"""Thermal modes, CPU power/temp limits, and hardware fan speed control."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from legionctl.core.fan_curve import (
    LEGION_FAN_STEP_RPMS,
    FanCurveEngine,
    rpm_to_step,
    step_to_rpm,
)
from legionctl.core.sysfs import (
    find_ext_module,
    find_hwmon,
    find_lenovo_fw_attrs,
    find_platform_profile,
    find_secondary_platform_profiles,
    is_ac_online,
    read_int,
    read_text,
    write_text,
)
from legionctl.errors import HardwarePolicyError, HardwareUnsupportedError

__all__ = [
    "AC_REQUIRED_MODES",
    "BATTERY_ALLOWED_MODES",
    "FanChannelStatus",
    "FanCurveEngine",
    "KERNEL_TO_FRIENDLY",
    "LEGION_FAN_STEP_RPMS",
    "MODE_TO_KERNEL",
    "PowerFanController",
    "PowerFanStatus",
    "PowerLimitAttr",
    "rpm_to_step",
    "step_to_rpm",
]

# Friendly mode aliases -> kernel platform-profile-1 names
MODE_TO_KERNEL = {
    "quiet": "low-power",
    "low-power": "low-power",
    "balanced": "balanced",
    "balance": "balanced",
    "performance": "performance",
    "perf": "performance",
    "extreme": "max-power",
    "max-power": "max-power",
    "custom": "custom",
    "godmode": "custom",
}

KERNEL_TO_FRIENDLY = {
    "low-power": "quiet",
    "balanced": "balanced",
    "performance": "performance",
    "max-power": "extreme",
    "custom": "custom",
}

BATTERY_ALLOWED_MODES = ("quiet", "balanced")
AC_REQUIRED_MODES = ("performance", "extreme", "custom")


def _require_ac(action: str) -> None:
    if not is_ac_online():
        raise HardwarePolicyError(
            f"{action} is disabled on battery power (AC adapter required)."
        )


@dataclass
class PowerLimitAttr:
    name: str
    display_name: str
    current_w: int | None
    default_w: int | None
    min_w: int | None
    max_w: int | None
    step_w: int | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PowerLimitAttr":
        return cls(
            name=str(data["name"]),
            display_name=str(data.get("display_name", data["name"])),
            current_w=data.get("current_w"),
            default_w=data.get("default_w"),
            min_w=data.get("min_w"),
            max_w=data.get("max_w"),
            step_w=data.get("step_w"),
        )


@dataclass
class FanChannelStatus:
    index: int
    label: str
    rpm: int | None
    target_rpm: int | None
    min_rpm: int | None
    max_rpm: int | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FanChannelStatus":
        return cls(
            index=int(data["index"]),
            label=str(data["label"]),
            rpm=data.get("rpm"),
            target_rpm=data.get("target_rpm"),
            min_rpm=data.get("min_rpm"),
            max_rpm=data.get("max_rpm"),
        )


@dataclass
class PowerFanStatus:
    thermal_mode: str | None
    thermal_mode_raw: str | None
    available_modes: list[str]
    cpu_temp_c: float | None
    fans: list[FanChannelStatus]
    fan_full_speed: bool | None
    cpu_limits: dict[str, PowerLimitAttr]
    cpu_temp_limit_c: int | None
    apu_sppt_limit_w: int | None
    cpu_cross_load_w: int | None
    ext_module_loaded: bool
    ac_online: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PowerFanStatus":
        return cls(
            thermal_mode=data.get("thermal_mode"),
            thermal_mode_raw=data.get("thermal_mode_raw"),
            available_modes=list(data.get("available_modes", [])),
            cpu_temp_c=data.get("cpu_temp_c"),
            fans=[FanChannelStatus.from_dict(f) for f in data.get("fans", [])],
            fan_full_speed=data.get("fan_full_speed"),
            cpu_limits={
                k: PowerLimitAttr.from_dict(v)
                for k, v in (data.get("cpu_limits") or {}).items()
            },
            cpu_temp_limit_c=data.get("cpu_temp_limit_c"),
            apu_sppt_limit_w=data.get("apu_sppt_limit_w"),
            cpu_cross_load_w=data.get("cpu_cross_load_w"),
            ext_module_loaded=bool(data.get("ext_module_loaded", False)),
            ac_online=bool(data.get("ac_online", True)),
        )


class PowerFanController:
    def _profile_dir(self) -> Path | None:
        return find_platform_profile("lenovo-wmi-gamezone")

    def _profile_file(self) -> Path | None:
        d = self._profile_dir()
        if d is None:
            return None
        p = d / "profile"
        if p.exists():
            return p
        legacy = d / "platform_profile"
        return legacy if legacy.exists() else None

    def _choices_file(self) -> Path | None:
        d = self._profile_dir()
        if d is None:
            return None
        p = d / "choices"
        if p.exists():
            return p
        legacy = d / "platform_profile_choices"
        return legacy if legacy.exists() else None

    def _get_thermal_mode_with_ac(self, ac_online: bool) -> tuple[str | None, str | None, list[str]]:
        raw = read_text(self._profile_file())
        choices_txt = read_text(self._choices_file()) or ""
        raw_choices = choices_txt.split()
        friendly_choices = [KERNEL_TO_FRIENDLY.get(c, c) for c in raw_choices]
        if not ac_online:
            friendly_choices = [m for m in friendly_choices if m in BATTERY_ALLOWED_MODES]
        friendly = KERNEL_TO_FRIENDLY.get(raw, raw) if raw else None
        return friendly, raw, friendly_choices

    def get_thermal_mode(self) -> tuple[str | None, str | None, list[str]]:
        return self._get_thermal_mode_with_ac(is_ac_online())

    @staticmethod
    def _sync_secondary_profiles(kernel_mode: str) -> None:
        sec_map = {
            "low-power": "low-power",
            "balanced": "balanced",
            "performance": "performance",
            "max-power": "performance",
            "custom": "performance",
        }
        mapped = sec_map.get(kernel_mode)
        if not mapped:
            return
        for d in find_secondary_platform_profiles():
            choices = (read_text(d / "choices") or "").split()
            if not choices or mapped in choices:
                target_file = d / "profile" if (d / "profile").exists() else d / "platform_profile"
                try:
                    write_text(target_file, mapped)
                except Exception:
                    pass

    def set_thermal_mode(self, mode: str) -> str:
        key = mode.strip().lower()
        if key not in MODE_TO_KERNEL:
            raise ValueError(
                f"Unknown thermal mode '{mode}'. Valid: quiet, balanced, performance, extreme, custom"
            )
        target = MODE_TO_KERNEL[key]
        friendly_target = KERNEL_TO_FRIENDLY.get(target, target)
        ac_online = is_ac_online()
        if not ac_online and friendly_target in AC_REQUIRED_MODES:
            raise HardwarePolicyError(
                f"Thermal mode '{friendly_target}' is disabled on battery power. "
                "Only 'quiet' and 'balanced' are available without AC power."
            )

        choices_txt = read_text(self._choices_file()) or ""
        choices = choices_txt.split()
        if choices and target not in choices:
            raise HardwareUnsupportedError(
                f"Mode '{mode}' ({target}) not in available choices: {choices}"
            )

        if target != "custom":
            ext = find_ext_module()
            cur_mode, _, _ = self._get_thermal_mode_with_ac(ac_online)
            fs_path = ext / "fan_full_speed" if ext else None
            if fs_path and fs_path.exists():
                if read_int(fs_path) == 1 or cur_mode == "custom":
                    if ac_online and cur_mode != "custom" and "custom" in choices:
                        write_text(self._profile_file(), "custom")
                    try:
                        write_text(fs_path, "0")
                    except Exception:
                        pass

        write_text(self._profile_file(), target)
        self._sync_secondary_profiles(target)
        return friendly_target

    def get_cpu_temp_c(self) -> float | None:
        k10 = find_hwmon("k10temp")
        if k10:
            v = read_int(k10 / "temp1_input")
            if v is not None:
                return round(v / 1000.0, 1)
        ct = find_hwmon("coretemp")
        if ct:
            v = read_int(ct / "temp1_input")
            if v is not None:
                return round(v / 1000.0, 1)
        tz = find_hwmon("acpitz")
        if tz:
            v = read_int(tz / "temp1_input")
            if v is not None:
                return round(v / 1000.0, 1)
        return None

    def get_fans(
        self,
        *,
        _ext: Path | None = None,
        _cur_mode: str | None = None,
    ) -> list[FanChannelStatus]:
        hw = find_hwmon("lenovo_wmi_other")
        if not hw:
            return []

        ext_target_rpm: int | None = None
        ext = _ext if _ext is not None else find_ext_module()
        if ext and (ext / "fan_table").exists():
            cur_mode = _cur_mode if _cur_mode is not None else self.get_thermal_mode()[0]
            txt = read_text(ext / "fan_table")
            if txt and cur_mode == "custom":
                try:
                    steps = [int(x) for x in txt.split()]
                    if len(steps) == 10:
                        if len(set(steps)) == 1:
                            ext_target_rpm = step_to_rpm(steps[0])
                        elif steps != list(range(1, 11)):
                            ext_target_rpm = step_to_rpm(max(steps))
                except ValueError:
                    pass

        labels = {1: "CPU Fan", 2: "GPU Fan", 3: "System Fan"}
        fans: list[FanChannelStatus] = []
        for idx in (1, 2, 3):
            inp = hw / f"fan{idx}_input"
            if not inp.exists():
                continue
            tgt = read_int(hw / f"fan{idx}_target")
            if (tgt is None or tgt == 0) and ext_target_rpm is not None:
                tgt = ext_target_rpm
            fans.append(
                FanChannelStatus(
                    index=idx,
                    label=labels.get(idx, f"Fan {idx}"),
                    rpm=read_int(inp),
                    target_rpm=tgt,
                    min_rpm=read_int(hw / f"fan{idx}_min"),
                    max_rpm=read_int(hw / f"fan{idx}_max"),
                )
            )
        return fans

    def set_fan_target(self, fan_index: int, rpm: int, ensure_custom: bool = True) -> None:
        if rpm == 0:
            self.set_fans_auto()
            return

        _require_ac("Manual fan speed control")

        hw = find_hwmon("lenovo_wmi_other")
        ext = find_ext_module()
        has_fan_table = ext is not None and (ext / "fan_table").exists()
        if not hw and not has_fan_table:
            raise HardwareUnsupportedError("No fan control interface found")

        min_rpm = (read_int(hw / f"fan{fan_index}_min") if hw else None) or 1800
        max_rpm = (read_int(hw / f"fan{fan_index}_max") if hw else None) or 5400
        rpm = max(min_rpm, min(max_rpm, int(rpm)))
        div = (read_int(hw / f"fan{fan_index}_div") if hw else None) or 100
        if div > 1:
            rpm = int(round(rpm / div) * div)
            rpm = max(min_rpm, min(max_rpm, rpm))

        if ensure_custom:
            cur_mode, _, choices = self.get_thermal_mode()
            if cur_mode != "custom" and "custom" in choices:
                self.set_thermal_mode("custom")

        if has_fan_table:
            step = rpm_to_step(rpm)
            write_text(ext / "fan_table", str(step))

        if hw and (hw / f"fan{fan_index}_target").exists():
            if has_fan_table:
                try:
                    write_text(hw / f"fan{fan_index}_target", str(rpm))
                except Exception:
                    pass
            else:
                write_text(hw / f"fan{fan_index}_target", str(rpm))

    def set_fan_table_steps(self, steps: list[int], ensure_custom: bool = True) -> list[int]:
        _require_ac("Custom fan table")
        ext = find_ext_module()
        if not ext or not (ext / "fan_table").exists():
            raise HardwareUnsupportedError(
                "legion_wmi_ext fan_table not loaded. Run scripts/install-system.sh first."
            )
        if len(steps) != 10:
            raise ValueError("Fan table requires exactly 10 step indices (1..10).")
        clamped = [max(1, min(10, int(s))) for s in steps]
        if ensure_custom:
            cur_mode, _, choices = self.get_thermal_mode()
            if cur_mode != "custom" and "custom" in choices:
                self.set_thermal_mode("custom")
        write_text(ext / "fan_table", " ".join(str(s) for s in clamped))
        return clamped

    def set_fans_auto(self) -> None:
        hw = find_hwmon("lenovo_wmi_other")
        ext = find_ext_module()
        ac_on = is_ac_online()
        cur_mode, raw_mode, _ = self._get_thermal_mode_with_ac(ac_on)
        raw_choices = (read_text(self._choices_file()) or "").split()
        if ext:
            if ac_on and cur_mode != "custom" and "custom" in raw_choices:
                write_text(self._profile_file(), "custom")
            if (ext / "fan_full_speed").exists():
                try:
                    write_text(ext / "fan_full_speed", "0")
                except Exception:
                    pass
            if (ext / "fan_table").exists():
                try:
                    write_text(ext / "fan_table", "auto")
                except Exception:
                    pass
            if ac_on and cur_mode != "custom" and raw_mode and raw_mode != "custom":
                try:
                    write_text(self._profile_file(), raw_mode)
                except Exception:
                    pass
        if hw:
            for idx in (1, 2, 3):
                p = hw / f"fan{idx}_target"
                if p.exists():
                    try:
                        write_text(p, "0")
                    except Exception:
                        pass

    def get_fan_full_speed(self, *, _ext: Path | None = None) -> bool | None:
        ext = _ext if _ext is not None else find_ext_module()
        if not ext:
            return None
        v = read_int(ext / "fan_full_speed")
        return None if v is None else bool(v)

    def set_fan_full_speed(self, enabled: bool) -> None:
        if enabled:
            _require_ac("Fan Full Speed")
        ext = find_ext_module()
        if not ext:
            raise HardwareUnsupportedError(
                "legion_wmi_ext kernel module not loaded. Run scripts/install-system.sh to unlock Fan Full Speed."
            )
        ac_on = is_ac_online()
        cur_mode, raw_mode, _ = self._get_thermal_mode_with_ac(ac_on)
        raw_choices = (read_text(self._choices_file()) or "").split()
        if enabled:
            if cur_mode != "custom" and "custom" in raw_choices:
                write_text(self._profile_file(), "custom")
            write_text(ext / "fan_full_speed", "1")
        else:
            if ac_on and cur_mode != "custom" and "custom" in raw_choices:
                write_text(self._profile_file(), "custom")
            write_text(ext / "fan_full_speed", "0")
            if ac_on and cur_mode != "custom" and raw_mode and raw_mode != "custom":
                write_text(self._profile_file(), raw_mode)

    def get_cpu_limits(self) -> dict[str, PowerLimitAttr]:
        attrs_dir = find_lenovo_fw_attrs()
        if not attrs_dir:
            return {}
        out: dict[str, PowerLimitAttr] = {}
        for attr_name in ("ppt_pl1_spl", "ppt_pl2_sppt", "ppt_pl3_fppt"):
            d = attrs_dir / attr_name
            if not d.exists():
                continue
            out[attr_name] = PowerLimitAttr(
                name=attr_name,
                display_name=read_text(d / "display_name") or attr_name,
                current_w=read_int(d / "current_value"),
                default_w=read_int(d / "default_value"),
                min_w=read_int(d / "min_value"),
                max_w=read_int(d / "max_value"),
                step_w=read_int(d / "scalar_increment"),
            )
        return out

    def set_cpu_power_limit(self, attr_name: str, watts: int, ensure_custom: bool = True) -> int:
        _require_ac("CPU power tuning")
        alias_map = {
            "pl1": "ppt_pl1_spl",
            "spl": "ppt_pl1_spl",
            "ppt_pl1_spl": "ppt_pl1_spl",
            "pl2": "ppt_pl2_sppt",
            "sppt": "ppt_pl2_sppt",
            "ppt_pl2_sppt": "ppt_pl2_sppt",
            "pl3": "ppt_pl3_fppt",
            "fppt": "ppt_pl3_fppt",
            "ppt_pl3_fppt": "ppt_pl3_fppt",
        }
        key = alias_map.get(attr_name.lower())
        if not key:
            raise ValueError(f"Unknown CPU power limit '{attr_name}'. Use pl1, pl2, or pl3.")
        attrs_dir = find_lenovo_fw_attrs()
        if not attrs_dir or not (attrs_dir / key).exists():
            raise HardwareUnsupportedError(f"Firmware attribute '{key}' not available")

        d = attrs_dir / key
        mn = read_int(d / "min_value")
        mx = read_int(d / "max_value")
        if mn is not None and watts < mn:
            raise ValueError(f"{key} value {watts}W below hardware minimum {mn}W")
        if mx is not None and watts > mx:
            raise ValueError(f"{key} value {watts}W above hardware maximum {mx}W")

        if ensure_custom:
            cur_mode, _, choices = self.get_thermal_mode()
            if cur_mode != "custom" and "custom" in choices:
                self.set_thermal_mode("custom")

        write_text(d / "current_value", str(watts))
        return watts

    def set_ext_cpu_attr(self, attr_name: str, value: int) -> None:
        _require_ac("Extended CPU tuning")
        ext = find_ext_module()
        if not ext:
            raise HardwareUnsupportedError(
                "legion_wmi_ext kernel module not loaded. Run scripts/install-system.sh first."
            )
        cur_mode, _, choices = self.get_thermal_mode()
        if cur_mode != "custom" and "custom" in choices:
            self.set_thermal_mode("custom")
        write_text(ext / attr_name, str(value))

    def get_status(self) -> PowerFanStatus:
        ac_on = is_ac_online()
        mode, raw_mode, choices = self._get_thermal_mode_with_ac(ac_on)
        ext = find_ext_module()
        return PowerFanStatus(
            thermal_mode=mode,
            thermal_mode_raw=raw_mode,
            available_modes=choices,
            cpu_temp_c=self.get_cpu_temp_c(),
            fans=self.get_fans(_ext=ext, _cur_mode=mode),
            fan_full_speed=self.get_fan_full_speed(_ext=ext),
            cpu_limits=self.get_cpu_limits(),
            cpu_temp_limit_c=read_int(ext / "cpu_temp_limit") if ext else None,
            apu_sppt_limit_w=read_int(ext / "apu_sppt_limit") if ext else None,
            cpu_cross_load_w=read_int(ext / "cpu_cross_load") if ext else None,
            ext_module_loaded=ext is not None,
            ac_online=ac_on,
        )
