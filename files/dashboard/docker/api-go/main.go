// Lab dashboard API — Go port of the FastAPI service.
// Single static binary, stdlib HTTP, SQLite via modernc (no cgo).
package main

import (
	"crypto/aes"
	"crypto/cipher"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"golang.org/x/crypto/scrypt"
	"golang.org/x/crypto/ssh"

	_ "modernc.org/sqlite"
)

var (
	dbPath       = env("NETDB", "/data/net.db")
	secret       = env("JWT_SECRET", "")
	cookieSecure = env("COOKIE_SECURE", "false") == "true"
	tokenTTL     = envInt("TOKEN_TTL", 1800)
	staticDir    = env("STATIC_DIR", "/app/static")
)

// ------------------------------------------------------------------ proxy
// The API never sees the visitor's TLS connection. Pangolin terminates it and
// forwards plain HTTP over the docker bridge, so r.TLS is nil on every public
// request. Three things broke because of that:
//
//   - HSTS was never sent on https://ansible.dpdns.org, because the guard was
//     `if r.TLS != nil`.
//   - the session cookie was not Secure, for the same reason.
//   - worse: handleLogin keyed the rate limiter on r.RemoteAddr, which is the
//     connector's bridge address for every visitor. Ten wrong passwords from
//     one attacker would have locked out the whole public site.
//
// So the scheme and the client address are read from the forwarding headers,
// but only when the immediate peer is a proxy we actually run. If the header
// were trusted from anyone, a caller could pick its own IP and walk straight
// past the rate limiter, which is the bug we are fixing.
//
// The default is deliberately narrow: the API's own docker bridge (lab_default
// is 172.20.0.0/16, the connector peers from 172.20.0.1) plus loopback. It is
// NOT "all of RFC1918" - a lab client on 192.168.23.x reaches :8080 directly,
// so its X-Forwarded-For must be ignored or it could dodge the limiter.
// Widen this with TRUSTED_PROXIES only if another hop is added in front.
var trustedProxies = parseTrustedProxies(env("TRUSTED_PROXIES",
	"127.0.0.0/8,::1/128,172.20.0.0/16"))

func parseTrustedProxies(spec string) []*net.IPNet {
	var out []*net.IPNet
	for _, part := range strings.Split(spec, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		if _, n, err := net.ParseCIDR(part); err == nil {
			out = append(out, n)
		}
	}
	return out
}

func hostOf(addr string) string {
	if h, _, err := net.SplitHostPort(addr); err == nil {
		return h
	}
	return addr
}

// fromTrustedProxy reports whether the immediate peer is one of our proxies.
func fromTrustedProxy(r *http.Request) bool {
	ip := net.ParseIP(hostOf(r.RemoteAddr))
	if ip == nil {
		return false
	}
	for _, n := range trustedProxies {
		if n.Contains(ip) {
			return true
		}
	}
	return false
}

// requestScheme is "https" when the request arrived over TLS directly, or when
// a trusted proxy says it terminated TLS for us.
func requestScheme(r *http.Request) string {
	if r.TLS != nil {
		return "https"
	}
	if fromTrustedProxy(r) {
		if p := strings.TrimSpace(strings.Split(r.Header.Get("X-Forwarded-Proto"), ",")[0]); p != "" {
			return strings.ToLower(p)
		}
	}
	return "http"
}

// clientIP is the real visitor address. Behind the proxy it comes from
// X-Forwarded-For, walking right to left and skipping hops that are themselves
// trusted proxies: the rightmost untrusted entry is the one our proxy appended,
// and anything a client put further left can be forged.
func clientIP(r *http.Request) string {
	direct := hostOf(r.RemoteAddr)
	if !fromTrustedProxy(r) {
		return direct
	}
	xf := r.Header.Get("X-Forwarded-For")
	if xf == "" {
		return direct
	}
	parts := strings.Split(xf, ",")
	for i := len(parts) - 1; i >= 0; i-- {
		cand := strings.TrimSpace(parts[i])
		ip := net.ParseIP(cand)
		if ip == nil {
			continue
		}
		trusted := false
		for _, n := range trustedProxies {
			if n.Contains(ip) {
				trusted = true
				break
			}
		}
		if !trusted {
			return cand
		}
	}
	return direct
}

func env(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return d
}

func envInt(k string, d int) int {
	if v, err := strconv.Atoi(os.Getenv(k)); err == nil {
		return v
	}
	return d
}

// ---------------------------------------------------------------- db

var db *sql.DB

func openDB() error {
	dsn := "file:" + dbPath + "?_pragma=busy_timeout(15000)&_pragma=journal_mode(WAL)&_pragma=foreign_keys(1)"
	var err error
	db, err = sql.Open("sqlite", dsn)
	if err != nil {
		return err
	}
	db.SetMaxOpenConns(4)
	db.SetMaxIdleConns(2)
	db.SetConnMaxLifetime(time.Hour)
	return db.Ping()
}

// ---------------------------------------------------------------- json

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func fail(w http.ResponseWriter, code int, msg string) {
	writeJSON(w, code, map[string]string{"detail": msg})
}

func decode(r *http.Request, v any) error {
	return json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(v)
}

// ---------------------------------------------------------------- crypto

func hashPassword(pw string) (string, error) {
	salt := make([]byte, 16)
	if _, err := rand.Read(salt); err != nil {
		return "", err
	}
	dk, err := scrypt.Key([]byte(pw), salt, 16384, 8, 1, 32)
	if err != nil {
		return "", err
	}
	return fmt.Sprintf("scrypt$16384$8$1$%s$%s", hex.EncodeToString(salt), hex.EncodeToString(dk)), nil
}

func verifyPassword(pw, stored string) bool {
	p := strings.Split(stored, "$")
	if len(p) != 6 || p[0] != "scrypt" {
		return false
	}
	n, _ := strconv.Atoi(p[1])
	r, _ := strconv.Atoi(p[2])
	pp, _ := strconv.Atoi(p[3])
	salt, err1 := hex.DecodeString(p[4])
	want, err2 := hex.DecodeString(p[5])
	if err1 != nil || err2 != nil {
		return false
	}
	dk, err := scrypt.Key([]byte(pw), salt, n, r, pp, 32)
	if err != nil {
		return false
	}
	return subtle.ConstantTimeCompare(dk, want) == 1
}

func b64(b []byte) string { return base64.RawURLEncoding.EncodeToString(b) }

func jwtSign(userID int64, jti string) string {
	head := b64([]byte(`{"alg":"HS256","typ":"JWT"}`))
	body := b64([]byte(fmt.Sprintf(`{"sub":%d,"jti":%q,"exp":%d}`, userID, jti, time.Now().Unix()+int64(tokenTTL))))
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(head + "." + body))
	return head + "." + body + "." + b64(mac.Sum(nil))
}

func jwtParse(token string) (int64, string, bool) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 {
		return 0, "", false
	}
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(parts[0] + "." + parts[1]))
	if subtle.ConstantTimeCompare(mac.Sum(nil), mustB64(parts[2])) != 1 {
		return 0, "", false
	}
	raw, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil {
		return 0, "", false
	}
	var c struct {
		Sub int64  `json:"sub"`
		Jti string `json:"jti"`
		Exp int64  `json:"exp"`
	}
	if json.Unmarshal(raw, &c) != nil || c.Exp < time.Now().Unix() {
		return 0, "", false
	}
	return c.Sub, c.Jti, true
}

func mustB64(s string) []byte {
	b, _ := base64.RawURLEncoding.DecodeString(s)
	return b
}

