#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Please run with sudo: sudo $0"
  exit 1
fi

KVER="$(uname -r)"
systemctl disable --now legionctld.service 2>/dev/null || true
rm -f /etc/systemd/system/legionctld.service
systemctl daemon-reload

modprobe -r legion_wmi_ext 2>/dev/null || true
rm -f /etc/modules-load.d/legion_wmi_ext.conf
rm -f "/lib/modules/$KVER/extra/legion_wmi_ext.ko"
depmod -a "$KVER"

rm -f /usr/local/bin/legionctl
echo "LegionCtl system service and kernel module removed."
