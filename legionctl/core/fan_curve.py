"""Piecewise-linear temperature-to-RPM fan curve engine with anchor-based hysteresis."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from legionctl.config import FanCurveConfig, FanCurvePoint
from legionctl.core.sysfs import find_ext_module, write_text

if TYPE_CHECKING:
    from legionctl.core.power_fan import PowerFanController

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


class FanCurveEngine:
    """Piecewise-linear temperature-to-RPM fan curve evaluator with anchor hysteresis."""

    def __init__(self, config: FanCurveConfig) -> None:
        self.config = config
        self._anchor_cpu_temp: float | None = None
        self._anchor_gpu_temp: float | None = None
        self._last_cpu_rpm: int | None = None
        self._last_gpu_rpm: int | None = None
        self._last_ec_step: int | None = None

    def reset(self) -> None:
        """Clear accumulated hysteresis anchors and cached EC step."""
        self._anchor_cpu_temp = None
        self._anchor_gpu_temp = None
        self._last_cpu_rpm = None
        self._last_gpu_rpm = None
        self._last_ec_step = None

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
        cpu_rpm, self._anchor_cpu_temp = self._eval_channel(
            cpu_temp, self.config.cpu_points, self._anchor_cpu_temp, self._last_cpu_rpm, hyst
        )
        if cpu_rpm is not None:
            self._last_cpu_rpm = cpu_rpm

        gpu_rpm, self._anchor_gpu_temp = self._eval_channel(
            gpu_temp, self.config.gpu_points, self._anchor_gpu_temp, self._last_gpu_rpm, hyst
        )
        if gpu_rpm is not None:
            self._last_gpu_rpm = gpu_rpm

        return cpu_rpm, gpu_rpm

    def _eval_channel(
        self,
        temp: float | None,
        points: list[FanCurvePoint],
        anchor_temp: float | None,
        last_rpm: int | None,
        hyst: int,
    ) -> tuple[int | None, float | None]:
        if temp is None or not points:
            return None, anchor_temp
        desired = self.interpolate(points, temp)
        # Snap to 100 RPM increments
        desired = int(round(desired / 100.0) * 100)

        if last_rpm is None or anchor_temp is None:
            return desired, temp
        if desired > last_rpm:
            # Ramp UP immediately and move the thermal anchor up
            return desired, temp
        if desired == last_rpm:
            # Raise anchor if temperature drifts slightly higher at the same RPM target
            return desired, max(anchor_temp, temp)
        # Hold previous RPM until temperature cools by at least `hyst` below anchor
        if (anchor_temp - temp) < hyst:
            return last_rpm, anchor_temp
        return desired, temp

    def step(
        self, pf: "PowerFanController", cpu_temp: float | None, gpu_temp: float | None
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
