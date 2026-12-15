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

MOK_PRIV="/var/lib/shim-signed/mok/MOK.priv"
MOK_DER="/var/lib/shim-signed/mok/MOK.der"

echo "[1/4] Building & installing legion_wmi_ext kernel module for kernel $KVER..."
make -C "$PROJECT_DIR/kmod"
chown -R "$TARGET_USER:$TARGET_GROUP" "$PROJECT_DIR/kmod"

MOD_DIR="/lib/modules/$KVER/extra"
mkdir -p "$MOD_DIR"
install -m 644 "$PROJECT_DIR/kmod/legion_wmi_ext.ko" "$MOD_DIR/legion_wmi_ext.ko"

if [[ -f "$MOK_PRIV" && -f "$MOK_DER" ]]; then
  echo "Signing legion_wmi_ext.ko with existing MOK key..."
  if [[ -x /usr/bin/kmodsign ]]; then
    /usr/bin/kmodsign sha512 "$MOK_PRIV" "$MOK_DER" "$MOD_DIR/legion_wmi_ext.ko"
  elif [[ -x "/lib/modules/$KVER/build/scripts/sign-file" ]]; then
    "/lib/modules/$KVER/build/scripts/sign-file" sha512 "$MOK_PRIV" "$MOK_DER" "$MOD_DIR/legion_wmi_ext.ko"
  fi
fi

depmod -a "$KVER"
modprobe -r legion_wmi_ext 2>/dev/null || true

KMOD_LOADED=0
if modprobe legion_wmi_ext 2>/dev/null; then
  KMOD_LOADED=1
  echo "legion_wmi_ext" > /etc/modules-load.d/legion_wmi_ext.conf
else
  SB_STATE=""
  if command -v mokutil >/dev/null 2>&1; then
    SB_STATE="$(mokutil --sb-state 2>/dev/null || true)"
  fi
  echo ""
  if echo "$SB_STATE" | grep -qi "SecureBoot enabled"; then
    echo "WARNING: UEFI Secure Boot is enabled, so the unsigned/unenrolled legion_wmi_ext.ko was rejected by the kernel."
    echo "Continuing installation of legionctl and legionctld.service!"
    echo "Thermal modes, manual fan RPMs, custom fan curves, CPU PL1/PL2/PL3, GPU power/OC, battery conservation, USB/FnLock/Camera/KBD backlight, and GNOME Wayland HDR/Hz/VRR will work immediately."
    echo ""
    echo "To also unlock Fan Full Speed, GPU MUX/cTGP, Panel Overdrive, and Rapid Charge, choose one:"
    echo "  1) Sign & enroll a Machine Owner Key (keeps Secure Boot ON; requires 1 reboot):"
    echo "     sudo \"$SCRIPT_DIR/setup-secureboot-mok.sh\""
    echo "  2) Or disable Secure Boot in BIOS (F2 -> Security -> Secure Boot)."
  else
    echo "WARNING: modprobe legion_wmi_ext failed; continuing with legionctl and legionctld.service installation."
  fi
  echo ""
fi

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
systemctl restart legionctld.service

echo "[4/4] Verifying installation..."
if [[ "$KMOD_LOADED" -eq 1 && -r /sys/kernel/legion_wmi_ext/capabilities ]]; then
  echo "--- /sys/kernel/legion_wmi_ext/capabilities ---"
  cat /sys/kernel/legion_wmi_ext/capabilities
else
  echo "legionctld.service is active (stock kernel, NVML, and Wayland display controls ready)."
fi
echo ""
echo "Done! You can now run 'legionctl status' or 'legionctl tui' without sudo."
