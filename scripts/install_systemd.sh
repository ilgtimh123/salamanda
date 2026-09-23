#!/usr/bin/env bash
    set -euo pipefail

    ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    VENV="${SALAMANDA_VENV:-$ROOT/.venv}"
    CONFIG="${SALAMANDA_CONFIG:-$ROOT/config.toml}"
    UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    SERVICE="$UNIT_DIR/salamanda.service"
    WEB_SERVICE="$UNIT_DIR/salamanda-web.service"
    USER_NAME="$USER"
    UID_NUM="$(id -u)"

    python3 -m venv "$VENV"
    "$VENV/bin/pip" install -U pip
    "$VENV/bin/pip" install "$ROOT[dashboard]"

    if [[ ! -f "$CONFIG" ]]; then
      cp "$ROOT/config.example.toml" "$CONFIG"
      echo "Created $CONFIG. Review execution backend, profiles and repositories."
    fi

    mkdir -p "$UNIT_DIR"
    for pair in "salamanda.service:$SERVICE" "salamanda-web.service:$WEB_SERVICE"; do
      template="${pair%%:*}"
      target="${pair#*:}"
      sed \
        -e "s|CHANGE_ME_PROJECT_DIR|$ROOT|g" \
        -e "s|CHANGE_ME_CONFIG|$CONFIG|g" \
        -e "s|CHANGE_ME_VENV|$VENV|g" \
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
    echo "Linger enabled for: $USER_NAME"
    echo "Dashboard: http://127.0.0.1:8765"
    echo "Controller: systemctl --user status salamanda --no-pager"
    echo "Dashboard:  systemctl --user status salamanda-web --no-pager"
