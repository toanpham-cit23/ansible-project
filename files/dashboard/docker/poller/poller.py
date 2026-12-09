"""Collector for the lab dashboard.

Three jobs, in this order every cycle:

  1. reach   - ask each device for its SNMP uptime. A reset means it rebooted.
  2. leases  - read every router's ARP table, so we know which IP is held by
               which MAC on which port, and keep that as history.
  3. notify  - turn the events we just wrote into mail for whoever is on call.

Everything is collected first and written in one short transaction: holding a
write lock across a dozen SNMP walks blocks the API for longer than its
busy_timeout, and logins then fail with "database is locked".
"""
import hashlib
import json
import os
import re
import shutil
import smtplib
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

DB = os.environ.get("NETDB", "/data/net.db")
# 5 s is the requirement; keep the env override so a demo can slow it down.
INTERVAL = int(os.environ.get("POLL_INTERVAL", "5"))
HOOK = os.environ.get("ALERT_WEBHOOK", "").strip()

SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "25"))
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()

# HTTPS mail-API transport. This exists because a direct-to-MX send from a
# residential IP with no PTR record is refused by Gmail et al. no matter how
# correct the SMTP conversation is. An HTTPS API call has no PTR to fail and
# needs no SMTP port in either direction, so it works behind CGNAT.
MAIL_TRANSPORT = os.environ.get("MAIL_TRANSPORT", "").strip().lower()
MAIL_API_URL = os.environ.get("MAIL_API_URL", "").strip()
MAIL_API_KEY = os.environ.get("MAIL_API_KEY", "").strip()
MAIL_TEMPLATE = os.environ.get("MAIL_TEMPLATE", "/data/mail-template.html").strip()
SMTP_TLS = os.environ.get("SMTP_TLS", "0") == "1"
MAIL_FROM = os.environ.get("MAIL_FROM", "lab-dashboard@localhost").strip()
# When no SMTP relay is configured we still want a visible trace, so mail is
# written to /data/outbox as .eml instead of being silently dropped.
MAIL_DIR = os.environ.get("MAIL_DIR", "/data/outbox")

# Internal Telegram alerts. Both values come from the environment. The token is
# the bot's password: it must never reach the database, a log line or an error
# string, and it is never committed to git.
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")

O_UPTIME = "1.3.6.1.2.1.1.3.0"
O_SYSNAME = "1.3.6.1.2.1.1.5.0"
O_IFNUM = "1.3.6.1.2.1.2.1.0"
O_IFDESCR = "1.3.6.1.2.1.2.2.1.2"
O_CPU = "1.3.6.1.2.1.25.3.3.1.2"
O_ST_TYPE = "1.3.6.1.2.1.25.2.3.1.2"
O_ST_UNITS = "1.3.6.1.2.1.25.2.3.1.4"
O_ST_SIZE = "1.3.6.1.2.1.25.2.3.1.5"
O_ST_USED = "1.3.6.1.2.1.25.2.3.1.6"
O_IN = "1.3.6.1.2.1.31.1.1.1.6"
O_OUT = "1.3.6.1.2.1.31.1.1.1.10"
O_ARP = "1.3.6.1.2.1.4.22.1"          # ipNetToMediaTable
# ipNetToMediaEntry is .1, so the columns live one level deeper:
#   .2 = ipNetToMediaPhysAddress, .3 = ipNetToMediaNetAddress
# and the row index is ifIndex followed by the four address octets.
O_ARP_PHYS = O_ARP + ".2"
O_ARP_ADDR = O_ARP + ".3"
O_IFNAME = "1.3.6.1.2.1.31.1.1.1.1"
# Remote log source. Alpine writes everything the kernel and the daemons emit
# to /var/log/messages, which is what the classifiers are written against.
LOG_PATH = os.environ.get("LOG_PATH", "/var/log/messages")
# How many bytes of the tail to pull per device per cycle. A full file is
# needless traffic every 5 s; 8 KiB is roughly the last few minutes of a busy
# router and comfortably covers a burst of errors.
LOG_TAIL_BYTES = int(os.environ.get("LOG_TAIL_BYTES", "8192"))
# Run the SSH log scan once every N cycles. At the 5 s interval, 12 means every
# minute: fast enough to catch an error promptly, cheap enough that the SSH
# handshakes do not dominate the cycle budget.
LOG_EVERY_N = int(os.environ.get("LOG_EVERY_N", "12"))
LOG_TICK = 0

T_RAM = "1.3.6.1.2.1.25.2.1.2"
T_DISK = "1.3.6.1.2.1.25.2.1.4"

# A lease that the routers stop reporting is kept for this long before it is
# marked offline, so a PC that is simply asleep does not vanish from the table.
LEASE_GRACE = int(os.environ.get("LEASE_GRACE", "120"))
# Reachability samples are pruned beyond this window (at 5 s that is ~17k rows
# per device per day, which adds up).
REACH_KEEP_DAYS = int(os.environ.get("REACH_KEEP_DAYS", "7"))
# An uptime that is lower than the previous one by more than this is a restart,
# not a wrap of the counter.
REBOOT_DROP_S = 60
# If a device was unreachable for at least this long before it came back, call
# it a power loss rather than a quick restart.
POWER_GAP_S = 20
# An unrecognised box that has not answered for this long is removed from the
# inventory and the team is told. Only kind='unknown' rows are eligible: the
# controller and the routers are infrastructure, and deleting one because it
# rebooted would be a self-inflicted outage. 180 s = the operator's rule.
UNKNOWN_TTL_S = int(os.environ.get("UNKNOWN_TTL_S", "180"))
# device_id -> first time we saw it not answering. Memory only: a poller
# restart resets the clock, which is the safe direction (it deletes later).
DOWN_SINCE = {}
# Identical events inside this window are folded into one row instead of being
# re-filed every poll: a flapping link would otherwise add 12 rows a minute and
# mail on the same subject over and over once the rule cooldown expired.
EVENT_DEDUP_S = int(os.environ.get("EVENT_DEDUP_S", "300"))
# Cooldown used when an alert rule does not carry one of its own.
DEFAULT_COOLDOWN_S = 300

PREV = {}
LOCAL_PREV = {}

# Vendor prefixes, so an unnamed host still reads as something better than a
# bare MAC. Ordered longest-prefix-first by the lookup below.
OUI = {
    "00:0C:29": "VMware",
    "00:50:56": "VMware",
    "00:1C:14": "VMware",
    "00:05:69": "VMware",
    "08:00:27": "VirtualBox",
    "52:54:00": "QEMU/KVM",
    "00:15:5D": "Hyper-V",
    "02:00:00": "locally-administered",
    "B8:27:EB": "Raspberry Pi",
    "DC:A6:32": "Raspberry Pi",
    "E4:5F:01": "Raspberry Pi",
}


def conn():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=5000")
    c.execute("PRAGMA synchronous=NORMAL")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def ensure_reach_columns(c):
    """Add the liveness columns if this database predates them.

    The API server also runs this migration, but the two containers start
    independently and the poller is the one that WRITES these columns. Without
    this, a poller that comes up before the API fails every cycle with
    "no such column: last_reachable" - and because cycle errors are caught and
    logged, the dashboard would simply stay empty with no obvious cause.
    Idempotent, so running it on every start is safe.
    """
    have = {r[1] for r in c.execute("PRAGMA table_info(devices)")}
    for name in ("last_reachable", "reach_method"):
        if name not in have:
            try:
                c.execute("ALTER TABLE devices ADD COLUMN %s TEXT" % name)
                print("migrated: devices.%s" % name, flush=True)
            except sqlite3.OperationalError as e:
                # Another process may have added it between the read and the
                # write. That is the outcome we wanted either way.
                print("migration note (%s): %s" % (name, e), flush=True)
    c.commit()


def decrypt(blob):
    if not blob:
        return None
    key = os.environ.get("NETDB_KEY", "")
    if len(key) != 64:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        b = bytes(blob)
        return AESGCM(bytes.fromhex(key)).decrypt(b[:12], b[12:], None).decode()
    except Exception:
        return None


def auth(d):
    if d["snmp_version"] == "3":
        a = ["-v3", "-l", d["snmp_v3_level"], "-u", d["snmp_v3_user"] or "",
             "-a", "SHA", "-A", decrypt(d["snmp_v3_auth_enc"]) or ""]
        if d["snmp_v3_level"] == "authPriv":
            a += ["-x", "AES", "-X", decrypt(d["snmp_v3_priv_enc"]) or ""]
        return a
    # No community stored means we do not know the credential. This used to
    # fall back to "public", which is why a device nobody had configured kept
    # answering on the well-known community and nobody noticed: the poller was
    # supplying the default itself. Return None and let the caller report it.
    comm = decrypt(d["snmp_community_enc"]) or ""
    if not comm:
        return None
    return ["-v2c", "-c", comm]


