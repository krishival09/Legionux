"""Interactive curses TUI dashboard for LegionCtl (5 tabs, live telemetry & curve editor)."""

from __future__ import annotations

import curses
import time
from typing import Any

from legionctl.client import LegionClient
from legionctl.core.telemetry import SystemSnapshot

TABS = [
    "1:Overview",
    "2:Thermal & Fans",
    "3:GPU & OC",
    "4:Display & HDR",
    "5:Battery & Sys",
]


def _bar(value: float | None, vmax: float, width: int = 20) -> str:
    if value is None or vmax <= 0:
        return "[" + "-" * width + "]"
    ratio = max(0.0, min(1.0, value / vmax))
    filled = int(round(ratio * width))
    return "[" + "#" * filled + "." * (width - filled) + "]"


class LegionTUI:
    def __init__(self, stdscr: Any) -> None:
        self.scr = stdscr
        self.client = LegionClient()
        self.tab = 0
        self.sel = 0
        self.status_msg = "Use 1-5/Tab to switch tabs, Up/Down to select, Left/Right/Enter to change, q to quit."
        self.status_is_err = False
        self.snap: SystemSnapshot = self.client.get_snapshot()
        self.daemon_up = self.snap.daemon_running or self.client.daemon_available()
        self._last_refresh = time.monotonic()

    def _refresh(self) -> None:
        self.snap = self.client.get_snapshot()
        self.daemon_up = self.snap.daemon_running or self.client.daemon_available()
        self._last_refresh = time.monotonic()

    def _set_msg(self, msg: str, err: bool = False) -> None:
        self.status_msg = msg
        self.status_is_err = err

    def _safe_add(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        trimmed = text[: max(0, w - x - 1)]
        try:
            self.scr.addstr(y, x, trimmed, attr)
        except curses.error:
            pass

    def _items_for_tab(self) -> list[tuple[str, str, Any]]:
        """Return list of (label, value_display, action_handler(delta_or_0))."""
        pf = self.snap.power_fan
        gpu = self.snap.gpu
        disp = self.snap.displays[0] if self.snap.displays else None
        sys_st = self.snap.system
        fc = self.snap.fan_curve

        on_battery = sys_st.ac_online is False

        if self.tab == 0:
            modes = pf.available_modes or (["quiet", "balanced"] if on_battery else ["quiet", "balanced", "performance", "extreme", "custom"])
            items = [
                ("Thermal Mode", f"< {pf.thermal_mode or 'unknown'} >", ("cycle_mode", modes)),
                ("Display HDR (BT2100)", "ON" if (disp and disp.hdr_enabled) else "OFF", ("toggle_hdr", None)),
                (
                    "Refresh Rate",
                    f"{disp.refresh_hz:g} Hz" if disp else "n/a",
                    ("cycle_hz", disp.available_refresh_rates if disp else []),
                ),
                ("Fan Full Speed", "[Disabled on Battery]" if on_battery else self._onoff(pf.fan_full_speed), ("toggle_fullspeed", None)),
                ("Custom Fan Curve", "[Disabled on Battery]" if on_battery else ("ON" if fc.enabled else "OFF"), ("toggle_curve", None)),
                ("Battery Charge Mode", f"< {sys_st.charge_mode} >", ("cycle_battery", None)),
                (
                    "GPU Clock Offsets",
                    f"Core +{gpu.core_offset_mhz or 0} / Mem +{gpu.mem_offset_mhz or 0} MHz",
                    ("reset_oc", None),
                ),
            ]
            return items

        if self.tab == 1:
            modes = pf.available_modes or (["quiet", "balanced"] if on_battery else ["quiet", "balanced", "performance", "extreme", "custom"])
            items: list[tuple[str, str, Any]] = [
                ("Thermal Mode", f"< {pf.thermal_mode or 'unknown'} >", ("cycle_mode", modes)),
                ("Fan Full Speed (WMI)", "[Disabled on Battery]" if on_battery else self._onoff(pf.fan_full_speed), ("toggle_fullspeed", None)),
                ("Return All Fans to Auto", "[Enter to reset]", ("fans_auto", None)),
            ]
            for f in pf.fans:
                tgt = f"Auto ({f.rpm} RPM)" if not f.target_rpm else f"{f.target_rpm} RPM (now {f.rpm})"
                val_s = "[Disabled on Battery]" if on_battery else f"< {tgt} >"
                items.append((f"{f.label} Manual Target", val_s, ("fan_rpm", f.index)))
            for key in ("ppt_pl1_spl", "ppt_pl2_sppt", "ppt_pl3_fppt"):
                if key in pf.cpu_limits:
                    a = pf.cpu_limits[key]
                    val_s = "[Disabled on Battery]" if on_battery else f"< {a.current_w} W >"
                    items.append((f"CPU {key.upper()} ({a.min_w}..{a.max_w}W)", val_s, ("cpu_pl", key)))
            items.append(("Custom Fan Curve Daemon", "[Disabled on Battery]" if on_battery else ("ENABLED" if fc.enabled else "DISABLED"), ("toggle_curve", None)))
            for idx, pt in enumerate(fc.cpu_points):
                items.append((f"  CPU Curve Pt {idx+1} ({pt.temp_c}°C)", f"< {pt.rpm} RPM >", ("curve_pt", ("cpu", idx))))
            for idx, pt in enumerate(fc.gpu_points):
                items.append((f"  GPU Curve Pt {idx+1} ({pt.temp_c}°C)", f"< {pt.rpm} RPM >", ("curve_pt", ("gpu", idx))))
            return items

        if self.tab == 2:
            items = [
                (
                    f"GPU Power Limit ({int(gpu.power_min_w or 5)}..{int(gpu.power_max_w or 115)}W)",
                    f"< {gpu.power_limit_w or gpu.power_default_w or 50:g} W >",
                    ("gpu_power", None),
                ),
                (
                    f"GPU Core OC (0..+{gpu.max_core_offset_mhz} MHz)",
                    f"< +{gpu.core_offset_mhz or 0} MHz >",
                    ("gpu_core_oc", None),
                ),
                (
                    f"GPU Memory OC (0..+{gpu.max_mem_offset_mhz} MHz)",
                    f"< +{gpu.mem_offset_mhz or 0} MHz >",
                    ("gpu_mem_oc", None),
                ),
                ("Reset GPU Overclock to 0", "[Enter to reset]", ("reset_oc", None)),
                (
                    "MUX / GPU Working Mode",
                    f"< {gpu.gpu_working_mode or 'needs legion_wmi_ext'} >",
                    ("cycle_gpu_mode", None),
                ),
                ("WMI cTGP Limit", f"< {gpu.wmi_ctgp_w if gpu.wmi_ctgp_w is not None else 'n/a'} W >", ("gpu_wmi", "ctgp")),
                ("WMI Dynamic Boost (PPAB)", f"< {gpu.wmi_power_boost_w if gpu.wmi_power_boost_w is not None else 'n/a'} W >", ("gpu_wmi", "boost")),
                ("WMI GPU Temp Limit", f"< {gpu.wmi_temp_limit_c if gpu.wmi_temp_limit_c is not None else 'n/a'} °C >", ("gpu_wmi", "temp")),
            ]
            return items

        if self.tab == 3:
            rates = disp.available_refresh_rates if disp else []
            return [
                ("HDR Mode (BT2100 Wayland)", "ON" if (disp and disp.hdr_enabled) else "OFF", ("toggle_hdr", None)),
                ("Refresh Rate", f"< {disp.refresh_hz:g} Hz >" if disp else "n/a", ("cycle_hz", rates)),
                ("Variable Refresh Rate (VRR)", "ON" if (disp and disp.vrr_enabled) else "OFF", ("toggle_vrr", None)),
                ("Panel Overdrive (WMI OD)", self._onoff(disp.overdrive if disp else None), ("toggle_od", None)),
            ]

        return [
            ("Battery Charge Mode", f"< {sys_st.charge_mode} >", ("cycle_battery", None)),
            ("Always-On USB Charging", self._onoff(sys_st.usb_charging), ("vpc_toggle", "usb_charging")),
            ("Fn-Lock", self._onoff(sys_st.fn_lock), ("vpc_toggle", "fn_lock")),
            ("Camera Power", self._onoff(sys_st.camera_power), ("vpc_toggle", "camera_power")),
            ("White Keyboard Backlight", f"< {sys_st.kbd_backlight}/{sys_st.kbd_backlight_max} >", ("kbd_bl", None)),
            ("Win-Key Lock (WMI)", self._onoff(sys_st.win_key_lock), ("ext_toggle", "win_key_lock")),
            ("Touchpad Lock (WMI)", self._onoff(sys_st.touchpad_lock), ("ext_toggle", "touchpad_lock")),
            ("Flip-to-Start (WMI)", self._onoff(sys_st.flip_to_start), ("ext_toggle", "flip_to_start")),
        ]

    @staticmethod
    def _onoff(val: bool | None) -> str:
        if val is None:
            return "n/a (load kmod)"
        return "ON" if val else "OFF"

    def _execute(self, action: tuple[str, Any], delta: int) -> None:
        kind, arg = action
        pf = self.snap.power_fan
        gpu = self.snap.gpu
        disp = self.snap.displays[0] if self.snap.displays else None
        sys_st = self.snap.system
        fc = self.snap.fan_curve

        try:
            if kind == "cycle_mode":
                modes = arg or ["quiet", "balanced", "performance", "extreme", "custom"]
                cur = pf.thermal_mode if pf.thermal_mode in modes else modes[0]
                nxt = modes[(modes.index(cur) + (delta or 1)) % len(modes)]
                res = self.client.set_thermal_mode(nxt)
                self._set_msg(f"Thermal mode -> {res}")
            elif kind == "toggle_hdr":
                d = self.client.toggle_hdr()
                self._set_msg(f"{d.connector} HDR -> {'ON (BT2100)' if d.hdr_enabled else 'OFF (SDR)'}")
            elif kind == "cycle_hz":
                rates = arg
                if not rates or not disp:
                    self._set_msg("No refresh rates available", err=True)
                    return
                idx = min(range(len(rates)), key=lambda i: abs(rates[i] - disp.refresh_hz))
                nxt = rates[(idx + (delta or 1)) % len(rates)]
                d = self.client.set_refresh_rate(nxt)
                self._set_msg(f"{d.connector} refresh rate -> {d.refresh_hz:g} Hz")
            elif kind == "toggle_vrr":
                if not disp:
                    return
                d = self.client.set_vrr(not disp.vrr_enabled)
                self._set_msg(f"{d.connector} VRR -> {'ON' if d.vrr_enabled else 'OFF'}")
            elif kind == "toggle_od":
                cur = bool(disp.overdrive) if (disp and disp.overdrive is not None) else False
                self.client.set_overdrive(not cur)
                self._set_msg(f"Panel Overdrive -> {'ON' if not cur else 'OFF'}")
            elif kind == "toggle_fullspeed":
                cur = bool(pf.fan_full_speed) if pf.fan_full_speed is not None else False
                self.client.set_fan_full_speed(not cur)
                self._set_msg(f"Fan Full Speed -> {'ON' if not cur else 'OFF'}")
            elif kind == "fans_auto":
                self.client.set_fans_auto()
                self._set_msg("All fans returned to Auto.")
            elif kind == "fan_rpm":
                idx = int(arg)
                f = next((x for x in pf.fans if x.index == idx), None)
                if not f:
                    return
                step = 200 * (delta or 1)
                cur = f.target_rpm or f.min_rpm or 1800
                nxt = max(f.min_rpm or 1800, min(f.max_rpm or 5400, cur + step))
                self.client.set_fan_target(idx, nxt)
                self._set_msg(f"{f.label} target -> {nxt} RPM (Custom mode)")
            elif kind == "cpu_pl":
                a = pf.cpu_limits[arg]
                step = (a.step_w or 1) * 5 * (delta or 1)
                nxt = max(a.min_w or 15, min(a.max_w or 150, (a.current_w or a.default_w or 65) + step))
                w = self.client.set_cpu_pl(arg, nxt)
                self._set_msg(f"{arg.upper()} -> {w} W")
            elif kind == "toggle_curve":
                self.client.update_fan_curve(enabled=not fc.enabled)
                self._set_msg(f"Custom Fan Curve -> {'ENABLED' if not fc.enabled else 'DISABLED'}")
            elif kind == "curve_pt":
                chan, idx = arg
                pts = [
                    {"temp_c": p.temp_c, "rpm": p.rpm}
                    for p in (fc.cpu_points if chan == "cpu" else fc.gpu_points)
                ]
                pts[idx]["rpm"] = max(1800, min(5400, pts[idx]["rpm"] + 200 * (delta or 1)))
                if chan == "cpu":
                    self.client.update_fan_curve(cpu_points=pts)
                else:
                    self.client.update_fan_curve(gpu_points=pts)
                self._set_msg(f"{chan.upper()} curve {pts[idx]['temp_c']}°C -> {pts[idx]['rpm']} RPM")
            elif kind == "gpu_power":
                cur = int(round(gpu.power_limit_w or gpu.power_default_w or 50))
                nxt = max(int(gpu.power_min_w or 5), min(int(gpu.power_max_w or 115), cur + 5 * (delta or 1)))
                w = self.client.set_gpu_power(nxt)
                self._set_msg(f"GPU Power Limit -> {w} W")
            elif kind == "gpu_core_oc":
                cur = gpu.core_offset_mhz or 0
                nxt = max(0, min(gpu.max_core_offset_mhz, cur + 15 * (delta or 1)))
                self.client.set_gpu_oc(core_mhz=nxt)
                self._set_msg(f"GPU Core OC -> +{nxt} MHz")
            elif kind == "gpu_mem_oc":
                cur = gpu.mem_offset_mhz or 0
                nxt = max(0, min(gpu.max_mem_offset_mhz, cur + 25 * (delta or 1)))
                self.client.set_gpu_oc(mem_mhz=nxt)
                self._set_msg(f"GPU Memory OC -> +{nxt} MHz")
            elif kind == "reset_oc":
                self.client.reset_gpu_oc()
                self._set_msg("GPU Overclock reset to 0 MHz.")
            elif kind == "cycle_gpu_mode":
                modes = ["hybrid", "dgpu", "igpu", "auto"]
                cur_str = (gpu.gpu_working_mode or "hybrid").split()[0]
                cur = cur_str if cur_str in modes else ("dgpu" if "dgpu" in cur_str else "hybrid")
                nxt = modes[(modes.index(cur) + (delta or 1)) % len(modes)]
                res = self.client.set_gpu_mode(nxt)
                self._set_msg(f"GPU Mode -> {res}")
            elif kind == "gpu_wmi":
                cur_map = {
                    "ctgp": gpu.wmi_ctgp_w or 100,
                    "boost": gpu.wmi_power_boost_w or 15,
                    "temp": gpu.wmi_temp_limit_c or 87,
                }
                step_map = {"ctgp": 5, "boost": 5, "temp": 1}
                nxt = cur_map[arg] + step_map[arg] * (delta or 1)
                self.client.set_gpu_wmi(arg, nxt)
                self._set_msg(f"GPU WMI {arg} -> {nxt}")
            elif kind == "cycle_battery":
                modes = ["conservation", "normal", "rapid"]
                cur = sys_st.charge_mode if sys_st.charge_mode in modes else "normal"
                nxt = modes[(modes.index(cur) + (delta or 1)) % len(modes)]
                res = self.client.set_battery_mode(nxt)
                self._set_msg(f"Battery Charge Mode -> {res}")
            elif kind == "vpc_toggle":
                cur = bool(getattr(sys_st, arg) or False)
                self.client.set_vpc_toggle(arg, not cur)
                self._set_msg(f"{arg} -> {'ON' if not cur else 'OFF'}")
            elif kind == "ext_toggle":
                cur = bool(getattr(sys_st, arg) or False)
                self.client.set_ext_toggle(arg, not cur)
                self._set_msg(f"{arg} -> {'ON' if not cur else 'OFF'}")
            elif kind == "kbd_bl":
                mx = sys_st.kbd_backlight_max or 2
                cur = sys_st.kbd_backlight or 0
                nxt = (cur + (delta or 1)) % (mx + 1)
                self.client.set_kbd_backlight(nxt)
                self._set_msg(f"Keyboard backlight -> {nxt}/{mx}")
            self._refresh()
        except Exception as exc:
            self._set_msg(str(exc), err=True)

    def _draw(self) -> None:
        self.scr.erase()
        h, w = self.scr.getmaxyx()

        c_hdr = curses.color_pair(1) | curses.A_BOLD
        c_tab_act = curses.color_pair(2) | curses.A_BOLD
        c_sel = curses.color_pair(3) | curses.A_BOLD
        c_ok = curses.color_pair(4)
        c_warn = curses.color_pair(5)
        c_err = curses.color_pair(6) | curses.A_BOLD

        # Header bar
        pf = self.snap.power_fan
        gpu = self.snap.gpu
        sys_st = self.snap.system
        title = (
            f" LEGIONCTL TUI  |  BIOS:{self.snap.bios_version or '?'}  "
            f"|  Daemon:{'ON' if self.daemon_up else 'DIRECT'}  "
            f"|  Kmod:{'ON' if pf.ext_module_loaded else 'OFF'} "
        )
        self._safe_add(0, 0, title.ljust(w - 1), c_hdr)

        # Tabs
        x = 1
        for i, t in enumerate(TABS):
            attr = c_tab_act if i == self.tab else curses.A_DIM
            label = f" {t} "
            self._safe_add(1, x, label, attr)
            x += len(label) + 1

        # Live telemetry ribbon
        f1 = pf.fans[0].rpm if len(pf.fans) > 0 else None
        f2 = pf.fans[1].rpm if len(pf.fans) > 1 else None
        cpu_str = f"CPU {pf.cpu_temp_c or 0:4.1f}°C {_bar(pf.cpu_temp_c, 100, 10)}"
        gpu_str = f"GPU {gpu.temp_c or 0:2d}°C {gpu.power_draw_w or 0:5.1f}W {_bar(gpu.power_draw_w, gpu.power_max_w or 115, 10)}"
        fan_str = f"FANS {f1 or 0}/{f2 or 0} RPM"
        bat_str = f"BAT {sys_st.battery_capacity_pct or 0}% ({'AC' if sys_st.ac_online else 'DC'})"
        self._safe_add(3, 2, f"{cpu_str}   {gpu_str}", c_ok)
        self._safe_add(4, 2, f"{fan_str}   {bat_str}   MODE: {(pf.thermal_mode or '?').upper()}", c_warn)
        self._safe_add(5, 1, "─" * max(1, w - 3), curses.A_DIM)

        # Action list
        items = self._items_for_tab()
        if items:
            self.sel = max(0, min(len(items) - 1, self.sel))
        max_rows = max(1, h - 9)
        scroll = max(0, self.sel - max_rows + 1)
        for row_i, idx in enumerate(range(scroll, min(len(items), scroll + max_rows))):
            label, val_s, _act = items[idx]
            y = 6 + row_i
            prefix = "▸ " if idx == self.sel else "  "
            line = f"{prefix}{label:<36} {val_s}"
            self._safe_add(y, 2, line.ljust(max(1, w - 4)), c_sel if idx == self.sel else 0)

        # Footer / status bar
        self._safe_add(h - 2, 1, "─" * max(1, w - 3), curses.A_DIM)
        self._safe_add(h - 1, 2, self.status_msg, c_err if self.status_is_err else c_ok)
        self.scr.refresh()

    def run(self) -> None:
        curses.curs_set(0)
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_GREEN)
        curses.init_pair(3, curses.COLOR_BLACK, curses.COLOR_WHITE)
        curses.init_pair(4, curses.COLOR_GREEN, -1)
        curses.init_pair(5, curses.COLOR_YELLOW, -1)
        curses.init_pair(6, curses.COLOR_RED, -1)
        self.scr.timeout(500)

        while True:
            if time.monotonic() - self._last_refresh >= 1.5:
                self._refresh()
            self._draw()
            ch = self.scr.getch()
            if ch == -1:
                continue
            if ch in (ord("q"), ord("Q"), 27):
                break
            if ch in (ord("r"), ord("R")):
                self._refresh()
                self._set_msg("Refreshed hardware telemetry.")
            elif ord("1") <= ch <= ord("5"):
                self.tab = ch - ord("1")
                self.sel = 0
            elif ch == 9:  # Tab
                self.tab = (self.tab + 1) % len(TABS)
                self.sel = 0
            elif ch == curses.KEY_BTAB:
                self.tab = (self.tab - 1) % len(TABS)
                self.sel = 0
            elif ch in (curses.KEY_UP, ord("k")):
                items = self._items_for_tab()
                if items:
                    self.sel = (self.sel - 1) % len(items)
            elif ch in (curses.KEY_DOWN, ord("j")):
                items = self._items_for_tab()
                if items:
                    self.sel = (self.sel + 1) % len(items)
            elif ch in (curses.KEY_RIGHT, ord("l"), ord("+"), ord("=")):
                items = self._items_for_tab()
                if items:
                    self._execute(items[self.sel][2], +1)
            elif ch in (curses.KEY_LEFT, ord("h"), ord("-")):
                items = self._items_for_tab()
                if items:
                    self._execute(items[self.sel][2], -1)
            elif ch in (10, 13, curses.KEY_ENTER, ord(" ")):
                items = self._items_for_tab()
                if items:
                    self._execute(items[self.sel][2], 0)


def run_tui() -> None:
    curses.wrapper(lambda scr: LegionTUI(scr).run())
