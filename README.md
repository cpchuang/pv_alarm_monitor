# pv_alarm — Channel Access alarm monitor for EPICS PVs

Watches **one or more** EPICS PVs over Channel Access in a single process and
emails when a PV goes into alarm, clears, disconnects, reconnects, or never
connects at all. Alarm detection keys on the EPICS **severity**
(`NO_ALARM`/`MINOR`/`MAJOR`/`INVALID`), *not* the value string.

The PVs to watch are listed as `[[pv]]` blocks. The global `[alarm]` and
`[email]` sections are **defaults**; each `[[pv]]` block may override a selected
subset of those keys (e.g. a different `min_severity` or `recipients` per PV).
A single legacy `[pv]` table is still accepted and behaves like one PV that
inherits every default — old single-PV configs keep working unchanged.

Runs as a beamline user account with **no root required**. Two independent
persistence options are provided (systemd `--user`, and a cron fallback); a
`flock` single-instance guard makes it safe to arm both at once.

---

## What it does

- Emails immediately on `NORMAL → ALARM` (severity ≥ `min_severity`).
- Periodic "still in alarm" reminders every `renotify_interval_s`.
- Emails immediately on severity **escalation** (e.g. MINOR → MAJOR), even inside
  the reminder cooldown.
- Emails on **clear** (`ALARM → NORMAL`) with the alarm duration (optional).
- **Flapping** suppression: rapid alarm/clear cycles produce a single "flapping"
  notice instead of a storm of emails.
- **Disconnect** detection (dead IOC / network): emails only after
  `disconnect_grace_s` so brief blips are ignored; matching **reconnect** notice.
- **Startup-in-alarm**: if the PV is already in alarm when the monitor starts, it
  emails once, labelled "current state at monitor start".
- **Never-connect** alert: if a PV never establishes its first CA connection
  within `connect_grace_s`, it emails once ("PV NEVER CONNECTED") — this catches a
  misspelled PV name or an IOC that is down at startup, which would otherwise be
  silently unwatched. Sent once per PV; if the PV later connects, normal
  monitoring resumes.
- **Multi-PV**: all of the above apply per PV, each with its own effective alarm
  thresholds and recipients. A single misbehaving PV cannot affect the others —
  per-PV callback/dispatch/tick error isolation keeps one bad PV from stalling the
  rest.
- **Heartbeat dead-man's-switch**: the monitor touches one heartbeat file each
  tick (process-level, covering all PVs); a separate cron check emails if that
  file goes stale (monitor hung/dead).

Architecture: pyepics callbacks (CA thread) only update a **pure state machine**
and enqueue `Action`s; the main thread drains the queue, sends mail, and runs
time-based transitions via `tick()`. This keeps all logic unit-testable with no
CA and no real mail.

---

## Files

```
pv_alarm_monitor/
├── README.md                  ← this file
├── config.toml                ← runtime config (EDIT the email addresses)
├── config.example.toml        ← documented template
├── run_monitor.sh             ← single source of EPICS CA env; launches python
├── pytest.ini
├── pv_alarm/
│   ├── __init__.py            ← version only (no epics import)
│   ├── __main__.py            ← CLI: run / --check-config / --test-email / --dry-run
│   ├── config.py              ← tomllib load + validation → typed Settings
│   ├── statemachine.py        ← PURE AlarmStateMachine (no I/O)
│   ├── notifier.py            ← Sendmail/Smtplib/Recording/Logging + templating
│   ├── monitor.py             ← CAMonitor: epics.PV ↔ state machine ↔ mail
│   ├── logging_setup.py       ← rotating file log + stdout
│   └── heartbeat_check.py     ← standalone dead-man's-switch (cron */15)
├── systemd/
│   └── pv-alarm.service       ← user unit
├── install_systemd_user.sh    ← primary install (systemd --user + linger)
├── install_cron.sh            ← fallback install (@reboot + */5 + */15)
├── watchdog.sh                ← cron watchdog: restart monitor if absent
└── tests/                     ← pytest suite (no CA, no real mail)
```

