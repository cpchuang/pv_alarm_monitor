#!/usr/bin/env bash
#
# install_systemd_user.sh -- install the monitor as a systemd --user service
# (PRIMARY persistence option). No root required.
#
# Idempotent. Safe to re-run. Do NOT run as root.
#
# What it does:
#   1. best-effort `loginctl enable-linger` so the service survives logout/reboot
#   2. GATE on linger actually being enabled -- if not, prints the cron fallback
#      instructions and stops (systemd --user without linger dies on logout)
#   3. symlinks the unit into ~/.config/systemd/user/
#   4. daemon-reload, enable --now, and prints status
#
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_SRC="${DIR}/systemd/pv-alarm.service"
UNIT_NAME="pv-alarm.service"
USER_UNIT_DIR="${HOME}/.config/systemd/user"

if [[ "$(id -u)" -eq 0 ]]; then
    echo "ERROR: do not run this as root; it installs a --user service." >&2
    exit 1
fi

if [[ ! -f "${UNIT_SRC}" ]]; then
    echo "ERROR: unit file not found: ${UNIT_SRC}" >&2
    exit 1
fi

echo "==> Ensuring run_monitor.sh is executable"
chmod +x "${DIR}/run_monitor.sh"

echo "==> Requesting linger for user '${USER}' (best effort)"
loginctl enable-linger "${USER}" 2>/dev/null || \
    echo "    (could not enable-linger automatically; will check status next)"

LINGER="$(loginctl show-user "${USER}" -p Linger --value 2>/dev/null || echo "unknown")"
echo "    Linger = ${LINGER}"

if [[ "${LINGER}" != "yes" ]]; then
    cat <<EOF >&2

WARNING: linger is NOT enabled for '${USER}'.
A systemd --user service without linger is killed when you log out and does not
start at boot. Either ask an admin to run:

    sudo loginctl enable-linger ${USER}

...and re-run this script, OR use the cron fallback instead:

    ${DIR}/install_cron.sh

Aborting systemd install.
EOF
    exit 1
fi

echo "==> Linking unit into ${USER_UNIT_DIR}"
mkdir -p "${USER_UNIT_DIR}"
ln -sf "${UNIT_SRC}" "${USER_UNIT_DIR}/${UNIT_NAME}"

echo "==> systemctl --user daemon-reload"
systemctl --user daemon-reload

echo "==> Enabling and starting ${UNIT_NAME}"
systemctl --user enable --now "${UNIT_NAME}"

echo "==> Status:"
systemctl --user --no-pager status "${UNIT_NAME}" || true

cat <<EOF

Done. Useful commands:
    systemctl --user status  ${UNIT_NAME}
    systemctl --user restart ${UNIT_NAME}
    systemctl --user stop    ${UNIT_NAME}
    journalctl --user -u ${UNIT_NAME} -f

You may ALSO arm the cron fallback (${DIR}/install_cron.sh); the flock guard
ensures only one instance actually runs.
EOF