func aesEncrypt(key []byte, plain string) ([]byte, error) {
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return nil, err
	}
	nonce := make([]byte, gcm.NonceSize())
	if _, err := rand.Read(nonce); err != nil {
		return nil, err
	}
	return append(nonce, gcm.Seal(nil, nonce, []byte(plain), nil)...), nil
}

func aesDecrypt(key, blob []byte) (string, error) {
	block, err := aes.NewCipher(key)
	if err != nil {
		return "", err
	}
	gcm, err := cipher.NewGCM(block)
	if err != nil {
		return "", err
	}
	if len(blob) < gcm.NonceSize() {
		return "", fmt.Errorf("ciphertext too short")
	}
	out, err := gcm.Open(nil, blob[:gcm.NonceSize()], blob[gcm.NonceSize():], nil)
	return string(out), err
}

func netdbKey() []byte {
	h := os.Getenv("NETDB_KEY")
	if len(h) != 64 {
		return nil
	}
	k, err := hex.DecodeString(h)
	if err != nil {
		return nil
	}
	return k
}

// ---------------------------------------------------------------- auth

type User struct {
	ID       int64  `json:"id"`
	Username string `json:"username"`
	Role     string `json:"role"`
}

func currentUser(r *http.Request) (*User, bool) {
	c, err := r.Cookie("sess")
	if err != nil {
		return nil, false
	}
	uid, jti, ok := jwtParse(c.Value)
	if !ok {
		return nil, false
	}
	var u User
	err = db.QueryRow(`SELECT u.id, u.username, u.role FROM sessions s
	                   JOIN users u ON u.id = s.user_id
	                   WHERE s.jti = ? AND s.expires_at > datetime('now')`, jti).
		Scan(&u.ID, &u.Username, &u.Role)
	if err != nil || u.ID != uid {
		return nil, false
	}
	return &u, true
}

func withUser(h func(http.ResponseWriter, *http.Request, *User)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		u, ok := currentUser(r)
		if !ok {
			fail(w, http.StatusUnauthorized, "auth required")
			return
		}
		h(w, r, u)
	}
}

func withAdmin(h func(http.ResponseWriter, *http.Request, *User)) http.HandlerFunc {
	return withUser(func(w http.ResponseWriter, r *http.Request, u *User) {
		if u.Role != "admin" {
			fail(w, http.StatusForbidden, "admin only")
			return
		}
		h(w, r, u)
	})
}

var attempts = map[string][]time.Time{}
var attemptMu = make(chan struct{}, 1)

// loginWindow is how long a failed attempt keeps counting, and loginMaxFailures
// is how many are tolerated inside it. Only failures are recorded: counting
// successful logins against the budget locked out an operator who reloaded the
// page a few times, which is exactly the person this is meant to let in.
const (
	loginWindow      = 5 * time.Minute
	loginMaxFailures = 10
)

// rateBlocked reports whether this address has failed too often lately.
func rateBlocked(ip string) bool {
	attemptMu <- struct{}{}
	defer func() { <-attemptMu }()
	now := time.Now()
	keep := attempts[ip][:0]
	for _, t := range attempts[ip] {
		if now.Sub(t) < loginWindow {
			keep = append(keep, t)
		}
	}
	attempts[ip] = keep
	return len(keep) >= loginMaxFailures
}

// rateFail records one failed attempt.
func rateFail(ip string) {
	attemptMu <- struct{}{}
	defer func() { <-attemptMu }()
	attempts[ip] = append(attempts[ip], time.Now())
}

// rateClearForget drops the history after a good login, so a correct password
// always resets the counter.
func rateClear(ip string) {
	attemptMu <- struct{}{}
	defer func() { <-attemptMu }()
	delete(attempts, ip)
}

// ---------------------------------------------------------------- models

type Device struct {
	ID             int64   `json:"id"`
	Hostname       string  `json:"hostname"`
	MgmtIP         string  `json:"mgmt_ip"`
	EffectiveKind  string  `json:"effective_kind"`
	KindConfidence float64 `json:"kind_confidence"`
	Vendor         *string `json:"vendor"`
	Model          *string `json:"model"`
	AssetTag       *string `json:"asset_tag"`
	Site           string  `json:"site"`
	LastSeen       *string `json:"last_seen"`
	LastState      *string `json:"last_state"`
	// LastReachable answers a different question than LastState. LastState is
	// the SNMP verdict; LastReachable is whether the host answered at all.
	// A router whose snmpd stopped is reachable and unmonitored, which is not
	// the same thing as being down.
	LastReachable  *string `json:"last_reachable"`
	ReachMethod    *string `json:"reach_method"`
	SSHPort        int     `json:"ssh_port"`
	TelnetPort     int     `json:"telnet_port"`
}

const deviceSQL = `SELECT d.id, d.hostname, d.mgmt_ip,
       COALESCE(d.kind_override, d.kind) AS effective_kind,
       d.kind_confidence, d.vendor, d.model, d.asset_tag,
       COALESCE(s.name,'') AS site, d.last_seen, d.last_state,
       d.last_reachable, d.reach_method,
       d.ssh_port, d.telnet_port
FROM devices d LEFT JOIN sites s ON s.id = d.site_id`

func scanDevices(rows *sql.Rows) ([]Device, error) {
	defer rows.Close()
	out := []Device{}
	for rows.Next() {
		var d Device
		if err := rows.Scan(&d.ID, &d.Hostname, &d.MgmtIP, &d.EffectiveKind, &d.KindConfidence,
			&d.Vendor, &d.Model, &d.AssetTag, &d.Site, &d.LastSeen, &d.LastState,
			&d.LastReachable, &d.ReachMethod,
			&d.SSHPort, &d.TelnetPort); err != nil {
			return nil, err
		}
		out = append(out, d)
	}
	return out, rows.Err()
}

// ---------------------------------------------------------------- handlers

func handleHealthz(w http.ResponseWriter, r *http.Request) {
	if err := db.Ping(); err != nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]bool{"ok": false})
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func handleLogin(w http.ResponseWriter, r *http.Request) {
	// Behind the proxy r.RemoteAddr is the connector's bridge address for every
	// visitor, so keying the limiter on it locked out the whole site after ten
	// wrong passwords from one person. clientIP() returns the real address.
	ip := clientIP(r)
	if rateBlocked(ip) {
		fail(w, http.StatusTooManyRequests, "too many attempts")
		return
	}
	var body struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	if err := decode(r, &body); err != nil || body.Username == "" || body.Password == "" {
		fail(w, http.StatusBadRequest, "invalid request")
		return
	}
	var id int64
	var hash string
	err := db.QueryRow("SELECT id, pw_hash FROM users WHERE username = ?", body.Username).Scan(&id, &hash)
	if err != nil || !verifyPassword(body.Password, hash) {
		rateFail(ip)
		logEvent(0, "warning", "login failed for user "+body.Username)
		fail(w, http.StatusUnauthorized, "bad credentials")
		return
	}
	rateClear(ip)
	resetRevealBudget(id)
	jti := randomToken(16)
	if _, err := db.Exec(`INSERT INTO sessions(jti, user_id, expires_at, ip, ua)
	                      VALUES (?,?,datetime('now', ?),?,?)`,
		jti, id, fmt.Sprintf("+%d seconds", tokenTTL), ip, truncate(r.UserAgent(), 180)); err != nil {
		fail(w, http.StatusInternalServerError, "session error")
		return
	}
	http.SetCookie(w, &http.Cookie{
		Name: "sess", Value: jwtSign(id, jti), Path: "/", MaxAge: tokenTTL,
		HttpOnly: true, Secure: cookieSecure || requestScheme(r) == "https", SameSite: http.SameSiteStrictMode,
	})
	var role, name string
	_ = db.QueryRow("SELECT username, role FROM users WHERE id = ?", id).Scan(&name, &role)
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "user": name, "role": role})
}

