"""Rich terminal rendering helpers for LegionCtl CLI status output."""

from __future__ import annotations

from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from legionctl.core.gpu import GpuProcess
from legionctl.core.nvidia_driver import (
    DriverBranch,
    DriverHistoryEntry,
    NvidiaDriverController,
    NvidiaDriverStatus,
)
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

    sm = NvidiaDriverController().get_safe_mode_state()
    if sm.safe_mode_active:
        console.print(
            Panel(
                f"[bold red]SAFE DRIVER MODE ACTIVE (iGPU Fallback)[/]\n"
                f"Reason: {sm.safe_mode_reason or 'NVIDIA crash recovery'}\n"
                f"Recovery: [bold]legionctl nvidia rollback[/]  |  Restore NVIDIA: [bold]legionctl nvidia safe-mode off[/]",
                border_style="red",
            )
        )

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


def render_nvidia_status(console: Console, st: NvidiaDriverStatus) -> None:
    """Render comprehensive NVIDIA driver, Safe Mode, and runtime/kernel settings."""
    sm = st.safe_mode
    if sm.safe_mode_active:
        console.print(
            Panel(
                f"[bold red]SAFE DRIVER MODE IS ACTIVE (Running on iGPU Fallback)[/]\n"
                f"Reason: {sm.safe_mode_reason or 'Unknown'} ({sm.activated_at or ''})\n"
                f"Next steps: [bold]legionctl nvidia rollback[/] or [bold]legionctl nvidia safe-mode off[/]",
                title="[bold red]Crash Recovery[/]",
                border_style="red",
            )
        )

    hdr = (
        f"[bold cyan]Package:[/] {st.installed_package or 'none'} ({st.installed_version or 'n/a'})  |  "
        f"[bold cyan]Loaded:[/] {st.loaded_version or '[yellow]not loaded[/]'} ({st.module_type})  |  "
        f"[bold cyan]Blackwell -open Req:[/] {'Yes' if st.requires_open_kernel else 'No'}  |  "
        f"[bold cyan]Reboot Needed:[/] {'[yellow]YES[/]' if st.reboot_required else '[green]No[/]'}"
    )
    console.print(Panel(hdr, title="[bold white]LegionCtl NVIDIA Driver Status[/]", border_style="green"))

    job = st.active_job
    if job and job.get("state") in ("running", "ok", "failed"):
        jstate = str(job.get("state", "idle"))
        pct = float(job.get("percent") or 0.0)
        border = "cyan" if jstate == "running" else ("green" if jstate == "ok" else "red")
        filled = max(0, min(24, int(round(pct / 100.0 * 24))))
        bar = f"[{'#' * filled}{'-' * (24 - filled)}]"
        dl = job.get("download_text") or ""
        dl_part = f" | [cyan]DL:[/] {dl}" if dl else ""
        drv_from = job.get("installed_driver") or st.installed_package or "none"
        drv_to = job.get("target_driver") or ""
        arrow = f" ({drv_from} -> {drv_to})" if drv_to else ""
        elapsed = job.get("elapsed_s")
        el_part = f" | {elapsed:.1f}s" if isinstance(elapsed, (int, float)) else ""
        jline = (
            f"[bold]{job.get('action')}{arrow}[/] [{jstate.upper()}]  "
            f"{bar} {pct:5.1f}%  |  {job.get('phase', 'working')}{dl_part}{el_part}"
        )
        if job.get("current_item"):
            jline += f"\n[dim]Current:[/] {job.get('current_item')}"
        if jstate == "failed" and job.get("error"):
            jline += f"\n[red]Error:[/] {job.get('error')}"
        console.print(Panel(jline, title="[bold white]Current / Last Driver Job[/]", border_style=border))

    t_drv = Table(title="Driver Lifecycle, Repos & Safe Mode", expand=True)
    t_drv.add_column("Item", style="bold")
    t_drv.add_column("State")
    t_drv.add_column("Details", style="dim")

    upd_s = f"[yellow]Update -> {st.candidate_version or st.latest_branch}[/]" if st.update_available else "[green]Up to date[/]"
    t_drv.add_row("Installed Branch", str(st.installed_branch or "none"), f"Repo: Ubuntu Official ({upd_s})")
    t_drv.add_row("APT Hold (Pin)", f"[yellow]{len(st.held_packages)} held[/]" if st.held_packages else "[dim]Unheld[/]", ", ".join(st.held_packages[:4]))
    t_drv.add_row("Secure Boot", fmt_bool(st.secure_boot_enabled), "Ubuntu HWE prebuilt signed modules")
    t_drv.add_row("Safe Driver Mode", "[bold red]ACTIVE (iGPU)[/]" if sm.safe_mode_active else "[green]Normal[/]", f"Watchdog: {'ON' if sm.watchdog_enabled else 'OFF'}")
    t_drv.add_row("Rollback Snapshots", str(st.history_count), f"Last rollback target: {st.last_rollback_target or 'n/a'}")
    console.print(t_drv)

    t_set = Table(title="Runtime & Persistent Kernel Module Settings", expand=True)
    t_set.add_column("Setting", style="bold")
    t_set.add_column("Current / Live")
    t_set.add_column("Configured Drop-in (Reboot)", style="dim")

    mp = st.configured_modprobe
    t_set.add_row("PRIME Profile", str(st.prime_mode or "n/a"), "on-demand | nvidia | intel")
    t_set.add_row("Notebook Dynamic Boost", f"enabled={fmt_bool(st.dynamic_boost_enabled)} active={fmt_bool(st.dynamic_boost_active)}", "nvidia-powerd.service")
    t_set.add_row("Persistence / Compute Mode", f"{fmt_bool(st.persistence_mode)} / {st.compute_mode or 'n/a'}", "Immediate NVML")
    t_set.add_row(
        "Runtime D3 (RTD3)",
        str(st.rtd3_status or f"val={st.live_params.get('DynamicPowerManagement', 'n/a')}"),
        f"mode={mp.dynamic_power_management if mp.dynamic_power_management is not None else 'default'} vram={mp.dynamic_power_vram_threshold if mp.dynamic_power_vram_threshold is not None else 'default'}MB",
    )
    t_set.add_row(
        "S0ix Modern Standby",
        f"{st.s0ix_status or 'n/a'} (supported={st.s0ix_supported})",
        fmt_bool(mp.enable_s0ix) if mp.enable_s0ix is not None else "default",
    )
    t_set.add_row(
        "PCIe Resizable BAR",
        fmt_bool(bool(st.live_params["EnableResizableBar"])) if "EnableResizableBar" in st.live_params else "n/a",
        fmt_bool(mp.enable_rebar) if mp.enable_rebar is not None else "default",
    )
    t_set.add_row(
        "Preserve VRAM on Suspend",
        fmt_bool(bool(st.live_params["PreserveVideoMemoryAllocations"])) if "PreserveVideoMemoryAllocations" in st.live_params else "n/a",
        fmt_bool(mp.preserve_vram) if mp.preserve_vram is not None else "default",
    )
    t_set.add_row(
        "nvidia_drm modeset / fbdev",
        f"modeset={st.drm_params.get('modeset')} fbdev={st.drm_params.get('fbdev')}",
        f"modeset={mp.drm_modeset} fbdev={mp.drm_fbdev}",
    )
    console.print(t_set)


