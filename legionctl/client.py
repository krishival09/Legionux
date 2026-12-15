"""Transparent client API for CLI, TUI, and future GUI frontends.

Routes privileged hardware writes and unified telemetry queries through the
legionctld Unix socket when available, and runs GNOME Wayland Display/HDR calls
directly in the active user session.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

from legionctl.config import DEFAULT_SOCKET_PATH, load_config, save_config
from legionctl.core.display import DisplayController, DisplayStatus
from legionctl.core.gpu import GpuController
from legionctl.core.power_fan import PowerFanController, PowerFanStatus, PowerLimitAttr
from legionctl.core.sysfs import is_ac_online
from legionctl.core.system_ctrl import SystemController
from legionctl.core.telemetry import SystemSnapshot, collect_snapshot
from legionctl.errors import (
    DaemonConnectionError,
    HardwarePermissionError,
    HardwarePolicyError,
    HardwareUnsupportedError,
)


class LegionClient:
    def __init__(self, socket_path: str = DEFAULT_SOCKET_PATH) -> None:
        self.socket_path = Path(socket_path)
        self._pf: PowerFanController | None = None
        self._gpu: GpuController | None = None
        self._disp: DisplayController | None = None
        self._sys: SystemController | None = None

    @property
    def pf(self) -> PowerFanController:
        if self._pf is None:
            self._pf = PowerFanController()
        return self._pf

    @property
    def gpu(self) -> GpuController:
        if self._gpu is None:
            self._gpu = GpuController()
        return self._gpu

    @property
    def disp(self) -> DisplayController:
        if self._disp is None:
            self._disp = DisplayController()
        return self._disp

    @property
    def sys(self) -> SystemController:
        if self._sys is None:
            self._sys = SystemController()
        return self._sys

    def daemon_available(self) -> bool:
        if not self.socket_path.exists():
            return False
        try:
            self._rpc("ping", {})
            return True
        except Exception:
            return False

    def _rpc(self, method: str, params: dict[str, Any]) -> Any:
        try:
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
                raise DaemonConnectionError("Empty response from legionctld")
            resp = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        except DaemonConnectionError:
            raise
        except (OSError, ValueError) as exc:
            raise DaemonConnectionError(str(exc)) from exc

        if not resp.get("ok"):
            err_type = resp.get("error_type", "")
            msg = resp.get("error", "Unknown daemon error")
            if err_type == "HardwarePolicyError":
                raise HardwarePolicyError(msg)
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
            except DaemonConnectionError:
                pass
            except ValueError as exc:
                if not str(exc).startswith("Unknown RPC method:"):
                    raise
        return direct_fn()

    # --- Telemetry & Read Facades ---
    def get_snapshot(self, include_display: bool = True) -> SystemSnapshot:
        if self.socket_path.exists():
            try:
                raw = self._rpc("get_status", {})
                snap = SystemSnapshot.from_dict(raw)
                if include_display:
                    snap.displays = self.disp.get_displays()
                    daemon_od = (raw.get("daemon") or {}).get("overdrive")
                    if daemon_od is not None:
                        for d in snap.displays:
                            if d.is_builtin and d.overdrive is None:
                                d.overdrive = bool(daemon_od)
                return snap
            except DaemonConnectionError:
                pass
        return collect_snapshot(include_display=include_display)

    def get_thermal_mode(self) -> tuple[str | None, str | None, list[str]]:
        return self.pf.get_thermal_mode()

    def get_fan_status(self) -> PowerFanStatus:
        return self.pf.get_status()

    def get_cpu_limits(self) -> dict[str, PowerLimitAttr]:
        return self.pf.get_cpu_limits()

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

    def set_fan_table(self, steps: list[int] | None, auto: bool = False) -> list[int] | None:
        if auto:
            self._call_priv("set_fan_table", {"auto": True}, lambda: self.pf.set_fans_auto())
            return None
        assert steps is not None
        res = self._call_priv(
            "set_fan_table",
            {"steps": [int(s) for s in steps]},
            lambda: {"steps": self.pf.set_fan_table_steps(steps, ensure_custom=True)},
        )
        return list(res.get("steps", steps))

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
            if enabled is True and not is_ac_online():
                raise HardwarePolicyError(
                    "Custom fan curve requires AC power (Custom mode is disabled on battery)."
                )
            cfg = load_config()
            cfg.fan_curve.apply_patch(
                enabled=enabled,
                hysteresis_c=hysteresis_c,
                cpu_points=cpu_points,
                gpu_points=gpu_points,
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
