# Security notes

This repository is a teaching lab, not a production system. That is the
reason for the shortcuts below, not a justification for them.

## Exposed credentials

The following values were committed to a **public** repository and should be
treated as compromised. Untracking them does not make them secret again —
they remain readable in the git history and in any existing fork.

| Credential | Where it was exposed | Since |
| --- | --- | --- |
| Router SSH password for `r1`, `r2`, `r3` (user `root`) | `hosts.ini`, commit `eb7f929` | 2026-10-16 |
| Seeded device passwords `r1`, `r2`, `r3`, `alpinelinux` | `files/dashboard/setup.sh`, commit `5aa5b71` | 2026-10-28 |
| SNMP community string `public` | `playbooks/04_snmp.yml` | 2026-10-16 |
| Simulator SSH password `lab12345` | `playbooks/22_testnet.yml`, `files/sim/*` | 2026-10-28 |

The last row was found on 2026-12-10 while rotating the others, by hashing the
password stored for each device in the dashboard database and searching every
git object for a token with the same hash. It had been in the tree the whole
time and was not in this table. The same technique is the quickest way to
answer "is this stored credential already public" for any future value.

`hosts.ini` was removed from tracking in `6394969` and is now gitignored.
`hosts.ini.example` is the committed template; it carries `CHANGE_ME` and
holds no usable value.

**Status checked 2026-11-18.** The repository is still **public** (verified by
an unauthenticated `git ls-remote` succeeding), so everything above remains
world-readable regardless of untracking.

### What still has to happen

Rotation is the only remediation that matters, and it happens outside this
repository:

- [x] **`root` SSH password on r1, r2, r3 — rotated 2026-12-10.** Each router
      now has its own 24-character random password, changed on the device and
      in the dashboard database together (`password_enc` feeds the SSH session
      feature, so the two must not disagree). Verified by logging in with the
      new value and confirming the old one is refused on all three.
- [ ] **The seven simulator hosts still carry `lab12345`.** Not rotated, on
      purpose. Their containers sit on a macvlan that is already unreachable
      from both the controller and the API, so the credential cannot be
      exercised; recreating them means re-running `simctl.py up`, which
      reinstalls the host macvlan shim — not something to do to a working
      controller for hosts nothing can reach. When that network is repaired:
      `SIM_DEV_PASS=... DEV_PASS=... SNMP_COMMUNITY=... simctl.py up` and
      `testnet.sh up`, then set the same values through the dashboard API.
      Both scripts now refuse to start without them.
- [x] **SNMP community — rotated 2026-12-10.** `public` now times out on `.11`,
      `.12` and `.13` and the new community answers, checked from the
      controller and from each router. The community is stored per device in
      the database (`snmp_community_enc`) for the three routers.
- [x] **No credential has a default in the code any more.** The leaked values
      were durable because they were *fallbacks*: `default('public')` in
      `04_snmp.yml`, `decrypt(...) or "public"` in `poller.py`, and
      `ROOT_PW`/`DEV_PASS`/`SIM_DEV_PASS` literals in the simulator stack.
      A run that forgot the variable therefore deployed the published value and
      nothing complained. All of them are now required variables that fail
      loudly. The poller reports a device with no stored community as
      "reachable, unmonitored" instead of guessing.
- [x] **Rotated 2026-12-10 — dashboard `ADMIN_PASSWORD`, and the controller's
      `admin` OS password (the same string).** Two things made this less
      trivial than editing `.env`:
      * `ADMIN_PASSWORD` in `/root/lab/.env` is only the **bootstrap seed**.
        `bootstrap()` returns early once `users` has a row, so the live
        credential is a scrypt hash in SQLite and changing `.env` does nothing
        to an existing install. Rotation went through
        `POST /api/account/password`, which verifies the old password — so the
        request succeeding is itself the proof the new one took. `.env` was
        then updated so a fresh deploy cannot resurrect the old value.
      * The controller's `admin` password was rotated with `chpasswd`, after
        staging a temporary `authorized_keys` entry so a failed change could
        not lock the box out. That entry was removed and key auth confirmed
        closed again.
      Both were verified by logging in with the new value and confirming the
      old one now returns 401 / `Authentication failed`.
      **This does not cover the seeded *device* passwords** in the row above —
      see the open item below.

Until those are done, the remaining credentials in the history are live.

### Correction to the 2026-11-18 audit

That audit recorded password authentication as **disabled on all three
routers**, and marked the router password mitigated on that basis. On
2026-12-10 that was measured and found to be false: `r1` offered
`publickey,password,keyboard-interactive`, and the leaked two-character
password logged in as `root` on `.11`, `.12` and `.13` without complaint.

So the credential was live for the entire period it was documented as
mitigated, and the checkbox had been recording an intention rather than a
fact. Two things follow: the password has now actually been rotated, and
`PasswordAuthentication` is still **enabled** on all three routers. It is left
enabled deliberately — Ansible reaches them with the key at
`/root/.ssh/id_labops`, so password auth is only a manual-recovery path, and
turning it off from a remote session risks a lockout that a rotation does not.
If the routers have console access, disabling it is the better end state.

The general lesson, which is why this is written down: a control that is
recorded as applied but never re-measured is indistinguishable from no control
at all.

