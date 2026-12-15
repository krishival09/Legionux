#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Please run with sudo: sudo $0"
  exit 1
fi

systemctl disable --now legionctld.service legionctl-nvidia-guard.service 2>/dev/null || true
rm -f /etc/systemd/system/legionctld.service /etc/systemd/system/legionctl-nvidia-guard.service
rm -f /etc/modprobe.d/99-legionctl-nvidia-safemode.conf
systemctl daemon-reload

modprobe -r legion_wmi_ext 2>/dev/null || true
rm -f /etc/modules-load.d/legion_wmi_ext.conf
for kdir in /lib/modules/*; do
  rm -f "$kdir/extra/legion_wmi_ext.ko" "$kdir/extra/legion_wmi_ext.sha256"
  depmod -a "$(basename "$kdir")" 2>/dev/null || true
done

rm -f /etc/kernel/postinst.d/legion-wmi-ext /etc/kernel/header_postinst.d/legion-wmi-ext
rm -f /usr/local/bin/legionctl
rm -rf /opt/legionctl
rm -f /etc/legionctl/install.json
echo "LegionCtl system service, kernel module, and hooks removed (config in /etc/legionctl kept)."
