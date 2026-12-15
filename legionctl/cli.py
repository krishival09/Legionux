"""Rich CLI interface for LegionCtl."""

from __future__ import annotations

import json
import os
import sys
from typing import Callable

import click
from rich.console import Console

from legionctl import __version__
from legionctl.cli_render import fmt_bool, render_status
from legionctl.client import LegionClient
from legionctl.config import DEFAULT_SOCKET_PATH
from legionctl.errors import (
    HardwarePermissionError,
    HardwarePolicyError,
    HardwareUnsupportedError,
)
from legionctl.installer import INSTALL_ROOT, check_install, run_install, wait_for_daemon

console = Console()


def _parse_bool(val: str) -> bool:
    v = val.strip().lower()
    if v in ("1", "on", "true", "yes", "enable", "enabled"):
        return True
    if v in ("0", "off", "false", "no", "disable", "disabled"):
        return False
    raise click.BadParameter(f"Expected on/off, got '{val}'")


def _parse_curve_points(spec: str) -> list[dict[str, int]]:
    points: list[dict[str, int]] = []
    for raw_pair in spec.split(","):
        item = raw_pair.strip()
        if not item:
            continue
        if ":" not in item:
            raise click.BadParameter(f"Expected TEMP:RPM pair, got '{item}'")
        temp_s, rpm_s = item.split(":", 1)
        try:
            points.append({"temp_c": int(temp_s.strip()), "rpm": int(rpm_s.strip())})
        except ValueError as exc:
            raise click.BadParameter(f"Invalid TEMP:RPM integers in '{item}'") from exc
    if not points:
        raise click.BadParameter("Curve specification cannot be empty")
    return points


def _run_action(fn: Callable[[], None]) -> None:
    try:
        fn()
    except HardwarePermissionError as exc:
        console.print(f"[bold red]Permission Error:[/] {exc}")
        console.print("[dim]Tip: Install the background service once with scripts/install-system.sh so sudo isn't needed.[/]")
        sys.exit(2)
    except HardwarePolicyError as exc:
        console.print(f"[bold yellow]Power Policy (Battery):[/] {exc}")
        sys.exit(3)
    except HardwareUnsupportedError as exc:
        console.print(f"[bold yellow]Unsupported / Module Not Loaded:[/] {exc}")
        sys.exit(3)
    except Exception as exc:
        console.print(f"[bold red]Error:[/] {exc}")
        sys.exit(1)


def _ensure_installed_interactive(no_update: bool, reexec_args: list[str]) -> None:
    if no_update or os.environ.get("LEGIONCTL_NO_UPDATE") == "1":
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return

    chk = check_install()
    if not chk.needed:
        return
    if chk.source_dir is None:
        console.print("[yellow]LegionCtl source directory not found; skipping auto-update.[/]")
        return

    console.print(
        f"[cyan]LegionCtl:[/] Updating system service & kernel module ({'; '.join(chk.reasons)})..."
    )
    rc = run_install(chk.source_dir, quiet=True)
    if rc == 0:
        wait_for_daemon(timeout_s=8.0)
        installed_bin = INSTALL_ROOT / "bin" / "legionctl"
        if installed_bin.exists():
            os.execv(
                sys.executable,
                [sys.executable, str(installed_bin), "--no-update", *reexec_args],
            )
    else:
        console.print(
            f"[yellow]Update skipped or incomplete (exit {rc}); continuing in current mode.[/]"
        )


@click.group(invoke_without_command=True)
@click.version_option(__version__, prog_name="legionctl")
@click.option(
    "--no-update",
    is_flag=True,
    help="Skip automatic install/update check before launching TUI.",
)
@click.pass_context
def main(ctx: click.Context, no_update: bool) -> None:
    """Lenovo Legion hardware control suite for Ubuntu (fans, power, GPU, HDR)."""
    ctx.ensure_object(dict)["no_update"] = no_update
    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            _ensure_installed_interactive(no_update, reexec_args=[])
            from legionctl.tui import run_tui

            run_tui()
        else:
            click.echo(ctx.get_help())


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Output complete telemetry as JSON.")
def status(as_json: bool) -> None:
    """Show live hardware telemetry and current settings."""
    client = LegionClient()
    snap = client.get_snapshot()
    daemon_ok = snap.daemon_running or client.daemon_available()
    if as_json:
        data = snap.to_dict()
        data["daemon_connected"] = daemon_ok
        click.echo(json.dumps(data, indent=2))
        return

    render_status(console, snap, daemon_ok)