### Audit performed 2026-11-18

| Scope | Method | Result |
| --- | --- | --- |
| Current tree (102 tracked files) | Pattern scan: GitHub/OpenAI/AWS/Slack/JWT/Telegram/Google key shapes, PEM headers, inline `ansible_password`, creds-in-URL | No live secret. The only matches are `CHANGE_ME` placeholders (`hosts.ini.example`, `main_test.go`), a unit-test token (`telegram_auth_test.go`), and `${DUCKDNS_TOKEN:-…}` indirection |
| All 474 historical text blobs | Same patterns plus `JWT_SECRET`/`NETDB_KEY`/`ADMIN_PASSWORD`/`TELEGRAM_BOT_TOKEN` assignments | Clean |
| Files that must never be committed | `git log --all --pretty=format: --name-only` for `.env`, `net.db`, `*.pem`, `*.key`, `vault_pass`, `token.yml`, `id_rsa` | **Never committed at any point** |
| `hosts.ini` exposure window | `git rev-list HEAD` ∩ blobs containing the path | 17 of 47 commits, **all ancestors of** `6394969`. No commit after the removal carries the file |
| Pushed binaries | `git ls-files` for `*.exe`, `compliance/bin/` | None tracked |

One correction to an earlier claim: the 2-character passwords in `hosts.ini`
(`r1`/`r2`/`r3`, identical to the hostnames) are confirmed **unchanged** — the
historical blob and the current lab inventory hash identically. They are not
merely old, and that is why disabling password auth mattered more than
untracking the file did.

Also worth stating plainly: **the `/24`-vs-`/29` OSPF drift recorded in
`compliance/PORT-REPORT.md` §7 could not be re-confirmed on 2026-11-18.** The
routers were unreachable for audit because key-based auth also fails
(`Permission denied (publickey,keyboard-interactive)`), so only password auth
is known to be closed. Restoring key access is what the compliance audit
depends on; without it every verdict is historical.

### What was not done, and why

History was **not** rewritten. `git filter-repo` or BFG would remove
`hosts.ini` from every commit, but the repository has a fork, and a fork
keeps its own copy of the history regardless. Rewriting would break every
existing clone and invalidate the commit hashes other people may have
referenced, in exchange for hiding a password that is already public and
already needs rotating. Rotating is cheaper and actually closes the hole.

If you fork this for real use, start from a fresh history rather than
filtering this one.

## Deliberate weaknesses

These are known and intentional for the lab. Do not carry them into
anything reachable from an untrusted network.

- **Plaintext passwords in the inventory.** `hosts.ini` stores
  `ansible_password` inline, and the file is excluded from git. For shared
  use, move it into Ansible Vault and reference `{{ vault_... }}`.
- **SNMP v2c.** The community string travels in clear text on every request.
  Acceptable inside an isolated lab segment; use v3 elsewhere.
- **`ansible_user=root`.** The playbooks drive FRR through `shell` and
  `vtysh`, which needs privilege. A dedicated user with sudo would be
  better.
- **Self-signed TLS.** The dashboard stack terminates TLS with a generated
  certificate, so clients cannot verify the host.

## Reporting

This is a personal lab. Open an issue rather than expecting a private
disclosure channel.

## CRLF line endings in `run_backup.sh`

One committed script, `run_backup.sh`, is stored in git with CRLF line
endings, so its `#!/bin/sh` is followed by a carriage return. On Linux/Alpine
that is a `bad interpreter: /bin/sh^M` failure, not a warning — the script will
not run until the file is converted. The other fourteen `.sh` files are stored
with LF and are fine; this is not a repository-wide problem.

The cause is a checkout where `core.autocrlf` was off or unset when this file
was committed, so the CRLF bytes were stored verbatim. With `core.autocrlf=true`
Git converts CRLF to LF on **commit** (verified: a CRLF scratch file added here
stores LF in the index), so re-committing this file from a checkout with that
setting is sufficient. The other scripts were added from such a checkout and
store LF.

`ansible.cfg`, `host_vars/*.yml` and most of `playbooks/*.yml` also carry CRLF
in their blobs. That is harmless — YAML and INI parsers accept CRLF, and only
the shebang line of an executable is sensitive to it. Leave them alone rather
than producing a 15-file whitespace diff; if you do normalise, do it as its own
commit so the real changes stay reviewable.

Fix:

    tr -d '\r' < run_backup.sh > run_backup.sh.tmp && mv run_backup.sh.tmp run_backup.sh
    git add run_backup.sh
    git commit -m "Store run_backup.sh with LF line endings"

Verify — count carriage returns in each stored blob and print the paths that
have any. Expect `run_backup.sh` before the fix and nothing after it:

    git ls-files '*.sh' | while read f; do
      n=$(git cat-file -p "HEAD:$f" | tr -cd '\r' | wc -c)
      [ "$n" -gt 0 ] && echo "CRLF: $f ($n CRs)"
    done

Use `tr`, not `grep -q $'\r'`. GNU grep on Git Bash drops a literal CR from a
command-line pattern and reports no match even against a file that contains
one — a verification command that silently passes on the exact file it should
catch is worse than no verification command.

Until that is done, convert before use on the controller:
`sed -i 's/\r$//' run_backup.sh`.