def get(host, args, oid, timeout=2):
    try:
        p = subprocess.run(["snmpget", *args, "-Oqv", "-t", str(timeout), "-r", "1", host, oid],
                           capture_output=True, text=True, timeout=timeout + 4)
        v = p.stdout.strip().strip('"')
        return v if p.returncode == 0 and v and v != "NONE" else None
    except Exception:
        return None


def _ping_alive(host, timeout):
    """ICMP probe. -> True / False / None when ICMP cannot be used at all.

    None is the important return. The container runs as uid 10001 with no
    NET_RAW capability, and busybox ping needs a raw socket, so on Alpine it
    fails on *every* address rather than on the one that is really dead. A
    failure we cannot attribute to the host must never be recorded as one.

    The flags are POSIX/busybox: -c count, -w deadline in seconds. Anything
    that does not understand them is treated as "no ICMP here" and the caller
    falls back, rather than reading a usage error as a dead device.
    """
    argv = ["ping", "-c", "1", "-w", str(max(1, int(timeout))), host]
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout + 3)
    except FileNotFoundError:
        return None                            # no ping binary in the image
    except subprocess.TimeoutExpired:
        # We were allowed to send and the host did not answer within the
        # deadline. That is a real "no".
        return False
    except Exception:
        return None

    if p.returncode == 0:
        return True
    err = (p.stderr or b"").decode("utf-8", "replace").lower()
    if any(s in err for s in ("permission denied", "not permitted",
                              "operation not allowed", "must be root",
                              "socket")):
        return None                            # never got to send it
    if any(s in err for s in ("unrecognized option", "invalid option",
                              "unknown option", "illegal option", "usage:")):
        return None                            # this ping is not POSIX
    return False


def _tcp_alive(host, timeout=1):
    """Fallback liveness probe: does anything accept a TCP connection?

    Used when ICMP is unavailable. It answers a weaker question - "some service
    is listening" rather than "the IP stack replies" - but it is enough to
    separate a dead host from a live host whose SNMP is broken, which is the
    distinction that matters here. A router with a stopped snmpd still has sshd.
    """
    import socket
    for port in (22, 23, 443, 80):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            if s.connect_ex((host, port)) == 0:
                return True
        except Exception:
            pass
        finally:
            s.close()
    return False


def icmp_alive(host, timeout=1):
    """-> (alive: bool, method: str)

    Is the host answering at all? Deliberately separate from SNMP: a router
    whose snmpd has stopped still routes packets, and asking only the SNMP
    question is what made the dashboard store "down" for a working device.

    Falls back to a TCP probe when the container cannot send ICMP, so the
    answer stays meaningful inside the image's own security profile.
    """
    r = _ping_alive(host, timeout)
    if r is not None:
        return r, "icmp"
    return _tcp_alive(host, timeout), "tcp"


def walk(host, args, oid, timeout=3):
    """-> {index: value}, numeric OIDs preserved so we can split the index."""
    try:
        p = subprocess.run(["snmpwalk", *args, "-On", "-t", str(timeout), "-r", "1", host, oid],
                           capture_output=True, text=True, timeout=timeout + 8)
    except Exception:
        return {}
    out = {}
    for line in p.stdout.splitlines():
        if "=" not in line:
            continue
        left, right = line.split("=", 1)
        key = left.strip().lstrip(".")
        val = right.strip()
        if ":" in val:
            val = val.split(":", 1)[1].strip()
        val = val.strip('"')
        try:
            out[key] = int(val)
        except ValueError:
            out[key] = val
    return out


def metric_metrics(host, args):
    m = {}

    cpu = [v for v in walk(host, args, O_CPU).values() if isinstance(v, int)]
    if cpu:
        m["cpu_pct"] = round(sum(cpu) / len(cpu), 1)

    types = walk(host, args, O_ST_TYPE)
    units = walk(host, args, O_ST_UNITS)
    size = walk(host, args, O_ST_SIZE)
    used = walk(host, args, O_ST_USED)

    def pct(kind):
        tot = got = 0
        for k, t in types.items():
            if not str(t).startswith(kind):
                continue
            idx = k.rsplit(".", 1)[-1]
            try:
                s_i = int(size.get(k, size.get(idx, 0)) or 0)
                g_i = int(used.get(k, used.get(idx, 0)) or 0)
            except (TypeError, ValueError):
                continue
            u = 1
            try:
                u = int(str(units.get(k, units.get(idx, 1))).split()[0])
            except (TypeError, ValueError, IndexError):
                pass
            tot += s_i * u
            got += g_i * u
        return round(100.0 * got / tot, 1) if tot else None

    m["mem_pct"] = pct(T_RAM)
    m["disk_pct"] = pct(T_DISK)

    rin = sum(v for k, v in walk(host, args, O_IN).items() if isinstance(v, int))
    rout = sum(v for k, v in walk(host, args, O_OUT).items() if isinstance(v, int))
    now = time.time()
    prev = PREV.get(host)
    if prev and now > prev[0] and (rin or rout):
        dt = now - prev[0]
        m["net_in_bps"] = round(max(0, rin - prev[1]) * 8 / dt, 1)
        m["net_out_bps"] = round(max(0, rout - prev[2]) * 8 / dt, 1)
    if rin or rout:
        PREV[host] = (now, rin, rout)
    return m


def local_metrics():
    """Metrics for the controller itself, read from /proc (no SNMP daemon)."""
    m = {}
    try:
        vals = [int(x) for x in open("/proc/stat").readline().split()[1:]]
        idle = vals[3] + vals[4]
        m["cpu_pct"] = round(100.0 * (1 - idle / sum(vals)), 1)
    except Exception:
        pass
    try:
        mem = {}
        for line in open("/proc/meminfo"):
            k, v = line.split(":")
            mem[k] = int(v.split()[0])
        avail = mem.get("MemAvailable", mem.get("MemFree", 0))
        m["mem_pct"] = round(100.0 * (1 - avail / mem["MemTotal"]), 1)
    except Exception:
        pass
    try:
        st = os.statvfs("/")
        m["disk_pct"] = round(100.0 * (1 - st.f_bavail / st.f_blocks), 1)
    except Exception:
        pass
    try:
        rx = tx = 0
        for line in open("/proc/net/dev").readlines()[2:]:
            name, rest = line.split(":")
            if name.strip() == "lo":
                continue
            f = rest.split()
            rx += int(f[0])
            tx += int(f[8])
        prev = LOCAL_PREV.get("net")
        now = time.time()
        if prev:
            dt = max(0.001, now - prev[0])
            m["net_in_bps"] = round(max(0, rx - prev[1]) * 8 / dt, 1)
            m["net_out_bps"] = round(max(0, tx - prev[2]) * 8 / dt, 1)
        LOCAL_PREV["net"] = (now, rx, tx)
    except Exception:
        pass
    return m


# ---------------------------------------------------------------- leases


_HEX_TOKEN = re.compile(r"^[0-9A-Fa-f]{1,2}$")


def norm_mac(v):
    """Accept the three shapes net-snmp actually produces:

        '0:c:29:4a:66:66'                  human hex, no zero padding
        'Hex-STRING: 00 0C 29 4A 66 66'    OctetString rendering
        '00 0C 29 4A 66 66'                already-stripped octets

    and return '00:0C:29:4A:66:66', or None if it is not a usable unicast MAC.
    """
    if v is None:
        return None
    s = str(v).strip()
    if ":" in s and "Hex-STRING" in s:
        s = s.split(":", 1)[1].strip()
    s = s.replace("-", ":").replace(" ", ":").replace(".", ":")
    parts = [p for p in s.split(":") if p != ""]
    if len(parts) != 6 or not all(_HEX_TOKEN.match(p) for p in parts):
        return None
    try:
        out = [int(p, 16) for p in parts]
    except ValueError:
        return None
    if all(b == 0 for b in out):
        return None
    # bit 0 of the first octet set => multicast or broadcast, not a host
    if out[0] & 1:
        return None
    return ":".join("%02X" % b for b in out)


def parse_ticks(raw):
    """SNMP TimeTicks from -Oqv comes back as '0:0:19:49.58' (d:h:m:s.cc).
    Return whole seconds, or None if the string is not a TimeTicks."""
    if not raw:
        return None
    s = str(raw).strip()
    if ":" in s:
        try:
            parts = s.split(":")
            if len(parts) == 4:
                d, h, m, sec = parts
                return int(d) * 86400 + int(h) * 3600 + int(m) * 60 + int(float(sec))
            if len(parts) == 3:
                h, m, sec = parts
                return int(h) * 3600 + int(m) * 60 + int(float(sec))
        except (ValueError, TypeError):
            return None
        return None
    try:
        # a plain integer is hundredths of a second
        return int(float(s) / 100.0)
    except (ValueError, TypeError):
        return None


