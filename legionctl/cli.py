"""Rich CLI interface for LegionCtl."""

from __future__ import annotations

import json
import sys
from typing import Callable

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from legionctl import __version__
from legionctl.client import LegionClient
from legionctl.config import DEFAULT_SOCKET_PATH
from legionctl.core.sysfs import HardwarePermissionError, HardwareUnsupportedError

console = Console()


def _parse_bool(val: str) -> bool:
    v = val.strip().lower()
    if v in ("1", "on", "true", "yes", "enable", "enabled"):
        return True
    if v in ("0", "off", "false", "no", "disable", "disabled"):
        return False
    raise click.BadParameter(f"Expected on/off, got '{val}'")


def _run_action(fn: Callable[[], None]) -> None:
    try:
        fn()
    except HardwarePermissionError as exc:
        console.print(f"[bold red]Permission Error:[/] {exc}")
        console.print("[dim]Tip: Install the background service once with scripts/install-system.sh so sudo isn't needed.[/]")
        sys.exit(2)
    except HardwareUnsupportedError as exc:
        console.print(f"[bold yellow]Unsupported / Module Not Loaded:[/] {exc}")
        sys.exit(3)
    except Exception as exc:
        console.print(f"[bold red]Error:[/] {exc}")
        sys.exit(1)


def _fmt_bool(val: bool | None) -> str:
    if val is None:
        return "[dim]n/a[/]"
    return "[bold green]ON[/]" if val else "[dim]OFF[/]"


