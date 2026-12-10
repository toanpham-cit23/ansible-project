# HANDOFF — Lab mạng ảo hoá: từ con số 0 đến hiện tại

Cập nhật lần cuối: **2026-12-10 16:30 (GMT+7)** · commit `4fd893c` · 84 commit kể từ 2026-10-16.

Tài liệu này để một người khác (hoặc chính bạn sau vài tháng) tiếp quản mà không phải
dò lại từ đầu: hệ thống gồm những gì, cái gì đang chạy thật, đo bằng số nào, và cái gì
còn hở.

---

## 1. Bài toán

Một lab mạng doanh nghiệp thu nhỏ, chạy hoàn toàn bằng máy ảo, có thể chứng minh bằng
số đo chứ không phải bằng lời mô tả:

- **Định tuyến thật** — 3 router FRR chạy OSPF, có bảng định tuyến thật.
- **Phân đoạn thật** — 9 VLAN, mỗi VLAN một router làm gateway.
- **Giám sát thật** — một dashboard đọc SNMP/SSH từ thiết bị, không phải dữ liệu mẫu.
- **Tự động hoá thật** — 21 playbook Ansible, chạy lại được nhiều lần, không hỏng.
- **Bảo mật thật** — không có mật khẩu nào nằm trong repo công khai.

Điểm khó nhất không phải dựng được, mà là **làm cho các nguồn sự thật đồng ý với nhau**:
router nói một đằng, dashboard nói một đẻo, và không ai biết cái nào đúng.

---

## 2. Kiến trúc và địa chỉ

```
                    Internet / LAN upstream
                             │
                    ┌────────┴────────┐
                    │   controller    │  192.168.23.10  (Alpine, Docker)
                    │  dashboard+DB   │
                    └────────┬────────┘
                             │ 192.168.23.0/24 (management, untagged)
        ┌────────────────────┼────────────────────┐
     ┌──┴──┐              ┌──┴──┐              ┌──┴──┐
     │ r1  │──────────────│ r2  │──────────────│ r3  │   FRR + OSPF
     │ .11 │              │ .12 │              │ .13 │
     └──┬──┘              └──┬──┘              └──┬──┘
      s1 (10,20)          s2 (40,60,70)        s3 (50,90,95)
```

### Thiết bị hạ tầng (đang có trong inventory)

| Thiết bị | Địa chỉ | Vai trò |
|---|---|---|
| controller | 192.168.23.10 | API + dashboard + SQLite + poller |
| r1 | 192.168.23.11 | FRR, OSPF, gateway VLAN 10 & 20 |
| r2 | 192.168.23.12 | FRR, OSPF, gateway VLAN 40, 60, 70 |
| r3 | 192.168.23.13 | FRR, OSPF, gateway VLAN 50, 90, 95 |

### VLAN (`files/lab/vlans.yml` — nguồn sự thật duy nhất)

| ID | Tên | Subnet | Gateway | Router |
|---|---|---|---|---|
| 10 | Accounting | 10.10.10.0/24 | 10.10.10.254 | r1 |
| 20 | HR | 10.10.20.0/24 | 10.10.20.254 | r1 |
| 40 | Sales | 10.10.40.0/24 | 10.10.40.254 | r2 |
| 60 | Wireless internal | 10.10.60.0/24 | 10.10.60.254 | r2 |
| 70 | Servers | 10.10.70.0/24 | 10.10.70.254 | r2 |
| 50 | Director | 10.10.50.0/24 | 10.10.50.254 | r3 |
| 90 | CCTV | 10.10.90.0/24 | 10.10.90.254 | r3 |
| 95 | Recorder | 10.10.95.0/24 | 10.10.95.254 | r3 |
| 99 | Management | 192.168.23.0/24 | 192.168.23.1 | — |

Cân bằng có chủ ý: r1 giữ 2 VLAN, r2 giữ 3, r3 giữ 3. Chuyển một dòng giữa các router
là cân bằng chuyển theo, không phải sửa chỗ nào khác.

> **Giới hạn đã biết:** VLAN là thật trong inventory và trong từng lease, nhưng **chưa
> thật trên dây**. Controller và router nằm chung một port group VMware untagged, ba
> switch chỉ được *vẽ* chứ chưa được *đấu cáp*. Ngày có switch thật thì VLAN thành thật
> trên wire mà không phải sửa code.

---

## 3. Đã làm được, theo từng mảng

### 3.1 Hạ tầng mạng (playbook 00–07, 16–20)

