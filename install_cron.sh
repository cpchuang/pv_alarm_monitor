#!/usr/bin/env bash
#
# install_cron.sh -- install the cron FALLBACK persistence option. No root.
#
# Adds three lines to the user crontab (idempotently, WITHOUT clobbering existing
# entries), each tagged with a marker comment so re-running replaces only our
# lines:
#   @reboot   -> start the monitor at boot (run_monitor.sh)
#   */5       -> watchdog: restart the monitor if it died
#   */15      -> heartbeat dead-man's-switch check
#
# Safe to run alongside the systemd unit; the flock guard prevents a second
# instance.
#
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Python 3.11+ interpreter for the cron heartbeat entry. Set PV_ALARM_PYTHON
# before running this installer, e.g.:
#   export PV_ALARM_PYTHON=/path/to/conda_envs/pyfai/bin/python
PYTHON="${PV_ALARM_PYTHON:-python3}"
MARKER="# pv_alarm-monitor (managed by install_cron.sh)"

REBOOT_LINE="@reboot ${DIR}/run_monitor.sh >>${DIR}/logs/cron_reboot.out 2>&1 ${MARKER}"
WATCHDOG_LINE="*/5 * * * * ${DIR}/watchdog.sh >>${DIR}/logs/cron_watchdog.out 2>&1 ${MARKER}"
HEARTBEAT_LINE="*/15 * * * * ${PYTHON} -m pv_alarm.heartbeat_check --config ${DIR}/config.toml >>${DIR}/logs/cron_heartbeat.out 2>&1 ${MARKER}"

echo "==> Ensuring scripts are executable"
chmod +x "${DIR}/run_monitor.sh" "${DIR}/watchdog.sh"

echo "==> Reading current crontab"
# `crontab -l` exits non-zero when there is no crontab yet; tolerate that.
CURRENT="$(crontab -l 2>/dev/null || true)"

echo "==> Stripping any previously-managed pv_alarm lines"
# Keep every line that is NOT one of ours (identified by the marker).
FILTERED="$(printf '%s\n' "${CURRENT}" | grep -vF "${MARKER}" || true)"

echo "==> Building new crontab"
{
    # Preserve existing (non-managed) crontab content, trimming leading blanks.
    printf '%s\n' "${FILTERED}" | sed '/^[[:space:]]*$/d'
    echo "${REBOOT_LINE}"
    echo "${WATCHDOG_LINE}"
    echo "${HEARTBEAT_LINE}"
} | crontab -

echo "==> Installed. Current pv_alarm crontab entries:"
crontab -l | grep -F "${MARKER}" || true

mkdir -p "${DIR}/logs"

cat <<EOF

Done. The monitor will start at next @reboot; the */5 watchdog will also start it
within 5 minutes if it is not running. To start it right now without rebooting:

    ${DIR}/run_monitor.sh &

To remove these entries later:

    crontab -l | grep -vF '${MARKER}' | crontab -
EOF
