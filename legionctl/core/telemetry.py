"""Unified telemetry snapshot aggregator (JSON-ready for CLI, TUI, and future GUI)."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from legionctl.config import FanCurveConfig, GpuOcConfig, LegionConfig, load_config
from legionctl.core.display import DisplayController, DisplayStatus
from legionctl.core.gpu import GpuController, GpuStatus
from legionctl.core.power_fan import PowerFanController, PowerFanStatus
from legionctl.core.sysfs import read_text
from legionctl.core.system_ctrl import SystemController, SystemStatus


@lru_cache(maxsize=1)
def _static_host_info() -> tuple[str | None, str]:
    return read_text(Path("/sys/class/dmi/id/bios_version")), os.uname().release


@dataclass
class SystemSnapshot:
    bios_version: str | None
    kernel_release: str
    power_fan: PowerFanStatus
    gpu: GpuStatus
    displays: list[DisplayStatus]
    system: SystemStatus
    fan_curve: FanCurveConfig
    gpu_oc_saved: GpuOcConfig
    daemon_running: bool = False
    last_curve_targets: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SystemSnapshot":
        cfg = LegionConfig.from_dict(
            {
                "fan_curve": data.get("fan_curve", {}),
                "gpu_oc": data.get("gpu_oc_saved", {}),
            }
        )
        daemon_info = data.get("daemon") or {}
        return cls(
            bios_version=data.get("bios_version"),
            kernel_release=str(data.get("kernel_release") or os.uname().release),
            power_fan=PowerFanStatus.from_dict(data.get("power_fan") or {}),
            gpu=GpuStatus.from_dict(data.get("gpu") or {}),
            displays=[DisplayStatus.from_dict(d) for d in (data.get("displays") or [])],
            system=SystemStatus.from_dict(data.get("system") or {}),
            fan_curve=cfg.fan_curve,
            gpu_oc_saved=cfg.gpu_oc,
            daemon_running=bool(daemon_info.get("running", data.get("daemon_running", False))),
            last_curve_targets=dict(
                daemon_info.get("last_curve_targets", data.get("last_curve_targets", {}))
            ),
        )


def collect_snapshot(include_display: bool = True) -> SystemSnapshot:
    cfg = load_config()
    pf = PowerFanController().get_status()
    gpu = GpuController().get_status()
    displays = DisplayController().get_displays() if include_display else []
    sys_st = SystemController().get_status()
    bios_version, kernel_release = _static_host_info()
    return SystemSnapshot(
        bios_version=bios_version,
        kernel_release=kernel_release,
        power_fan=pf,
        gpu=gpu,
        displays=displays,
        system=sys_st,
        fan_curve=cfg.fan_curve,
        gpu_oc_saved=cfg.gpu_oc,
    )
