"""Rich terminal rendering helpers for LegionCtl CLI status output."""

from __future__ import annotations

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from legionctl.core.telemetry import SystemSnapshot


def fmt_bool(val: bool | None) -> str:
    if val is None:
        return "[dim]n/a[/]"
    return "[bold green]ON[/]" if val else "[dim]OFF[/]"


def render_status(console: Console, snap: SystemSnapshot, daemon_connected: bool) -> None:
    """Render full live hardware status tables cleanly with Rich."""
    pf = snap.power_fan
    gpu = snap.gpu
    sys_st = snap.system

    hdr_line = (
        f"[bold cyan]BIOS:[/] {snap.bios_version or 'unknown'}  |  "
        f"[bold cyan]Kernel:[/] {snap.kernel_release}  |  "
        f"[bold cyan]Daemon:[/] {'[green]connected[/]' if daemon_connected else '[yellow]direct mode[/]'}  |  "
        f"[bold cyan]Ext Kmod:[/] {'[green]loaded[/]' if pf.ext_module_loaded else '[yellow]not loaded[/]'}"
    )
    console.print(Panel(hdr_line, title="[bold white]LegionCtl Hardware Status[/]", border_style="cyan"))

    # Thermal & Fans table
    t_pf = Table(title="Thermal, CPU & Fans", expand=True)
    t_pf.add_column("Metric", style="bold")
    t_pf.add_column("Value")
    t_pf.add_column("Details / Range", style="dim")

    t_pf.add_row(
        "Thermal Mode",
        f"[bold magenta]{pf.thermal_mode or 'unknown'}[/]",
        f"Available: {', '.join(pf.available_modes)}",
    )
    t_pf.add_row("CPU Temp", f"{pf.cpu_temp_c:.1f} °C" if pf.cpu_temp_c is not None else "n/a", "k10temp")
    for f in pf.fans:
        tgt = "Auto" if not f.target_rpm else f"Target {f.target_rpm} RPM"
        t_pf.add_row(
            f.label,
            f"[bold]{f.rpm} RPM[/]" if f.rpm is not None else "n/a",
            f"{tgt} (range {f.min_rpm}..{f.max_rpm} RPM)",
        )
    t_pf.add_row("Fan Full Speed", fmt_bool(pf.fan_full_speed), "WMI 0x04020000 (legion_wmi_ext)")

    curve_detail = f"Hysteresis {snap.fan_curve.hysteresis_c} °C"
    if snap.fan_curve.enabled and snap.last_curve_targets:
        ct = snap.last_curve_targets
        cpu_t = ct.get("cpu_target_rpm")
        gpu_t = ct.get("gpu_target_rpm")
        ec_s = ct.get("ec_step")
        curve_detail += f" | Active targets: CPU {cpu_t or '-'} / GPU {gpu_t or '-'} RPM (step {ec_s or '-'})"
    t_pf.add_row("Custom Fan Curve", fmt_bool(snap.fan_curve.enabled), curve_detail)

    for key, attr in pf.cpu_limits.items():
        t_pf.add_row(
            key.upper(),
            f"{attr.current_w} W",
            f"default {attr.default_w}W, range {attr.min_w}..{attr.max_w}W",
        )
    if pf.ext_module_loaded:
        t_pf.add_row(
            "WMI CPU Limits (Temp / SPPT / Cross)",
            f"{pf.cpu_temp_limit_c if pf.cpu_temp_limit_c is not None else 'n/a'}°C / "
            f"{pf.apu_sppt_limit_w if pf.apu_sppt_limit_w is not None else 'n/a'}W / "
            f"{pf.cpu_cross_load_w if pf.cpu_cross_load_w is not None else 'n/a'}W",
            "LENOVO_OTHER_METHOD (legion_wmi_ext)",
        )
    console.print(t_pf)

    # GPU table
    t_gpu = Table(title=f"GPU ({gpu.name or 'Unavailable'})", expand=True)
    t_gpu.add_column("Metric", style="bold")
    t_gpu.add_column("Value")
    t_gpu.add_column("Details / Range", style="dim")
    t_gpu.add_row("Temp / P-State", f"{gpu.temp_c} °C / {gpu.pstate or 'n/a'}", f"Driver {gpu.driver_version or 'n/a'}")
    t_gpu.add_row(
        "Power Draw / Limit",
        f"{gpu.power_draw_w} W / {gpu.power_limit_w or 'n/a'} W",
        f"Default {gpu.power_default_w}W, range {gpu.power_min_w}..{gpu.power_max_w}W",
    )
    t_gpu.add_row("Clocks (Core / Mem)", f"{gpu.gpu_clock_mhz} MHz / {gpu.mem_clock_mhz} MHz", f"Util {gpu.gpu_util_pct}% | VRAM {gpu.mem_used_mb}/{gpu.mem_total_mb} MiB")
    t_gpu.add_row(
        "Clock Offsets (OC)",
        f"Core +{gpu.core_offset_mhz} MHz | Mem +{gpu.mem_offset_mhz} MHz",
        f"Safe max: +{gpu.max_core_offset_mhz} / +{gpu.max_mem_offset_mhz} MHz",
    )
    t_gpu.add_row("MUX / Working Mode", str(gpu.gpu_working_mode or "[dim]needs legion_wmi_ext[/]"), "GameZone GSync/iGPU")
    if gpu.ext_module_loaded:
        t_gpu.add_row("WMI cTGP / Boost / Temp", f"{gpu.wmi_ctgp_w}W / +{gpu.wmi_power_boost_w}W / {gpu.wmi_temp_limit_c}°C", "LENOVO_OTHER_METHOD")
    console.print(t_gpu)

    # Displays & HDR table
    t_disp = Table(title="Display & HDR (GNOME Wayland)", expand=True)
    t_disp.add_column("Connector", style="bold")
    t_disp.add_column("Resolution & Hz")
    t_disp.add_column("HDR (BT2100)")
    t_disp.add_column("VRR")
    t_disp.add_column("Overdrive")
    for d in snap.displays:
        hdr_s = "[bold green]ON[/]" if d.hdr_enabled else ("[dim]OFF[/]" if d.hdr_supported else "[red]Unsupported[/]")
        vrr_s = "[bold green]ON[/]" if d.vrr_enabled else ("[dim]OFF[/]" if d.vrr_supported else "[dim]n/a[/]")
        t_disp.add_row(
            f"{d.connector} ({d.product})",
            f"{d.width}x{d.height} @ {d.refresh_hz:g} Hz  [dim](avail: {', '.join(f'{r:g}' for r in d.available_refresh_rates)})[/]",
            hdr_s,
            vrr_s,
            fmt_bool(d.overdrive),
        )
    console.print(t_disp)

    # Battery & System table
    t_sys = Table(title="Battery & System Controls", expand=True)
    t_sys.add_column("Control", style="bold")
    t_sys.add_column("State")
    pwr_str = f", {sys_st.battery_power_w:.2f}W" if sys_st.battery_power_w is not None else ""
    t_sys.add_row(
        "Battery",
        f"{sys_st.battery_capacity_pct}% ({sys_st.battery_status}, AC={'ON' if sys_st.ac_online else 'OFF'}{pwr_str}) — Charge Mode: [bold]{sys_st.charge_mode}[/]",
    )
    t_sys.add_row(
        "EC Toggles",
        f"USB Always-On: {fmt_bool(sys_st.usb_charging)}  |  Fn-Lock: {fmt_bool(sys_st.fn_lock)}  |  Camera: {fmt_bool(sys_st.camera_power)}  |  KBD Backlight: {sys_st.kbd_backlight}/{sys_st.kbd_backlight_max}",
    )
    t_sys.add_row(
        "WMI Toggles",
        f"Win-Key Lock: {fmt_bool(sys_st.win_key_lock)}  |  Touchpad Lock: {fmt_bool(sys_st.touchpad_lock)}  |  Flip-to-Start: {fmt_bool(sys_st.flip_to_start)}",
    )
    console.print(t_sys)
