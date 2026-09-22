#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${SALAMANDA_VENV:-$ROOT/.venv}"
CONFIG="${SALAMANDA_CONFIG:-$ROOT/config.toml}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE="$UNIT_DIR/salamanda.service"
USER_NAME="${SALAMANDA_USER:-$USER}"
UID_NUM="$(id -u "$USER_NAME")"

python3 -m venv "$VENV"
"$VENV/bin/pip" install -U pip
"$VENV/bin/pip" install "$ROOT"

if [[ ! -f "$CONFIG" ]]; then
  cp "$ROOT/config.example.toml" "$CONFIG"
  echo "Created $CONFIG. Review execution backend, profiles and repositories."
fi

mkdir -p "$UNIT_DIR"
sed   -e "s|CHANGE_ME_PROJECT_DIR|$ROOT|g"   -e "s|CHANGE_ME_CONFIG|$CONFIG|g"   -e "s|CHANGE_ME_VENV|$VENV|g"   "$ROOT/systemd/salamanda.service" > "$SERVICE"

# A lingering user manager starts at boot and survives logout. Salamanda and
# its transient step services then live as sibling user units, so restarting
# salamanda.service does not kill an in-flight step.
sudo loginctl enable-linger "$USER_NAME"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID_NUM}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

systemctl --user daemon-reload
systemctl --user enable --now salamanda.service

echo "Installed user service: $SERVICE"
echo "Linger enabled for: $USER_NAME"
echo "Review: $CONFIG"
echo "Status: systemctl --user status salamanda --no-pager"
echo "Logs:   journalctl --user -u salamanda -n 200 --no-pager"
