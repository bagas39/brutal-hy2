#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "run as root: sudo bash server/setup.sh" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/.env"

if [ ! -f "$ENV_FILE" ]; then
  echo "missing ${ENV_FILE} (copy .env.example first)" >&2
  exit 1
fi

# strip windows crlf
set -a
source <(sed 's/\r$//' "$ENV_FILE")
set +a

DOMAIN="${DOMAIN:-}"
ACME_EMAIL="${ACME_EMAIL:-}"
AUTH_PASSWORD="${AUTH_PASSWORD:-}"
UP_MBPS="${UP_MBPS:-100}"
DOWN_MBPS="${DOWN_MBPS:-100}"
MASQUERADE_MODE="${MASQUERADE_MODE:-file}"
MASQUERADE_URL="${MASQUERADE_URL:-https://example.com}"
OBFS_PASSWORD="${OBFS_PASSWORD:-}"
PORT_HOP_RANGE="${PORT_HOP_RANGE:-}"

DOMAIN="${DOMAIN#https://}"
DOMAIN="${DOMAIN#http://}"
DOMAIN="${DOMAIN%%/*}"

if [ -z "$DOMAIN" ] || [ "$DOMAIN" = "[your-domain]" ] || ! [[ "$DOMAIN" =~ ^[a-zA-Z0-9.-]+$ ]]; then
  echo "invalid DOMAIN: ${DOMAIN}" >&2
  exit 1
fi

if [ -z "$ACME_EMAIL" ] || [ "$ACME_EMAIL" = "[your-email]" ] || ! [[ "$ACME_EMAIL" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]]; then
  echo "invalid ACME_EMAIL: ${ACME_EMAIL}" >&2
  exit 1
fi

if [ -z "$AUTH_PASSWORD" ] || [ "$AUTH_PASSWORD" = "[your-password]" ] || ! [[ "$AUTH_PASSWORD" =~ ^[a-zA-Z0-9._-]{16,128}$ ]]; then
  echo "invalid AUTH_PASSWORD (16-128 chars)" >&2
  exit 1
fi

if ! [[ "$UP_MBPS" =~ ^[0-9]+$ ]] || [ "$UP_MBPS" -lt 1 ] || [ "$UP_MBPS" -gt 10000 ]; then
  echo "invalid UP_MBPS: ${UP_MBPS}" >&2
  exit 1
fi

if ! [[ "$DOWN_MBPS" =~ ^[0-9]+$ ]] || [ "$DOWN_MBPS" -lt 1 ] || [ "$DOWN_MBPS" -gt 10000 ]; then
  echo "invalid DOWN_MBPS: ${DOWN_MBPS}" >&2
  exit 1
fi

MASQUERADE_MODE="${MASQUERADE_MODE,,}"
case "$MASQUERADE_MODE" in
  file|proxy) ;;
  *)
    echo "invalid MASQUERADE_MODE: ${MASQUERADE_MODE}" >&2
    exit 1
    ;;
esac

if [ "$MASQUERADE_MODE" = "proxy" ] && ! [[ "$MASQUERADE_URL" =~ ^https://[^[:space:]]+$ ]]; then
  echo "invalid MASQUERADE_URL: ${MASQUERADE_URL}" >&2
  exit 1
fi

if [ -n "$OBFS_PASSWORD" ] && ! [[ "$OBFS_PASSWORD" =~ ^[a-zA-Z0-9._-]{8,128}$ ]]; then
  echo "invalid OBFS_PASSWORD (8-128 chars)" >&2
  exit 1
fi

HOP_START=""
HOP_END=""
if [ -n "$PORT_HOP_RANGE" ]; then
  if ! [[ "$PORT_HOP_RANGE" =~ ^([0-9]+)-([0-9]+)$ ]]; then
    echo "invalid PORT_HOP_RANGE (expected start-end, e.g. 20000-50000)" >&2
    exit 1
  fi
  HOP_START="${BASH_REMATCH[1]}"
  HOP_END="${BASH_REMATCH[2]}"
  if [ "$HOP_START" -lt 1024 ] || [ "$HOP_END" -gt 65535 ] || [ "$HOP_START" -ge "$HOP_END" ]; then
    echo "invalid PORT_HOP_RANGE bounds: ${PORT_HOP_RANGE}" >&2
    exit 1
  fi
fi

missing_pkgs=()
command -v curl >/dev/null 2>&1 || missing_pkgs+=(curl)
if [ -n "$PORT_HOP_RANGE" ] && ! command -v iptables >/dev/null 2>&1; then
  missing_pkgs+=(iptables)
fi
if [ ! -d /etc/ssl/certs ] || [ -z "$(ls -A /etc/ssl/certs 2>/dev/null || true)" ]; then
  missing_pkgs+=(ca-certificates)
fi

if [ "${#missing_pkgs[@]}" -gt 0 ]; then
  if command -v apt-get >/dev/null 2>&1; then
    echo "installing: ${missing_pkgs[*]}"
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing_pkgs[@]}"
  else
    echo "missing tools (no apt-get): ${missing_pkgs[*]}" >&2
    exit 1
  fi
fi

BIN_TARGET="/usr/local/bin/hysteria"
if [ ! -x "$BIN_TARGET" ]; then
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64|amd64)
      HY_ASSET="hysteria-linux-amd64"
      ;;
    aarch64|arm64)
      HY_ASSET="hysteria-linux-arm64"
      ;;
    *)
      echo "unsupported arch: ${ARCH}" >&2
      exit 1
      ;;
  esac

  TMP_BIN="$(mktemp)"
  trap 'rm -f "$TMP_BIN"' EXIT

  echo "downloading ${HY_ASSET}"
  curl -fsSL "https://github.com/HyNetworks/hysteria/releases/latest/download/${HY_ASSET}" -o "$TMP_BIN"
  install -m 755 "$TMP_BIN" "$BIN_TARGET"
  rm -f "$TMP_BIN"
  trap - EXIT
  echo "installed ${BIN_TARGET}"
