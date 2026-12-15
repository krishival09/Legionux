#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Please run with sudo: sudo $0"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TARGET_USER="${SUDO_USER:-$(logname 2>/dev/null || echo root)}"
TARGET_GROUP="$(id -gn "$TARGET_USER")"
KVER="$(uname -r)"

echo "[1/4] Building & installing legion_wmi_ext kernel module for kernel $KVER..."
make -C "$PROJECT_DIR/kmod"
MOD_DIR="/lib/modules/$KVER/extra"
mkdir -p "$MOD_DIR"
install -m 644 "$PROJECT_DIR/kmod/legion_wmi_ext.ko" "$MOD_DIR/legion_wmi_ext.ko"
depmod -a "$KVER"
modprobe -r legion_wmi_ext 2>/dev/null || true
modprobe legion_wmi_ext
echo "legion_wmi_ext" > /etc/modules-load.d/legion_wmi_ext.conf

echo "[2/4] Installing /usr/local/bin/legionctl..."
chmod +x "$PROJECT_DIR/bin/legionctl"
ln -sf "$PROJECT_DIR/bin/legionctl" /usr/local/bin/legionctl

echo "[3/4] Installing legionctld systemd service (socket group: $TARGET_GROUP)..."
mkdir -p /etc/legionctl
cat > /etc/systemd/system/legionctld.service <<EOF
[Unit]
Description=LegionCtl Hardware Control Daemon (Lenovo Legion)
After=multi-user.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 $PROJECT_DIR/bin/legionctl daemon --socket /run/legionctl/legionctld.sock --group $TARGET_GROUP
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now legionctld.service

echo "[4/4] Verifying hardware bridge..."
if [[ -r /sys/kernel/legion_wmi_ext/capabilities ]]; then
  echo "--- /sys/kernel/legion_wmi_ext/capabilities ---"
  cat /sys/kernel/legion_wmi_ext/capabilities
fi
echo ""
echo "Done! You can now run 'legionctl status' or 'legionctl tui' without sudo."