def render_nvidia_branches(console: Console, branches: list[DriverBranch]) -> None:
    t = Table(title="Ubuntu Official NVIDIA Driver Branches", expand=True)
    t.add_column("Branch", style="bold")
    t.add_column("Type")
    t.add_column("Candidate Version")
    t.add_column("Status")
    t.add_column("Kernel Modules / Notes", style="dim")
    for b in branches:
        tags = []
        if b.installed:
            tags.append("[bold green]INSTALLED[/]")
        if b.recommended:
            tags.append("[cyan]recommended[/]")
        if not b.compatible:
            tags.append("[red]incompatible[/]")
        t.add_row(
            b.branch,
            "open" if b.is_open else "proprietary",
            b.candidate_version or b.installed_version or "n/a",
            ", ".join(tags) or "available",
            b.kmod_package or b.note or "",
        )
    console.print(t)


def render_nvidia_history(console: Console, entries: list[DriverHistoryEntry]) -> None:
    t = Table(title="NVIDIA Driver Snapshot History", expand=True)
    t.add_column("ID", style="bold")
    t.add_column("Timestamp")
    t.add_column("Action")
    t.add_column("Branch / Version")
    t.add_column("Kernel / PRIME")
    t.add_column("Verified")
    for e in reversed(entries):
        t.add_row(
            f"#{e.id}",
            e.timestamp[:19].replace("T", " "),
            e.action,
            f"{e.branch or '?'} ({e.version or 'n/a'})",
            f"{e.kernel} / {e.prime_mode or '?'}",
            "[green]YES[/]" if e.verified else "[yellow]pending[/]",
        )
    console.print(t)


