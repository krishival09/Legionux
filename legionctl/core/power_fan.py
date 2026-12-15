"""Thermal modes, CPU power/temp limits, fan speed control, and custom fan curves."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from legionctl.config import FanCurveConfig, FanCurvePoint
from legionctl.core.sysfs import (
    HardwareUnsupportedError,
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

# Exact 10 hardware speed steps (RPM) extracted from Legion Space SEThermalModePlugin.log.logdat
LEGION_FAN_STEP_RPMS = [1800, 2000, 2100, 2300, 2500, 3000, 3500, 4000, 4900, 5400]


def rpm_to_step(rpm: int) -> int:
    """Map target RPM to 1-based Legion EC hardware step (1..10)."""
    best_idx = min(
        range(len(LEGION_FAN_STEP_RPMS)),
        key=lambda i: (abs(LEGION_FAN_STEP_RPMS[i] - rpm), i),
    )
    return best_idx + 1


def step_to_rpm(step: int) -> int:
    """Map 1-based Legion EC hardware step (1..10) to nominal RPM."""
    idx = max(0, min(len(LEGION_FAN_STEP_RPMS) - 1, int(step) - 1))
    return LEGION_FAN_STEP_RPMS[idx]


@dataclass
class PowerLimitAttr:
    name: str
    display_name: str
    current_w: int | None
    default_w: int | None
    min_w: int | None
    max_w: int | None
    step_w: int | None


@dataclass
class FanChannelStatus:
    index: int
    label: str
    rpm: int | None
    target_rpm: int | None
    min_rpm: int | None
    max_rpm: int | None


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

    def get_thermal_mode(self) -> tuple[str | None, str | None, list[str]]:
        raw = read_text(self._profile_file())
        choices_txt = read_text(self._choices_file()) or ""
        raw_choices = choices_txt.split()
        friendly_choices = [KERNEL_TO_FRIENDLY.get(c, c) for c in raw_choices]
        if not is_ac_online():
            friendly_choices = [m for m in friendly_choices if m in BATTERY_ALLOWED_MODES]
        friendly = KERNEL_TO_FRIENDLY.get(raw, raw) if raw else None
        return friendly, raw, friendly_choices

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
                try:
                    write_text(d / "profile", mapped)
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
        if not is_ac_online() and friendly_target in AC_REQUIRED_MODES:
            raise HardwareUnsupportedError(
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
            cur_mode, _, _ = self.get_thermal_mode()
            fs_path = ext / "fan_full_speed" if ext else None
            if fs_path and fs_path.exists():
                if read_int(fs_path) == 1 or cur_mode == "custom":
                    if is_ac_online() and cur_mode != "custom" and "custom" in choices:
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

    def get_fans(self) -> list[FanChannelStatus]:
        hw = find_hwmon("lenovo_wmi_other")
        if not hw:
            return []

        ext_target_rpm: int | None = None
        ext = find_ext_module()
        if ext and (ext / "fan_table").exists():
            cur_mode, _, _ = self.get_thermal_mode()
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

        if not is_ac_online():
            raise HardwareUnsupportedError(
                "Custom fan speed and CPU power tuning require AC power (Custom mode is disabled on battery)."
            )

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
        if not is_ac_online():
            raise HardwareUnsupportedError(
                "Custom fan speed and CPU power tuning require AC power (Custom mode is disabled on battery)."
            )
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
        cur_mode, raw_mode, _ = self.get_thermal_mode()
        raw_choices = (read_text(self._choices_file()) or "").split()
        ac_on = is_ac_online()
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

    def get_fan_full_speed(self) -> bool | None:
        ext = find_ext_module()
        if not ext:
            return None
        v = read_int(ext / "fan_full_speed")
        return None if v is None else bool(v)

    def set_fan_full_speed(self, enabled: bool) -> None:
        if enabled and not is_ac_online():
            raise HardwareUnsupportedError(
                "Custom fan speed and CPU power tuning require AC power (Custom mode is disabled on battery)."
            )
        ext = find_ext_module()
        if not ext:
            raise HardwareUnsupportedError(
                "legion_wmi_ext kernel module not loaded. Run scripts/install-system.sh to unlock Fan Full Speed."
            )
        cur_mode, raw_mode, _ = self.get_thermal_mode()
        raw_choices = (read_text(self._choices_file()) or "").split()
        ac_on = is_ac_online()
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
        if not is_ac_online():
            raise HardwareUnsupportedError(
                "Custom fan speed and CPU power tuning require AC power (Custom mode is disabled on battery)."
            )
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
        if not is_ac_online():
            raise HardwareUnsupportedError(
                "Custom fan speed and CPU power tuning require AC power (Custom mode is disabled on battery)."
            )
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
        mode, raw_mode, choices = self.get_thermal_mode()
        ext = find_ext_module()
        return PowerFanStatus(
            thermal_mode=mode,
            thermal_mode_raw=raw_mode,
            available_modes=choices,
            cpu_temp_c=self.get_cpu_temp_c(),
            fans=self.get_fans(),
            fan_full_speed=self.get_fan_full_speed(),
            cpu_limits=self.get_cpu_limits(),
            cpu_temp_limit_c=read_int(ext / "cpu_temp_limit") if ext else None,
            apu_sppt_limit_w=read_int(ext / "apu_sppt_limit") if ext else None,
            cpu_cross_load_w=read_int(ext / "cpu_cross_load") if ext else None,
            ext_module_loaded=ext is not None,
            ac_online=is_ac_online(),
        )


class FanCurveEngine:
    """Piecewise-linear temperature-to-RPM fan curve evaluator with hysteresis."""

    def __init__(self, config: FanCurveConfig) -> None:
        self.config = config
        self._last_cpu_temp: float | None = None
        self._last_gpu_temp: float | None = None
        self._last_cpu_rpm: int | None = None
        self._last_gpu_rpm: int | None = None
        self._last_ec_step: int | None = None

    @staticmethod
    def interpolate(points: list[FanCurvePoint], temp_c: float) -> int:
        if not points:
            return 0
        pts = sorted(points, key=lambda p: p.temp_c)
        if temp_c <= pts[0].temp_c:
            return pts[0].rpm
        if temp_c >= pts[-1].temp_c:
            return pts[-1].rpm
        for i in range(len(pts) - 1):
            p0, p1 = pts[i], pts[i + 1]
            if p0.temp_c <= temp_c <= p1.temp_c:
                span = max(1, p1.temp_c - p0.temp_c)
                ratio = (temp_c - p0.temp_c) / span
                return int(round(p0.rpm + ratio * (p1.rpm - p0.rpm)))
        return pts[-1].rpm

    def compute_targets(
        self, cpu_temp: float | None, gpu_temp: float | None
    ) -> tuple[int | None, int | None]:
        hyst = max(0, self.config.hysteresis_c)
        cpu_rpm = self._eval_channel(
            cpu_temp, self.config.cpu_points, self._last_cpu_temp, self._last_cpu_rpm, hyst
        )
        if cpu_rpm is not None:
            self._last_cpu_rpm = cpu_rpm
            if cpu_temp is not None:
                self._last_cpu_temp = cpu_temp

        gpu_rpm = self._eval_channel(
            gpu_temp, self.config.gpu_points, self._last_gpu_temp, self._last_gpu_rpm, hyst
        )
        if gpu_rpm is not None:
            self._last_gpu_rpm = gpu_rpm
            if gpu_temp is not None:
                self._last_gpu_temp = gpu_temp

        return cpu_rpm, gpu_rpm

    def _eval_channel(
        self,
        temp: float | None,
        points: list[FanCurvePoint],
        last_temp: float | None,
        last_rpm: int | None,
        hyst: int,
    ) -> int | None:
        if temp is None or not points:
            return None
        desired = self.interpolate(points, temp)
        # Snap to 100 RPM increments
        desired = int(round(desired / 100.0) * 100)
        if last_rpm is not None and last_temp is not None:
            # Allow ramping UP immediately; apply hysteresis when ramping DOWN
            if desired < last_rpm and (last_temp - temp) < hyst:
                return last_rpm
        return desired

    def step(
        self, pf: PowerFanController, cpu_temp: float | None, gpu_temp: float | None
    ) -> dict[str, Any]:
        cpu_rpm, gpu_rpm = self.compute_targets(cpu_temp, gpu_temp)
        target_rpm = max(cpu_rpm or 0, gpu_rpm or 0)
        ext = find_ext_module()
        if target_rpm > 0:
            if ext and (ext / "fan_table").exists():
                step = rpm_to_step(target_rpm)
                if step != self._last_ec_step:
                    cur_mode, _, choices = pf.get_thermal_mode()
                    if cur_mode != "custom" and "custom" in choices:
                        pf.set_thermal_mode("custom")
                    write_text(ext / "fan_table", str(step))
                    self._last_ec_step = step
            else:
                if cpu_rpm is not None:
                    pf.set_fan_target(1, cpu_rpm, ensure_custom=True)
                if gpu_rpm is not None:
                    pf.set_fan_target(2, gpu_rpm, ensure_custom=True)
        return {
            "cpu_target_rpm": cpu_rpm,
            "gpu_target_rpm": gpu_rpm,
            "ec_step": self._last_ec_step,
        }