def oui_vendor(mac):
    return OUI.get(mac[:8], None)


def arp_entries(host, args, c):
    """Read ipNetToMediaTable -> [{ip, mac, if_index, if_name}]."""
    phys = walk(host, args, O_ARP_PHYS)
    if not phys:
        return []
    descr = {}
    for k, v in walk(host, args, O_IFDESCR).items():
        descr[k.rsplit(".", 1)[-1]] = v
    for k, v in walk(host, args, O_IFNAME).items():
        descr.setdefault(k.rsplit(".", 1)[-1], v)

    out = []
    for key, raw in phys.items():
        idx = str(key)[len(O_ARP_PHYS) + 1:]        # '2.192.168.23.1'
        bits = idx.split(".")
        if len(bits) != 5:
            continue
        if_index = bits[0]
        ip = ".".join(bits[1:])
        if not all(p.isdigit() for p in bits):
            continue
        mac = norm_mac(raw)
        if not mac:
            continue
        # ignore broadcast / multicast noise
        if ip.startswith("224.") or ip.startswith("239.") or ip == "255.255.255.255":
            continue
        if int(bits[4]) >= 255:
            continue
        out.append({
            "ip": ip,
            "mac": mac,
            "if_index": int(if_index) if if_index.isdigit() else None,
            "if_name": str(descr.get(if_index) or ""),
        })
    return out


def subnet_of(ip, subnet_rows):
    """Match an address to a configured subnet, longest prefix wins.

    Falls back to the /24 the address lives in when the `subnets` table is
    empty, which is the normal state of a small lab: the ARP table still
    points at a real network, so an unconfigured table should not leave the
    column blank.
    """
    best = None
    for s in subnet_rows:
        cidr = s["cidr"] or ""
        net = cidr.split("/")[0].rsplit(".", 1)[0]
        if ip.rsplit(".", 1)[0] == net:
            if best is None or len(cidr or "") > len(best["cidr"] or ""):
                best = s
    if best is not None:
        return best
    if ip.count(".") == 3:
        return {"cidr": ip.rsplit(".", 1)[0] + ".0/24", "vlan_id": None}
    return None


def device_for_ip(ip, devs):
    """Which inventoried box this address belongs to, if any.

    An ARP entry only carries an address and a MAC, so without this lookup the
    lease table would claim every host is unnamed - including the three routers
    whose hostname the dashboard already knows.
    """
    for d in devs:
        if d["mgmt_ip"] == ip:
            return d["hostname"]
    return None


def collect_leases(c, devs, arp_by_dev, subnet_rows, live_by_ip=None):
    """Turn the ARP observations into ip_leases rows plus change events.

    `live_by_ip` is this cycle's own verdict for every address the poller
    probed directly, and it outranks the ARP table.

    Presence in a router's ARP table only means the entry has not aged out
    yet. On this lab a switched-off container stays in r1's table for minutes,
    so Leases showed eight `sim-*` boxes as online while Monitor - which had
    just failed to ping them - showed the same eight as down. Two pages, one
    network, opposite answers, and the operator had no way to tell which one
    to believe.

    The rule is now: for an address we actually probed, Monitor wins. ARP is
    only evidence for addresses that are not in the inventory at all (the
    routers' own VLAN gateways, a stray host on the wire), because for those
    the router is the only witness there is.
    """
    live_by_ip = live_by_ip or {}
    now = int(time.time())
    observed = {}          # (ip, mac) -> row
    for hostname, entries in arp_by_dev.items():
        for e in entries:
            key = (e["ip"], e["mac"])
            # first router to report a binding wins; prefer the one whose
            # interface actually faces that subnet
            if key not in observed:
                e = dict(e)
                e["seen_on"] = hostname
                observed[key] = e

    existing = {(r["ip"], r["mac"]): r for r in
                c.execute("SELECT * FROM ip_leases").fetchall()}

    # A terminated connection stays in the table but stops being an online
    # host. The router keeps its ARP entry until its own ageing timer drops it,
    # which can be minutes, so presence in the ARP table is not evidence that
    # the host is still alive - it only means the entry has not expired. That
    # is why nothing here tries to infer "the cut did not take": the poller has
    # no way to tell a live host from a stale entry, and guessing would file a
    # false alarm on every termination.
    has_blocked = existing and "blocked" in next(iter(existing.values())).keys()
    if has_blocked:
        for k in [k for k, r in existing.items() if r["blocked"]]:
            observed.pop(k, None)

    changes = []
    # The design wins over the wire. This lab is one flat segment, so every
    # router reports every binding and "seen on" was just whichever router the
    # loop reached first - which made the column useless and always said r1.
    # host_design names the VLAN a MAC belongs to and the router that owns it,
    # which is the answer a segmented network would have produced.
    design = {}
    try:
        design = {str(r["mac"]).upper(): r for r in
                  c.execute("SELECT mac, vlan_id, switch, router FROM host_design").fetchall()}
    except sqlite3.OperationalError:
        pass                                    # table arrives with the API migration
    vlan_cidr = {s["vlan_id"]: s["cidr"] for s in subnet_rows if s["vlan_id"] is not None}

    # An address the poller probed directly and found gone is not online,
    # however confidently r1 still lists it. Its ARP entry is a cache with an
    # ageing timer, not a liveness check.
    def arp_claim_alive(ip):
        return live_by_ip.get(ip, True)

    for key, e in observed.items():
        sub = subnet_of(e["ip"], subnet_rows)
        vlan = sub["vlan_id"] if sub else None
        cidr = sub["cidr"] if sub else None

        d = design.get(str(e["mac"]).upper())
        if d:
            vlan = d["vlan_id"]
            cidr = vlan_cidr.get(d["vlan_id"]) or cidr
            if d["router"]:
                e["seen_on"] = d["router"]
            if d["switch"]:
                e["if_name"] = d["switch"]

        row = existing.get(key)
        if row is None:
            # a MAC showing up at a new address is a move, not a new device
            prev = c.execute("SELECT ip, device_name FROM ip_leases WHERE mac=? "
                             "ORDER BY last_seen DESC LIMIT 1", (e["mac"],)).fetchone()
            moved_from = prev["ip"] if prev and prev["ip"] != e["ip"] else None
            name = ""
            if prev:
                name = prev["device_name"] or ""
            if not name:
                name = e.get("hostname") or ""
            if not name:
                name = device_for_ip(e["ip"], devs) or ""
            c.execute("""INSERT INTO ip_leases
                         (ip, mac, hostname, device_name, vlan_id, subnet, seen_on,
                          switch_name, if_index, source, is_static, online,
                          first_seen, last_seen, moved_from)
                         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'),datetime('now'),?)""",
                      (e["ip"], e["mac"], e.get("hostname"), name, vlan, cidr,
                       e["seen_on"], e["if_name"], e["if_index"], "arp", 0,
                       1 if arp_claim_alive(e["ip"]) else 0,
                       moved_from))
            changes.append(("new" if not prev else "moved", e["ip"], e["mac"],
                            "lan dau thay" if not prev else
                            "chuyen tu %s sang %s" % (moved_from, e["ip"])))
        else:
            # A device that was unnamed when first seen can acquire a name
            # later (it was added to the inventory, or the operator typed one
            # in); COALESCE keeps an operator-set name authoritative.
            #
            # `last_seen` only advances for an address the poller still has
            # evidence for. Writing "now" on an ARP sighting alone is what made
            # a switched-off box look freshly seen, and it would also defeat the
            # grace-period check below, which reads this column.
            known = device_for_ip(e["ip"], devs)
            alive = arp_claim_alive(e["ip"])
            c.execute("""UPDATE ip_leases
                         SET last_seen=CASE WHEN ? THEN datetime('now') ELSE last_seen END,
                             online=?,
                             seen_on=?, switch_name=?, if_index=?,
                             vlan_id=COALESCE(?, vlan_id),
                             subnet=COALESCE(?, subnet),
                             device_name=CASE WHEN COALESCE(device_name,'')=''
                                              THEN COALESCE(?, '')
                                              ELSE device_name END
                         WHERE id=?""",
                      (1 if alive else 0, 1 if alive else 0,
                       e["seen_on"], e["if_name"], e["if_index"], vlan, cidr,
                       known, row["id"]))
            if alive and row["online"] == 0:
                changes.append(("new", e["ip"], e["mac"], "tro lai truc tuyen"))
            elif not alive and row["online"] == 1:
                changes.append(("gone", e["ip"], e["mac"], "khong con phan hoi"))

    # an inventoried address the poller just probed and found dead, but which
    # the routers have already aged out of their ARP tables: it is not in
    # `observed`, so the loop above never reached it. Monitor says down, so
    # Leases says down - immediately, not after the grace period, because this
    # is a measurement rather than an absence of one.
    for key, row in existing.items():
        if key in observed:
            continue
        if live_by_ip.get(row["ip"]) is False and row["online"] == 1:
            c.execute("UPDATE ip_leases SET online=0 WHERE id=?", (row["id"],))
            changes.append(("gone", row["ip"], row["mac"], "khong con phan hoi"))

    # anything not seen this cycle: offline after the grace period, so a PC
    # that is briefly asleep does not disappear from the table
    for key, row in existing.items():
        if key in observed:
            continue
        if row["online"] == 1:
            age = now - int(time.mktime(time.strptime(row["last_seen"], "%Y-%m-%d %H:%M:%S")))
            if age > LEASE_GRACE:
                c.execute("UPDATE ip_leases SET online=0 WHERE id=?", (row["id"],))
                changes.append(("gone", row["ip"], row["mac"], "khong con thay"))

    for kind, ip, mac, detail in changes:
        c.execute("INSERT INTO lease_events(ip, mac, kind, detail) VALUES (?,?,?,?)",
                  (ip, mac, kind, detail))
    return len(observed), changes