---

## Before first run — REQUIRED

1. **Confirm the email addresses** and **list the PV(s) to watch** in
   `config.toml` (the addresses are placeholders):

   ```toml
   [email]
   from_addr  = "you@example.com"   # TODO: confirm
   recipients = ["you@example.com"] # TODO: confirm (global default)

   [[pv]]
   name = "LN:C:DewarPressHighLive"
   # add more [[pv]] blocks to watch more PVs; each may override a subset
   # of the global [alarm]/[email] defaults (see Configuration reference).
   ```

2. **Validate the config** and see the effective CA environment and the effective
   (merged) per-PV config with `[override]`/`[inherited]` markers:

   ```bash
   ./run_monitor.sh --check-config
   ```

3. **Send yourself a test email** (uses the real configured notifier):

   ```bash
   ./run_monitor.sh --test-email
   ```

   With multiple PVs, one test email is sent per **distinct** delivery set
   (`from_addr` + `recipients` + `smtp_method`) — so PVs that share recipients
   don't produce duplicate test mails.

If both look right, choose a persistence option below.

> `run_monitor.sh` is the single source of the EPICS CA environment. It exports
> `EPICS_CA_ADDR_LIST` / `EPICS_CA_AUTO_ADDR_LIST` **before** Python starts —
> essential because cron and systemd do **not** inherit your interactive shell.
> Keep the values in `run_monitor.sh` and `[ca]` in `config.toml` in sync.

---

## Install — option A: systemd `--user` (primary)

```bash
./install_systemd_user.sh
```

It best-effort enables **linger** (so the service survives logout and starts at
boot), and **gates** on linger actually being enabled — if it is not, it prints
the cron fallback instructions and stops (a `--user` service without linger dies
on logout). Then it symlinks the unit, reloads, and `enable --now`s it.

Manage it:

```bash
systemctl --user status  pv-alarm.service
systemctl --user restart pv-alarm.service
journalctl --user -u pv-alarm.service -f
```

If linger cannot be enabled, ask an admin for:

```bash
sudo loginctl enable-linger <your-username>
```

…or use option B.

## Install — option B: cron fallback

```bash
./install_cron.sh
```

Idempotently adds three lines to your crontab (without clobbering existing
entries), each tagged with a marker comment:

- `@reboot` → start the monitor at boot
- `*/5`  → **watchdog** (`watchdog.sh`) restarts the monitor if it died
- `*/15` → **heartbeat check** (`heartbeat_check`) emails if the monitor stalled

To start immediately without waiting for a reboot: `./run_monitor.sh &`

> Arming **both** options is safe: the `flock` guard in the monitor means only one
> instance actually runs; the loser exits cleanly.

---

## Verify / operate

```bash
./run_monitor.sh --check-config     # validate config, print effective CA env
./run_monitor.sh --test-email       # send one test email now
./run_monitor.sh --dry-run          # run, but LOG emails instead of sending
./run_monitor.sh                     # run in the foreground (Ctrl-C to stop)
```

Logs: `logs/monitor.log` (rotating, ~5 MB × 5) and stdout (captured by
journald/cron). Heartbeat file: `logs/heartbeat`.

---

## Configuration reference

See `config.example.toml` for the fully-documented template.

### Multi-PV model

- The global `[alarm]` and `[email]` sections are the **defaults**.
- Each `[[pv]]` block sets `name` and may **override** a subset of those defaults.
  Anything a block does not set is **inherited** from the global default.
- A single legacy `[pv]` table is accepted and behaves as one inheriting PV.
- At least one PV is required; PV names must be unique.

`--check-config` prints each PV's *effective* config with an `[override]` /
`[inherited]` marker per value.

**Per-PV overridable keys** (may appear inside a `[[pv]]` block):