func handleLogout(w http.ResponseWriter, r *http.Request, u *User) {
	if c, err := r.Cookie("sess"); err == nil {
		if _, jti, ok := jwtParse(c.Value); ok {
			_, _ = db.Exec("DELETE FROM sessions WHERE jti = ?", jti)
		}
	}
	http.SetCookie(w, &http.Cookie{Name: "sess", Value: "", Path: "/", MaxAge: -1})
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func handleMe(w http.ResponseWriter, r *http.Request, u *User) {
	theme, layout := "light", "detailed"
	rows, err := db.Query("SELECT key, value FROM settings")
	if err == nil {
		defer rows.Close()
		for rows.Next() {
			var k, v string
			if rows.Scan(&k, &v) == nil {
				switch k {
				case "theme":
					theme = v
				case "layout":
					layout = v
				}
			}
		}
	}
	writeJSON(w, http.StatusOK, map[string]string{
		"user": u.Username, "role": u.Role, "theme": theme, "layout": layout,
	})
}

func handleSummary(w http.ResponseWriter, r *http.Request, u *User) {
	// "down" here must mean what the Monitor page means by it, or the two
	// disagree the moment a device answers ICMP without answering SNMP.
	//
	// last_state is the SNMP verdict; last_reachable is the host verdict. A
	// box that pings but has no agent is `state=down, reach=up`, and counting
	// that as an outage is how eleven healthy containers were reported as a
	// red outage. It is reachable-and-unmonitored, so it is counted separately
	// and not as down.
	// last_reachable lives on `devices`, not on the view, so it has to be
	// joined in rather than selected from v_inventory.
	rows, err := db.Query(`SELECT v.effective_kind, COUNT(*),
	                              SUM(v.last_state='up'),
	                              SUM(COALESCE(d.last_reachable,'')='up' AND v.last_state<>'up'),
	                              SUM(COALESCE(d.last_reachable,'')<>'up' AND v.last_state<>'up')
	                       FROM v_inventory v
	                       LEFT JOIN devices d ON d.id = v.id
	                       GROUP BY v.effective_kind`)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	defer rows.Close()
	out := []map[string]any{}
	for rows.Next() {
		var kind string
		var n, up, blind, down sql.NullInt64
		if rows.Scan(&kind, &n, &up, &blind, &down) == nil {
			out = append(out, map[string]any{
				"kind": kind, "n": n.Int64, "up": up.Int64,
				"blind": blind.Int64, "down": down.Int64,
			})
		}
	}
	writeJSON(w, http.StatusOK, out)
}

func handleDevices(w http.ResponseWriter, r *http.Request, u *User) {
	rows, err := db.Query(deviceSQL + " ORDER BY d.hostname")
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	list, err := scanDevices(rows)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, list)
}

func handlePatchDevice(w http.ResponseWriter, r *http.Request, u *User) {
	id, _ := strconv.ParseInt(r.PathValue("id"), 10, 64)
	var body map[string]any
	if err := decode(r, &body); err != nil {
		fail(w, http.StatusBadRequest, "invalid request")
		return
	}
	allowed := map[string]bool{"mgmt_ip": true, "ssh_port": true, "telnet_port": true,
		"asset_tag": true, "notes": true, "kind_override": true}
	sets, args := []string{}, []any{}
	for k, v := range body {
		if !allowed[k] || v == nil {
			continue
		}
		if k == "kind_override" {
			s, _ := v.(string)
			if s != "" && s != "router" && s != "l3switch" && s != "switch" && s != "server" {
				fail(w, http.StatusBadRequest, "bad kind_override")
				return
			}
		}
		sets = append(sets, k+" = ?")
		args = append(args, v)
	}
	if len(sets) == 0 {
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "changed": 0})
		return
	}
	args = append(args, id)
	res, err := db.Exec("UPDATE devices SET "+strings.Join(sets, ", ")+" WHERE id = ?", args...)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	n, _ := res.RowsAffected()
	if n == 0 {
		fail(w, http.StatusNotFound, "no such device")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "changed": n})
}