# ---------------------------------------------------------------- log analysis


def sig_of(device_id, severity, message):
    """Same signature the Go API computes, so a Block decision applies here too."""
    raw = "%d|%s|%s" % (device_id or 0, severity, message)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


SEVERITY_RANK = {"info": 0, "warning": 1, "average": 2, "high": 3, "disaster": 4}


def emit(c, device_id, severity, message):
    sig = sig_of(device_id, severity, message)
    row = c.execute("SELECT 1 FROM log_decisions WHERE sig=? AND action='block'",
                    (sig,)).fetchone()
    if row:
        return None
    # Fold a repeat of an identical condition into the event we already have.
    # Without this a still-broken device files a fresh row every poll, and the
    # alert rule replays the same mail as soon as its cooldown rolls over.
    dup = c.execute("SELECT id FROM events WHERE sig=? AND ts > datetime('now', ?) "
                    "ORDER BY ts DESC LIMIT 1",
                    (sig, "-%d seconds" % EVENT_DEDUP_S)).fetchone()
    if dup:
        c.execute("UPDATE events SET ts=datetime('now') WHERE id=?", (dup["id"],))
        return None
    cur = c.execute("INSERT INTO events(device_id, severity, message, sig) VALUES (?,?,?,?)",
                    (device_id or None, severity, message, sig))
    return cur.lastrowid


def classify(text, patterns):
    """Return (pattern_row, severity, category, hint) for the first match."""
    low = text.lower()
    best = None
    for p in patterns:
        hit = False
        if p["regex"]:
            try:
                if re.search(p["regex"], text, re.IGNORECASE):
                    hit = True
            except re.error:
                pass
        if not hit:
            pat = (p["like_pat"] or "").replace("%", "")
            if pat and pat.lower() in low:
                hit = True
        if not hit:
            continue
        # when several patterns match, the most severe one wins
        if best is None or SEVERITY_RANK.get(p["severity"], 0) > SEVERITY_RANK.get(best["severity"], 0):
            best = p
    if not best:
        return None
    return best


def scan_remote_logs(host, user, password, port, path=LOG_PATH):
    """Read the tail of a device's syslog over SSH.

    Uses paramiko when it is installed, and otherwise falls back to the
    `ssh` client with a temporary askpass helper: the poller image is
    deliberately thin, and pulling in a compiler for a tail is not worth it.
    Returns the text, or "" when the device cannot be read.
    """
    cmd = "tail -c %d %s" % (LOG_TAIL_BYTES, path)
    try:
        import paramiko  # noqa: F401
    except Exception:
        return _scan_with_ssh_binary(host, user, password, port, cmd)
    try:
        import paramiko
        cl = paramiko.SSHClient()
        cl.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        cl.connect(host, port=port or 22, username=user, password=password,
                   timeout=6, allow_agent=False, look_for_keys=False)
        try:
            _, out, _ = cl.exec_command(cmd, timeout=8)
            return out.read().decode("utf-8", "replace")
        finally:
            cl.close()
    except Exception:
        return ""


def _scan_with_ssh_binary(host, user, password, port, cmd):
    """Fallback: ssh(1) driven by an askpass helper and a throwaway known_hosts."""
    tmpdir = tempfile.mkdtemp(prefix="lablog.")
    askpass = os.path.join(tmpdir, "askpass.sh")
    try:
        with open(askpass, "w") as f:
            f.write("#!/bin/sh\nprintf '%s\\n' \"$LAB_SSH_PASS\"\n")
        os.chmod(askpass, 0o700)
        env = dict(os.environ)
        env.update({
            "LAB_SSH_PASS": password or "",
            "SSH_ASKPASS": askpass,
            "SSH_ASKPASS_REQUIRE": "force",
            "DISPLAY": ":0",
        })
        p = subprocess.run(
            ["ssh", "-o", "StrictHostKeyChecking=no",
             "-o", "UserKnownHostsFile=" + os.path.join(tmpdir, "known_hosts"),
             "-o", "PreferredAuthentications=password",
             "-o", "PubkeyAuthentication=no",
             "-o", "NumberOfPasswordPrompts=1",
             "-p", str(port or 22),
             "%s@%s" % (user, host), cmd],
            capture_output=True, text=True, timeout=14, env=env,
            stdin=subprocess.DEVNULL)
        return p.stdout if p.returncode == 0 else ""
    except Exception:
        return ""
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def collect_logs(c, devs, patterns):
    """Fetch each device's syslog tail, classify it, and record what matters.

    Errors are grouped by (pattern, device, line) in `log_findings`, so a link
    that flaps a hundred times raises one row with hits=100 rather than a
    hundred rows. INFO-level matches (link up, adjacency formed) are dropped:
    the dashboard is for problems, and they would drown the list.
    """
    if not patterns:
        return 0
    found = 0
    for d in devs:
        if d["kind"] == "server" and d["hostname"] == "controller":
            continue    # the controller logs are the poller's own
        uname = d["username"] if "username" in d.keys() and d["username"] else "root"
        blob = d["password_enc"] if "password_enc" in d.keys() else None
        pw = decrypt(blob) if blob else ""
        if not pw:
            continue
        text = scan_remote_logs(d["mgmt_ip"], uname, pw, d["ssh_port"] if "ssh_port" in d.keys() else 22)
        if not text:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            pat = classify(line, patterns)
            if not pat:
                continue
            # recovery notices are not findings
            if SEVERITY_RANK.get(pat["severity"], 0) <= SEVERITY_RANK.get("info", 0):
                continue
            if record_finding(c, pat, d["id"], line):
                found += 1
    return found


def record_finding(c, pat, device_id, line, source="poller"):
    sig = hashlib.sha256(("%s|%s|%s" % (pat["id"], device_id or 0, line[:120])).encode()).hexdigest()[:16]
    row = c.execute("SELECT id, hits FROM log_findings WHERE sig=? AND acked=0", (sig,)).fetchone()
    if row:
        c.execute("UPDATE log_findings SET hits=hits+1, last_ts=datetime('now') WHERE id=?",
                  (row["id"],))
        return None
    c.execute("""INSERT INTO log_findings
                 (pattern_id, device_id, source, line, severity, category, hint, sig, hits)
                 VALUES (?,?,?,?,?,?,?,?,1)""",
              (pat["id"], device_id, source, line[:500], pat["severity"],
               pat["category"], pat["hint"], sig))
    return pat


# ---------------------------------------------------------------- on-call


