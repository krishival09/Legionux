"""Unified telemetry snapshot aggregator (JSON-ready for CLI, TUI, and future GUI)."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from typing import Any

from legionctl.config import FanCurveConfig, GpuOcConfig, load_config
from legionctl.core.display import DisplayController, DisplayStatus
from legionctl.core.gpu import GpuController, GpuStatus
from legionctl.core.power_fan import PowerFanController, PowerFanStatus
from legionctl.core.sysfs import read_text
from legionctl.core.system_ctrl import SystemController, SystemStatus
from pathlib import Path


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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def collect_snapshot(include_display: bool = True) -> SystemSnapshot:
    cfg = load_config()
    pf = PowerFanController().get_status()
    gpu = GpuController().get_status()
    displays = DisplayController().get_displays() if include_display else []
    sys_st = SystemController().get_status()
    return SystemSnapshot(
        bios_version=read_text(Path("/sys/class/dmi/id/bios_version")),
        kernel_release=os.uname().release,
        power_fan=pf,
        gpu=gpu,
        displays=displays,
        system=sys_st,
        fan_curve=cfg.fan_curve,
        gpu_oc_saved=cfg.gpu_oc,
    )
