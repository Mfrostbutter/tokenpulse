#!/bin/bash
# TokenPulse installer for a Raspberry Pi with the official DSI touch display.
# Idempotent: safe to re-run for upgrades. Run as root from the repo root.
#
#   sudo ./deploy/install.sh            # daemon + kiosk
#   sudo ./deploy/install.sh --no-kiosk # daemon only (headless Pi)
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR=/opt/tokenpulse
CFG_DIR=/etc/tokenpulse
STATE_DIR=/var/lib/tokenpulse
KIOSK_USER="${KIOSK_USER:-pi}"
WANT_KIOSK=1

for arg in "$@"; do
  case "$arg" in
    --no-kiosk) WANT_KIOSK=0 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }

say() { printf '\n== %s\n' "$1"; }

say "Checking Python"
python3 - <<'PY'
import sys
if sys.version_info < (3, 11):
    sys.exit("TokenPulse needs Python 3.11+ (tomllib); found %s" % sys.version.split()[0])
print("python3 %s OK" % sys.version.split()[0])
PY

say "Installing OS packages"
PKGS=(python3 curl fonts-inter fonts-jetbrains-mono)
if [ "$WANT_KIOSK" -eq 1 ]; then PKGS+=(cage chromium); fi
MISSING=()
for p in "${PKGS[@]}"; do
  dpkg -s "$p" >/dev/null 2>&1 || MISSING+=("$p")
done
if [ "${#MISSING[@]}" -gt 0 ]; then
  echo "installing: ${MISSING[*]}"
  apt-get update -qq || true
  # An unrelated half-configured package elsewhere on the box makes apt exit
  # non-zero even when our packages install fine, so judge by what landed
  # rather than by the exit code.
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    "${MISSING[@]}" || true
  STILL_MISSING=()
  for p in "${MISSING[@]}"; do
    dpkg -s "$p" >/dev/null 2>&1 || STILL_MISSING+=("$p")
  done
  if [ "${#STILL_MISSING[@]}" -gt 0 ]; then
    echo "ERROR: could not install: ${STILL_MISSING[*]}" >&2
    echo "Check 'dpkg --audit' and 'apt-get -f install' first." >&2
    exit 1
  fi
  echo "installed"
else
  echo "all present"
fi

say "Creating service user"
if ! id -u tokenpulse >/dev/null 2>&1; then
  useradd --system --home-dir "$STATE_DIR" --shell /usr/sbin/nologin tokenpulse
  echo "created user tokenpulse"
fi
# video grants write on /sys/class/backlight/*/brightness, which the UI slider needs.
usermod -aG video tokenpulse

say "Installing application to $APP_DIR"
install -d -m 0755 "$APP_DIR"
rm -rf "$APP_DIR/tokenpulse"
cp -r "$SRC_DIR/tokenpulse" "$APP_DIR/tokenpulse"
find "$APP_DIR" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
chown -R root:root "$APP_DIR"
chmod -R a+rX "$APP_DIR"

say "Preparing $CFG_DIR and $STATE_DIR"
install -d -m 0755 "$CFG_DIR" "$CFG_DIR/plugins"
install -d -m 0750 -o tokenpulse -g tokenpulse "$STATE_DIR"

if [ ! -f "$CFG_DIR/config.toml" ]; then
  cp "$SRC_DIR/config.example.toml" "$CFG_DIR/config.toml"
  echo "wrote $CFG_DIR/config.toml (from the example)"
else
  echo "kept existing $CFG_DIR/config.toml"
fi

if [ ! -f "$CFG_DIR/secrets.env" ]; then
  umask 077
  cat > "$CFG_DIR/secrets.env" <<'EOF'
# TokenPulse secrets. One KEY=VALUE per line. Mode 0600, owned by root:tokenpulse.
# Names here must match the `secret_name` values in config.toml.

# Anthropic ADMIN key (sk-ant-admin...), not a normal API key.
ANTHROPIC_ADMIN_KEY=

# OpenAI ADMIN key (sk-admin-...).
OPENAI_ADMIN_KEY=

# OpenRouter inference key (sk-or-v1-...).
OPENROUTER_API_KEY=

# Shared secret the workstation forwarder presents to POST /api/v1/ingest.
INGEST_TOKEN=
EOF
  echo "wrote $CFG_DIR/secrets.env (fill it in)"
else
  echo "kept existing $CFG_DIR/secrets.env"
fi
chown root:tokenpulse "$CFG_DIR/secrets.env"
chmod 0640 "$CFG_DIR/secrets.env"

say "Installing the CLI wrapper"
install -m 0755 "$SRC_DIR/deploy/tokenpulse-cli" /usr/local/bin/tokenpulse

say "Installing systemd units"
install -m 0644 "$SRC_DIR/deploy/tokenpulse.service" /etc/systemd/system/tokenpulse.service

if [ "$WANT_KIOSK" -eq 1 ]; then
  if ! id -u "$KIOSK_USER" >/dev/null 2>&1; then
    echo "kiosk user $KIOSK_USER does not exist; set KIOSK_USER=<name>" >&2
    exit 1
  fi
  install -m 0755 "$SRC_DIR/deploy/tokenpulse-kiosk" /usr/local/bin/tokenpulse-kiosk
  python3 "$SRC_DIR/deploy/make-blank-cursor.py" /usr/local/share/icons/blank
  sed "s/^User=pi$/User=$KIOSK_USER/" \
    "$SRC_DIR/deploy/tokenpulse-kiosk.service" > /etc/systemd/system/tokenpulse-kiosk.service
  chmod 0644 /etc/systemd/system/tokenpulse-kiosk.service
  # The kiosk user needs the panel and input devices.
  usermod -aG video,input,render "$KIOSK_USER"
fi

say "Reloading systemd"
systemctl daemon-reload
systemctl enable --now tokenpulse.service

PORT="$(python3 - "$CFG_DIR/config.toml" <<'PY'
import sys, tomllib
try:
    with open(sys.argv[1], "rb") as fh:
        print(tomllib.load(fh).get("server", {}).get("port", 8770))
except Exception:
    print(8770)
PY
)"

say "Waiting for the daemon"
for _ in $(seq 1 30); do
  if curl -fsS --max-time 2 "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
    echo "daemon healthy on :$PORT"
    break
  fi
  sleep 1
done

if [ "$WANT_KIOSK" -eq 1 ]; then
  say "Starting the kiosk on tty1"
  # The kiosk unit Conflicts= getty@tty1, so systemd stops the console login
  # for us. Disabling it here keeps it from racing the kiosk at boot.
  systemctl disable --now getty@tty1.service 2>/dev/null || true
  systemctl enable --now tokenpulse-kiosk.service
fi

cat <<EOF

== Done

  Config    $CFG_DIR/config.toml
  Secrets   $CFG_DIR/secrets.env   (fill in your provider keys)
  History   $STATE_DIR/history.db
  Plugins   $CFG_DIR/plugins/
  Panel     http://127.0.0.1:$PORT/

Next:
  1. Put your keys in $CFG_DIR/secrets.env
  2. sudo systemctl restart tokenpulse
  3. sudo -u tokenpulse tokenpulse check

Logs:
  journalctl -u tokenpulse -f
  journalctl -u tokenpulse-kiosk -f
EOF