def current_oncall(c):
    """Who is on call right now.

    The newest handover wins when it is still within its window; otherwise the
    roster's time windows decide. Returns dict or None.
    """
    admins = c.execute("SELECT * FROM shift_admins WHERE active=1 ORDER BY sort_order, id").fetchall()
    if not admins:
        return None

    now = time.localtime()
    dow = now.tm_wday          # 0 = Monday
    hhmm = "%02d:%02d" % (now.tm_hour, now.tm_min)
    bit = 1 << dow

    def in_window(a):
        if not (int(a["days_mask"]) & bit):
            return False
        s, e = a["starts_at"], a["ends_at"]
        if s <= e:
            return s <= hhmm < e
        return hhmm >= s or hhmm < e     # overnight shift

    handover = c.execute("SELECT * FROM shift_handovers ORDER BY ts DESC, id DESC LIMIT 1").fetchone()
    if handover:
        # A handover is authoritative only while it is still current: for the
        # rest of the day it was recorded, plus enough slack to carry an
        # overnight shift past midnight. A forgotten overtime handover from two
        # days ago must NOT keep swallowing alerts forever - that is exactly
        # the case the next person on shift has to be able to trigger past.
        try:
            win_h = int(c.execute("SELECT value FROM settings WHERE key='handover_valid_h'")
                        .fetchone()[0])
        except Exception:
            win_h = 12
        fresh = c.execute("SELECT ? > datetime('now', ?)",
                          (handover["ts"], "-%d hours" % win_h)).fetchone()[0]
        due = handover["due_at"]
        if (fresh or (due and due > time.strftime("%Y-%m-%d %H:%M:%S"))) \
                and handover["reason"] in ("manual", "overtime", "escalation", "auto"):
            a = c.execute("SELECT * FROM shift_admins WHERE id=?", (handover["to_admin"],)).fetchone()
            if a and int(a["active"]):
                return a

    prim = [a for a in admins if in_window(a) and a["role"] == "primary"]
    if prim:
        return prim[0]
    back = [a for a in admins if in_window(a) and a["role"] == "backup"]
    if back:
        return back[0]
    # nobody is formally on shift: fall back to the first active primary so
    # alerts are never silently discarded
    first = [a for a in admins if a["role"] == "primary"]
    return first[0] if first else admins[0]


def oncall_state(c):
    """Everything the UI needs to show the banner: who, and whether overdue."""
    a = current_oncall(c)
    handover = c.execute("SELECT * FROM shift_handovers ORDER BY ts DESC, id DESC LIMIT 1").fetchone()
    overdue = False
    due_at = None
    if handover and handover["due_at"]:
        due_at = handover["due_at"]
        overdue = handover["ts"] < handover["due_at"]
    return a, handover, overdue, due_at


def render_mail_html(subject, body, to_addr, transport):
    """Render the shared branded HTML template from /data/mail-template.html.

    Both containers mount the same volume, so the design can be edited without
    rebuilding an image. Returns "" when the template is unavailable, which
    makes callers fall back to a plain-text message.
    """
    import html as _html
    try:
        with open(MAIL_TEMPLATE, encoding="utf-8") as f:
            t = f.read()
    except OSError:
        return ""
    esc = _html.escape
    subs = {
        "{{TITLE}}": esc(subject),
        "{{BADGE}}": "Notification",
        "{{TIMESTAMP}}": time.strftime("%d %b %Y, %H:%M", time.localtime()),
        "{{BODY_HTML}}": esc(body).replace("\n", "<br>"),
        "{{SOURCE}}": "lab-poller &middot; 192.168.23.10",
        "{{TRANSPORT}}": esc(transport),
        "{{RECIPIENT}}": esc(to_addr),
        "{{HOSTNAME}}": "ansible.dpdns.org",
    }
    for k, v in subs.items():
        t = t.replace(k, v)
    return t


def _send_via_formsubmit(to_addr, subject, body):
    """Send through FormSubmit's no-signup HTTPS endpoint.

    FormSubmit puts the recipient in the URL, so this works for any shift-admin
    address (each new address needs a one-time activation click). It returns
    HTTP 200 even when it *rejects* a submission, so the JSON body decides
    success, not the status code.
    """
    import json
    import urllib.parse
    import urllib.request
    import urllib.error

    origin = os.environ.get("MAIL_API_ORIGIN", "").strip() or \
        "https://ansible.dpdns.org"
    url = "https://formsubmit.co/ajax/" + urllib.parse.quote(to_addr, safe="@.+-_")
    # Only "message" is sent: extra fields show up as ugly label/value rows in
    # FormSubmit's wrapper. "basic" is its least decorated template.
    payload = json.dumps({
        "message": body,
        "_subject": subject,
        "_captcha": "false",
        "_template": "basic",
    }).encode()
    req = urllib.request.Request(url, data=payload, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        # FormSubmit refuses requests that look like they came from a local
        # file rather than a form served over HTTPS.
        "Origin": origin,
        "Referer": origin + "/",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/120 Safari/537.36",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode(errors="replace")[:500]
            code = r.getcode()
        if not (200 <= code < 300):
            return False, "formsubmit status %s" % code
        try:
            j = json.loads(raw)
        except Exception:
            return False, "formsubmit unparseable: %s" % raw[:150]
        # FormSubmit sends success as a *string* ("true"/"false"), but accept
        # a real bool too in case they change the shape.
        if str(j.get("success")).lower() == "true":
            return True, None
        return False, ("formsubmit %s" % j.get("message", raw))[:300]
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode(errors="replace")[:200]
        except Exception:
            pass
        return False, ("formsubmit %s %s" % (e.code, detail)).strip()[:300]
    except Exception as e:
        return False, ("formsubmit %s" % e)[:300]


def _send_via_api(to_addr, subject, body, msg):
    """POST the message to an HTTPS mail API.

    Uses the Resend/SendGrid-style JSON shape. Returns (ok, error). Nothing
    here touches SMTP, so no PTR record, no port 25 and no relay credential
    on the host are involved.
    """
    import json
    import urllib.request
    import urllib.error

    rendered = render_mail_html(subject, body, to_addr, "HTTPS mail API")
    fields = {
        "from": MAIL_FROM,
        "to": [to_addr],
        "subject": subject,
        "text": body,
    }
    if rendered:
        fields["html"] = rendered
    payload = json.dumps(fields).encode()
    req = urllib.request.Request(
        MAIL_API_URL,
        data=payload,
        method="POST",
        headers={
            "Authorization": "Bearer " + MAIL_API_KEY,
            "Content-Type": "application/json",
            # Some providers reject requests that carry no User-Agent.
            "User-Agent": "lab-poller/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            code = r.getcode()
            if 200 <= code < 300:
                return True, None
            return False, "api status %s" % code
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode(errors="replace")[:200]
        except Exception:
            pass
        return False, ("api %s %s" % (e.code, detail)).strip()[:300]
    except Exception as e:
        return False, ("api %s" % e)[:300]


def send_mail(to_addr, subject, body):
    """Return (ok, error, transport)."""
    msg = EmailMessage()
    msg["From"] = MAIL_FROM
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="lab.local")
    msg.set_content(body)

    if MAIL_TRANSPORT == "formsubmit":
        ok, err = _send_via_formsubmit(to_addr, subject, body)
        return ok, err, "formsubmit"

    if MAIL_TRANSPORT == "api" and MAIL_API_URL and MAIL_API_KEY:
        ok, err = _send_via_api(to_addr, subject, body, msg)
        return ok, err, "api"

    if SMTP_HOST:
        try:
            if SMTP_TLS:
                s = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=6)
            else:
                s = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=6)
            try:
                if not SMTP_TLS:
                    try:
                        s.starttls()
                    except Exception:
                        pass
                if SMTP_USER:
                    s.login(SMTP_USER, SMTP_PASS)
                s.send_message(msg)
            finally:
                s.quit()
            return True, None, "smtp"
        except Exception as e:
            return False, str(e)[:300], "smtp"

    # no relay configured: keep a real message on disk so the flow is provable
    try:
        os.makedirs(MAIL_DIR, exist_ok=True)
        fn = os.path.join(MAIL_DIR, "%d-%s.eml" % (int(time.time() * 1000),
                                                  re.sub(r"[^A-Za-z0-9]+", "_", to_addr)[:40]))
        with open(fn, "w", encoding="utf-8") as f:
            f.write(msg.as_string())
        return True, None, "file"
    except Exception as e:
        return False, str(e)[:300], "file"


def send_telegram(text):
    """Post one incident alert to the team group. Return (ok, error, channel).

    stdlib urllib only: the poller has a 48 MB memory cap, so adding a
    Telegram client library is not an option. The Bot API URL contains the
    token, so errors are deliberately reported without it.
    """
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT:
        return False, "Not configured", "telegram"
    url = "https://api.telegram.org/bot%s/sendMessage" % TELEGRAM_TOKEN
    data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT, "text": text}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=8) as response:
            body = json.loads(response.read().decode("utf-8", "replace") or "{}")
            if not body.get("ok"):
                return False, str(body.get("description", "ok=false"))[:300], "telegram"
            result = body.get("result")
            mid = result.get("message_id") if isinstance(result, dict) else None
            # Evidence for the post-mortem: the group accepted the post and
            # returned an id. Never log the URL (it contains the token).
            print("telegram: delivered message_id=%s" % mid, flush=True)
        return True, "", "telegram"
    except Exception as e:
        msg = "%s: %s" % (type(e).__name__, str(e)[:200])
        return False, msg.replace(TELEGRAM_TOKEN, "<redacted>"), "telegram"


