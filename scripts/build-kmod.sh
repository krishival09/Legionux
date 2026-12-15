#!/usr/bin/env bash
# Build, sign, and install legion_wmi_ext.ko for one kernel version.
#
# Usage: build-kmod.sh [KERNEL_VERSION] [--force]
#
# Safe to call from /etc/kernel/postinst.d and /etc/kernel/header_postinst.d:
# it exits 0 (skipping) when headers for the kernel are not installed yet, and
# skips rebuilding when the installed module already matches the source.
set -euo pipefail

KVER="$(uname -r)"
FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    -*) ;;
    *) KVER="$arg" ;;
  esac
done

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "build-kmod.sh must run as root" >&2
  exit 1
fi

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../kmod" && pwd)"
KDIR="/lib/modules/$KVER/build"
DEST_DIR="/lib/modules/$KVER/extra"
DEST="$DEST_DIR/legion_wmi_ext.ko"
STAMP="$DEST_DIR/legion_wmi_ext.sha256"
MOK_PRIV="/var/lib/shim-signed/mok/MOK.priv"
MOK_DER="/var/lib/shim-signed/mok/MOK.der"

if [[ ! -d "$KDIR" ]]; then
  echo "legion_wmi_ext: headers for $KVER not installed yet; skipping build"
  exit 0
fi

SRC_SHA="$(cat "$SRC/legion_wmi_ext.c" "$SRC/Makefile" | sha256sum | cut -d' ' -f1)"
if [[ "$FORCE" -eq 0 && -f "$DEST" && -f "$STAMP" && "$(cat "$STAMP")" == "$SRC_SHA" ]]; then
  echo "legion_wmi_ext: already up to date for $KVER"
  exit 0
fi

BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
cp "$SRC/legion_wmi_ext.c" "$SRC/Makefile" "$BUILD/"

echo "legion_wmi_ext: building for $KVER"
make -C "$KDIR" M="$BUILD" modules

install -D -m 644 "$BUILD/legion_wmi_ext.ko" "$DEST"

if [[ -f "$MOK_PRIV" && -f "$MOK_DER" ]]; then
  if [[ -x /usr/bin/kmodsign ]]; then
    /usr/bin/kmodsign sha512 "$MOK_PRIV" "$MOK_DER" "$DEST"
  elif [[ -x "$KDIR/scripts/sign-file" ]]; then
    "$KDIR/scripts/sign-file" sha512 "$MOK_PRIV" "$MOK_DER" "$DEST"
  fi
fi

echo "$SRC_SHA" > "$STAMP"
depmod -a "$KVER"
echo "legion_wmi_ext: installed $DEST"