| Key | Meaning |
|---|---|
| `name` | PV to watch (required; unique per PV) |
| `min_severity` | `MINOR` (alert on MINOR/MAJOR/INVALID) or `MAJOR` |
| `renotify_interval_s` | seconds between "still in alarm" reminders |
| `disconnect_grace_s` | seconds a disconnect must persist before alerting |
| `flap_suppress_s` | window that collapses alarm/clear churn into one flap notice |
| `send_clear_email` | send "returned to normal" emails |
| `alert_on_invalid` | treat SEVR=INVALID (connected) as an alarm |
| `alert_on_disconnect` | send disconnect/reconnect notices |
| `connect_grace_s` | seconds to wait for the FIRST connection before a never-connect alert |
| `alert_on_never_connect` | enable the "PV NEVER CONNECTED" alert |
| `recipients` | recipient list — **override = full replace** (not appended to the global list) |
| `subject_prefix` | per-PV subject-line prefix |
| `from_addr` | per-PV envelope From |

**Global-only keys** (valid only in the global sections — putting one inside a
`[[pv]]` block, or any unknown/typo'd key, is a hard error that names the PV and
the offending key):

| Key | Meaning |
|---|---|
| `[email].smtp_method` | `sendmail` (local postfix) or `smtplib` |
| `[email].smtp_host` / `smtp_port` | relay for `smtplib` (default `localhost:25`) |
| `[ca].addr_list` / `auto_addr_list` | CA gateway/IOC addressing (keep in sync with `run_monitor.sh`) |
| `[heartbeat].*` | one process-level dead-man's-switch file + staleness threshold |

Relative paths (`logs/heartbeat`) resolve against the directory containing
`config.toml`.

> `connect_grace_s` / `alert_on_never_connect` are optional in the global
> `[alarm]` section (they default to `60` / `true`), so a config that predates
> these keys still loads.

---

## Troubleshooting

- **"Runs but never connects" (no alarms ever, no disconnect either).**
  Almost always the **CA environment is not set**. cron/systemd don't inherit
  your shell, so the monitor must be launched via `run_monitor.sh`, which exports
  `EPICS_CA_ADDR_LIST`. Check `./run_monitor.sh --check-config` and the startup
  log line "effective CA env: …". If `EPICS_CA_ADDR_LIST` is `<unset>` there, you
  bypassed `run_monitor.sh`.

- **"PV NEVER CONNECTED" email.** That PV never made its first CA connection
  within `connect_grace_s`. Usual causes: the `name` under `[[pv]]` is
  misspelled, the IOC serving it is down, or the CA addressing can't reach it.
  Fix the name / IOC; the alert is sent once per PV and normal monitoring resumes
  automatically if it later connects. Raise `connect_grace_s` if a slow IOC needs
  more startup time, or set `alert_on_never_connect = false` to disable it.

- **No email arrives.** Run `./run_monitor.sh --test-email`. If it fails, check
  `/usr/sbin/sendmail` exists and `localhost:25` is reachable; look for ERROR
  lines in `logs/monitor.log`. Confirm `from_addr`/`recipients`.

- **systemd service stops when I log out.** Linger is not enabled. Re-run
  `./install_systemd_user.sh` (it reports linger status), or use the cron option.

- **Two instances?** You can't have two — the `flock` on `run/pv_alarm.lock`
  guarantees a single runner; the second logs "another instance is already
  running" and exits 0.

- **Heartbeat alerts but the monitor is fine.** Increase `[heartbeat].stale_after_s`
  or check clock skew; the check compares file mtime against wall-clock now.

---

## Tests

```bash
cd /path/to/pv_alarm_monitor
python -m pytest -q
```

Requires a Python 3.11+ environment with `pytest` and `epics` (pyepics)
installed. State-machine and notifier tests need neither CA nor mail; the
monitor test injects a fake `epics.PV` and a recording notifier. (If `pytest`
is not installed in your environment, install it there or run the suite from
an env that has it — the tests only import stdlib + `epics`.)
