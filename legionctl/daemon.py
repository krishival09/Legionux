"""Privileged Unix-socket JSON-RPC daemon (legionctld) + live custom fan curve loop."""

from __future__ import annotations

import grp
import json
import os
import signal
import socket
import stat
import threading
from pathlib import Path
from typing import Any

from legionctl.config import (
    DEFAULT_SOCKET_PATH,
    LegionConfig,
    load_config,
    save_config,
)
from legionctl.core.display import DisplayController
from legionctl.core.fan_curve import FanCurveEngine
from legionctl.core.gpu import GpuController
from legionctl.core.power_fan import (
    BATTERY_ALLOWED_MODES,
    PowerFanController,
)
from legionctl.core.sysfs import is_ac_online
from legionctl.core.system_ctrl import SystemController
from legionctl.core.telemetry import collect_snapshot
from legionctl.errors import HardwarePolicyError
from legionctl.installer import project_root, source_fingerprint


class LegionDaemon:
    def __init__(
        self,
        socket_path: str = DEFAULT_SOCKET_PATH,
        socket_group: str | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.socket_group = socket_group
        self.pf = PowerFanController()
        self.gpu = GpuController()
        self.disp = DisplayController()
        self.sys = SystemController()

        self.cfg: LegionConfig = load_config()
        self.curve_engine = FanCurveEngine(self.cfg.fan_curve)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._last_curve_targets: dict[str, Any] = {}
        self._user_full_speed = False
        self._last_ac_online: bool | None = None
        self.fingerprint = source_fingerprint(project_root())

    def apply_boot_settings(self) -> None:
        with self._lock:
            ac_now = is_ac_online()
            if not ac_now:
                try:
                    cur_mode, _, _ = self.pf.get_thermal_mode()
                    if cur_mode not in BATTERY_ALLOWED_MODES:
                        self.pf.set_thermal_mode("balanced")
                except Exception as exc:
                    print(f"[legionctld] boot battery fallback warning: {exc}", flush=True)

            if self.cfg.apply_on_boot and self.cfg.boot_thermal_mode:
                try:
                    self.pf.set_thermal_mode(self.cfg.boot_thermal_mode)
                except Exception as exc:
                    print(f"[legionctld] boot thermal mode warning: {exc}", flush=True)

            if self.cfg.gpu_oc.enabled:
                if not ac_now:
                    print("[legionctld] skipping GPU OC boot settings on battery power.", flush=True)
                else:
                    try:
                        if self.cfg.gpu_oc.power_limit_w is not None:
                            self.gpu.set_power_limit(self.cfg.gpu_oc.power_limit_w)
                        self.gpu.set_overclock(
                            self.cfg.gpu_oc.core_offset_mhz,
                            self.cfg.gpu_oc.mem_offset_mhz,
                        )
                    except Exception as exc:
                        print(f"[legionctld] boot GPU OC warning: {exc}", flush=True)

    def _fan_curve_loop(self) -> None:
        while not self._stop_event.is_set():
            interval = 2.0
            with self._lock:
                enabled = self.cfg.fan_curve.enabled
                interval = max(0.5, float(self.cfg.fan_curve.poll_interval_s))
                ac_now = is_ac_online()

                if self._last_ac_online is False and ac_now:
                    if not self._user_full_speed:
                        try:
                            self.pf.set_fan_full_speed(False)
                        except Exception as exc:
                            print(f"[legionctld] AC plug-in clear fullspeed warning: {exc}", flush=True)
                elif self._last_ac_online in (True, None) and not ac_now:
                    self._user_full_speed = False
                    try:
                        cur_mode, _, _ = self.pf.get_thermal_mode()
                        if cur_mode not in BATTERY_ALLOWED_MODES:
                            self.pf.set_thermal_mode("balanced")
                    except Exception as exc:
                        print(f"[legionctld] battery fallback warning: {exc}", flush=True)

                self._last_ac_online = ac_now

                if enabled and ac_now:
                    try:
                        cpu_t = self.pf.get_cpu_temp_c()
                        gpu_t = self.gpu.get_temp_c()
                        self._last_curve_targets = self.curve_engine.step(
                            self.pf, cpu_t, float(gpu_t) if gpu_t is not None else None
                        )
                    except Exception as exc:
                        print(f"[legionctld] fan curve step error: {exc}", flush=True)
            self._stop_event.wait(interval)

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        with self._lock:
            if method == "ping":
                return {
                    "pong": True,
                    "pid": os.getpid(),
                    "euid": os.geteuid(),
                    "fingerprint": self.fingerprint,
                    "root": str(project_root()),
                }
            if method == "get_status":
                snap = collect_snapshot(include_display=False).to_dict()
                snap["daemon"] = {
                    "running": True,
                    "fan_curve_enabled": self.cfg.fan_curve.enabled,
                    "last_curve_targets": self._last_curve_targets,
                    "overdrive": self.disp.get_overdrive(),
                }
                return snap
            if method == "set_thermal_mode":
                mode = self.pf.set_thermal_mode(str(params["mode"]))
                self._user_full_speed = False
                if mode != "custom" and self.cfg.fan_curve.enabled:
                    self.cfg.fan_curve.enabled = False
                    save_config(self.cfg)
                return {"mode": mode}
            if method == "set_fan_target":
                if self.cfg.fan_curve.enabled:
                    self.cfg.fan_curve.enabled = False
                    save_config(self.cfg)
                fan_idx = int(params["fan_index"])
                rpm = int(params["rpm"])
                self.pf.set_fan_target(fan_idx, rpm, ensure_custom=True)
                self._user_full_speed = False
                return {"fan_index": fan_idx, "rpm": rpm}
            if method == "set_fan_table":
                if self.cfg.fan_curve.enabled:
                    self.cfg.fan_curve.enabled = False
                    save_config(self.cfg)
                self._user_full_speed = False
                if params.get("auto"):
                    self.pf.set_fans_auto()
                    return {"auto": True}
                steps = [int(s) for s in params["steps"]]
                applied = self.pf.set_fan_table_steps(steps, ensure_custom=True)
                return {"steps": applied}
            if method == "set_fans_auto":
                self.cfg.fan_curve.enabled = False
                save_config(self.cfg)
                self._user_full_speed = False
                self.pf.set_fans_auto()
                return {"auto": True}
            if method == "set_fan_full_speed":
                en = bool(params["enabled"])
                if en and self.cfg.fan_curve.enabled:
                    self.cfg.fan_curve.enabled = False
                    save_config(self.cfg)
                self.pf.set_fan_full_speed(en)
                self._user_full_speed = en
                return {"fan_full_speed": en}
            if method == "set_fan_curve":
                if params.get("enabled") is True and not is_ac_online():
                    raise HardwarePolicyError(
                        "Custom fan curve requires AC power (Custom mode is disabled on battery)."
                    )
                self.cfg.fan_curve.apply_patch(
                    enabled=params.get("enabled"),
                    hysteresis_c=params.get("hysteresis_c"),
                    poll_interval_s=params.get("poll_interval_s"),
                    cpu_points=params.get("cpu_points"),
                    gpu_points=params.get("gpu_points"),
                )
                self.curve_engine.reset()
                save_config(self.cfg)
                if not self.cfg.fan_curve.enabled:
                    self._last_curve_targets = {}
                    try:
                        self.pf.set_fans_auto()
                    except Exception:
                        pass
                return self.cfg.to_dict()["fan_curve"]
            if method == "set_cpu_pl":
                w = self.pf.set_cpu_power_limit(str(params["attr"]), int(params["watts"]))
                return {"attr": params["attr"], "watts": w}
            if method == "set_cpu_ext":
                self.pf.set_ext_cpu_attr(str(params["attr"]), int(params["value"]))
                return {"attr": params["attr"], "value": int(params["value"])}
            if method == "set_gpu_power":
                w = self.gpu.set_power_limit(int(params["watts"]))
                self.cfg.gpu_oc.power_limit_w = w
                save_config(self.cfg)
                return {"watts": w}
            if method == "set_gpu_oc":
                core = params.get("core_mhz")
                mem = params.get("mem_mhz")
                c_out, m_out = self.gpu.set_overclock(
                    int(core) if core is not None else None,
                    int(mem) if mem is not None else None,
                )
                self.cfg.gpu_oc.enabled = True
                if c_out is not None:
                    self.cfg.gpu_oc.core_offset_mhz = c_out
                if m_out is not None:
                    self.cfg.gpu_oc.mem_offset_mhz = m_out
                save_config(self.cfg)
                return {"core_mhz": c_out, "mem_mhz": m_out}
            if method == "reset_gpu_oc":
                self.gpu.reset_overclock()
                self.cfg.gpu_oc.enabled = False
                self.cfg.gpu_oc.core_offset_mhz = 0
                self.cfg.gpu_oc.mem_offset_mhz = 0
                save_config(self.cfg)
                return {"reset": True}
            if method == "set_gpu_mode":
                res = self.gpu.set_working_mode(str(params["mode"]))
                return {"mode": res}
            if method == "set_gpu_wmi":
                self.gpu.set_wmi_limit(str(params["name"]), int(params["value"]))
                return {"name": params["name"], "value": int(params["value"])}
            if method == "set_overdrive":
                en = bool(params["enabled"])
                self.disp.set_overdrive(en)
                return {"overdrive": en}
            if method == "set_battery_mode":
                m = self.sys.set_battery_mode(str(params["mode"]))
                return {"mode": m}
            if method == "set_vpc_toggle":
                self.sys.set_vpc_toggle(str(params["attr"]), bool(params["enabled"]))
                return {"attr": params["attr"], "enabled": bool(params["enabled"])}
            if method == "set_ext_toggle":
                self.sys.set_ext_toggle(str(params["attr"]), bool(params["enabled"]))
                return {"attr": params["attr"], "enabled": bool(params["enabled"])}
            if method == "set_kbd_backlight":
                lvl = self.sys.set_kbd_backlight(int(params["level"]))
                return {"level": lvl}
            raise ValueError(f"Unknown RPC method: {method}")

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            data = b""
            while b"\n" not in data and len(data) < 256 * 1024:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            if not data:
                return
            req = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
            method = req.get("method", "")
            params = req.get("params") or {}
            try:
                result = self.dispatch(method, params)
                resp = {"ok": True, "result": result}
            except Exception as exc:
                resp = {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        except Exception as exc:
            try:
                conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
            except Exception:
                pass
        finally:
            conn.close()

    def serve_forever(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))

        # Allow local group/users to communicate with daemon without sudo
        if self.socket_group:
            try:
                gid = grp.getgrnam(self.socket_group).gr_gid
                os.chown(self.socket_path, 0, gid)
                os.chmod(self.socket_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IWGRP)
            except KeyError:
                os.chmod(self.socket_path, 0o666)
        else:
            os.chmod(self.socket_path, 0o666)

        srv.listen(16)
        srv.settimeout(1.0)

        self.apply_boot_settings()
        fan_thread = threading.Thread(target=self._fan_curve_loop, daemon=True)
        fan_thread.start()

        def _stop(_sig: int, _frame: Any) -> None:
            self._stop_event.set()

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)
        print(f"[legionctld] listening on {self.socket_path}", flush=True)

        try:
            while not self._stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
        finally:
            self._stop_event.set()
            srv.close()
            if self.socket_path.exists():
                try:
                    self.socket_path.unlink()
                except OSError:
                    pass