- Hostname, precheck (21 bước kiểm tra trước khi làm gì), sửa FRR, OSPF, NTP,
  SNMP, ACL, backup.
- **OSPF thật**: 3 router adjacency Full, loopback 1.1.1.1/2.2.2.2/3.3.3.3 quảng bá.
- **NTP**: controller làm server, router đồng bộ theo, có chờ sync thay vì đoán.
- **SNMP v2c**: mỗi router một community riêng, lưu mã hoá trong DB, không hard-code.
- **ACL**: chặn theo VLAN, có đường fallback khi FRR đổi cú pháp.
- **NAT, DHCP, VLAN plan**: đọc từ `files/lab/vlans.yml`, nạp vào DB, poller đọc lại
  để gán mỗi lease vào đúng VLAN và đúng router sở hữu VLAN đó.

### 3.2 Tự động hoá (21 playbook + master)

`00_precheck` → `01_fix_frr` → `02_ospf` → `03_ntp` → `04_snmp` → `05_acl` → `06_backup`
→ `07_check` → `08_vault` → `09_git_github` → `10_cron` → `14_restore` → `15_dashboard`
→ `16_vlan` → `17_nat` → `18_dhcp` → `19_usersim` → `20_vlans` → `21_ops` → `22_testnet`
→ `master.yml`.

Nguyên tắc đã giữ xuyên suốt: **playbook không được báo xanh khi chưa làm gì**. Đã có
một loạt commit sửa đúng lỗi này (`b456287`, `8eea133`, `25699bb`, `7608e37`) — kiểm
tra bằng *phản hồi thật* (một gói SNMP v2c trả về) chứ không bằng *dòng cấu hình đã ghi*.

### 3.3 Dashboard (Go + SQLite + SPA thuần, không framework)

Chín trang: `dashboard · monitoring · database · logs · leases · shifts · compliance ·
discovery · settings`.

| Thành phần | Đường dẫn | Việc nó làm |
|---|---|---|
| API | `api-go/` | REST + session JWT, SQLite (modernc, không cgo) |
| Poller | `poller/poller.py` | 5 giây/lần: SNMP, SSH probe, ARP → leases |
| Frontend | `static/` | SPA không build step, CSP không `unsafe-inline` |

Điểm đáng kể:

- **Topology** vẽ từ dữ liệu thật (OSPF + ARP + design), không phải ảnh tĩnh. Kéo để
  di chuyển, `+`/`−` để zoom, lăn chuột **không** zoom (đã bỏ, vì nó chiếm scroll của
  trang). Pan dời `scrollLeft/scrollTop` nên trình duyệt tự kẹp — không thể kéo sơ đồ
  ra ngoài khung và mất nó.
- **Leases** và **Monitor** đọc cùng một sự thật. Trước đây hai trang cãi nhau; đã sửa
  và có script `sync_check.py` in ra `MISMATCHES: 0`.
- **Terminal SSH** thật qua WebSocket tới sshd trên thiết bị đích (không phải giả lập).
- **Compliance**: so từng rule trong `desired_state.yml` với running-config, chỉ rõ
  rule nào lệch, kèm kết quả lần trước để thấy nó *vừa* lệch.
- **Telegram**: cảnh báo sự cố + lệnh join nhóm, token nằm trong `.env` không vào repo.

### 3.4 Mô phỏng

- 8 container `sim-*` (accounting, hr, sales, ap, director, fileserver, nvr, camera),
  mỗi máy có sshd + snmpd thật, địa chỉ thật trong 192.168.23.144/28.
- 3 thiết bị test (`test-router`, `test-switch`, `test-l3switch`) dựng bằng
  `22_testnet.yml` — **đã bỏ khỏi inventory** (xem §6).

### 3.5 Bảo mật

Đây là phần tốn nhiều công nhất và cũng ít hiển thị nhất:

- **Truy vết credential bị lộ trong lịch sử git.** Quét toàn bộ object của repo, băm
  từng credential đang lưu trong DB rồi so với mọi blob — tìm ra 4 mật khẩu đã lộ,
  trong đó có một mật khẩu dùng chung cho 7 dòng thiết bị mô phỏng.
- **Xoay vòng toàn bộ** (2026-12-10): mật khẩu dashboard, mật khẩu OS của controller,
  mật khẩu 3 router, community SNMP. Xoay qua `POST /api/account/password` (endpoint
  này bắt nhập mật khẩu cũ, nên trả 200 tự nó là bằng chứng đã đổi).