func handleCredentials(w http.ResponseWriter, r *http.Request, u *User) {
	id, _ := strconv.ParseInt(r.PathValue("id"), 10, 64)
	var body struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	if err := decode(r, &body); err != nil {
		fail(w, http.StatusBadRequest, "invalid request")
		return
	}
	key := netdbKey()
	if key == nil {
		fail(w, http.StatusServiceUnavailable, "NETDB_KEY not configured")
		return
	}
	blob, err := aesEncrypt(key, body.Password)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	res, err := db.Exec("UPDATE devices SET username = ?, password_enc = ? WHERE id = ?",
		body.Username, blob, id)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	if n, _ := res.RowsAffected(); n == 0 {
		fail(w, http.StatusNotFound, "no such device")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func handleDeviceHealth(w http.ResponseWriter, r *http.Request, u *User) {
	id, _ := strconv.ParseInt(r.PathValue("id"), 10, 64)
	rng := r.URL.Query().Get("range")
	if rng == "" {
		rng = "5m"
	}
	type row struct {
		TS      string   `json:"ts"`
		CPUPct  *float64 `json:"cpu_pct"`
		MemPct  *float64 `json:"mem_pct"`
		DiskPct *float64 `json:"disk_pct"`
		NetIn   *float64 `json:"net_in_bps"`
		NetOut  *float64 `json:"net_out_bps"`
	}
	collect := func(q string, args ...any) ([]row, error) {
		rs, err := db.Query(q, args...)
		if err != nil {
			return nil, err
		}
		defer rs.Close()
		out := []row{}
		for rs.Next() {
			var x row
			if err := rs.Scan(&x.TS, &x.CPUPct, &x.MemPct, &x.DiskPct, &x.NetIn, &x.NetOut); err == nil {
				out = append(out, x)
			}
		}
		return out, rs.Err()
	}

	if rng == "live" {
		rs, err := collect(`SELECT ts, cpu_pct, mem_pct, disk_pct, net_in_bps, net_out_bps
		                    FROM health_samples WHERE device_id = ?
		                    ORDER BY ts DESC LIMIT 60`, id)
		if err != nil {
			fail(w, http.StatusInternalServerError, err.Error())
			return
		}
		for i, j := 0, len(rs)-1; i < j; i, j = i+1, j-1 {
			rs[i], rs[j] = rs[j], rs[i]
		}
		writeJSON(w, http.StatusOK, rs)
		return
	}

	if rng == "all" {
		rs, err := collect(`SELECT ts, cpu_pct, mem_pct, disk_pct, net_in_bps, net_out_bps
		                    FROM health_samples WHERE device_id = ? ORDER BY ts`, id)
		if err != nil {
			fail(w, http.StatusInternalServerError, err.Error())
			return
		}
		step := len(rs) / 240
		if step < 1 {
			step = 1
		}
		out := []row{}
		for i := 0; i < len(rs); i += step {
			out = append(out, rs[i])
		}
		writeJSON(w, http.StatusOK, out)
		return
	}

	minutes := map[string]int{"5m": 5, "15m": 15, "30m": 30, "60m": 60, "6h": 360, "12h": 720, "24h": 1440}
	m, ok := minutes[rng]
	if !ok {
		fail(w, http.StatusBadRequest, "bad range")
		return
	}
	rs, err := collect(`SELECT strftime('%Y-%m-%d %H:%M', ts) AS b,
	                           ROUND(AVG(cpu_pct),1), ROUND(AVG(mem_pct),1), ROUND(AVG(disk_pct),1),
	                           ROUND(AVG(net_in_bps),0), ROUND(AVG(net_out_bps),0)
	                    FROM health_samples
	                    WHERE device_id = ? AND ts >= datetime('now', ?)
	                    GROUP BY b ORDER BY b`, id, fmt.Sprintf("-%d minutes", m))
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, rs)
}

func handleEvents(w http.ResponseWriter, r *http.Request, u *User) {
	limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
	if limit <= 0 || limit > 500 {
		limit = 50
	}
	sev := r.URL.Query().Get("severity")
	q := `SELECT e.ts, e.severity, e.message, COALESCE(d.hostname,'')
	      FROM events e LEFT JOIN devices d ON d.id = e.device_id`
	args := []any{}
	if sev != "" {
		q += " WHERE e.severity = ?"
		args = append(args, sev)
	}
	q += " ORDER BY e.ts DESC LIMIT ?"
	args = append(args, limit)

	rs, err := db.Query(q, args...)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	defer rs.Close()
	out := []map[string]any{}
	for rs.Next() {
		var ts, severity, msg, host string
		if rs.Scan(&ts, &severity, &msg, &host) == nil {
			out = append(out, map[string]any{"ts": ts, "severity": severity, "message": msg, "hostname": host})
		}
	}
	writeJSON(w, http.StatusOK, out)
}

func handleTopology(w http.ResponseWriter, r *http.Request, u *User) {
	nodes := []map[string]any{}
	// protected travels with the node: the UI must not offer a Delete button on
	// infrastructure, and the API must refuse the call even if it is forged.
	nr, err := db.Query(`SELECT v.id, v.hostname, v.mgmt_ip, v.effective_kind, v.last_state,
	                            COALESCE(d.protected,0), d.last_reachable, d.reach_method
	                     FROM v_inventory v LEFT JOIN devices d ON d.id = v.id`)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	for nr.Next() {
		var id int64
		var host, ip, kind string
		var state, reachable, method sql.NullString
		var prot int
		if nr.Scan(&id, &host, &ip, &kind, &state, &prot, &reachable, &method) == nil {
			nodes = append(nodes, map[string]any{"id": id, "hostname": host, "mgmt_ip": ip,
				"effective_kind": kind, "last_state": state.String, "protected": prot == 1,
				"last_reachable": reachable.String, "reach_method": method.String})
		}
	}
	nr.Close()

	links := []map[string]any{}
	lr, err := db.Query(`SELECT a_device_id, b_device_id, if_a, if_b, proto FROM links`)
	if err == nil {
		for lr.Next() {
			var a, b int64
			var ia, ib, proto sql.NullString
			if lr.Scan(&a, &b, &ia, &ib, &proto) == nil {
				links = append(links, map[string]any{"a_device_id": a, "b_device_id": b,
					"if_a": ia.String, "if_b": ib.String, "proto": proto.String})
			}
		}
		lr.Close()
	}
	writeJSON(w, http.StatusOK, map[string]any{"nodes": nodes, "links": links})
}

func handleGetSettings(w http.ResponseWriter, r *http.Request, u *User) {
	out := map[string]string{}
	rs, err := db.Query("SELECT key, value FROM settings")
	if err == nil {
		defer rs.Close()
		for rs.Next() {
			var k, v string
			if rs.Scan(&k, &v) == nil {
				out[k] = v
			}
		}
	}
	writeJSON(w, http.StatusOK, out)
}

func handlePutSettings(w http.ResponseWriter, r *http.Request, u *User) {
	var body map[string]string
	if err := decode(r, &body); err != nil {
		fail(w, http.StatusBadRequest, "invalid request")
		return
	}
	allow := map[string]map[string]bool{
		"theme":  {"light": true, "dark": true},
		"layout": {"detailed": true, "simple": true},
	}
	for k, v := range body {
		ok, exists := allow[k]
		if !exists || !ok[v] {
			fail(w, http.StatusBadRequest, "bad setting: "+k)
			return
		}
	}
	for k, v := range body {
		if _, err := db.Exec(`INSERT INTO settings(key, value) VALUES(?,?)
		                      ON CONFLICT(key) DO UPDATE SET value = excluded.value`, k, v); err != nil {
			fail(w, http.StatusInternalServerError, err.Error())
			return
		}
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func handleChangePassword(w http.ResponseWriter, r *http.Request, u *User) {
	var body struct {
		Old string `json:"old"`
		New string `json:"new"`
	}
	if err := decode(r, &body); err != nil || len(body.New) < 8 {
		fail(w, http.StatusBadRequest, "new password needs 8+ characters")
		return
	}
	var hash string
	if err := db.QueryRow("SELECT pw_hash FROM users WHERE id = ?", u.ID).Scan(&hash); err != nil {
		fail(w, http.StatusNotFound, "no such user")
		return
	}
	if !verifyPassword(body.Old, hash) {
		fail(w, http.StatusUnauthorized, "current password is incorrect")
		return
	}
	newHash, err := hashPassword(body.New)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	if _, err := db.Exec("UPDATE users SET pw_hash = ? WHERE id = ?", newHash, u.ID); err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

var usernameRe = regexp.MustCompile(`^[A-Za-z0-9_.-]{3,32}$`)

func handleListUsers(w http.ResponseWriter, r *http.Request, u *User) {
	rs, err := db.Query("SELECT id, username, role, created_at FROM users ORDER BY id")
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	defer rs.Close()
	out := []map[string]any{}
	for rs.Next() {
		var id int64
		var name, role string
		var created sql.NullString
		if rs.Scan(&id, &name, &role, &created) == nil {
			out = append(out, map[string]any{"id": id, "username": name, "role": role, "created_at": created.String})
		}
	}
	writeJSON(w, http.StatusOK, out)
}

func handleAddUser(w http.ResponseWriter, r *http.Request, u *User) {
	var body struct {
		Username string `json:"username"`
		Password string `json:"password"`
		Role     string `json:"role"`
	}
	if err := decode(r, &body); err != nil {
		fail(w, http.StatusBadRequest, "invalid request")
		return
	}
	if !usernameRe.MatchString(body.Username) {
		fail(w, http.StatusBadRequest, "username must be 3-32 chars: letters, digits, . _ -")
		return
	}
	if len(body.Password) < 8 {
		fail(w, http.StatusBadRequest, "password needs 8+ characters")
		return
	}
	if body.Role != "viewer" && body.Role != "admin" {
		fail(w, http.StatusBadRequest, "bad role")
		return
	}
	hash, err := hashPassword(body.Password)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	if _, err := db.Exec("INSERT INTO users(username, pw_hash, role) VALUES(?,?,?)",
		body.Username, hash, body.Role); err != nil {
		fail(w, http.StatusConflict, "username already exists")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func handleSetRole(w http.ResponseWriter, r *http.Request, u *User) {
	id, _ := strconv.ParseInt(r.PathValue("id"), 10, 64)
	var body struct {
		Role string `json:"role"`
	}
	if err := decode(r, &body); err != nil || (body.Role != "viewer" && body.Role != "admin") {
		fail(w, http.StatusBadRequest, "bad role")
		return
	}
	res, err := db.Exec("UPDATE users SET role = ? WHERE id = ?", body.Role, id)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	if n, _ := res.RowsAffected(); n == 0 {
		fail(w, http.StatusNotFound, "no such user")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

func handleDeleteUser(w http.ResponseWriter, r *http.Request, u *User) {
	id, _ := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if id == u.ID {
		fail(w, http.StatusBadRequest, "cannot delete the account you are using")
		return
	}
	res, err := db.Exec("DELETE FROM users WHERE id = ?", id)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	if n, _ := res.RowsAffected(); n == 0 {
		fail(w, http.StatusNotFound, "no such user")
		return
	}
	writeJSON(w, http.StatusOK, map[string]bool{"ok": true})
}

// What the Terminal console may run. Every entry is a read-only diagnostic:
// nothing here writes, restarts, installs or deletes. `show ...` is translated
// to `vtysh -c '...'` further down, so the same list serves FRR routers and
// plain Linux hosts.
//
// ping, traceroute and ip neigh were added because "can this PC reach that PC"
// is the single most common thing an operator wants to prove in this lab, and
// the console could not answer it. The argument is still validated: the
// allowlist matches a prefix, so `ping 192.168.23.11` passes and
// `ping 8.8.8.8; rm -rf /` does not (the whole string must start with an
// allowed command, and `;` after a valid prefix is rejected below).
var allowedCmds = []string{
	"show ip ospf neighbor", "show ip route summary", "show ip route",
	"show version", "show interfaces", "show run", "show memory",
	"show ip interface brief", "show ip bgp summary", "show vlan brief",
	"uptime", "free -m", "df -h", "ip -br a", "ip addr show", "ip route show",
	"ip neigh show",
	"cat /etc/frr/frr.conf", "cat /etc/snmp/snmpd.conf", "cat /etc/resolv.conf",
	"ping", "traceroute", "uname -a", "ps", "netstat -rn", "whoami", "nslookup",
}

// Deliberately NOT in the list, because each of these has a write mode that a
// prefix match would let through:
//   ip route      -> `ip route add/del` changes the routing table
//   ip addr       -> `ip addr add/del` changes the interface
//   ip neigh      -> `ip neigh flush` empties the ARP cache
//   hostname      -> `hostname foo` renames the box
//   date          -> `date -s ...` sets the clock
// Only the read-only sub-forms above are allowed. This is a diagnostic
// console, not a shell.

// A command that reaches the shell must not contain a second one. The prefix
// check alone would accept "ping 1.1.1.1 && reboot", because it starts with an
// allowed word. These characters are how a shell chains, redirects or
// substitutes, and none of them belongs in a diagnostic command.
var shellMeta = []string{";", "&", "|", "`", "$(", ">", "<", "\n", "\r"}

func cmdAllowed(c string) bool {
	for _, m := range shellMeta {
		if strings.Contains(c, m) {
			return false
		}
	}
	for _, a := range allowedCmds {
		if c == a || strings.HasPrefix(c, a+" ") {
			return true
		}
	}
	return false
}

// vtyshHost reports whether `show ...` makes sense on this device, by asking
// the inventory rather than guessing from the address. The three lab routers
// are class 'router' and run FRR; the simulated workstations and the test
// switches are not, and `show` there is simply not a command.
func vtyshHost(hostname string) bool {
	var kind string
	err := db.QueryRow(`SELECT COALESCE(effective_kind,'') FROM v_inventory
	                    WHERE hostname = ?`, hostname).Scan(&kind)
	if err != nil {
		return false
	}
	k := strings.ToLower(kind)
	return k == "router" || k == "l3switch"
}

func handleTerminal(w http.ResponseWriter, r *http.Request, u *User) {
	id, _ := strconv.ParseInt(r.PathValue("id"), 10, 64)
	var body struct {
		Cmd string `json:"cmd"`
	}
	if err := decode(r, &body); err != nil {
		fail(w, http.StatusBadRequest, "invalid request")
		return
	}
	cmd := strings.TrimSpace(body.Cmd)
	if cmd == "" || len(cmd) > 200 || !cmdAllowed(cmd) {
		fail(w, http.StatusForbidden, "command not in allowlist")
		return
	}

	var host, mgmtIP string
	user := "root"
	port := 22
	var sshPort sql.NullInt64
	var uname sql.NullString
	var blob []byte
	if err := db.QueryRow(`SELECT hostname, mgmt_ip, username, ssh_port, password_enc
	                       FROM devices WHERE id = ?`, id).
		Scan(&host, &mgmtIP, &uname, &sshPort, &blob); err != nil {
		fail(w, http.StatusNotFound, "no such device")
		return
	}
	if uname.Valid {
		user = uname.String
	}
	if sshPort.Valid {
		port = int(sshPort.Int64)
	}
	if port == 0 {
		port = 22
	}

	key := netdbKey()
	if key == nil || len(blob) == 0 {
		fail(w, http.StatusServiceUnavailable, "no stored credential for this device")
		return
	}
	password, err := aesDecrypt(key, blob)
	if err != nil {
		fail(w, http.StatusInternalServerError, "cannot decrypt credential")
		return
	}

	// `show ...` is FRR syntax. It only exists on the routers, where it has to
	// be run through vtysh; on a plain Linux host the same words would be a
	// command-not-found. The device's class decides, not the command's prefix:
	// sending `show ip route` to a workstation produced "sh: show: not found",
	// which reads like a broken console rather than a wrong target.
	remote := cmd
	if strings.HasPrefix(cmd, "show") {
		if !vtyshHost(host) {
			fail(w, http.StatusBadRequest,
				"`show ...` is FRR syntax; this device is not a router. Try: ip -br a, ip route show, ping <ip>")
			return
		}
		remote = "vtysh -c '" + strings.ReplaceAll(cmd, "'", "") + "'"
	}

	cfg := &ssh.ClientConfig{
		User:            user,
		Auth:            []ssh.AuthMethod{ssh.Password(password)},
		HostKeyCallback: ssh.InsecureIgnoreHostKey(),
		Timeout:         8 * time.Second,
	}
	client, err := ssh.Dial("tcp", fmt.Sprintf("%s:%d", mgmtIP, port), cfg)
	if err != nil {
		fail(w, http.StatusBadGateway, "ssh failed: "+err.Error())
		return
	}
	defer client.Close()

	sess, err := client.NewSession()
	if err != nil {
		fail(w, http.StatusBadGateway, "ssh session failed: "+err.Error())
		return
	}
	defer sess.Close()
	out, _ := sess.CombinedOutput(remote)

	if len(out) > 20000 {
		out = out[len(out)-20000:]
	}
	logEvent(id, "info", truncate("terminal: "+cmd, 120))
	writeJSON(w, http.StatusOK, map[string]string{"host": host, "cmd": cmd, "output": string(out)})
}

func randomToken(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return base64.RawURLEncoding.EncodeToString(b)
}

func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n]
}

// ---------------------------------------------------------------- logs

// sigOf identifies an event class: same device + severity + message means the
// same kind of thing happening again, so a decision taken once applies later.
func sigOf(deviceID int64, severity, message string) string {
	h := sha256.Sum256([]byte(fmt.Sprintf("%d|%s|%s", deviceID, severity, message)))
	return hex.EncodeToString(h[:])[:16]
}

func ensureLogSchema() {
	_, _ = db.Exec(`CREATE TABLE IF NOT EXISTS log_decisions(
		sig      TEXT PRIMARY KEY,
		action   TEXT NOT NULL CHECK (action IN ('block','ignore','allow')),
		by_user  TEXT,
		at       TEXT NOT NULL DEFAULT (datetime('now')))`)
	// additive columns; errors are "duplicate column", which is the steady state
	_, _ = db.Exec("ALTER TABLE events ADD COLUMN sig TEXT")
	_, _ = db.Exec("ALTER TABLE events ADD COLUMN action TEXT")
	_, _ = db.Exec("ALTER TABLE events ADD COLUMN acked INTEGER NOT NULL DEFAULT 0")
	_, _ = db.Exec("CREATE INDEX IF NOT EXISTS ix_events_sig ON events(sig)")
	// backfill signatures for rows written before this feature existed
	rows, err := db.Query("SELECT id, COALESCE(device_id,0), severity, message FROM events WHERE sig IS NULL")
	if err != nil {
		return
	}
	type pending struct {
		id  int64
		sig string
	}
	var todo []pending
	for rows.Next() {
		var id, dev int64
		var sev, msg string
		if rows.Scan(&id, &dev, &sev, &msg) == nil {
			todo = append(todo, pending{id, sigOf(dev, sev, msg)})
		}
	}
	rows.Close()
	for _, t := range todo {
		_, _ = db.Exec("UPDATE events SET sig = ? WHERE id = ?", t.sig, t.id)
	}
}

func isBlocked(sig string) bool {
	var n int
	_ = db.QueryRow("SELECT COUNT(*) FROM log_decisions WHERE sig = ? AND action = 'block'", sig).Scan(&n)
	return n > 0
}

// logEvent writes an event unless that class has been blocked.
func logEvent(deviceID int64, severity, message string) {
	sig := sigOf(deviceID, severity, message)
	if isBlocked(sig) {
		return
	}
	// The column is a foreign key to devices with enforcement on, so an event
	// that belongs to no device - a login failure, a terminated connection -
	// has to be NULL. Passing 0 made the insert fail and the event vanish.
	var dev any
	if deviceID > 0 {
		dev = deviceID
	}
	_, _ = db.Exec("INSERT INTO events(device_id, severity, message, sig) VALUES (?,?,?,?)",
		dev, severity, message, sig)
}

func levelOf(sev string) string {
	switch sev {
	case "info":
		return "info"
	case "warning":
		return "warning"
	default:
		return "critical"
	}
}

func handleLogs(w http.ResponseWriter, r *http.Request, u *User) {
	q := r.URL.Query()
	page, _ := strconv.Atoi(q.Get("page"))
	if page < 1 {
		page = 1
	}
	per, _ := strconv.Atoi(q.Get("per_page"))
	if per <= 0 || per > 100 {
		per = 10
	}

	where := []string{"1=1"}
	args := []any{}
	switch q.Get("level") {
	case "info":
		where = append(where, "e.severity = 'info'")
	case "warning":
		where = append(where, "e.severity = 'warning'")
	case "critical":
		where = append(where, "e.severity IN ('average','high','disaster')")
	}
	// Ten fixed categories. They are message patterns rather than a new column
	// because the events table is written by three different producers and a
	// category column would be wrong for every row written before today.
	// Each entry is (key, human label, SQL predicate).
	switch q.Get("cat") {
	case "state":
		where = append(where, "e.message LIKE 'state %'")
	case "reach":
		where = append(where, "e.message LIKE '%unreachable%'")
	case "reboot":
		where = append(where, "(e.message LIKE '%restart%' OR e.message LIKE '%power loss%')")
	case "config":
		where = append(where, "(e.message LIKE '%config%' OR e.message LIKE '%vlan%' OR e.message LIKE '%route%')")
	case "security":
		where = append(where, "(e.message LIKE '%login%' OR e.message LIKE '%auth%' OR e.message LIKE '%denied%' OR e.message LIKE '%blocked%')")
	case "terminal":
		where = append(where, "e.message LIKE 'terminal:%'")
	case "lease":
		where = append(where, "(e.message LIKE '%lease%' OR e.message LIKE '%arp%' OR e.message LIKE '%new host%')")
	case "alert":
		where = append(where, "(e.message LIKE '%alert%' OR e.message LIKE '%delivery%')")
	case "discovery":
		where = append(where, "(e.message LIKE '%discover%' OR e.message LIKE '%unknown%' OR e.message LIKE '%unidentified%')")
	case "other":
		where = append(where, "(e.message NOT LIKE 'state %' AND e.message NOT LIKE '%unreachable%'"+
			" AND e.message NOT LIKE '%restart%' AND e.message NOT LIKE '%power loss%'"+
			" AND e.message NOT LIKE '%config%' AND e.message NOT LIKE '%vlan%' AND e.message NOT LIKE '%route%'"+
			" AND e.message NOT LIKE '%login%' AND e.message NOT LIKE '%auth%' AND e.message NOT LIKE '%denied%' AND e.message NOT LIKE '%blocked%'"+
			" AND e.message NOT LIKE 'terminal:%' AND e.message NOT LIKE '%lease%' AND e.message NOT LIKE '%arp%'"+
			" AND e.message NOT LIKE '%alert%' AND e.message NOT LIKE '%delivery%'"+
			" AND e.message NOT LIKE '%discover%' AND e.message NOT LIKE '%unknown%' AND e.message NOT LIKE '%unidentified%')")
	}
	if search := strings.TrimSpace(q.Get("q")); search != "" {
		where = append(where, "(e.message LIKE ? OR d.hostname LIKE ?)")
		args = append(args, "%"+search+"%", "%"+search+"%")
	}
	if q.Get("include_ignored") != "1" {
		where = append(where, "(e.action IS NULL OR e.action <> 'ignore')")
	}
	cond := strings.Join(where, " AND ")

	var total int
	if err := db.QueryRow(`SELECT COUNT(*) FROM events e
	                       LEFT JOIN devices d ON d.id = e.device_id WHERE `+cond, args...).Scan(&total); err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	pages := (total + per - 1) / per
	if pages < 1 {
		pages = 1
	}
	if page > pages {
		page = pages
	}

	rows, err := db.Query(`SELECT e.id, e.ts, e.severity, e.message,
	                              COALESCE(d.hostname,''), COALESCE(e.sig,''), COALESCE(e.action,'')
	                       FROM events e LEFT JOIN devices d ON d.id = e.device_id
	                       WHERE `+cond+` ORDER BY e.ts DESC, e.id DESC LIMIT ? OFFSET ?`,
		append(args, per, (page-1)*per)...)
	if err != nil {
		fail(w, http.StatusInternalServerError, err.Error())
		return
	}
	defer rows.Close()
	items := []map[string]any{}
	for rows.Next() {
		var id int64
		var ts, sev, msg, host, sig, action string
		if rows.Scan(&id, &ts, &sev, &msg, &host, &sig, &action) == nil {
			items = append(items, map[string]any{
				"id": id, "ts": ts, "severity": sev, "level": levelOf(sev),
				"message": msg, "device": host, "sig": sig, "action": action,
			})
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"items": items, "total": total, "page": page, "pages": pages, "per_page": per,
	})
}

func handleLogAction(w http.ResponseWriter, r *http.Request, u *User) {
	var body struct {
		Sig    string `json:"sig"`
		Action string `json:"action"`
	}
	if err := decode(r, &body); err != nil || len(body.Sig) < 8 {
		fail(w, http.StatusBadRequest, "sig required")
		return
	}
	switch body.Action {
	case "block", "ignore", "allow":
		_, err := db.Exec(`INSERT INTO log_decisions(sig, action, by_user) VALUES (?,?,?)
		                   ON CONFLICT(sig) DO UPDATE SET action = excluded.action,
		                                                 by_user = excluded.by_user,
		                                                 at = datetime('now')`,
			body.Sig, body.Action, u.Username)
		if err != nil {
			fail(w, http.StatusInternalServerError, err.Error())
			return
		}
		_, _ = db.Exec("UPDATE events SET action = ? WHERE sig = ?", body.Action, body.Sig)
	case "none":
		_, _ = db.Exec("DELETE FROM log_decisions WHERE sig = ?", body.Sig)
		_, _ = db.Exec("UPDATE events SET action = NULL WHERE sig = ?", body.Sig)
	default:
		fail(w, http.StatusBadRequest, "action must be block, ignore, allow or none")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "sig": body.Sig, "action": body.Action})
}

// ---------------------------------------------------------------- bootstrap

func bootstrap() {
	var n int
	if err := db.QueryRow("SELECT COUNT(*) FROM users").Scan(&n); err != nil {
		log.Fatal("bootstrap: ", err)
	}
	if n > 0 {
		return
	}
	user := env("ADMIN_USER", "admin")
	pass := os.Getenv("ADMIN_PASSWORD")
	generated := false
	if pass == "" {
		pass = randomToken(12)
		generated = true
	}
	hash, err := hashPassword(pass)
	if err != nil {
		log.Fatal("bootstrap hash: ", err)
	}
	if _, err := db.Exec("INSERT INTO users(username, pw_hash, role) VALUES(?,?,'admin')", user, hash); err != nil {
		log.Fatal("bootstrap insert: ", err)
	}
	_, _ = db.Exec("INSERT OR IGNORE INTO settings(key, value) VALUES('theme','light'),('layout','detailed')")

	// Never log the password. This line used to print it in the clear, and
	// container logs are the first thing any log collector ships off the box -
	// the same way the seed password reached the public repository history.
	// When the operator supplied ADMIN_PASSWORD they already know it. When it
	// was generated they have no other way to learn it, so it goes to a 0600
	// file beside the database instead of into the log stream.
	if !generated {
		log.Printf("BOOTSTRAP admin=%s created from ADMIN_PASSWORD", user)
	} else {
		pwFile := filepath.Join(filepath.Dir(dbPath), "admin-password.txt")
		msg := user + "\t" + pass + "\n"
		if err := os.WriteFile(pwFile, []byte(msg), 0600); err != nil {
			log.Printf("BOOTSTRAP admin=%s created with a generated password "+
				"that could not be written to %s: %v - rotate it now", user, pwFile, err)
		} else {
			log.Printf("BOOTSTRAP admin=%s created with a generated password; "+
				"read it from %s (0600) and delete that file", user, pwFile)
		}
	}
}

// ---------------------------------------------------------------- main

func main() {
	if len(secret) < 32 {
		log.Fatal("JWT_SECRET must be at least 32 chars")
	}
	for i := 0; i < 30; i++ {
		if _, err := os.Stat(dbPath); err == nil {
			break
		}
		time.Sleep(time.Second)
	}
	if err := openDB(); err != nil {
		log.Fatal("db: ", err)
	}
	defer db.Close()
	ensureLogSchema()
	ensureLabSchema()
	ensureTelegramSchema()   // adds shift_admins.telegram + the Telegram ledger tables
	ensureDiscoverySchema()  // B.9 new-device ledger, fed from the poller's ip_leases
	ensureStaffSchema()      // self-service roster requests from the Telegram group
	ensureComplianceSchema() // read-only FRR configuration compliance history
	ensureDeviceProtection() // r1/r2/r3/controller must never be auto-deleted
	bootstrap()

	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", handleHealthz)
	mux.HandleFunc("POST /api/login", handleLogin)
	mux.HandleFunc("POST /api/logout", withUser(handleLogout))
	mux.HandleFunc("GET /api/me", withUser(handleMe))
	mux.HandleFunc("GET /api/summary", withUser(handleSummary))
	mux.HandleFunc("GET /api/compliance", withUser(handleCompliance))
	mux.HandleFunc("GET /api/compliance/device", withUser(handleComplianceDevice))
	mux.HandleFunc("GET /api/devices", withUser(handleDevices))
	mux.HandleFunc("GET /api/ssh/pool", withUser(handleSSHPool))
	// Interactive terminal for the Database view. WebSocket, admin only.
	mux.HandleFunc("GET /api/ssh/session/{id}", withAdmin(handleSSHSession))
	// Reveal one device's password on demand (demo use). Admin only, logged.
	mux.HandleFunc("GET /api/devices/{id}/password", withAdmin(handleDevicePassword))
	// The reveal is a two-step act: confirm first, then read. See reveal.go for
	// why an admin-only button was not enough on its own.
	mux.HandleFunc("POST /api/devices/{id}/password/confirm", withAdmin(handlePasswordConfirm))
	mux.HandleFunc("PATCH /api/devices/{id}", withAdmin(handlePatchDevice))
	mux.HandleFunc("PUT /api/devices/{id}/credentials", withAdmin(handleCredentials))
	mux.HandleFunc("GET /api/devices/{id}/health", withUser(handleDeviceHealth))
	mux.HandleFunc("GET /api/events", withUser(handleEvents))
	mux.HandleFunc("GET /api/topology", withUser(handleTopology))
	mux.HandleFunc("GET /api/settings", withUser(handleGetSettings))
	mux.HandleFunc("PUT /api/settings", withAdmin(handlePutSettings))
	mux.HandleFunc("POST /api/account/password", withUser(handleChangePassword))
	mux.HandleFunc("GET /api/users", withAdmin(handleListUsers))
	mux.HandleFunc("POST /api/users", withAdmin(handleAddUser))
	mux.HandleFunc("PATCH /api/users/{id}", withAdmin(handleSetRole))
	mux.HandleFunc("DELETE /api/users/{id}", withAdmin(handleDeleteUser))
	mux.HandleFunc("POST /api/terminal/{id}/exec", withAdmin(handleTerminal))
	mux.HandleFunc("GET /api/logs", withUser(handleLogs))
	mux.HandleFunc("POST /api/logs/action", withAdmin(handleLogAction))

	// ---- operations layer (lab.go)
	mux.HandleFunc("GET /api/leases", withUser(handleLeases))
	mux.HandleFunc("PATCH /api/leases/{id}", withAdmin(handlePatchLease))
	// Terminating a connection is an operational action, so it is recorded in
	// the lease history and filed as an event rather than silently flipping a
	// flag: whoever picks up the next shift has to be able to see who cut what.
	mux.HandleFunc("POST /api/leases/{id}/terminate", withAdmin(handleTerminateLease))
	mux.HandleFunc("POST /api/leases/{id}/restore", withAdmin(handleRestoreLease))
	mux.HandleFunc("GET /api/lease-events", withUser(handleLeaseEvents))
	mux.HandleFunc("GET /api/reboots", withUser(handleReboots))
	mux.HandleFunc("GET /api/reachability", withUser(handleReachability))
	mux.HandleFunc("GET /api/poll", withUser(handlePollInfo))

	mux.HandleFunc("GET /api/shifts", withUser(handleShifts))
	mux.HandleFunc("PUT /api/shifts", withAdmin(handlePutShift))
	mux.HandleFunc("DELETE /api/shifts/{id}", withAdmin(handleDeleteShift))
	mux.HandleFunc("GET /api/handovers", withUser(handleHandovers))
	mux.HandleFunc("POST /api/handover", withAdmin(handleHandover))

	mux.HandleFunc("GET /api/alerts", withUser(handleAlerts))
	mux.HandleFunc("PATCH /api/alerts/rules/{id}", withAdmin(handlePutAlertRule))
	mux.HandleFunc("POST /api/alerts/test", withAdmin(handleTestAlert))
	mux.HandleFunc("POST /api/alerts/redispatch", withAdmin(handleRedispatch))

	mux.HandleFunc("GET /api/logs/analysis", withUser(handleLogAnalysis))
	mux.HandleFunc("POST /api/logs/analysis/{id}/ack", withAdmin(handleAckFinding))
	mux.HandleFunc("POST /api/events/{id}/ack", withAdmin(handleAckEvent))

	mux.HandleFunc("GET /api/devices/pool", withUser(handleDevicePool))
	mux.HandleFunc("POST /api/devices", withAdmin(handleAddDevice))
	mux.HandleFunc("DELETE /api/devices/{id}", withAdmin(handleDeleteDevice))
	mux.HandleFunc("POST /api/topology/discover", withAdmin(handleDiscover))
	mux.HandleFunc("GET /api/topology/proposals", withUser(handleProposals))
	mux.HandleFunc("POST /api/topology/proposals/{id}", withAdmin(handleDecideProposal))

	mux.HandleFunc("GET /api/dns", withUser(handleDNS))
	mux.HandleFunc("PUT /api/dns", withAdmin(handlePutDNS))
	mux.HandleFunc("DELETE /api/dns/{id}", withAdmin(handleDeleteDNS))

	// Operational surface. The controller does the work over SSH; these routes
	// only read its status files and leave request markers for a host cron job.
	mux.HandleFunc("GET /api/ops", withUser(handleOps))
	mux.HandleFunc("GET /api/ops/telemetry", withUser(handleOpsTelemetry))
	mux.HandleFunc("GET /api/ops/activity", withUser(handleOpsActivity))
	mux.HandleFunc("GET /api/ops/gaps", withUser(handleOpsGaps))
	mux.HandleFunc("POST /api/ops/snapshot", withAdmin(handleOpsSnapshot))
	mux.HandleFunc("POST /api/ops/retention", withAdmin(handleOpsRetention))

	// ---- B.9 new device discovery (poller ARP data -> ledger)
	mux.HandleFunc("GET /api/discovery", withUser(handleDiscovery))
	mux.HandleFunc("POST /api/discovery/action", withAdmin(handleDiscoveryAction))

	// ---- Telegram incident alerts. Reads are for any signed-in user; every
	// write is admin-only. The frontend hides the controls too, but this is the
	// real boundary (defense in depth, runbook 4.1c).
	mux.HandleFunc("GET /api/telegram/status", withUser(handleTelegramStatus))
	mux.HandleFunc("GET /api/telegram/followers", withUser(handleTelegramFollowers))
	mux.HandleFunc("GET /api/telegram/incidents", withUser(handleTelegramIncidents))
	mux.HandleFunc("GET /api/telegram/deliveries", withUser(handleTelegramDeliveries))
	mux.HandleFunc("PUT /api/telegram/config", withAdmin(handleTelegramConfig))
	mux.HandleFunc("DELETE /api/telegram/config", withAdmin(handleTelegramDelete))
	mux.HandleFunc("GET /api/staff/lookup", withAdmin(handleStaffLookup))
	mux.HandleFunc("GET /api/staff/requests", withUser(handleStaffRequests))
	mux.HandleFunc("POST /api/staff/requests/{id}", withAdmin(handleStaffDecision))
	mux.HandleFunc("POST /api/telegram/auth", withUser(handleTelegramAuth))
	mux.HandleFunc("POST /api/telegram/link-token", withUser(handleTelegramLinkToken))
	mux.HandleFunc("POST /api/telegram/test", withAdmin(handleTelegramTest))
	mux.HandleFunc("POST /api/telegram/alert", withAdmin(handleTelegramAlert))
	mux.HandleFunc("POST /api/telegram/incident", withAdmin(handleTelegramIncident))

	noStore := func(p string) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Cache-Control", "no-store, max-age=0")
			http.ServeFile(w, r, filepath.Join(staticDir, p))
		}
	}
	mux.HandleFunc("GET /{$}", noStore("index.html"))
	mux.HandleFunc("GET /app", noStore("app.html"))
	// Static assets carry a ?v= cache-buster, so the versioned ones can be
	// cached hard - a reload then costs nothing. Without an explicit header the
	// browser falls back to heuristic freshness, which is how a page kept
	// pointing at the previous build's CSS and looked like the deploy had done
	// nothing at all. The unversioned HTML shell is the opposite case: it names
	// the versions, so it must never be served from cache.
	fs := http.StripPrefix("/static/", http.FileServer(http.Dir(staticDir)))
	mux.Handle("GET /static/", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Query().Get("v") != "":
			w.Header().Set("Cache-Control", "public, max-age=31536000, immutable")
		case strings.HasSuffix(r.URL.Path, ".html"):
			w.Header().Set("Cache-Control", "no-store, max-age=0")
		default:
			w.Header().Set("Cache-Control", "public, max-age=3600")
		}
		fs.ServeHTTP(w, r)
	}))

	// One handler for both listeners.
	//
	// The headers below are the whole answer to "what stops someone who opens
	// DevTools". They do not stop DevTools - nothing can - but they remove the
	// things an attacker would use it *for*:
	//
	//   CSP          stops injected or edited script from calling the API, and
	//                stops the page being framed for clickjacking. script-src
	//                has no 'unsafe-inline' and no 'unsafe-eval', which is why
	//                the device-classification script was moved to boot.js.
	//                style-src keeps 'unsafe-inline' because the views set
	//                style="..." attributes on chart bars; that is a styling
	//                risk only, not a script-execution one.
	//   nosniff      stops the browser guessing a .txt is JavaScript.
	//   no-referrer  stops the lab URL leaking to any external link.
	//   frame-options  belt-and-braces with CSP frame-ancestors for old clients.
	//   HSTS         only over TLS - including TLS terminated by the proxy in
	//                front of us, which is the only way the public site on :443
	//                ever sees it. requestScheme() decides, and it trusts the
	//                forwarding header only from our own proxies; promising HSTS
	//                on a plain-HTTP request would be a lie the :8080 listener
	//                cannot keep.
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		h := w.Header()
		h.Set("Content-Security-Policy",
			"default-src 'self'; "+
				"script-src 'self'; "+
				"style-src 'self' 'unsafe-inline'; "+
				"img-src 'self' data:; "+
				"font-src 'self' data:; "+
				"connect-src 'self'; "+
				"frame-ancestors 'none'; "+
				"base-uri 'self'; "+
				"form-action 'self'; "+
				"object-src 'none'")
		h.Set("X-Content-Type-Options", "nosniff")
		h.Set("X-Frame-Options", "DENY")
		h.Set("Referrer-Policy", "no-referrer")
		h.Set("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
		if requestScheme(r) == "https" {
			h.Set("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
		}
		mux.ServeHTTP(w, r)
	})
	srv := &http.Server{
		Addr:              ":8000",
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	// A trusted certificate is optional until a DuckDNS token exists. When the
	// files appear, a second listener starts on 8443; :8080 stays up so the lab
	// never loses its local entry point while certificates are being arranged.
	if certPresent() {
		port := env("TLS_PORT", "8443")
		go func() {
			tlsSrv := &http.Server{
				Addr:              ":" + port,
				Handler:           handler,
				ReadHeaderTimeout: 5 * time.Second,
				IdleTimeout:       60 * time.Second,
			}
			log.Println("TLS listening on :" + port)
			if err := tlsSrv.ListenAndServeTLS(env("TLS_CERT", ""), env("TLS_KEY", "")); err != nil {
				log.Println("TLS listener:", err)
			}
		}()
	} else {
		log.Println("no certificate at TLS_CERT - HTTPS listener disabled, HTTP :8000 only")
	}
	// optional: the same records that back the UI can be served as a real
	// zone, so http://lab.local:8080 works without /etc/hosts
	startDNS()

	// Background long-polling for /start, /follow and /done. It idles when no
	// token is configured and only ever makes outbound HTTPS calls - no new
	// public listener or webhook is opened for it.
	startTelegramPoller()

	log.Println("listening on :8000")
	log.Fatal(srv.ListenAndServe())
}