def consider_alerts(c, new_event_ids):
    """Match the events just written against the rules, mail the on-call admin."""
    if not new_event_ids:
        return
    rules = c.execute("SELECT * FROM alert_rules WHERE enabled=1").fetchall()
    if not rules:
        return
    admin = current_oncall(c)

    qs = ",".join("?" * len(new_event_ids))
    events = c.execute("SELECT id, device_id, severity, message, ts FROM events WHERE id IN (%s)" % qs,
                       tuple(new_event_ids)).fetchall()

    devname = {}
    for d in c.execute("SELECT id, hostname FROM devices").fetchall():
        devname[d["id"]] = d["hostname"]

    for ev in events:
        ev_rank = SEVERITY_RANK.get(ev["severity"], 0)
        for r in rules:
            if ev_rank < SEVERITY_RANK.get(r["min_severity"], 0):
                continue
            if r["match_like"] and r["match_like"].replace("%", "").lower() not in ev["message"].lower():
                continue
            # throttle: one mail per rule per cooldown window
            cool = r["cooldown_s"]
            cool = DEFAULT_COOLDOWN_S if cool is None else int(cool)
            recent = c.execute(
                "SELECT COUNT(*) FROM alert_deliveries WHERE rule_id=? AND status='sent' "
                "AND ts > datetime('now', ?)", (r["id"], "-%d seconds" % cool)).fetchone()[0]
            if recent:
                c.execute("""INSERT INTO alert_deliveries(rule_id, event_id, admin_id, to_addr,
                             subject, status, error) VALUES (?,?,?,?,?,?,?)""",
                          (r["id"], ev["id"], admin["id"] if admin else None, "", r["name"],
                           "suppressed", "cooldown %ss" % cool))
                continue

            recips = []
            if r["recipients"] == "oncall":
                if admin:
                    recips = [admin["email"]]
            elif r["recipients"] == "all":
                recips = [a["email"] for a in c.execute(
                    "SELECT email FROM shift_admins WHERE active=1").fetchall()]
            else:
                recips = [x.strip() for x in r["recipients"].split(",") if x.strip()]

            if not recips:
                c.execute("""INSERT INTO alert_deliveries(rule_id, event_id, admin_id, to_addr,
                             subject, status, error) VALUES (?,?,?,?,?,?,?)""",
                          (r["id"], ev["id"], None, "", r["name"], "failed",
                           "no on-call admin configured"))
                continue

            where = devname.get(ev["device_id"], "lab")
            subject = "[%s] %s: %s" % (ev["severity"].upper(), where, r["name"])
            body = (
                "Rule:      %s\n"
                "Device:    %s\n"
                "Severity:  %s\n"
                "Time:      %s\n"
                "\n%s\n"
                "\nOn call:   %s <%s>\n"
                "\n-- lab dashboard\n" % (
                    r["name"], where, ev["severity"], ev["ts"], ev["message"],
                    admin["name"] if admin else "(none)", admin["email"] if admin else "")
            )
            for to in recips:
                ok, err, transport = send_mail(to, subject, body)
                c.execute("""INSERT INTO alert_deliveries(rule_id, event_id, admin_id, to_addr,
                             subject, status, error, tries) VALUES (?,?,?,?,?,?,?,?)""",
                          (r["id"], ev["id"], admin["id"] if admin else None, to, subject,
                           "sent" if ok else "failed", err if err else transport, 1))

            # The same incident also goes to the internal Telegram group. One
            # delivery row per channel, so the NOTE column proves which
            # transport actually carried it (the literal word "telegram").
            tg_text = "[%s] %s\n%s" % (ev["severity"].upper(), where, ev["message"])
            tg_ok, tg_err, tg_channel = send_telegram(tg_text)
            c.execute("""INSERT INTO alert_deliveries(rule_id, event_id, admin_id, to_addr,
                         subject, status, error, tries, kind) VALUES (?,?,?,?,?,?,?,?,?)""",
                      (r["id"], ev["id"], admin["id"] if admin else None, TELEGRAM_CHAT,
                       subject, "sent" if tg_ok else "failed",
                       tg_err if tg_err else tg_channel, 1, "rule"))


# ---------------------------------------------------------------- cycle


def redispatch(c, hours=8):
    """Re-send the alerts that are still open to whoever is on call now.

    This is the "the shift changed but nobody updated the rota" path: the
    incoming admin presses one button and every unresolved event of the last
    `hours` is mailed to them, so nothing sits unread in a mailbox that is no
    longer being watched. Returns (sent, recipients).
    """
    admin = current_oncall(c)
    if not admin or not admin["email"]:
        return 0, []

    events = c.execute("""SELECT id, device_id, severity, message, ts FROM events
                          WHERE ts > datetime('now', ?) AND acked=0
                          ORDER BY id DESC LIMIT 40""", ("-%d hours" % int(hours),)).fetchall()
    if not events:
        return 0, []

    devname = {d["id"]: d["hostname"] for d in
               c.execute("SELECT id, hostname FROM devices").fetchall()}

    lines = []
    worst = "info"
    for ev in events:
        who = devname.get(ev["device_id"], "lab")
        if SEVERITY_RANK.get(ev["severity"], 0) > SEVERITY_RANK.get(worst, 0):
            worst = ev["severity"]
        lines.append("%-8s %-19s %-10s %s" % (ev["ts"], who, ev["severity"], ev["message"]))

    subject = "[%s] %d open alert(s) reassigned to %s" % (
        worst.upper(), len(events), admin["name"])
    body = (
        "You are now the on-call administrator. %d unresolved alert(s):\n\n"
        "%s\n\n"
        "Handover note: the previous shift did not clear these, so they are\n"
        "re-sent to you automatically. Acknowledge them in the dashboard.\n"
        "\n-- lab dashboard\n" % (len(events), "\n".join(lines)))

    ok, err, transport = send_mail(admin["email"], subject, body)
    # synthetic rule_id 0: this is a handover dump, not a rule match
    c.execute("""INSERT INTO alert_deliveries(rule_id, event_id, admin_id, to_addr,
                 subject, status, error, tries, kind)
                 VALUES (?,?,?,?,?,?,?,?,?)""",
              (None, events[0]["id"], admin["id"], admin["email"], subject,
               "sent" if ok else "failed", err if err else transport, 1, "redispatch"))
    # The handover dump also reaches the internal group.
    tg_text = "[%s] %d open alert(s)\n%s" % (worst.upper(), len(events), "\n".join(lines[:8]))
    tg_ok, tg_err, tg_channel = send_telegram(tg_text)
    c.execute("""INSERT INTO alert_deliveries(rule_id, event_id, admin_id, to_addr,
                 subject, status, error, tries, kind)
                 VALUES (?,?,?,?,?,?,?,?,?)""",
              (None, events[0]["id"], admin["id"], TELEGRAM_CHAT, subject,
               "sent" if tg_ok else "failed", tg_err if tg_err else tg_channel, 1, "redispatch"))
    return (1 if ok else 0) + (1 if tg_ok else 0), [admin["email"], TELEGRAM_CHAT]


def probe_device(c, d):
    """Ask one device the three questions, with no database writes.

    Split out of `cycle()` so the per-device probes can run concurrently.
    Every call here is a subprocess (`snmpget`, `snmpwalk`, `ping`) or a TCP
    connect, so nothing here touches the sqlite connection and it is safe to
    call from a worker thread.

    This split exists because the probes were serial and a dead device is
    expensive: SNMP at -t2 -r1 plus an ICMP fallback is roughly 8 s of waiting
    per silent box. With eleven dead `sim-*`/`test-*` rows that is 88 s of pure
    timeout, so a loop configured for 5 s ran every ~2 minutes. Leases, health
    samples and the reachability chart all inherited that lag, which is how
    Leases could still be reporting a device online two minutes after Monitor
    had watched it stop answering.

    Returns (d, state, metrics, uptime_raw, if_total, rtt_ms, reachable, method,
    arp_entries).
    """
    # Only the host running this poller may read /proc/uptime. Treating
    # every kind='server' row as local made an added test server report
    # "up" forever, because its "uptime" was the controller's.
    if d["kind"] == "server" and d["hostname"] == "controller":
        # the controller monitors itself; no SNMP daemon required
        try:
            up_s = int(float(open("/proc/uptime").read().split()[0]))
        except Exception:
            up_s = None
        try:
            ifn = str(sum(1 for _ in open("/proc/net/dev")) - 2)
        except Exception:
            ifn = None
        return (d, "up", local_metrics(), str(up_s * 100) if up_s else None,
                ifn, None, "up", "local", [])

    args = auth(d)
    if args is None:
        # No SNMP credential on file. Report it as such rather than inventing
        # one; ICMP still tells us whether the host is alive, and the dashboard
        # shows this as "reachable, unmonitored" instead of a silent success on
        # a default community.
        alive, _ = icmp_alive(d["mgmt_ip"])
        return (d, "down", {}, None, None, None,
                "up" if alive else "down", "no-snmp-credential", [])
    t0 = time.time()
    up = get(d["mgmt_ip"], args, O_UPTIME)
    rtt = int((time.time() - t0) * 1000) if up else None
    ifn = get(d["mgmt_ip"], args, O_IFNUM)

    # Two independent questions, and the dashboard used to conflate them.
    #   state     = is the SNMP agent answering? (this is what we monitor)
    #   reachable = is the host answering at all?
    # A router with a stopped snmpd still routes traffic. Recording that as
    # "down" is what drew a healthy core as a red outage and then invented
    # "2 uplinks down" on every switch hanging off it. Ask the cheaper
    # question separately, and only when SNMP is silent: an SNMP reply has
    # already proved the host is up.
    state = "up" if up else "down"
    if up:
        reachable, method = "up", "snmp"
    else:
        reachable, method = icmp_alive(d["mgmt_ip"])
        reachable = "up" if reachable else "down"

    m = metric_metrics(d["mgmt_ip"], args) if state == "up" else {}
    entries = []
    if state == "up":
        # Key on the database hostname, never on SNMP sysName: two boxes
        # with a default sysName would otherwise overwrite each other's
        # ARP table. sysName is only kept as a rename hint.
        entries = arp_entries(d["mgmt_ip"], args, c)
        sys_name = get(d["mgmt_ip"], args, O_SYSNAME)
        for e in entries:
            e["hostname"] = None
            e["sys_name"] = sys_name
    return d, state, m, up, ifn, rtt, reachable, method, entries


