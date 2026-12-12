#!/usr/bin/env bash
#
# Install Get It on an Ubuntu box (built for Oracle Cloud ARM, works on x86).
#
#   sudo bash server/install.sh                 # service only
#   sudo bash server/install.sh --with-login    # + headless Chromium for Meta sign-in
#   sudo bash server/install.sh --with-login --tailscale   # + a public hostname
#   sudo TUNNEL_TOKEN=ey... bash server/install.sh         # Cloudflare named tunnel
#
# Getting it onto a hostname, in order of least hassle:
#
#   --tailscale     Free, no domain, no inbound ports, and the hostname is
#                   stable across restarts. Traffic is relayed, so it is
#                   bandwidth-limited. Best default.
#   TUNNEL_TOKEN=   Cloudflare named tunnel. Needs a domain on Cloudflare.
#                   Not relayed, so faster for large videos.
#
# A cloudflared *quick* tunnel is deliberately not offered: it hands out a
# new random trycloudflare.com hostname on every restart, which a Shortcut
# with a fixed URL cannot follow.
#
# Idempotent: safe to re-run to upgrade.

set -euo pipefail

APP_DIR=/opt/get-it
BROWSERS_DIR=/opt/get-it/browsers
DATA_DIR=/var/lib/get-it
SERVICE_USER=getit
PORT="${GETIT_PORT:-8788}"
WITH_LOGIN=0
WITH_TAILSCALE=0
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

for arg in "$@"; do
  case "$arg" in
    --with-login) WITH_LOGIN=1 ;;
    --tailscale) WITH_TAILSCALE=1 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo." >&2
  exit 1
fi

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

say "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
# One broken third-party source (a stale cloud-sdk line, for one) makes
# apt-get update exit non-zero even when the Ubuntu archives refreshed fine,
# and set -e would stop the whole install there.
apt-get update -qq || echo "  !! apt-get update reported errors (above); continuing with what it fetched."
apt-get install -y -qq python3 python3-venv python3-pip ffmpeg curl ca-certificates >/dev/null

say "Creating service user and directories"
id -u "$SERVICE_USER" >/dev/null 2>&1 || useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 750 "$DATA_DIR"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 700 "$DATA_DIR/cookies"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 750 "$DATA_DIR/work"
install -d -m 755 "$APP_DIR"

say "Installing application"
for f in app.py fetcher.py store.py metalogin.py; do
  install -m 644 "$SRC_DIR/$f" "$APP_DIR/$f"
done

say "Installing Python dependencies (this is the slow part)"
[[ -d $APP_DIR/venv ]] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --quiet --upgrade pip
# curl-cffi gives yt-dlp the browser TLS fingerprint that several sites
# require before they will answer at all.
"$APP_DIR/venv/bin/pip" install --quiet --upgrade "yt-dlp[default,curl-cffi]" gallery-dl

if [[ $WITH_LOGIN -eq 1 ]]; then
  say "Installing headless Chromium for Instagram/Facebook sign-in"
  "$APP_DIR/venv/bin/pip" install --quiet --upgrade playwright
  # Into a shared path, not the invoking user's cache. This runs under sudo,
  # so the default would be /root/.cache/ms-playwright, which the service
  # user cannot read at all once ProtectHome=yes is on.
  install -d -m 755 "$BROWSERS_DIR"
  PLAYWRIGHT_BROWSERS_PATH="$BROWSERS_DIR" "$APP_DIR/venv/bin/playwright" install --with-deps chromium
  chmod -R a+rX "$BROWSERS_DIR"
fi

say "Writing systemd service"
cat >/etc/systemd/system/get-it.service <<UNIT
[Unit]
Description=Get It media downloader
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
Environment=GETIT_DATA=$DATA_DIR
Environment=GETIT_PORT=$PORT
Environment=GETIT_BIND=127.0.0.1
Environment=GETIT_MAX_HEIGHT=${GETIT_MAX_HEIGHT:-1080}
Environment=PATH=$APP_DIR/venv/bin:/usr/local/bin:/usr/bin:/bin
Environment=PLAYWRIGHT_BROWSERS_PATH=$BROWSERS_DIR
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/app.py
Restart=always
RestartSec=3

# It downloads arbitrary media from the internet, so give it as little of
# the box as it can work with.
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=$DATA_DIR
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes

[Install]
WantedBy=multi-user.target
UNIT

say "Adding the weekly extractor update"
# The single most important piece of maintenance. Sites change their
# players constantly; yt-dlp keeps up, but only if it is updated.
cat >/etc/systemd/system/get-it-update.service <<'UNIT'
[Unit]
Description=Update yt-dlp and gallery-dl