- **Bỏ mọi giá trị mặc định của credential.** Lỗi gốc không phải "có mật khẩu yếu",
  mà là *mặc định*: community SNMP có `default(...)`, poller có `decrypt(...) or
  "<chuỗi dự phòng>"`, bộ mô phỏng có hằng số `DEV_PW_DEFAULT`. Một lần quên biến là
  tự động deploy đúng giá trị đã công khai. Tất cả giờ là biến bắt buộc, thiếu thì
  fail to. (Giá trị cụ thể không ghi lại ở đây: repo này công khai.)
- **Header bảo mật**: CSP không `unsafe-inline`/`unsafe-eval`, HSTS, `no-new-privileges`,
  container `read_only`, `GOMEMLIMIT`, rate-limit theo từng key chứ không dùng chung.
- **`SECURITY.md`** ghi cả những chỗ tài liệu cũ nói sai (ví dụ: từng ghi router đã tắt
  password auth trong khi thực tế vẫn đăng nhập được bằng mật khẩu 2 ký tự).

### 3.6 Giao diện (2026-12-10)

- Một thang hình khối duy nhất (card 10 px, control 7 px, bóng đổ riêng cho từng theme).
- Thanh trạng thái thành chip, nút Telegram ghim phải; trên điện thoại xếp dọc.
- Card co theo nội dung, tiêu đề mục thành nhãn nhỏ có đường kẻ.
- **WCAG AA**: 5 trang × 3 kích thước (1440/1024/390) × 2 theme, không có phần tử nào
  tràn khung, không có cặp màu nào dưới 4.5:1.
- Trang đăng nhập có logo, focus ring, và nền có quầng sáng.

---

## 4. Trạng thái hiện tại (đo lúc 16:30 ngày 2026-12-10)

| Hạng mục | Số đo |
|---|---|
| Container | 14 (api, poller, 8 sim, 3 test, ssh-demo) |
| `lab-api` | healthy, `GET /healthz` → `{"ok":true}` |
| `lab-poller` | chạy, chu kỳ 5 s |
| Poller báo | `6 reachable / 0 unreachable (2 reachable but unmonitored)` |
| Inventory | 6 thiết bị: controller, r1, r2, r3, sim-fileserver, sim-nvr |
| Topology | `8 online`, không có node đỏ |
| Leases | 22 lease đang thấy |
| Ổ đĩa controller | 8.0 G / 15.6 G (55 %) |
| Audit giao diện | 15/15 sạch |
| `ctx ci` / `prepush-audit` | green / CLEAN |

---

## 5. Vận hành

### Đăng nhập

`http://192.168.23.10:8080` — user `admin`, mật khẩu ở `/root/lab/.env`
(key **`ADMIN_PASSWORD`**). Mật khẩu trong DB là hash scrypt và **là nguồn sự thật**;
sửa `.env` không đổi được mật khẩu đang dùng (chỉ là seed cho lần bootstrap đầu).

### Deploy dashboard

Root filesystem của container là **read-only**, nên `docker cp` không dùng được —
phải rebuild:

```sh
cd /root/lab
docker tag lab/api:1.0 lab/api:rollback        # mốc quay lui
docker compose build api && docker compose up -d api
docker compose ps
```

Sau khi sửa `static/`: nhớ bump `?v=` trong `app.html` (và `index.html`). `/static/`
giờ gửi `Cache-Control` đúng — asset có `?v=` là `immutable`, HTML là `no-store` —
nên reload là thấy bản mới, không cần Ctrl+F5.

### Kiểm tra nhanh

```sh
curl -s http://127.0.0.1:8080/healthz                  # {"ok":true}
docker logs --tail 5 lab-poller                        # 6 reachable / 0 unreachable
curl -s http://127.0.0.1:8080/ -o /dev/null -w '%{http_code}\n'
python3 /root/sync_check.py                            # MISMATCHES: 0
```

### Nếu các host `sim-*` lại đỏ

Đó **không** phải lỗi SSH. Kiểm tra lớp 2 trước:

```sh
ip neigh | grep -E '\.15[0-9]'      # INCOMPLETE = không ai trả lời ARP
ip -br a show mvl0                  # phải tồn tại, 192.168.23.200/32
ip route | grep mvl0                # 192.168.23.144/28 dev mvl0
```

Thiếu thì chạy `/etc/local.d/macvlan-shim.start` (đã bật ở boot). Lý do: macvlan con
là *anh em* của NIC cha, nên controller không tới được container do chính nó chạy —
cần một interface macvlan thứ hai ở mode bridge.

---

## 6. Đã bỏ / không dùng nữa

