#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "run as root: sudo bash server/uninstall.sh" >&2
  exit 1
fi

PURGE=false
if [ "${1:-}" = "--purge" ]; then
  PURGE=true
fi

systemctl stop hysteria-server.service 2>/dev/null || true
systemctl disable hysteria-server.service 2>/dev/null || true

# remove port-hop rules
if command -v iptables >/dev/null 2>&1; then
  while read -r line; do
    read -r -a rule_args <<< "${line/-A /-D }"
    iptables -t nat "${rule_args[@]}" || break
  done < <(iptables -t nat -S PREROUTING 2>/dev/null | grep 'hysteria-porthop' || true)
fi

rm -f /etc/systemd/system/hysteria-server.service
rm -f /etc/sysctl.d/99-hysteria.conf
rm -rf /etc/hysteria /var/www/hysteria

systemctl daemon-reload
sysctl --system >/dev/null 2>&1 || true

if [ "$PURGE" = true ]; then
  rm -f /usr/local/bin/hysteria
  rm -rf /var/lib/hysteria
  echo "removed /usr/local/bin/hysteria and /var/lib/hysteria"
fi

echo "removed hysteria-server unit and /etc/hysteria"
