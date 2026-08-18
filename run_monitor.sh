#!/usr/bin/env bash
#
# run_monitor.sh -- the SINGLE source of environment truth for the monitor.
#
# cron and systemd do NOT inherit your interactive shell, so the EPICS Channel
# Access environment MUST be exported here before Python starts. These values
# must match [ca] in config.toml.
#
set -euo pipefail

# Resolve this script's own directory so paths are robust regardless of CWD.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# --- EPICS Channel Access environment ---
export EPICS_CA_ADDR_LIST="10.54.121.5 10.54.121.40 10.54.121.47 10.54.121.48 10.54.121.56"
export EPICS_CA_AUTO_ADDR_LIST="YES"

# Make the pv_alarm package importable via `python -m pv_alarm`.
export PYTHONPATH="${DIR}${PYTHONPATH:+:${PYTHONPATH}}"

# Python 3.11+ interpreter (the system python3 may be too old). Point
# PV_ALARM_PYTHON at it, e.g. in your shell rc or before invoking this script:
#   export PV_ALARM_PYTHON=/path/to/conda_envs/pyfai/bin/python
PYTHON="${PV_ALARM_PYTHON:-python3}"

cd "${DIR}"
exec "${PYTHON}" -m pv_alarm --config "${DIR}/config.toml" "$@"
