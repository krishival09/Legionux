# LegionCtl — Lenovo Legion Hardware Control for Ubuntu

Built from reverse-engineering **Lenovo Legion Space (`v2.1.11.33`)**, **Lenovo Legion Toolkit**, and **Ubuntu Linux Kernel 7.0**'s `lenovo_wmi_*` drivers specifically for Lenovo Legion laptops (including systems with corrupted/missing DMI serial numbers where `product_name` reports `INVALID`).

## Architecture Overview

- **Kernel Bridge (`kmod/legion_wmi_ext.c`)**: Out-of-tree GPL module exposing `/sys/kernel/legion_wmi_ext/` for `LENOVO_GAMEZONE_DATA`, `LENOVO_OTHER_METHOD`, `LENOVO_FAN_METHOD`, and `VPC2004` ACPI controls with cached GameZone capability probes and state mutex locking.
- **Core Hardware Backends (`legionctl/core/`)**:
  - `sysfs.py` + `legionctl/errors.py`: Self-healing sysfs path discovery cache and typed `HardwarePermissionError` / `HardwarePolicyError` / `HardwareUnsupportedError` hierarchy.
  - `power_fan.py` + `fan_curve.py`: Thermal presets (with battery power policy enforcement), 10-step EC fan table control, CPU PL1/PL2/PL3 & WMI limits, and `FanCurveEngine` with anchor-based cooling hysteresis.
  - `gpu.py`: Process-wide NVML handle reuse (`get_temp_c()`, power limits, Wayland-native VF OC) + WMI MUX/cTGP.
  - `display.py`: Cached GNOME Mutter `DisplayConfig` D-Bus proxy (BT2100 HDR, refresh rate, VRR) + WMI Panel Overdrive.
  - `system_ctrl.py` + `telemetry.py`: Battery conservation/normal/rapid modes, VPC2004/WMI toggles, and unified `SystemSnapshot`.
- **Daemon, Client & Frontends**: `legionctl/daemon.py` (`legionctld`), `legionctl/client.py` (`LegionClient`), `legionctl/cli.py` + `legionctl/cli_render.py`, and `legionctl/tui.py` (`LegionTUI`).

## Reverse-Engineered Hardware Map

| Control | Hardware Protocol | Interface on Ubuntu |
|---|---|---|
| Thermal Modes (`quiet`, `balanced`, `performance`, `extreme`, `custom`) | `LENOVO_GAMEZONE_DATA` (`887B54E3-DDDC-4B2C-8B88-68A26A8835D0`) | `/sys/class/platform-profile/platform-profile-1/profile` (`low-power`, `balanced`, `performance`, `max-power`, `custom`; `performance`/`extreme`/`custom` AC-only) |
| CPU/GPU Fan Speed & Manual Target (`1800..5400 RPM`) | `LENOVO_FAN_METHOD` (`92549549-4BDE-4F06-AC04-CE8BF898DBAA`, Method `6`) & `lenovo_wmi_other` | `/sys/kernel/legion_wmi_ext/fan_table` (steps `1..10`) + `hwmon` `fan{1,2}_input` |
| Custom Fan Curves | Software `FanCurveEngine` in `legionctld` | Piecewise-linear CPU (`k10temp`) & GPU (NVML `get_temp_c()`) curves with anchor hysteresis |
| Fan Full Speed (Max Cooling) | `LENOVO_OTHER_METHOD` CapID `0x04020000` + `LENOVO_FAN_METHOD` Method `2` | `/sys/kernel/legion_wmi_ext/fan_full_speed` |
| CPU Power & WMI Limits (PL1 / PL2 / PL3 / sPPT / Cross-Load) | `LENOVO_OTHER_METHOD` | `ppt_pl{1,2,3}_*` + `/sys/kernel/legion_wmi_ext/{cpu_temp_limit,apu_sppt_limit,cpu_cross_load}` |
| GPU Power Limit & Wayland-native OC | NVIDIA NVML (`libnvidia-ml.so.1`) | `nvmlDeviceSetPowerManagementLimit` (`5..115W`), `nvmlDeviceSetGpcClkVfOffset` (`0..+200 MHz`), `nvmlDeviceSetMemClkVfOffset` (`0..+400 MHz`) |
| GPU MUX / Working Mode (`hybrid`, `dgpu`, `igpu`, `auto`) | `LENOVO_GAMEZONE_DATA` Methods `40-42` (GSync) & `63-65` (iGPU) | `/sys/kernel/legion_wmi_ext/{gsync_status,igpu_mode}` |
| GPU WMI cTGP / Dynamic Boost / Temp Limit | `LENOVO_OTHER_METHOD` CapIDs `0x0202FF00`, `0x0201FF00`, `0x0203FF00` | `/sys/kernel/legion_wmi_ext/{gpu_ctgp,gpu_power_boost,gpu_temp_limit}` |
| Display HDR (BT2100), Refresh Rate & VRR | GNOME Mutter D-Bus (`org.gnome.Mutter.DisplayConfig`) | `ApplyMonitorsConfig` (`color-mode: 2` HDR / `0` SDR, `165 Hz` / `60 Hz`, `+vrr`) — **no root required** |
| Panel Overdrive (OD) | `LENOVO_GAMEZONE_DATA` Methods `49-51` / CapID `0x001A0000` | `/sys/kernel/legion_wmi_ext/overdrive` |
| Battery Modes (`conservation`, `normal`, `rapid`) | `ideapad_acpi` (`VPC2004:00`) + ACPI `GBMD` / `SBMC` (`0x07`/`0x08`) | `conservation_mode` + `/sys/kernel/legion_wmi_ext/rapid_charge` |
| System Toggles | `VPC2004:00` + `platform::kbd_backlight` + GameZone `20-25` + CapID `0x00030000` | `usb_charging`, `fn_lock`, `camera_power`, `kbd_backlight`, `win_key_lock`, `touchpad_lock`, `flip_to_start` |

