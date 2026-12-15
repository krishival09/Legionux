"""Transparent client API for CLI, TUI, and future GUI frontends.

Routes privileged hardware writes through legionctld Unix socket when running,
and runs GNOME Wayland Display/HDR calls directly in the active user session.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

from legionctl.config import DEFAULT_SOCKET_PATH, FanCurvePoint, load_config, save_config
from legionctl.core.display import DisplayController, DisplayStatus
from legionctl.core.gpu import GpuController
from legionctl.core.power_fan import PowerFanController
from legionctl.core.sysfs import HardwarePermissionError, HardwareUnsupportedError
from legionctl.core.system_ctrl import SystemController
from legionctl.core.telemetry import SystemSnapshot, collect_snapshot


class LegionClient:
    def __init__(self, socket_path: str = DEFAULT_SOCKET_PATH) -> None:
        self.socket_path = Path(socket_path)
        self.pf = PowerFanController()
        self.gpu = GpuController()
        self.disp = DisplayController()
        self.sys = SystemController()

    def daemon_available(self) -> bool:
        if not self.socket_path.exists():
            return False
        try:
            self._rpc("ping", {})
            return True
        except Exception:
            return False

    def _rpc(self, method: str, params: dict[str, Any]) -> Any:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5.0)
        try:
            s.connect(str(self.socket_path))
            payload = (json.dumps({"method": method, "params": params}) + "\n").encode("utf-8")
            s.sendall(payload)
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(8192)
                if not chunk:
                    break
                buf += chunk
        finally:
            s.close()
        if not buf:
            raise RuntimeError("Empty response from legionctld")
        resp = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        if not resp.get("ok"):
            err_type = resp.get("error_type", "")
            msg = resp.get("error", "Unknown daemon error")
            if err_type == "HardwarePermissionError":
                raise HardwarePermissionError(msg)
            if err_type == "HardwareUnsupportedError":
                raise HardwareUnsupportedError(msg)
            if err_type == "ValueError":
                raise ValueError(msg)
            raise RuntimeError(msg)
        return resp.get("result")

    def _call_priv(self, method: str, params: dict[str, Any], direct_fn) -> Any:
        if self.socket_path.exists():
            try:
                return self._rpc(method, params)
            except (OSError, ConnectionError):
                pass
        return direct_fn()

    # --- Telemetry ---
    def get_snapshot(self) -> SystemSnapshot:
        return collect_snapshot(include_display=True)

    # --- Thermal & Fan ---
    def set_thermal_mode(self, mode: str) -> str:
        res = self._call_priv(
            "set_thermal_mode",
            {"mode": mode},
            lambda: {"mode": self.pf.set_thermal_mode(mode)},
        )
        return str(res["mode"])

    def set_fan_target(self, fan_index: int, rpm: int) -> None:
        self._call_priv(
            "set_fan_target",
            {"fan_index": fan_index, "rpm": rpm},
            lambda: self.pf.set_fan_target(fan_index, rpm, ensure_custom=True),
        )

    def set_fans_auto(self) -> None:
        self._call_priv("set_fans_auto", {}, lambda: self.pf.set_fans_auto())

    def set_fan_full_speed(self, enabled: bool) -> None:
        self._call_priv(
            "set_fan_full_speed",
            {"enabled": enabled},
            lambda: self.pf.set_fan_full_speed(enabled),
        )

    def update_fan_curve(
        self,
        enabled: bool | None = None,
        cpu_points: list[dict[str, int]] | None = None,
        gpu_points: list[dict[str, int]] | None = None,
        hysteresis_c: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if enabled is not None:
            params["enabled"] = enabled
        if cpu_points is not None:
            params["cpu_points"] = cpu_points
        if gpu_points is not None:
            params["gpu_points"] = gpu_points
        if hysteresis_c is not None:
            params["hysteresis_c"] = hysteresis_c

        def _direct() -> dict[str, Any]:
            cfg = load_config()
            if enabled is not None:
                cfg.fan_curve.enabled = enabled
            if hysteresis_c is not None:
                cfg.fan_curve.hysteresis_c = hysteresis_c
            if cpu_points is not None:
                cfg.fan_curve.cpu_points = sorted(
                    [FanCurvePoint(p["temp_c"], p["rpm"]) for p in cpu_points],
                    key=lambda x: x.temp_c,
                )
            if gpu_points is not None:
                cfg.fan_curve.gpu_points = sorted(
                    [FanCurvePoint(p["temp_c"], p["rpm"]) for p in gpu_points],
                    key=lambda x: x.temp_c,
                )
            save_config(cfg)
            return cfg.to_dict()["fan_curve"]

        return self._call_priv("set_fan_curve", params, _direct)

    def set_cpu_pl(self, attr: str, watts: int) -> int:
        res = self._call_priv(
            "set_cpu_pl",
            {"attr": attr, "watts": watts},
            lambda: {"watts": self.pf.set_cpu_power_limit(attr, watts)},
        )
        return int(res["watts"])

    def set_cpu_ext(self, attr: str, value: int) -> None:
        self._call_priv(
            "set_cpu_ext",
            {"attr": attr, "value": value},
            lambda: self.pf.set_ext_cpu_attr(attr, value),
        )

    # --- GPU ---
    def set_gpu_power(self, watts: int) -> int:
        res = self._call_priv(
            "set_gpu_power",
            {"watts": watts},
            lambda: {"watts": self.gpu.set_power_limit(watts)},
        )
        return int(res["watts"])

    def set_gpu_oc(self, core_mhz: int | None = None, mem_mhz: int | None = None) -> dict[str, Any]:
        return self._call_priv(
            "set_gpu_oc",
            {"core_mhz": core_mhz, "mem_mhz": mem_mhz},
            lambda: dict(zip(("core_mhz", "mem_mhz"), self.gpu.set_overclock(core_mhz, mem_mhz))),
        )

    def reset_gpu_oc(self) -> None:
        self._call_priv("reset_gpu_oc", {}, lambda: self.gpu.reset_overclock())

    def set_gpu_mode(self, mode: str) -> str:
        res = self._call_priv(
            "set_gpu_mode",
            {"mode": mode},
            lambda: {"mode": self.gpu.set_working_mode(mode)},
        )
        return str(res["mode"])

    def set_gpu_wmi(self, name: str, value: int) -> None:
        self._call_priv(
            "set_gpu_wmi",
            {"name": name, "value": value},
            lambda: self.gpu.set_wmi_limit(name, value),
        )

    # --- Display & HDR (Wayland session calls run directly without root!) ---
    def set_hdr(self, enabled: bool, connector: str | None = None) -> DisplayStatus:
        return self.disp.set_hdr(enabled, connector=connector)

    def toggle_hdr(self, connector: str | None = None) -> DisplayStatus:
        return self.disp.toggle_hdr(connector=connector)

    def set_refresh_rate(self, hz: float, connector: str | None = None) -> DisplayStatus:
        return self.disp.set_refresh_rate(hz, connector=connector)

    def set_vrr(self, enabled: bool, connector: str | None = None) -> DisplayStatus:
        return self.disp.set_vrr(enabled, connector=connector)

    def set_overdrive(self, enabled: bool) -> None:
        self._call_priv(
            "set_overdrive",
            {"enabled": enabled},
            lambda: self.disp.set_overdrive(enabled),
        )

    # --- Battery & System ---
    def set_battery_mode(self, mode: str) -> str:
        res = self._call_priv(
            "set_battery_mode",
            {"mode": mode},
            lambda: {"mode": self.sys.set_battery_mode(mode)},
        )
        return str(res["mode"])

    def set_vpc_toggle(self, attr: str, enabled: bool) -> None:
        self._call_priv(
            "set_vpc_toggle",
            {"attr": attr, "enabled": enabled},
            lambda: self.sys.set_vpc_toggle(attr, enabled),
        )

    def set_ext_toggle(self, attr: str, enabled: bool) -> None:
        self._call_priv(
            "set_ext_toggle",
            {"attr": attr, "enabled": enabled},
            lambda: self.sys.set_ext_toggle(attr, enabled),
        )

    def set_kbd_backlight(self, level: int) -> int:
        res = self._call_priv(
            "set_kbd_backlight",
            {"level": level},
            lambda: {"level": self.sys.set_kbd_backlight(level)},
        )
        return int(res["level"])