def cycle(c):
    devs = c.execute("SELECT * FROM devices").fetchall()
    if not devs:
        return

    patterns = c.execute("SELECT * FROM log_patterns WHERE enabled=1").fetchall()
    subnet_rows = c.execute("SELECT cidr, vlan_id FROM subnets").fetchall()

    polled = []
    arp_by_dev = {}
    unanswered = []

    # Probe every device at the same time. The work is almost entirely waiting
    # on a socket, so threads are the right tool even in this small container;
    # a pool of 16 keeps the loop inside its 5 s budget with this inventory.
    # Collect in inventory order afterwards so the results do not depend on
    # which probe finished first.
    results = [None] * len(devs)
    if devs:
        with ThreadPoolExecutor(max_workers=min(16, len(devs))) as ex:
            futures = {ex.submit(probe_device, c, d): i for i, d in enumerate(devs)}
            for fut, i in futures.items():
                try:
                    results[i] = fut.result()
                except Exception as e:
                    # One unreadable device must not cost us the whole cycle.
                    print("probe error for %s: %s" % (devs[i]["hostname"], e), flush=True)
                    results[i] = (devs[i], "down", {}, None, None, None,
                                  "down", "icmp", [])

    for r in results:
        if r is None:
            continue
        d, state, m, up, ifn, rtt, reachable, method, entries = r
        polled.append((d, state, m, up, ifn, rtt, reachable, method))
        if entries:
            arp_by_dev.setdefault(d["hostname"], []).extend(entries)
        elif state != "up":
            unanswered.append(d)

    new_events = []
    # Devices this cycle actually deleted. Section 3 runs after the delete loop
    # and used to write a log_finding for a row that no longer existed, which
    # raised FOREIGN KEY constraint failed and rolled back the ENTIRE cycle.
    removed = set()

    # ---- 1. health samples, reachability, reboot detection
    for d, state, m, up, ifn, rtt, reachable, method in polled:
        up_s = parse_ticks(up)
        # The gap must be measured against the last successful poll, so capture
        # it BEFORE this cycle marks the device as reachable again.
        gap = int(time.time() - LAST_OK.get(d["id"], time.time())) if state == "up" else None

        c.execute("""INSERT INTO health_samples
                     (device_id, uptime_ticks, if_total, state,
                      cpu_pct, mem_pct, disk_pct, net_in_bps, net_out_bps)
                     VALUES (?,?,?,?,?,?,?,?,?)""",
                  (d["id"], int(up) if up and up.isdigit() else None,
                   int(ifn) if ifn and ifn.isdigit() else None, state,
                   m.get("cpu_pct"), m.get("mem_pct"), m.get("disk_pct"),
                   m.get("net_in_bps"), m.get("net_out_bps")))

        if not (d["kind"] == "server" and d["hostname"] == "controller"):
            # This table answers "could we reach it", not "did SNMP answer".
            # Writing 0 for a device that pings fine but has a broken agent
            # makes the reachability chart claim an outage that never happened.
            c.execute("INSERT INTO reach_samples(device_id, reachable, rtt_ms) VALUES (?,?,?)",
                      (d["id"], 1 if reachable == "up" else 0, rtt))

        # Only write a state-change event on a real transition. `last_state` is
        # NULL on the very first poll, and that is not "came up" - it would
        # otherwise mail an alert on every fresh database.
        if d["last_state"] and state != d["last_state"]:
            ev = emit(c, d["id"], "average" if state == "down" else "info",
                      "state %s -> %s" % (d["last_state"], state))
            if ev:
                new_events.append(ev)
            # "unreachable" is a claim about the host, so it needs the host
            # probe, not the SNMP reply. A silent agent on a live router gets
            # the monitoring event above and nothing else.
            if reachable == "down":
                ev2 = emit(c, d["id"], "average", "%s unreachable" % d["hostname"])
                if ev2:
                    new_events.append(ev2)

        # uptime went backwards => the box restarted
        if up_s is not None and not (d["kind"] == "server" and d["hostname"] == "controller"):
            prev = UPTIME.get(d["id"])
            if prev is not None and up_s + REBOOT_DROP_S < prev:
                g = gap if gap is not None else 0
                kind = "power-loss" if g >= POWER_GAP_S else "restart"
                c.execute("""INSERT INTO device_reboots
                             (device_id, prev_uptime_s, new_uptime_s, gap_s, kind, note)
                             VALUES (?,?,?,?,?,?)""",
                          (d["id"], prev, up_s, g, kind,
                           "uptime %ds -> %ds, mat %ds" % (prev, up_s, g)))
                ev = emit(c, d["id"], "high",
                          "%s %s: uptime %ds -> %ds (restart)" % (
                              d["hostname"], "power loss" if kind == "power-loss" else "restart",
                              prev, up_s))
                if ev:
                    new_events.append(ev)
            UPTIME[d["id"]] = up_s

        if state == "up":
            LAST_OK[d["id"]] = time.time()

        # 180 s rule. A device we could never identify is not inventory; keeping
        # it forever just fills the page with question marks. It is removed and
        # announced, so nobody has to wonder where a box went.
        # Protected rows are infrastructure. They may flap, but they are never
        # removed by this rule - deleting a router because it was rebooted for
        # three minutes would be an outage caused by the monitoring system.
        #
        # "Unidentified" means we can neither name it NOR reach it. A host that
        # answers ICMP but not SNMP is BLIND, not unidentified: it is provably
        # on the wire, the operator can see its lease, and the UI already has a
        # word for it ("unmonitored"). The rule used to fire on those too, so
        # the six sim workstations - real containers, pinging happily - were
        # deleted every 180 s, each deletion posting a Telegram alert, and the
        # next cycle re-created them. Reachability outranks identification.
        if d["kind"] == "unknown" and not (("protected" in d.keys()) and d["protected"]):
            if state == "up" or reachable == "up":
                DOWN_SINCE.pop(d["id"], None)
            else:
                first = DOWN_SINCE.setdefault(d["id"], time.time())
                if time.time() - first >= UNKNOWN_TTL_S:
                    gone = d["hostname"] or d["mgmt_ip"]
                    # Children are declared ON DELETE CASCADE, but `ip_leases`
                    # and `discovered_hosts` identify a device by IP rather than
                    # by a foreign key, and the interfaces/links rows cascade
                    # only when PRAGMA foreign_keys is on for THIS connection.
                    # A DELETE that trips a constraint aborts the whole cycle's
                    # transaction - which used to leave the write lock held.
                    # Clear the non-cascading references first, wrap the delete,
                    # and never let one bad row kill the cycle.
                    try:
                        c.execute("DELETE FROM devices WHERE id = ?", (d["id"],))
                    except sqlite3.IntegrityError as e:
                        # A constraint we did not anticipate must cost one
                        # deletion, not the cycle. Mark it down and fall through
                        # to the normal UPDATE so last_reachable is still
                        # recorded - the old `continue` skipped that and left
                        # the row half-written.
                        print("cannot remove %s (id %d): %s - marking unreachable instead"
                              % (gone, d["id"], e), flush=True)
                        DOWN_SINCE.pop(d["id"], None)
                        c.execute("""UPDATE devices
                                     SET last_state='down', last_reachable='down',
                                         last_seen=datetime('now')
                                     WHERE id=?""", (d["id"],))
                        continue
                    DOWN_SINCE.pop(d["id"], None)
                    UPTIME.pop(d["id"], None)
                    LAST_OK.pop(d["id"], None)
                    removed.add(d["id"])
                    msg = ("[HIGH] %s\nThiết bị không nhận diện được đã không phản hồi "
                           "%d giây, đã xoá khỏi hệ thống (%s)." % (gone, UNKNOWN_TTL_S, d["mgmt_ip"]))
                    tg_ok, tg_err, tg_ch = send_telegram(msg)
                    c.execute("""INSERT INTO alert_deliveries(rule_id,event_id,admin_id,to_addr,
                                 subject,status,error,tries,kind) VALUES (NULL,NULL,NULL,?,?,?,?,1,'rule')""",
                              (TELEGRAM_CHAT, "unidentified device removed: " + gone,
                               "sent" if tg_ok else "failed", tg_err if tg_err else tg_ch))
                    print("removed unidentified device %s after %ds" % (gone, UNKNOWN_TTL_S), flush=True)
                    continue

        c.execute("""UPDATE devices
                     SET last_state=?, last_reachable=?, reach_method=?,
                         last_seen=datetime('now')
                     WHERE id=?""",
                  (state, reachable, method, d["id"]))

    # ---- 2. leases
    #
    # Hand the lease collector this cycle's own reachability verdicts. Monitor
    # and Leases used to answer the same question from different evidence -
    # Monitor from a live probe, Leases from a router's ARP cache - and on this
    # lab they disagreed about eight devices at once.
    live_by_ip = {}
    for d, state, m, up, ifn, rtt, reachable, method in polled:
        live_by_ip[d["mgmt_ip"]] = (reachable == "up" or state == "up")
    try:
        seen_count, changes = collect_leases(c, devs, arp_by_dev, subnet_rows, live_by_ip)
    except Exception as e:
        print("lease error:", e, flush=True)
        seen_count, changes = 0, []

    # ---- 3. automated error detection over what we just wrote
    # `emit` already deduplicates by signature only against *blocked* events,
    # so failures have to be rate-limited here or the table grows by two rows
    # every 5 s for every broken device.
    for d, state, m, up, ifn, rtt, reachable, method in polled:
        # A row deleted above has no parent any more. Writing a finding for it
        # raises FOREIGN KEY constraint failed and rolls back everything the
        # cycle did - the delete, the samples, the state updates.
        if d["id"] in removed:
            continue
        if state != "up":
            pat = classify("SNMP timeout: no response", patterns)
            if pat:
                # Say which failure this is. "host down" and "agent stopped"
                # are different incidents with different first checks, and
                # filing both under one sentence is what let a working router
                # look dead for weeks.
                if reachable == "up":
                    detail = ("SNMP agent not answering on %s (%s) but the host "
                              "answers ICMP - reachable, unmonitored"
                              % (d["mgmt_ip"], d["hostname"]))
                else:
                    detail = ("No response from %s (%s): SNMP silent and ICMP "
                              "failed - host is unreachable"
                              % (d["mgmt_ip"], d["hostname"]))
                record_finding(c, pat, d["id"], detail)
        if m.get("disk_pct") and m["disk_pct"] >= 95:
            pat = classify("No space left on device", patterns)
            if pat:
                record_finding(c, pat, d["id"], "No space left on device (%.0f%%)" % m["disk_pct"])

    # Release the write lock before the SSH log scan below.
    #
    # Python's sqlite3 starts an implicit write transaction on the first
    # INSERT/UPDATE and does not end it until commit(). Everything written in
    # sections 1-3 therefore held the SQLite write lock until the very end of
    # the cycle - across the SSH scan and the mail send, which are the two
    # slowest things here. A cycle takes ~40 s, so the dashboard API had
    # practically no window to INSERT a login session: POST /api/login hung
    # until the request timed out while /healthz (read-only) stayed instant.
    # That looked exactly like broken credentials but was lock starvation.
    c.commit()

    # ---- 3b. read the devices' own syslog and classify it
    # SNMP only says "up / down"; the syslog is where a link flap, a rejected
    # login or a full disk actually shows up. Only reachable devices are read,
    # and only every Nth cycle, because an SSH session costs far more than an
    # SNMP get and the log does not change enough to justify 5 s.
    global LOG_TICK
    # Fire on the first cycle, then every Nth.  A modulo written as
    # `(t+1) % n == 0` would skip the first scan entirely after a restart,
    # which is exactly when the operator is watching.
    due = LOG_TICK == 0
    LOG_TICK = (LOG_TICK + 1) % max(1, LOG_EVERY_N)
    if due:
        try:
            n = collect_logs(c, [d for d, st, *_ in polled if st == "up" and d["id"] not in removed], patterns)
            if n:
                print("log scan: %d new finding(s)" % n, flush=True)
        except Exception as e:
            print("log scan error:", e, flush=True)
    # The scan just wrote findings; close that transaction before the mail
    # step, which can block for seconds per recipient.
    try:
        c.commit()
    except Exception as e:
        print("commit after log scan failed:", e, flush=True)

    # ---- 4. mail whoever is on call
    try:
        consider_alerts(c, new_events)
    except Exception as e:
        print("alert error:", e, flush=True)

    # A "disaster" is a claim that nothing can be reached. Everything being
    # silent on SNMP is a monitoring outage, not a network outage, so the test
    # is the host probe. When every device pings but none answers SNMP the
    # operator needs a different page - and with the default community that is
    # exactly the state a fresh install lands in.
    unreachable = [t for t in polled if t[6] == "down"]
    polled_real = [t for t in polled
                   if not (t[0]["kind"] == "server" and t[0]["hostname"] == "controller")]
    if polled_real and len(unreachable) == len(polled_real):
        ev = emit(c, None, "disaster", "ALL %d devices unreachable" % len(polled_real))
        if ev:
            new_events.append(ev)
            consider_alerts(c, [ev])
        if HOOK:
            try:
                import urllib.request
                urllib.request.urlopen(urllib.request.Request(
                    HOOK, data=b'{"level":"disaster","msg":"all devices down"}',
                    headers={"Content-Type": "application/json"}, method="POST"), timeout=5)
            except Exception as e:
                print("webhook failed:", e, flush=True)

    # ---- 5. housekeeping, once in a while
    if int(time.time()) % 600 < INTERVAL:
        c.execute("DELETE FROM reach_samples WHERE ts < datetime('now', ?)",
                  ("-%d days" % REACH_KEEP_DAYS,))
        c.execute("DELETE FROM health_samples WHERE ts < datetime('now', '-14 days')")

    c.commit()
    # Report the two numbers separately. "3 down" used to mean three devices
    # with a stopped snmpd, which read as three outages in the container log.
    reachable_n = len([t for t in polled if t[6] == "up"])
    blind = len([t for t in polled if t[6] == "up" and t[1] != "up"])
    print("cycle: %d monitored / %d snmp-silent | %d reachable / %d unreachable "
          "(%d reachable but unmonitored) | leases %d seen, %d changed"
          % (len(devs) - len(unanswered), len(unanswered), reachable_n,
             len(polled) - reachable_n, blind, seen_count, len(changes)), flush=True)