[Service]
Type=oneshot
ExecStart=/opt/get-it/venv/bin/pip install --quiet --upgrade "yt-dlp[default,curl-cffi]" gallery-dl
ExecStartPost=/bin/systemctl restart get-it.service
UNIT

cat >/etc/systemd/system/get-it-update.timer <<'UNIT'
[Unit]
Description=Weekly extractor update

[Timer]
OnCalendar=weekly
Persistent=true
RandomizedDelaySec=3h

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now get-it.service >/dev/null
systemctl enable --now get-it-update.timer >/dev/null

PUBLIC_URL=""

if [[ $WITH_TAILSCALE -eq 1 ]]; then
  say "Setting up Tailscale Funnel"
  if ! command -v tailscale >/dev/null 2>&1; then
    curl -fsSL https://tailscale.com/install.sh | sh
  fi

  if ! tailscale status >/dev/null 2>&1; then
    echo
    echo "  Sign in to Tailscale: open the URL below on your phone."
    echo "  This will wait until you have."
    echo
    tailscale up || echo "  !! Tailscale sign-in did not finish. Run: sudo tailscale up"
  fi

  # Shown, not silenced: the first time Funnel is enabled on a tailnet this
  # prints a one-time approval URL that has to be opened, and swallowing it
  # would leave a hostname that resolves but serves nothing. The command
  # blocks on that approval and then continues, so its own output is also the
  # most reliable signal that Funnel came up — it prints the live URL under
  # "Available on the internet:".
  echo
  # tee, not capture. The first time Funnel runs on a tailnet the command
  # blocks on a one-time approval URL that it prints while waiting, so
  # capturing the output hides the very thing being waited for and the
  # install looks hung with no way to tell why.
  funnel_log=$(mktemp)
  tailscale funnel --bg "$PORT" 2>&1 | tee "$funnel_log" || true
  funnel_out=$(cat "$funnel_log")
  rm -f "$funnel_log"
  echo

  PUBLIC_URL=$(printf '%s' "$funnel_out" \
    | grep -oE 'https://[A-Za-z0-9._-]+\.ts\.net' | head -1 || true)

  if [[ -z "$PUBLIC_URL" ]]; then
    # Nothing in the output. Fall back to asking, and only warn if that also
    # comes up empty — an earlier version tested `funnel status` alone, which
    # reported "not serving" on a tailnet where Funnel was demonstrably up.
    host=$(tailscale status --json 2>/dev/null \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)
    if [[ -n "$host" ]] && tailscale funnel status 2>&1 | grep -q "$PORT"; then
      PUBLIC_URL="https://$host"
    else
      echo "  !! Funnel does not look like it is serving yet."
      echo "     If a URL was printed just above, open it to allow Funnel on your"
      echo "     tailnet, then re-run:  sudo tailscale funnel --bg $PORT"
      [[ -n "$host" ]] && echo "     Your hostname will be: https://$host"
    fi
  fi
fi

if [[ -n "${TUNNEL_TOKEN:-}" ]]; then
  say "Installing Cloudflare Tunnel"
  if ! command -v cloudflared >/dev/null 2>&1; then
    arch=$(dpkg --print-architecture)
    curl -fsSL -o /tmp/cloudflared.deb \
      "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${arch}.deb"
    dpkg -i /tmp/cloudflared.deb >/dev/null
    rm -f /tmp/cloudflared.deb
  fi
  cloudflared service uninstall >/dev/null 2>&1 || true
  cloudflared service install "$TUNNEL_TOKEN"
  systemctl enable --now cloudflared >/dev/null 2>&1 || true
fi

sleep 2
TOKEN=$(cat "$DATA_DIR/token" 2>/dev/null || echo "<not created yet>")

say "Done"
cat <<INFO

  Service : $(systemctl is-active get-it.service)
  Local   : http://127.0.0.1:$PORT
  Token   : $TOKEN

INFO

if [[ -n "$PUBLIC_URL" ]]; then
  cat <<INFO
  Open this on your iPhone — it has the Shortcut steps with your
  hostname and token already filled in:

    $PUBLIC_URL/?t=$TOKEN

INFO
else
  cat <<INFO
  No public hostname yet. Re-run with --tailscale, or set TUNNEL_TOKEN.
  Then open:  https://YOUR-HOSTNAME/?t=$TOKEN

INFO
fi

cat <<INFO
  Health check, no token needed:
    curl -s http://127.0.0.1:$PORT/health

  Logs:
    journalctl -u get-it -f

INFO
