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

MOK_DIR="/var/lib/shim-signed/mok"
MOK_PRIV="$MOK_DIR/MOK.priv"
MOK_DER="$MOK_DIR/MOK.der"
MOD_DIR="/lib/modules/$KVER/extra"
MOD_PATH="$MOD_DIR/legion_wmi_ext.ko"

echo "[1/4] Checking Machine Owner Key (MOK) in $MOK_DIR..."
mkdir -p "$MOK_DIR"
chmod 700 "$MOK_DIR"

if [[ ! -f "$MOK_PRIV" || ! -f "$MOK_DER" ]]; then
  echo "Generating new 2048-bit RSA X.509 MOK signing keypair..."
  openssl req -new -x509 -newkey rsa:2048 \
    -keyout "$MOK_PRIV" -outform DER -out "$MOK_DER" \
    -nodes -days 36500 -subj "/CN=LegionCtl Kernel Module Signing/"
  chmod 600 "$MOK_PRIV"
  chmod 644 "$MOK_DER"
else
  echo "Using existing MOK keypair at $MOK_DIR."
fi

echo "[2/4] Ensuring legion_wmi_ext.ko is built and installed for kernel $KVER..."
if [[ ! -f "$MOD_PATH" ]]; then
  make -C "$PROJECT_DIR/kmod"
  chown -R "$TARGET_USER:$TARGET_GROUP" "$PROJECT_DIR/kmod"
  mkdir -p "$MOD_DIR"
  install -m 644 "$PROJECT_DIR/kmod/legion_wmi_ext.ko" "$MOD_PATH"
fi

echo "[3/4] Signing $MOD_PATH..."
if [[ -x /usr/bin/kmodsign ]]; then
  /usr/bin/kmodsign sha512 "$MOK_PRIV" "$MOK_DER" "$MOD_PATH"
elif [[ -x "/lib/modules/$KVER/build/scripts/sign-file" ]]; then
  "/lib/modules/$KVER/build/scripts/sign-file" sha512 "$MOK_PRIV" "$MOK_DER" "$MOD_PATH"
else
  echo "ERROR: Neither /usr/bin/kmodsign nor /lib/modules/$KVER/build/scripts/sign-file was found."
  exit 1
fi

depmod -a "$KVER"
echo "legion_wmi_ext" > /etc/modules-load.d/legion_wmi_ext.conf

echo "[4/4] Testing module load & enrolling MOK if needed..."
modprobe -r legion_wmi_ext 2>/dev/null || true
if modprobe legion_wmi_ext 2>/dev/null; then
  echo "SUCCESS: MOK key is already enrolled and legion_wmi_ext is now loaded!"
  if [[ -r /sys/kernel/legion_wmi_ext/capabilities ]]; then
    cat /sys/kernel/legion_wmi_ext/capabilities
  fi
  exit 0
fi

echo ""
echo "You will now be asked to enter a one-time password for MOK enrollment."
echo "Remember this password — you will enter it once on the blue UEFI screen after reboot."
echo ""
mokutil --import "$MOK_DER"

echo ""
echo "======================================================================"
echo "MOK enrollment queued! Reboot once to finish:"
echo "  1. On the blue 'Perform MOK management' screen, select: Enroll MOK"
echo "  2. Select: Continue"
echo "  3. Select: Yes"
echo "  4. Enter the one-time password you just set"
echo "  5. Select: Reboot"
echo ""
echo "After rebooting, legion_wmi_ext will load automatically."
echo "======================================================================"