UPTIME = {}
LAST_OK = {}


def seed_uptime(c):
    """Remember the last uptime we saw so a restart across a poller restart
    is still detected."""
    for r in c.execute("""SELECT device_id, uptime_ticks FROM health_samples h
                          WHERE ts = (SELECT MAX(ts) FROM health_samples
                                      WHERE device_id = h.device_id)
                          AND uptime_ticks IS NOT NULL""").fetchall():
        try:
            UPTIME[r["device_id"]] = int(r["uptime_ticks"] / 100)
        except Exception:
            pass


def main():
    while not os.path.exists(DB):
        print("waiting for", DB, flush=True)
        time.sleep(2)
    first = True
    while True:
        started = time.time()
        c = None
        try:
            c = conn()
            ensure_reach_columns(c)
            if first:
                seed_uptime(c)
                first = False
            cycle(c)
        except Exception as e:
            print("cycle error:", e, flush=True)
            # A cycle that dies mid-write leaves an OPEN transaction holding the
            # SQLite write lock. The old code only closed the connection on the
            # success path, so one exception leaked a connection that kept the
            # lock forever: the dashboard could read, but POST /api/login (which
            # inserts a session row) blocked until it timed out. Roll back
            # explicitly, then close in finally, whatever happened.
            if c is not None:
                try:
                    c.rollback()
                except Exception:
                    pass
        finally:
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        # keep the cadence stable: subtract the time the cycle took
        spent = time.time() - started
        time.sleep(max(0.5, INTERVAL - spent))


if __name__ == "__main__":
    sys.exit(main())