# --- Thermal Mode ---
@main.command()
@click.argument("target", required=False)
def mode(target: str | None) -> None:
    """Get or set thermal mode (quiet | balanced | performance | extreme | custom)."""
    client = LegionClient()
    if target is None:
        m, raw, choices = client.get_thermal_mode()
        console.print(f"Current mode: [bold magenta]{m}[/] ({raw}) — available: {', '.join(choices)}")
        return
    _run_action(lambda: console.print(f"[green]Thermal mode set to:[/] [bold]{client.set_thermal_mode(target)}[/]"))


# --- Fan Group ---
@main.group()
def fan() -> None:
    """Control fan speeds, fan table steps, full-speed mode, and custom fan curves."""


@fan.command("status")
def fan_status() -> None:
    client = LegionClient()
    pf = client.get_fan_status()
    for f in pf.fans:
        tgt = "Auto" if not f.target_rpm else f"{f.target_rpm} RPM"
        console.print(f"{f.label}: [bold]{f.rpm} RPM[/] (target: {tgt}, range {f.min_rpm}..{f.max_rpm})")
    console.print(f"Full Speed: {fmt_bool(pf.fan_full_speed)}")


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


@fan.command("table")
@click.argument("steps", nargs=-1, required=True)
def fan_table(steps: tuple[str, ...]) -> None:
    """Set raw 10-step EC fan table ('auto' or 10 integers in 1..10)."""
    client = LegionClient()

    def _do() -> None:
        if len(steps) == 1 and steps[0].strip().lower() in ("auto", "reset", "0"):
            client.set_fan_table(None, auto=True)
            console.print("[green]Fan table reset to Auto.[/]")
            return
        if len(steps) != 10:
            raise click.UsageError("Provide 'auto' or exactly 10 step integers (1..10).")
        parsed = [int(s) for s in steps]
        applied = client.set_fan_table(parsed, auto=False)
        console.print(f"[green]Fan table steps set to:[/] {applied}")

    _run_action(_do)


@fan.command("fullspeed")
@click.argument("state")
def fan_fullspeed(state: str) -> None:
    """Toggle hardware Fan Full Speed / Max Cooling (on | off)."""
    en = _parse_bool(state)
    client = LegionClient()
    _run_action(lambda: (client.set_fan_full_speed(en), console.print(f"[green]Fan Full Speed set to {'ON' if en else 'OFF'}.[/]")))


@fan.command("curve")
@click.argument("action", type=click.Choice(["show", "enable", "disable", "set"]))
@click.option("--cpu", "cpu_spec", default=None, help="Comma-separated CPU points, e.g. '45:1800,65:3000,85:4800'.")
@click.option("--gpu", "gpu_spec", default=None, help="Comma-separated GPU points, e.g. '45:1800,65:3200,80:4900'.")
@click.option("--hysteresis", type=int, default=None, help="Down-ramp temperature hysteresis in °C.")
def fan_curve(action: str, cpu_spec: str | None, gpu_spec: str | None, hysteresis: int | None) -> None:
    """Show, enable, disable, or edit the daemon custom fan curve."""
    client = LegionClient()
    if action == "show":
        snap = client.get_snapshot(include_display=False)
        fc = snap.fan_curve
        console.print(f"Custom Fan Curve: {fmt_bool(fc.enabled)} (hysteresis {fc.hysteresis_c}°C)")
        console.print("  CPU:", ", ".join(f"{p.temp_c}°C->{p.rpm}" for p in fc.cpu_points))
        console.print("  GPU:", ", ".join(f"{p.temp_c}°C->{p.rpm}" for p in fc.gpu_points))
        return

    cpu_points = _parse_curve_points(cpu_spec) if cpu_spec is not None else None
    gpu_points = _parse_curve_points(gpu_spec) if gpu_spec is not None else None
    if action == "set" and cpu_points is None and gpu_points is None and hysteresis is None:
        raise click.UsageError("Specify --cpu, --gpu, and/or --hysteresis with 'fan curve set'.")

    en = True if action == "enable" else (False if action == "disable" else None)

    def _do() -> None:
        res = client.update_fan_curve(
            enabled=en,
            cpu_points=cpu_points,
            gpu_points=gpu_points,
            hysteresis_c=hysteresis,
        )
        state = "enabled" if res.get("enabled") else "disabled"
        console.print(f"[green]Custom fan curve updated ({state}, hysteresis {res.get('hysteresis_c')}°C).[/]")

    _run_action(_do)


