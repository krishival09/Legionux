"""Dynamic sysfs device discovery and safe read/write helpers."""

from __future__ import annotations

from pathlib import Path


class HardwarePermissionError(PermissionError):
    """Raised when a hardware sysfs/NVML write requires root or legionctld."""


class HardwareUnsupportedError(RuntimeError):
    """Raised when a hardware control is not available on the current kernel/BIOS."""


def read_text(path: Path | None) -> str | None:
    if path is None or not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def read_int(path: Path | None) -> int | None:
    txt = read_text(path)
    if txt is None:
        return None
    try:
        return int(txt, 0)
    except ValueError:
        return None


def write_text(path: Path | None, value: str) -> None:
    if path is None or not path.exists():
        raise HardwareUnsupportedError(f"Hardware path not available: {path}")
    try:
        path.write_text(f"{value}\n", encoding="utf-8")
    except PermissionError as exc:
        raise HardwarePermissionError(
            f"Permission denied writing {path}. Run legionctld service or use sudo."
        ) from exc
    except OSError as exc:
        raise RuntimeError(f"Hardware rejected value '{value}' for {path}: {exc}") from exc


def find_hwmon(name: str) -> Path | None:
    root = Path("/sys/class/hwmon")
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if read_text(d / "name") == name:
            return d
    return None


def find_platform_profile(preferred_name: str = "lenovo-wmi-gamezone") -> Path | None:
    root = Path("/sys/class/platform-profile")
    if root.exists():
        for d in sorted(root.iterdir()):
            if read_text(d / "name") == preferred_name:
                return d
    legacy = Path("/sys/firmware/acpi/platform_profile")
    if legacy.exists():
        return legacy.parent
    return None


def find_secondary_platform_profiles(primary_name: str = "lenovo-wmi-gamezone") -> list[Path]:
    root = Path("/sys/class/platform-profile")
    if not root.exists():
        return []
    return [
        d
        for d in sorted(root.iterdir())
        if read_text(d / "name") != primary_name and (d / "profile").exists()
    ]


def find_lenovo_fw_attrs() -> Path | None:
    root = Path("/sys/class/firmware-attributes")
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if d.name.startswith("lenovo-wmi-other"):
            attrs = d / "attributes"
            if attrs.exists():
                return attrs
    return None


def find_vpc2004() -> Path | None:
    root = Path("/sys/bus/platform/devices")
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if d.name.startswith("VPC2004:"):
            return d
    return None


def find_ext_module() -> Path | None:
    p = Path("/sys/kernel/legion_wmi_ext")
    return p if p.exists() else None


def find_kbd_backlight() -> Path | None:
    p = Path("/sys/class/leds/platform::kbd_backlight")
    return p if p.exists() else None


def find_battery() -> Path | None:
    root = Path("/sys/class/power_supply")
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if read_text(d / "type") == "Battery":
            return d
    return None


def find_ac_adapter() -> Path | None:
    root = Path("/sys/class/power_supply")
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if read_text(d / "type") == "Mains":
            return d
    return None


def is_ac_online() -> bool:
    root = Path("/sys/class/power_supply")
    if not root.exists():
        return True
    supplies = [
        d for d in sorted(root.iterdir()) if read_text(d / "type") in ("Mains", "USB")
    ]
    if not supplies:
        return True
    return any(read_int(d / "online") == 1 for d in supplies)