else
  echo "hysteria already present"
fi

# udp buffer tuning
cat > /etc/sysctl.d/99-hysteria.conf <<EOF
net.core.rmem_max=16777216
net.core.wmem_max=16777216
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
EOF
sysctl --system >/dev/null 2>&1 || true

if ! id -u hysteria >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/hysteria --shell /usr/sbin/nologin hysteria
  echo "created user hysteria"
fi

mkdir -p /etc/hysteria /var/lib/hysteria/acme
chown root:hysteria /etc/hysteria
chmod 750 /etc/hysteria
chown -R hysteria:hysteria /var/lib/hysteria
chmod 700 /var/lib/hysteria

if [ "$MASQUERADE_MODE" = "file" ]; then
  mkdir -p /var/www/hysteria
  cat > /var/www/hysteria/index.html <<'HTML'
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Scheduled Maintenance</title>
  <style>body{font-family:system-ui,-apple-system,sans-serif;max-width:520px;margin:12vh auto;padding:0 20px;color:#1f2328;background:#fff;line-height:1.5}h1{font-size:1.25rem;font-weight:600;margin:0 0 8px}p{margin:0;color:#57606a}</style>
</head>
<body>
  <h1>Scheduled Maintenance</h1>
  <p>This service is currently undergoing maintenance. Please try again later.</p>
</body>
</html>
HTML
  chown -R hysteria:hysteria /var/www/hysteria
  chmod 755 /var/www/hysteria
  chmod 644 /var/www/hysteria/index.html

  MASQ_BLOCK=$(cat <<'YAML'
masquerade:
  type: file
  file:
    dir: /var/www/hysteria
  listenHTTP: :80
  listenHTTPS: :443
  forceHTTPS: true
YAML
)
else
  MASQ_BLOCK=$(cat <<YAML
masquerade:
  type: proxy
  proxy:
    url: ${MASQUERADE_URL}
    rewriteHost: true
  listenHTTP: :80
  listenHTTPS: :443
  forceHTTPS: true
YAML
)
fi

OBFS_BLOCK=""
if [ -n "$OBFS_PASSWORD" ]; then
  OBFS_BLOCK=$(cat <<YAML
obfs:
  type: salamander
  salamander:
    password: "${OBFS_PASSWORD}"

YAML
)
fi

cat > /etc/hysteria/config.yaml <<EOF
listen: :443

acme:
  domains:
    - ${DOMAIN}
  email: ${ACME_EMAIL}
  ca: letsencrypt
  dir: /var/lib/hysteria/acme

auth:
  type: password
  password: "${AUTH_PASSWORD}"

${OBFS_BLOCK}bandwidth:
  up: ${UP_MBPS} mbps
  down: ${DOWN_MBPS} mbps

ignoreClientBandwidth: false

${MASQ_BLOCK}
EOF

chown hysteria:hysteria /etc/hysteria/config.yaml
chmod 600 /etc/hysteria/config.yaml

# optional port hopping
HOP_UNIT_LINES=""
if [ -n "$PORT_HOP_RANGE" ]; then
  IPT_BIN="$(command -v iptables)"
  HOP_RULE="PREROUTING -p udp --dport ${HOP_START}:${HOP_END} -m comment --comment hysteria-porthop -j REDIRECT --to-ports 443"
  HOP_UNIT_LINES=$(cat <<UNIT
ExecStartPre=+/bin/sh -c '${IPT_BIN} -t nat -C ${HOP_RULE} 2>/dev/null || ${IPT_BIN} -t nat -A ${HOP_RULE}'
ExecStopPost=-+/bin/sh -c '${IPT_BIN} -t nat -D ${HOP_RULE} 2>/dev/null || true'
UNIT
)
fi

cat > /etc/systemd/system/hysteria-server.service <<EOF
[Unit]
Description=Hysteria2 server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=hysteria
Group=hysteria
WorkingDirectory=/var/lib/hysteria
${HOP_UNIT_LINES}
ExecStart=${BIN_TARGET} server -c /etc/hysteria/config.yaml
Restart=always
RestartSec=5
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF

# clean stale hop rules
if command -v iptables >/dev/null 2>&1; then
  while read -r line; do
    read -r -a rule_args <<< "${line/-A /-D }"
    iptables -t nat "${rule_args[@]}" || break
  done < <(iptables -t nat -S PREROUTING 2>/dev/null | grep 'hysteria-porthop' || true)
fi

systemctl daemon-reload
systemctl enable hysteria-server.service
systemctl restart hysteria-server.service

echo "done"
echo "  sudo systemctl status hysteria-server.service"
echo "  sudo journalctl -u hysteria-server -n 40 --no-pager"
echo "  curl -I https://${DOMAIN}"