# --- CPU Group ---
@main.group()
def cpu() -> None:
    """Control CPU power limits (PL1/PL2/PL3) and thermal limits."""


@cpu.command("pl")
@click.option("--pl1", type=int, default=None, help="Sustained power limit SPL (W).")
@click.option("--pl2", type=int, default=None, help="Slow package power tracking SPPT (W).")
@click.option("--pl3", type=int, default=None, help="Fast package power tracking FPPT (W).")
@click.option("--temp-limit", type=int, default=None, help="CPU temperature limit (°C, requires legion_wmi_ext).")
@click.option("--apu-sppt", type=int, default=None, help="APU sPPT power limit (W, requires legion_wmi_ext).")
@click.option("--cross-load", type=int, default=None, help="CPU cross-load power limit (W, requires legion_wmi_ext).")
def cpu_pl(
    pl1: int | None,
    pl2: int | None,
    pl3: int | None,
    temp_limit: int | None,
    apu_sppt: int | None,
    cross_load: int | None,
) -> None:
    """Set CPU PL1/PL2/PL3 wattage and WMI extended thermal/power limits."""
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
        if apu_sppt is not None:
            client.set_cpu_ext("apu_sppt_limit", apu_sppt)
            console.print(f"[green]APU sPPT Limit set to {apu_sppt}W[/]")
        if cross_load is not None:
            client.set_cpu_ext("cpu_cross_load", cross_load)
            console.print(f"[green]CPU Cross-Load Limit set to {cross_load}W[/]")
        if all(x is None for x in (pl1, pl2, pl3, temp_limit, apu_sppt, cross_load)):
            for k, v in client.get_cpu_limits().items():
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
    """Toggle EC/WMI hardware switches (USB always-on, Fn-Lock, Camera, KBD backlight, Locks)."""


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


@system_grp.command("flip-to-start")
@click.argument("state")
def sys_flip_to_start(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_ext_toggle("flip_to_start", en), console.print(f"[green]Flip-to-Start: {'ON' if en else 'OFF'}[/]")))


# --- Daemon & TUI ---
@main.command()
@click.option("--socket", "socket_path", default=DEFAULT_SOCKET_PATH, show_default=True)
@click.option("--group", "socket_group", default=None, help="Unix group allowed to access daemon socket.")
def daemon(socket_path: str, socket_group: str | None) -> None:
    """Run the privileged legionctld background daemon."""
    from legionctl.daemon import LegionDaemon

    LegionDaemon(socket_path=socket_path, socket_group=socket_group).serve_forever()


@main.command()
@click.pass_context
def tui(ctx: click.Context) -> None:
    """Launch the interactive LegionCtl TUI dashboard."""
    no_update = bool((ctx.obj or {}).get("no_update", False))
    _ensure_installed_interactive(no_update, reexec_args=["tui"])
    from legionctl.tui import run_tui

    run_tui()


@main.command("update")
@click.option("--verbose", is_flag=True, help="Show detailed build and installation output.")
def update_cmd(verbose: bool) -> None:
    """Install or update /opt/legionctl, legion_wmi_ext.ko, hooks, and legionctld."""
    chk = check_install()
    if chk.source_dir is None:
        raise click.ClickException(
            "LegionCtl source directory not found. Set LEGIONCTL_SOURCE=/path/to/LegionCtl."
        )
    if chk.reasons:
        console.print(f"[cyan]LegionCtl:[/] {', '.join(chk.reasons)}")
    else:
        console.print("[cyan]LegionCtl:[/] Re-running install check/sync...")
    rc = run_install(chk.source_dir, quiet=not verbose)
    if rc == 0:
        wait_for_daemon(timeout_s=8.0)
    sys.exit(rc)


@main.command("help")
@click.pass_context
def help_cmd(ctx: click.Context) -> None:
    """Show CLI help message."""
    if ctx.parent is not None:
        click.echo(ctx.parent.get_help())


if __name__ == "__main__":
    main()
