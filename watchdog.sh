#!/usr/bin/env bash
#
# watchdog.sh -- cron fallback watchdog. Restarts the monitor if it is not
# running. Safe to run alongside systemd: the monitor's flock guard means a
# duplicate start exits cleanly without a second instance.
#
# Intended to be run by cron every */5 minutes.
#
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Match the actual monitor process (python -m pv_alarm), not this script and
# not run_monitor.sh.
if pgrep -f "python.* -m pv_alarm( |\$)" >/dev/null 2>&1; then
    exit 0
fi

echo "$(date '+%Y-%m-%d %H:%M:%S') watchdog: monitor not running; starting via run_monitor.sh"
# Detach so cron returns promptly; run_monitor.sh execs the python process.
nohup "${DIR}/run_monitor.sh" >>"${DIR}/logs/watchdog.out" 2>&1 &
exit 0
