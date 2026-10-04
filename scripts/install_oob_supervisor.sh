#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST_ID="${SALAMANDA_OOB_HOST_ID:-server-linux}"
DISPATCH_REPO="${SALAMANDA_OOB_DISPATCH_REPO:-https://github.com/nguyen1234asdasd/GPT-DISPATCH.git}"
WORK_ROOT="${SALAMANDA_OOB_WORK_ROOT:-$HOME/.local/share/salamanda-oob}"
INSTALL_DIR="${SALAMANDA_OOB_INSTALL_DIR:-$HOME/.local/lib/salamanda-oob}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE="$UNIT_DIR/salamanda-oob-supervisor.service"
PYTHON_BIN="${SALAMANDA_OOB_PYTHON:-$(command -v python3)}"
GIT_BIN="$(command -v git)"
SOURCE="$ROOT/scripts/salamanda_oob_supervisor.py"
TARGET="$INSTALL_DIR/salamanda_oob_supervisor.py"

if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
  echo "ERROR: system python3 is required for the independent OOB supervisor." >&2
  exit 1
fi
if [[ -z "$GIT_BIN" || ! -x "$GIT_BIN" ]]; then
  echo "ERROR: git is required." >&2
  exit 1
fi
if [[ ! -f "$SOURCE" ]]; then
  echo "ERROR: missing $SOURCE" >&2
  exit 1
fi

GIT_TERMINAL_PROMPT=0 "$GIT_BIN" ls-remote "$DISPATCH_REPO" HEAD >/dev/null

mkdir -p "$INSTALL_DIR" "$WORK_ROOT" "$UNIT_DIR"
install -m 700 "$SOURCE" "$TARGET"

cat > "$SERVICE" <<EOF
[Unit]
Description=Salamanda out-of-band host supervisor
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=GIT_TERMINAL_PROMPT=0
ExecStart=$PYTHON_BIN $TARGET \
  --host-id $HOST_ID \
  --dispatch-repo $DISPATCH_REPO \
  --dispatch-branch main \
  --work-root $WORK_ROOT \
  --poll-seconds 15 \
  --allowed-root $HOME \
  --allowed-root $ROOT \
  --allowed-service salamanda.service \
  --allow-exec $GIT_BIN \
  --allow-exec $PYTHON_BIN \
  --allow-exec $ROOT/.venv/bin/python \
  --allow-exec $ROOT/.venv/bin/pip
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=false

[Install]
WantedBy=default.target
EOF

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

systemctl --user daemon-reload
systemctl --user enable --now salamanda-oob-supervisor.service
sleep 1
systemctl --user is-active --quiet salamanda-oob-supervisor.service

echo "OOB supervisor installed and active."
echo "Service: $SERVICE"
echo "Runtime copy: $TARGET"
echo "Host ID: $HOST_ID"
echo "Dispatch transport: $DISPATCH_REPO"
echo "Work root: $WORK_ROOT"
echo "The service uses $PYTHON_BIN, not Salamanda's .venv."
echo "Check: systemctl --user status salamanda-oob-supervisor --no-pager"