def render_nvidia_processes(console: Console, procs: list[GpuProcess]) -> None:
    if not procs:
        console.print("[dim]No active processes using the NVIDIA GPU.[/]")
        return
    t = Table(title="Active NVIDIA GPU Processes", expand=True)
    t.add_column("PID", style="bold")
    t.add_column("Kind")
    t.add_column("Process")
    t.add_column("VRAM (MiB)")
    for p in procs:
        t.add_row(str(p.pid), p.kind, p.name, str(p.used_memory_mb))
    console.print(t)


def render_nvidia_job(console: Console, job: dict[str, Any]) -> None:
    """Render live or recently completed background NVIDIA driver job progress."""
    state = str(job.get("state") or "idle")
    if state == "idle" or not job.get("job_id"):
        console.print("[dim]No NVIDIA driver job is running or recorded in this daemon session.[/]")
        return

    pct = float(job.get("percent") or 0.0)
    filled = max(0, min(30, int(round(pct / 100.0 * 30))))
    bar = f"[{'#' * filled}{'-' * (30 - filled)}]"
    border = "cyan" if state == "running" else ("green" if state == "ok" else "red")
    elapsed = job.get("elapsed_s")
    el_str = f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) else "n/a"

    lines = [
        f"[bold cyan]Job ID:[/] {job.get('job_id')}  |  [bold cyan]Action:[/] {job.get('action')}  |  "
        f"[bold cyan]State:[/] {state.upper()}  |  [bold cyan]Elapsed:[/] {el_str}",
        f"[bold cyan]Progress:[/] {bar} [bold]{pct:5.1f}%[/]  |  [bold cyan]Phase:[/] {job.get('phase') or 'working'}",
        f"[bold cyan]Driver:[/] {job.get('installed_driver') or 'none'}"
        + (f"  ->  [bold green]{job.get('target_driver')}[/]" if job.get("target_driver") else ""),
    ]
    if job.get("download_text"):
        dl_s = str(job.get("download_text"))
        if job.get("download_speed_text"):
            dl_s += f" ({job.get('download_speed_text')})"
        lines.append(f"[bold cyan]Download:[/] {dl_s}")
    if job.get("current_item"):
        lines.append(f"[bold cyan]Current Item:[/] {job.get('current_item')}")
    if job.get("detail"):
        lines.append(f"[dim]Detail:[/] {job.get('detail')}")
    if state == "failed" and job.get("error"):
        lines.append(f"[bold red]Error:[/] {job.get('error')}")
    console.print(Panel("\n".join(lines), title="[bold white]NVIDIA Background Job Status[/]", border_style=border))

    logs = job.get("logs") or []
    if logs:
        tail = "\n".join(str(x) for x in logs[-12:])
        console.print(Panel(tail, title="[dim]Recent Job Output[/]", border_style="dim"))
