"""Dynamic sysfs device discovery and safe read/write helpers."""

from __future__ import annotations

import threading
from pathlib import Path

from legionctl.errors import (
    HardwarePermissionError,
    HardwarePolicyError,
    HardwareUnsupportedError,
)

__all__ = [
    "HardwarePermissionError",
    "HardwarePolicyError",
    "HardwareUnsupportedError",
    "clear_sysfs_cache",
    "read_text",
    "read_int",
    "write_text",
    "find_hwmon",
    "find_platform_profile",
    "find_secondary_platform_profiles",
    "find_lenovo_fw_attrs",
    "find_vpc2004",
    "find_ext_module",
    "find_kbd_backlight",
    "find_battery",
    "find_ac_adapter",
    "is_ac_online",
]

_CACHE_LOCK = threading.Lock()
_PATH_CACHE: dict[tuple[str, str], Path | None] = {}
_SUPPLIES_CACHE: list[Path] | None = None


def clear_sysfs_cache() -> None:
    """Clear cached sysfs device paths (e.g. after module reload or testing)."""
    global _SUPPLIES_CACHE
    with _CACHE_LOCK:
        _PATH_CACHE.clear()
        _SUPPLIES_CACHE = None


def _cached_lookup(kind: str, key: str, probe_fn) -> Path | None:
    cache_key = (kind, f"{_SYS_ROOT}:{key}")
    with _CACHE_LOCK:
        if cache_key in _PATH_CACHE:
            cached = _PATH_CACHE[cache_key]
            if cached is not None and cached.exists():
                return cached
    found = probe_fn()
    with _CACHE_LOCK:
        if found is not None:
            _PATH_CACHE[cache_key] = found
        else:
            _PATH_CACHE.pop(cache_key, None)
    return found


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


_SYS_ROOT = Path("/sys")


def _probe_hwmon(name: str) -> Path | None:
    root = _SYS_ROOT / "class" / "hwmon"
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if read_text(d / "name") == name:
            return d
    return None


def find_hwmon(name: str) -> Path | None:
    return _cached_lookup("hwmon", name, lambda: _probe_hwmon(name))


def _probe_platform_profile(preferred_name: str) -> Path | None:
    root = _SYS_ROOT / "class" / "platform-profile"
    if root.exists():
        for d in sorted(root.iterdir()):
            if read_text(d / "name") == preferred_name:
                return d
    legacy = _SYS_ROOT / "firmware" / "acpi" / "platform_profile"
    if legacy.exists():
        return legacy.parent
    return None


def find_platform_profile(preferred_name: str = "lenovo-wmi-gamezone") -> Path | None:
    return _cached_lookup(
        "platform_profile", preferred_name, lambda: _probe_platform_profile(preferred_name)
    )


def find_secondary_platform_profiles(primary_name: str = "lenovo-wmi-gamezone") -> list[Path]:
    root = _SYS_ROOT / "class" / "platform-profile"
    if not root.exists():
        return []
    return [
        d
        for d in sorted(root.iterdir())
        if read_text(d / "name") != primary_name
        and ((d / "profile").exists() or (d / "platform_profile").exists())
    ]


def _probe_lenovo_fw_attrs() -> Path | None:
    root = _SYS_ROOT / "class" / "firmware-attributes"
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if d.name.startswith("lenovo-wmi-other"):
            attrs = d / "attributes"
            if attrs.exists():
                return attrs
    return None


def find_lenovo_fw_attrs() -> Path | None:
    return _cached_lookup("fw_attrs", "lenovo-wmi-other", _probe_lenovo_fw_attrs)


def _probe_vpc2004() -> Path | None:
    root = _SYS_ROOT / "bus" / "platform" / "devices"
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if d.name.startswith("VPC2004:"):
            return d
    return None


def find_vpc2004() -> Path | None:
    return _cached_lookup("vpc2004", "VPC2004", _probe_vpc2004)


def find_ext_module() -> Path | None:
    p = _SYS_ROOT / "kernel" / "legion_wmi_ext"
    return p if p.exists() else None


def _probe_kbd_backlight() -> Path | None:
    p = _SYS_ROOT / "class" / "leds" / "platform::kbd_backlight"
    return p if p.exists() else None


def find_kbd_backlight() -> Path | None:
    return _cached_lookup("kbd_backlight", "platform::kbd_backlight", _probe_kbd_backlight)


def _probe_power_supply(supply_type: str) -> Path | None:
    root = _SYS_ROOT / "class" / "power_supply"
    if not root.exists():
        return None
    for d in sorted(root.iterdir()):
        if read_text(d / "type") == supply_type:
            return d
    return None


def find_battery() -> Path | None:
    return _cached_lookup("power_supply", "Battery", lambda: _probe_power_supply("Battery"))


def find_ac_adapter() -> Path | None:
    return _cached_lookup("power_supply", "Mains", lambda: _probe_power_supply("Mains"))


def is_ac_online() -> bool:
    global _SUPPLIES_CACHE
    root = _SYS_ROOT / "class" / "power_supply"
    if not root.exists():
        return True
    supplies: list[Path] | None = None
    with _CACHE_LOCK:
        if _SUPPLIES_CACHE and all(d.exists() for d in _SUPPLIES_CACHE):
            supplies = list(_SUPPLIES_CACHE)
    if supplies is None:
        supplies = [
            d for d in sorted(root.iterdir()) if read_text(d / "type") in ("Mains", "USB")
        ]
        with _CACHE_LOCK:
            _SUPPLIES_CACHE = list(supplies) if supplies else None
    if not supplies:
        return True
    return any(read_int(d / "online") == 1 for d in supplies)
