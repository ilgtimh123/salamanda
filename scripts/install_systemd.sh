#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${SALAMANDA_VENV:-$ROOT/.venv}"
CONFIG="${SALAMANDA_CONFIG:-$ROOT/config.toml}"
SERVICE="/etc/systemd/system/salamanda.service"
USER_NAME="${SALAMANDA_USER:-$USER}"

python3 -m venv "$VENV"
"$VENV/bin/pip" install -U pip
"$VENV/bin/pip" install "$ROOT"

if [[ ! -f "$CONFIG" ]]; then
  cp "$ROOT/config.example.toml" "$CONFIG"
  echo "Created $CONFIG. Edit agent.command/repositories before starting the service."
fi

sed \
  -e "s|CHANGE_ME_PROJECT_DIR|$ROOT|g" \
  -e "s|CHANGE_ME_CONFIG|$CONFIG|g" \
  -e "s|CHANGE_ME_VENV|$VENV|g" \
  -e "s|CHANGE_ME|$USER_NAME|g" \
  "$ROOT/systemd/salamanda.service" | sudo tee "$SERVICE" >/dev/null

sudo systemctl daemon-reload
sudo systemctl enable salamanda.service

echo "Installed $SERVICE"
echo "Review $CONFIG, then: sudo systemctl restart salamanda"
echo "Status: sudo systemctl status salamanda --no-pager"