| Thứ | Lý do |
|---|---|
| DuckDNS + Cloudflare tunnel | Đã ngừng khi Pangolin tiếp quản :443. Chip "retired" chỉ chiếm chỗ nên bỏ khỏi dashboard; bật lại thì tự hiện lại. |
| `test-router` (.52), `test-switch` (.53), `test-l3switch` (.51) | Fixture của `22_testnet.yml`, bật/tắt liên tục, tạo cảnh báo giả. |
| `ssh-demo` (172.20.0.3) | Container demo trên docker bridge, không phải địa chỉ lab. |
| Mật khẩu seed của 7 thiết bị mô phỏng | Đã lộ trong git; đã xoay vòng. |

DB trước khi xoá: `/root/net.db.bak-20261210-161512` (+ `-wal`).
Khôi phục: copy đè `net.db` rồi `docker compose restart api`.

---

## 7. Việc còn mở

Theo thứ tự nên làm:

1. **Service `lab-sim` đang crashed.** Đây là watcher thực thi "terminate một PC →
   pause container". Log: `HTTP Error 401` (token cũ sau khi xoay mật khẩu) và
   `docker.sock` chưa sẵn sàng lúc boot. Cần: cho nó đọc credential từ `.env`, và
   thêm `after docker` + retry. Bản `simctl.py` trên controller cũng cũ hơn repo
   (chưa có lệnh `shim`).
2. **2 host `sim-fileserver` / `sim-nvr` chưa có SNMP community** → hiện "unmonitored"
   (vàng). Đúng sự thật, không phải lỗi. Đặt qua Database → *Set credential* nếu muốn xanh.
3. **VLAN chưa thật trên dây** (xem §2). Cần switch thật hoặc port group có tagging.
4. **`PasswordAuthentication` trên router vẫn bật.** Ansible dùng key
   `/root/.ssh/id_labops`; tắt password auth từ xa có nguy cơ tự khoá mình ra ngoài —
   chỉ nên tắt khi có console.
5. **Chưa có CI.** Repo không có workflow nào (0 run, 0 status). Kiểm tra hiện tại chỉ
   là local: `ctx ci`, `files/ops/prepush-audit.py`, audit giao diện.
6. **Tài liệu lệch nhỏ:** `DEMO-GIAO-SU.md` ghi key `LAB_ADMIN_PASSWORD` (thực tế là
   `ADMIN_PASSWORD`) và bước chuẩn bị còn kiểm tra container `ssh-demo` (container còn
   chạy nhưng đã bỏ khỏi inventory).
7. **Lịch sử git chưa viết lại.** Repo công khai và đã có fork, nên cách đóng lỗ là
   xoay vòng (đã làm), không phải `filter-branch`.

---

## 8. Bản đồ file

```
ansible-project-main/
├── playbooks/          22 playbook + master.yml
├── files/
│   ├── dashboard/      docker-compose, api-go (Go), poller (Python), static (SPA)
│   ├── lab/            vlans.yml (nguồn sự thật VLAN), design.json
│   ├── ops/            backup, acme, firewall guard, macvlan-shim.start
│   └── sim/            simctl.py, entrypoint, Dockerfile
├── compliance/         rule engine (Go), reports, port report
├── host_vars/          r1.yml r2.yml r3.yml
├── hosts.ini           inventory (lab, mật khẩu plaintext — chấp nhận cho lab)
├── SECURITY.md         kiểm toán credential, việc đã xoay, việc còn hở
├── DEMO-GIAO-SU.md     kịch bản demo 10–12 phút
└── HANDOFF.md          file này
```

---

## 9. Ba điều cần nhớ khi bàn giao

1. **Không có mật khẩu nào trong repo.** Mọi thứ nằm ở `/root/lab/.env` trên
   controller (quyền `0600`). Nếu `.env` mất, mật khẩu dashboard **không** lấy lại được
   từ repo — phải xoá hash trong SQLite để bootstrap lại.
2. **Mọi thay đổi UI phải bump `?v=`.** Không bump thì trình duyệt giữ bản cũ và bạn
   sẽ tưởng deploy hỏng.
3. **Đo, đừng đoán.** Cả dự án này được sửa theo đúng một nguyên tắc: mỗi lời khẳng
   định đi kèm một con số (`MISMATCHES: 0`, `6 reachable`, `4.5:1`, `15/15 clean`).
   Khi thấy dashboard nói một đằng mà router nói một đẻo, câu hỏi đúng là "cái nào đo
   được", không phải "cái nào trông đúng hơn".