## Quick Start

### 1. One-Command Launch (Auto-Installs, Updates & Opens TUI)
Once installed once (or from a checkout), just run:
```bash
legionctl
```
When run interactively in a terminal, bare `legionctl` automatically checks whether the installed `/opt/legionctl` copy, `legionctld.service`, or `legion_wmi_ext.ko` kernel module is missing or outdated. If anything needs updating, it prompts once for `sudo` via `scripts/install-system.sh`, sets up `/etc/kernel/postinst.d/legion-wmi-ext` for automatic kernel-upgrade rebuilds, restarts `legionctld`, and opens the TUI. Every subsequent `legionctl` run launches the TUI immediately with zero prompts.

- `legionctl update` (or `--verbose`) — force/inspect an install or update check
- `legionctl --no-update` — launch the TUI without checking for updates
- `legionctl help` — print CLI subcommand help

### 2. Run Without Root (Telemetry & Display HDR/Refresh Rate/VRR Only)
```bash
./bin/legionctl status
./bin/legionctl display hdr toggle
./bin/legionctl display hz 60
./bin/legionctl display hz 165
./bin/legionctl --no-update tui
```

### 3. Manual / First-Time System Setup & UEFI Secure Boot
To pre-install manually (creating `/opt/legionctl`, `legion_wmi_ext.ko`, kernel-upgrade hooks, `legionctld.service`, and `/usr/local/bin/legionctl`):
```bash
sudo ./scripts/install-system.sh
```

#### UEFI Secure Boot (If `legion_wmi_ext` Is Rejected)
If UEFI Secure Boot is enabled, the kernel rejects unsigned out-of-tree modules (`Key was rejected by service`). `install-system.sh` still installs `legionctl` and `legionctld.service` (so thermal modes, manual/curve fans, CPU PL1/PL2/PL3, GPU power/OC, and HDR/Hz/VRR work immediately). To also load `legion_wmi_ext.ko` with Secure Boot enabled, sign and enroll a Machine Owner Key (MOK):
```bash
sudo ./scripts/setup-secureboot-mok.sh
```
Reboot once and confirm **Enroll MOK -> Continue -> Yes -> (password) -> Reboot** on the blue UEFI screen.

Once installed, every CLI/TUI command (and any GUI you build later!) works cleanly without `sudo`:
```bash
legionctl tui
legionctl mode extreme
legionctl mode custom
legionctl fan set 3600
legionctl fan table 1 2 3 4 5 6 7 8 9 10
legionctl fan fullspeed on
legionctl fan curve set --cpu "45:1800,65:3000,85:4800" --hysteresis 4
legionctl fan curve enable
legionctl cpu pl --pl1 65 --pl2 85 --pl3 105 --apu-sppt 85 --cross-load 100
legionctl gpu power 115
legionctl gpu oc --core 150 --mem 200
legionctl gpu mode dgpu
legionctl nvidia status
legionctl nvidia list
legionctl nvidia update            # Safe Ubuntu official-repo update with pre-change snapshot
legionctl nvidia rollback          # Roll back to previous snapshot/branch
legionctl nvidia safe-mode on      # Switch to iGPU fallback (blacklists NVIDIA modules)
legionctl nvidia s0ix on           # Persistent S0ix modern standby / RTD3 / ReBAR settings
legionctl display hdr on
legionctl display overdrive on
legionctl battery rapid
legionctl system flip-to-start on
```

## Safe Driver Mode (Crash Recovery -> iGPU Fallback)
- **Early-boot guard (`legionctl-nvidia-guard.service`):** Runs automatically before GDM (`display-manager.service`) on every boot. If a driver fails to initialize or fatal kernel faults (`Xid 79`, `GPU has fallen off the bus`, `RmInitAdapter failed`, Secure Boot rejection) are detected, it automatically blacklists NVIDIA modules (`/etc/modprobe.d/99-legionctl-nvidia-safemode.conf`), sets `prime-select intel`, resets WMI MUX off `dgpu-only`, and lets Ubuntu boot cleanly on the AMD iGPU.
- **Runtime watchdog (`legionctld`):** Periodically verifies active dGPU health without waking RTD3-suspended GPUs, engaging Safe Mode automatically on repeated fatal NVML/PCIe failures.
- **Recovery:** Run `legionctl nvidia rollback` to restore your prior working Ubuntu `-open` driver, or `legionctl nvidia safe-mode off` to re-enable NVIDIA.

## GUI Integration (Built for Your Future GUI)
Your future GTK4 / Qt / Electron / Tauri GUI can talk directly to either:
1. **Python API:** `from legionctl.client import LegionClient` (`get_snapshot().to_dict()`, `set_thermal_mode()`, `set_gpu_oc()`, `toggle_hdr()`, etc.)
2. **Unix Socket JSON-RPC (`/run/legionctl/legionctld.sock`):** newline-delimited JSON `{"method": "set_thermal_mode", "params": {"mode": "custom"}}` -> `{"ok": true, "result": ...}`.
