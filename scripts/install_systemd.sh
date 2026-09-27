#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${SALAMANDA_VENV:-$ROOT/.venv}"
CONFIG="${SALAMANDA_CONFIG:-$ROOT/config.toml}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE="$UNIT_DIR/salamanda.service"
WEB_SERVICE="$UNIT_DIR/salamanda-web.service"
ENV_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/salamanda"
ENV_FILE="${SALAMANDA_ENV_FILE:-$ENV_DIR/environment}"
USER_NAME="$USER"
UID_NUM="$(id -u)"

python3 -m venv "$VENV"
"$VENV/bin/pip" install -U pip
"$VENV/bin/pip" install "$ROOT[dashboard]"

if [[ ! -f "$CONFIG" ]]; then
  cp "$ROOT/config.example.toml" "$CONFIG"
  echo "Created $CONFIG. Review execution backend, profiles and repositories."
fi

mkdir -p "$ENV_DIR"
touch "$ENV_FILE"
chmod 600 "$ENV_FILE"

# Persist only token variables explicitly referenced by enabled remote nodes.
# Values are written outside the repository and never printed. A currently
# configured remote node must have its token either in the installer process
# environment or already present in the persistent environment file.
mapfile -t TOKEN_VARS < <(
  "$VENV/bin/python" - "$CONFIG" <<'PY'
import sys
from salamanda.config import load_config
cfg = load_config(sys.argv[1])
for name in sorted({
    node.token_env
    for node in cfg.execution.nodes
    if node.enabled and node.mode == "remote-http" and node.token_env
}):
    print(name)
PY
)

for var_name in "${TOKEN_VARS[@]}"; do
  if [[ ! "$var_name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    echo "ERROR: unsafe node token environment variable name: $var_name" >&2
    exit 1
  fi
  value="${!var_name-}"
  if [[ -n "$value" ]]; then
    if [[ "$value" == *$'\n'* || "$value" == *$'\r'* ]]; then
      echo "ERROR: $var_name contains a newline and cannot be stored safely" >&2
      exit 1
    fi
    if [[ ! "$value" =~ ^[-A-Za-z0-9._~+/=]{24,}$ ]]; then
      echo "ERROR: $var_name must be at least 24 characters and use only token-safe characters" >&2
      echo "Recommended: openssl rand -hex 32" >&2
      exit 1
    fi
    tmp="$(mktemp)"
    grep -v "^${var_name}=" "$ENV_FILE" > "$tmp" || true
    printf '%s=%s\n' "$var_name" "$value" >> "$tmp"
    install -m 600 "$tmp" "$ENV_FILE"
    rm -f "$tmp"
  elif ! grep -q "^${var_name}=." "$ENV_FILE"; then
    echo "ERROR: enabled remote nodes require $var_name, but it is neither set nor persisted in $ENV_FILE" >&2
    echo "Set it before running the installer. The secret is never committed to Git." >&2
    exit 1
  fi
done

mkdir -p "$UNIT_DIR"
for pair in "salamanda.service:$SERVICE" "salamanda-web.service:$WEB_SERVICE"; do
  template="${pair%%:*}"
  target="${pair#*:}"
  sed \
    -e "s|CHANGE_ME_PROJECT_DIR|$ROOT|g" \
    -e "s|CHANGE_ME_CONFIG|$CONFIG|g" \
    -e "s|CHANGE_ME_VENV|$VENV|g" \
    -e "s|CHANGE_ME_ENV_FILE|$ENV_FILE|g" \
    "$ROOT/systemd/$template" > "$target"
done

sudo loginctl enable-linger "$USER_NAME"
sudo systemctl start "user@$UID_NUM.service"

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID_NUM}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

for _ in {1..40}; do
  [[ -S "$XDG_RUNTIME_DIR/bus" ]] && break
  sleep 0.25
done
if [[ ! -S "$XDG_RUNTIME_DIR/bus" ]]; then
  echo "ERROR: user manager bus did not appear at $XDG_RUNTIME_DIR/bus" >&2
  exit 1
fi

systemctl --user is-system-running >/dev/null || true
systemctl --user daemon-reload
systemctl --user enable --now salamanda.service salamanda-web.service

echo "Installed user services:"
echo "  $SERVICE"
echo "  $WEB_SERVICE"
echo "Persistent secret environment: $ENV_FILE (mode 0600)"
echo "Linger enabled for: $USER_NAME"
echo "Dashboard: http://127.0.0.1:8770"
echo "Controller: systemctl --user status salamanda --no-pager"
echo "Dashboard:  systemctl --user status salamanda-web --no-pager"
if (( ${#TOKEN_VARS[@]} > 0 )); then
  echo "Remote-node token variables are persisted for controller reboot recovery."
  echo "Run: $VENV/bin/salamanda --config $CONFIG nodes-acceptance --timeout-seconds 45"
fi