@click.group(invoke_without_command=True)
@click.version_option(__version__, prog_name="legionctl")
@click.pass_context
def main(ctx: click.Context) -> None:
    """Lenovo Legion hardware control suite for Ubuntu (fans, power, GPU, HDR)."""
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Output complete telemetry as JSON.")
def status(as_json: bool) -> None:
    """Show live hardware telemetry and current settings."""
    client = LegionClient()
    snap = client.get_snapshot()
    if as_json:
        data = snap.to_dict()
        data["daemon_connected"] = client.daemon_available()
        click.echo(json.dumps(data, indent=2))
        return

    pf = snap.power_fan
    gpu = snap.gpu
    sys_st = snap.system

    hdr_line = (
        f"[bold cyan]BIOS:[/] {snap.bios_version or 'unknown'}  |  "
        f"[bold cyan]Kernel:[/] {snap.kernel_release}  |  "
        f"[bold cyan]Daemon:[/] {'[green]connected[/]' if client.daemon_available() else '[yellow]direct mode[/]'}  |  "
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
    t_pf.add_row("Fan Full Speed", _fmt_bool(pf.fan_full_speed), "WMI 0x04020000 (legion_wmi_ext)")
    t_pf.add_row("Custom Fan Curve", _fmt_bool(snap.fan_curve.enabled), f"Hysteresis {snap.fan_curve.hysteresis_c} °C")
    for key, attr in pf.cpu_limits.items():
        t_pf.add_row(
            key.upper(),
            f"{attr.current_w} W",
            f"default {attr.default_w}W, range {attr.min_w}..{attr.max_w}W",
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
            _fmt_bool(d.overdrive),
        )
    console.print(t_disp)

    # Battery & System table
    t_sys = Table(title="Battery & System Controls", expand=True)
    t_sys.add_column("Control", style="bold")
    t_sys.add_column("State")
    t_sys.add_row(
        "Battery",
        f"{sys_st.battery_capacity_pct}% ({sys_st.battery_status}, AC={'ON' if sys_st.ac_online else 'OFF'}) — Charge Mode: [bold]{sys_st.charge_mode}[/]",
    )
    t_sys.add_row(
        "Toggles",
        f"USB Always-On: {_fmt_bool(sys_st.usb_charging)}  |  Fn-Lock: {_fmt_bool(sys_st.fn_lock)}  |  Camera: {_fmt_bool(sys_st.camera_power)}  |  KBD Backlight: {sys_st.kbd_backlight}/{sys_st.kbd_backlight_max}",
    )
    console.print(t_sys)


# --- Thermal Mode ---
@main.command()
@click.argument("target", required=False)
def mode(target: str | None) -> None:
    """Get or set thermal mode (quiet | balanced | performance | extreme | custom)."""
    client = LegionClient()
    if target is None:
        m, raw, choices = client.pf.get_thermal_mode()
        console.print(f"Current mode: [bold magenta]{m}[/] ({raw}) — available: {', '.join(choices)}")
        return
    _run_action(lambda: console.print(f"[green]Thermal mode set to:[/] [bold]{client.set_thermal_mode(target)}[/]"))


# --- Fan Group ---
@main.group()
def fan() -> None:
    """Control fan speeds, full-speed mode, and custom fan curves."""


@fan.command("status")
def fan_status() -> None:
    client = LegionClient()
    pf = client.pf.get_status()
    for f in pf.fans:
        tgt = "Auto" if not f.target_rpm else f"{f.target_rpm} RPM"
        console.print(f"{f.label}: [bold]{f.rpm} RPM[/] (target: {tgt}, range {f.min_rpm}..{f.max_rpm})")
    console.print(f"Full Speed: {_fmt_bool(pf.fan_full_speed)}")


@fan.command("auto")
def fan_auto() -> None:
    """Return all fans to automatic firmware control."""
    client = LegionClient()
    _run_action(lambda: (client.set_fans_auto(), console.print("[green]Fans returned to Auto mode.[/]")))


@fan.command("set")
@click.argument("rpm", required=False, type=int)
@click.option("--cpu", "cpu_rpm", type=int, default=None, help="CPU fan target RPM (1800..5400, 0=auto).")
@click.option("--gpu", "gpu_rpm", type=int, default=None, help="GPU fan target RPM (1800..5400, 0=auto).")
def fan_set(rpm: int | None, cpu_rpm: int | None, gpu_rpm: int | None) -> None:
    """Set manual target RPM for both fans or individually (--cpu / --gpu)."""
    client = LegionClient()
    if rpm is None and cpu_rpm is None and gpu_rpm is None:
        raise click.UsageError("Provide RPM or --cpu / --gpu")

    def _do() -> None:
        if rpm is not None:
            client.set_fan_target(1, rpm)
            client.set_fan_target(2, rpm)
            console.print(f"[green]Set CPU & GPU fan target to {rpm} RPM (Custom mode).[/]")
        else:
            if cpu_rpm is not None:
                client.set_fan_target(1, cpu_rpm)
                console.print(f"[green]Set CPU fan target to {cpu_rpm} RPM.[/]")
            if gpu_rpm is not None:
                client.set_fan_target(2, gpu_rpm)
                console.print(f"[green]Set GPU fan target to {gpu_rpm} RPM.[/]")

    _run_action(_do)


@fan.command("fullspeed")
@click.argument("state")
def fan_fullspeed(state: str) -> None:
    """Toggle hardware Fan Full Speed / Max Cooling (on | off)."""
    en = _parse_bool(state)
    client = LegionClient()
    _run_action(lambda: (client.set_fan_full_speed(en), console.print(f"[green]Fan Full Speed set to {'ON' if en else 'OFF'}.[/]")))


@fan.command("curve")
@click.argument("action", type=click.Choice(["show", "enable", "disable"]))
def fan_curve(action: str) -> None:
    """Show, enable, or disable the daemon custom fan curve."""
    client = LegionClient()
    if action == "show":
        snap = client.get_snapshot()
        fc = snap.fan_curve
        console.print(f"Custom Fan Curve: {_fmt_bool(fc.enabled)} (hysteresis {fc.hysteresis_c}°C)")
        console.print("  CPU:", ", ".join(f"{p.temp_c}°C->{p.rpm}" for p in fc.cpu_points))
        console.print("  GPU:", ", ".join(f"{p.temp_c}°C->{p.rpm}" for p in fc.gpu_points))
        return
    en = action == "enable"
    _run_action(lambda: (client.update_fan_curve(enabled=en), console.print(f"[green]Custom fan curve {'enabled' if en else 'disabled'}.[/]")))


# --- CPU Group ---
@main.group()
def cpu() -> None:
    """Control CPU power limits (PL1/PL2/PL3) and thermal limits."""


@cpu.command("pl")
@click.option("--pl1", type=int, default=None, help="Sustained power limit SPL (W).")
@click.option("--pl2", type=int, default=None, help="Slow package power tracking SPPT (W).")
@click.option("--pl3", type=int, default=None, help="Fast package power tracking FPPT (W).")
@click.option("--temp-limit", type=int, default=None, help="CPU temperature limit (°C, requires legion_wmi_ext).")
def cpu_pl(pl1: int | None, pl2: int | None, pl3: int | None, temp_limit: int | None) -> None:
    """Set CPU PL1/PL2/PL3 wattage limits."""
    client = LegionClient()

    def _do() -> None:
        if pl1 is not None:
            w = client.set_cpu_pl("pl1", pl1)
            console.print(f"[green]CPU PL1 (SPL) set to {w}W[/]")
        if pl2 is not None:
            w = client.set_cpu_pl("pl2", pl2)
            console.print(f"[green]CPU PL2 (SPPT) set to {w}W[/]")
        if pl3 is not None:
            w = client.set_cpu_pl("pl3", pl3)
            console.print(f"[green]CPU PL3 (FPPT) set to {w}W[/]")
        if temp_limit is not None:
            client.set_cpu_ext("cpu_temp_limit", temp_limit)
            console.print(f"[green]CPU Temp Limit set to {temp_limit}°C[/]")
        if all(x is None for x in (pl1, pl2, pl3, temp_limit)):
            for k, v in client.pf.get_cpu_limits().items():
                console.print(f"{k}: [bold]{v.current_w}W[/] (default {v.default_w}W, {v.min_w}..{v.max_w}W)")

    _run_action(_do)


# --- GPU Group ---
@main.group()
def gpu() -> None:
    """Control NVIDIA RTX GPU power limit, Wayland-native OC, and Lenovo MUX mode."""


@gpu.command("power")
@click.argument("watts", type=int)
def gpu_power(watts: int) -> None:
    """Set NVIDIA GPU power limit in watts (5..115W)."""
    client = LegionClient()
    _run_action(lambda: console.print(f"[green]GPU power limit set to {client.set_gpu_power(watts)}W[/]"))


@gpu.command("oc")
@click.option("--core", type=int, default=None, help="Core clock offset in MHz (0..200).")
@click.option("--mem", type=int, default=None, help="Memory clock offset in MHz (0..400).")
def gpu_oc(core: int | None, mem: int | None) -> None:
    """Apply GPU Core / Memory clock offsets via NVML (works on Wayland)."""
    if core is None and mem is None:
        raise click.UsageError("Specify --core and/or --mem")
    client = LegionClient()
    _run_action(lambda: console.print(f"[green]Applied GPU OC:[/] {client.set_gpu_oc(core, mem)}"))


@gpu.command("oc-reset")
def gpu_oc_reset() -> None:
    """Reset GPU Core & Memory offsets back to 0 MHz."""
    client = LegionClient()
    _run_action(lambda: (client.reset_gpu_oc(), console.print("[green]GPU OC reset to 0 MHz.[/]")))


@gpu.command("mode")
@click.argument("working_mode", type=click.Choice(["hybrid", "dgpu", "igpu", "auto"]))
def gpu_mode(working_mode: str) -> None:
    """Switch Lenovo MUX / GPU working mode (hybrid | dgpu | igpu | auto)."""
    client = LegionClient()
    _run_action(lambda: console.print(f"[green]GPU working mode:[/] {client.set_gpu_mode(working_mode)}"))


@gpu.command("wmi")
@click.argument("setting", type=click.Choice(["ctgp", "boost", "temp", "gpu_to_cpu"]))
@click.argument("value", type=int)
def gpu_wmi(setting: str, value: int) -> None:
    """Set Lenovo WMI GPU tuning value (ctgp, boost, temp, gpu_to_cpu)."""
    client = LegionClient()
    _run_action(lambda: (client.set_gpu_wmi(setting, value), console.print(f"[green]GPU WMI {setting} set to {value}.[/]")))


# --- Display & HDR Group ---
@main.group()
def display() -> None:
    """Control GNOME Wayland HDR (BT2100), refresh rate, VRR, and Panel Overdrive."""


@display.command("hdr")
@click.argument("state", type=click.Choice(["on", "off", "toggle"]))
@click.option("--connector", default=None, help="Monitor connector (default: built-in eDP).")
def display_hdr(state: str, connector: str | None) -> None:
    """Enable, disable, or toggle BT2100 HDR on GNOME Wayland (no root needed!)."""
    client = LegionClient()

    def _do() -> None:
        if state == "toggle":
            d = client.toggle_hdr(connector=connector)
        else:
            d = client.set_hdr(state == "on", connector=connector)
        console.print(f"[green]{d.connector} HDR is now {'ON (BT2100)' if d.hdr_enabled else 'OFF (SDR)'}.[/]")

    _run_action(_do)


@display.command("hz")
@click.argument("rate", type=float)
@click.option("--connector", default=None, help="Monitor connector (default: built-in eDP).")
def display_hz(rate: float, connector: str | None) -> None:
    """Switch display refresh rate (e.g. 60 or 165)."""
    client = LegionClient()
    _run_action(lambda: (
        (d := client.set_refresh_rate(rate, connector=connector)),
        console.print(f"[green]{d.connector} refresh rate set to {d.refresh_hz:g} Hz.[/]"),
    ))


@display.command("vrr")
@click.argument("state", type=click.Choice(["on", "off"]))
@click.option("--connector", default=None, help="Monitor connector (default: built-in eDP).")
def display_vrr(state: str, connector: str | None) -> None:
    """Toggle Variable Refresh Rate (FreeSync / VRR)."""
    client = LegionClient()
    _run_action(lambda: (
        (d := client.set_vrr(state == "on", connector=connector)),
        console.print(f"[green]{d.connector} VRR is now {'ON' if d.vrr_enabled else 'OFF'}.[/]"),
    ))


@display.command("overdrive")
@click.argument("state")
def display_overdrive(state: str) -> None:
    """Toggle hardware Panel Overdrive (on | off)."""
    en = _parse_bool(state)
    client = LegionClient()
    _run_action(lambda: (client.set_overdrive(en), console.print(f"[green]Panel Overdrive set to {'ON' if en else 'OFF'}.[/]")))


# --- Battery & System ---
@main.command()
@click.argument("charge_mode", type=click.Choice(["normal", "conservation", "rapid"]))
def battery(charge_mode: str) -> None:
    """Set battery charge mode (normal | conservation [80%] | rapid)."""
    client = LegionClient()
    _run_action(lambda: console.print(f"[green]Battery charge mode set to:[/] [bold]{client.set_battery_mode(charge_mode)}[/]"))


@main.group("system")
def system_grp() -> None:
    """Toggle EC/WMI hardware switches (USB always-on, Fn-Lock, Camera, KBD backlight)."""


@system_grp.command("usb")
@click.argument("state")
def sys_usb(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_vpc_toggle("usb_charging", en), console.print(f"[green]Always-On USB: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("fnlock")
@click.argument("state")
def sys_fnlock(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_vpc_toggle("fn_lock", en), console.print(f"[green]Fn-Lock: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("camera")
@click.argument("state")
def sys_camera(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_vpc_toggle("camera_power", en), console.print(f"[green]Camera Power: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("kbd")
@click.argument("level", type=int)
def sys_kbd(level: int) -> None:
    """Set white keyboard backlight level (0=Off, 1=Low, 2=High)."""
    _run_action(lambda: console.print(f"[green]Keyboard backlight set to level {LegionClient().set_kbd_backlight(level)}.[/]"))


@system_grp.command("winkey")
@click.argument("state")
def sys_winkey(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_ext_toggle("win_key_lock", en), console.print(f"[green]Win-Key Lock: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("touchpad")
@click.argument("state")
def sys_touchpad(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_ext_toggle("touchpad_lock", en), console.print(f"[green]Touchpad Lock: {'ON' if en else 'OFF'}[/]")))


# --- Daemon & TUI ---
@main.command()
@click.option("--socket", "socket_path", default=DEFAULT_SOCKET_PATH, show_default=True)
@click.option("--group", "socket_group", default=None, help="Unix group allowed to access daemon socket.")
def daemon(socket_path: str, socket_group: str | None) -> None:
    """Run the privileged legionctld background daemon."""
    from legionctl.daemon import LegionDaemon

    LegionDaemon(socket_path=socket_path, socket_group=socket_group).serve_forever()


@main.command()
def tui() -> None:
    """Launch the interactive LegionCtl TUI dashboard."""
    from legionctl.tui import run_tui

    run_tui()


if __name__ == "__main__":
    main()
