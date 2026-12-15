# LegionCtl — Lenovo Legion Hardware Control for Ubuntu

Built from reverse-engineering **Lenovo Legion Space (`v2.1.11.33`)**, **Lenovo Legion Toolkit**, and **Ubuntu Linux Kernel 7.0**'s `lenovo_wmi_*` drivers specifically for Lenovo Legion laptops (including systems with corrupted/missing DMI serial numbers where `product_name` reports `INVALID`).

## Reverse-Engineered Hardware Map

| Control | Hardware Protocol | Interface on Ubuntu |
|---|---|---|
| Thermal Modes (`quiet`, `balanced`, `performance`, `extreme`, `custom`) | `LENOVO_GAMEZONE_DATA` (`887B54E3-DDDC-4B2C-8B88-68A26A8835D0`) | `/sys/class/platform-profile/platform-profile-1/profile` (`low-power`, `balanced`, `performance`, `max-power`, `custom`) |
| CPU/GPU Fan Speed & Manual Target (`1800..5400 RPM`) | `LENOVO_OTHER_METHOD` (`DC2A8805-3A8C-41BA-A6F7-092E0089CD3B`) | `hwmon` (`lenovo_wmi_other`): `fan{1,2}_input`, `fan{1,2}_target` (`0` = auto) |
| Custom Fan Curves | Software `FanCurveEngine` in `legionctld` | Piecewise-linear CPU (`k10temp`) & GPU (NVML) curves with hysteresis |
| Fan Full Speed (Max Cooling) | `LENOVO_OTHER_METHOD` Method `17/18`, CapID `0x04020000` | `/sys/kernel/legion_wmi_ext/fan_full_speed` |
| CPU Power Limits (PL1 / PL2 / PL3) | `LENOVO_OTHER_METHOD` | `/sys/class/firmware-attributes/lenovo-wmi-other-0/attributes/ppt_pl{1,2,3}_*` |
| GPU Power Limit & Wayland-native OC | NVIDIA NVML (`libnvidia-ml.so.1`) | `nvmlDeviceSetPowerManagementLimit` (`5..115W`), `nvmlDeviceSetGpcClkVfOffset` (`0..+200 MHz`), `nvmlDeviceSetMemClkVfOffset` (`0..+400 MHz`) |
| GPU MUX / Working Mode (`hybrid`, `dgpu`, `igpu`, `auto`) | `LENOVO_GAMEZONE_DATA` Methods `40-42` (GSync) & `63-65` (iGPU) | `/sys/kernel/legion_wmi_ext/{gsync_status,igpu_mode}` |
| GPU WMI cTGP / Dynamic Boost / Temp Limit | `LENOVO_OTHER_METHOD` CapIDs `0x0202FF00`, `0x0201FF00`, `0x0203FF00` | `/sys/kernel/legion_wmi_ext/{gpu_ctgp,gpu_power_boost,gpu_temp_limit}` |
| Display HDR (BT2100), Refresh Rate & VRR | GNOME Mutter D-Bus (`org.gnome.Mutter.DisplayConfig`) | `ApplyMonitorsConfig` (`color-mode: 2` HDR / `0` SDR, `165 Hz` / `60 Hz`, `+vrr`) — **no root required** |
| Panel Overdrive (OD) | `LENOVO_GAMEZONE_DATA` Methods `49-51` / CapID `0x001A0000` | `/sys/kernel/legion_wmi_ext/overdrive` |
| Battery Modes (`conservation`, `normal`, `rapid`) | `ideapad_acpi` (`VPC2004:00`) + ACPI `GBMD` / `SBMC` (`0x07`/`0x08`) | `conservation_mode` + `/sys/kernel/legion_wmi_ext/rapid_charge` |
| System Toggles | `VPC2004:00` + `platform::kbd_backlight` + GameZone `20-25` | `usb_charging`, `fn_lock`, `camera_power`, `kbd_backlight`, `win_key_lock`, `touchpad_lock` |

## Quick Start

### 1. Run Immediately (No Root Required for Telemetry & HDR/Refresh Rate/VRR)
```bash
./bin/legionctl status
./bin/legionctl display hdr toggle
./bin/legionctl display hz 60
./bin/legionctl display hz 165
./bin/legionctl tui
```

### 2. Enable Full Hardware Control Without `sudo` (One-Time Setup)
This installs the companion kernel module (`legion_wmi_ext.ko`), the root background daemon (`legionctld.service`), and `/usr/local/bin/legionctl`:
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
legionctl fan fullspeed on
legionctl fan curve enable
legionctl cpu pl --pl1 65 --pl2 85 --pl3 105
legionctl gpu power 115
legionctl gpu oc --core 150 --mem 200
legionctl gpu mode dgpu
legionctl display hdr on
legionctl display overdrive on
legionctl battery rapid
```

## GUI Integration (Built for Your Future GUI)
Your future GTK4 / Qt / Electron / Tauri GUI can talk directly to either:
1. **Python API:** `from legionctl.client import LegionClient` (`get_snapshot().to_dict()`, `set_thermal_mode()`, `set_gpu_oc()`, `toggle_hdr()`, etc.)
2. **Unix Socket JSON-RPC (`/run/legionctl/legionctld.sock`):** newline-delimited JSON `{"method": "set_thermal_mode", "params": {"mode": "custom"}}` -> `{"ok": true, "result": ...}`.
