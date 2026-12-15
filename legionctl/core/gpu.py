"""NVIDIA NVML GPU control (Wayland-native OC & power limit) + Lenovo WMI MUX/cTGP."""

from __future__ import annotations

import atexit
import ctypes
import threading
from dataclasses import dataclass
from typing import Any

from legionctl.config import DEFAULT_GPU_OC_MAX_CORE_MHZ, DEFAULT_GPU_OC_MAX_MEM_MHZ
from legionctl.core.sysfs import find_ext_module, read_int, write_text
from legionctl.errors import HardwarePermissionError, HardwareUnsupportedError

# NVML return codes
NVML_SUCCESS = 0
NVML_ERROR_NO_PERMISSION = 4
NVML_ERROR_NOT_SUPPORTED = 3
NVML_TEMPERATURE_GPU = 0
NVML_CLOCK_GRAPHICS = 0
NVML_CLOCK_MEM = 2


class _NvmlUtilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


@dataclass
class GpuStatus:
    name: str | None
    driver_version: str | None
    temp_c: int | None
    power_draw_w: float | None
    power_limit_w: float | None
    power_default_w: float | None
    power_min_w: float | None
    power_max_w: float | None
    gpu_clock_mhz: int | None
    mem_clock_mhz: int | None
    gpu_util_pct: int | None
    mem_used_mb: int | None
    mem_total_mb: int | None
    pstate: str | None
    core_offset_mhz: int | None
    mem_offset_mhz: int | None
    max_core_offset_mhz: int
    max_mem_offset_mhz: int
    # Lenovo WMI GPU settings (via legion_wmi_ext)
    gsync_status: int | None
    igpu_mode: int | None
    gpu_working_mode: str | None
    wmi_ctgp_w: int | None
    wmi_power_boost_w: int | None
    wmi_temp_limit_c: int | None
    wmi_gpu_to_cpu_boost_w: int | None
    ext_module_loaded: bool

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GpuStatus":
        return cls(
            name=data.get("name"),
            driver_version=data.get("driver_version"),
            temp_c=data.get("temp_c"),
            power_draw_w=data.get("power_draw_w"),
            power_limit_w=data.get("power_limit_w"),
            power_default_w=data.get("power_default_w"),
            power_min_w=data.get("power_min_w"),
            power_max_w=data.get("power_max_w"),
            gpu_clock_mhz=data.get("gpu_clock_mhz"),
            mem_clock_mhz=data.get("mem_clock_mhz"),
            gpu_util_pct=data.get("gpu_util_pct"),
            mem_used_mb=data.get("mem_used_mb"),
            mem_total_mb=data.get("mem_total_mb"),
            pstate=data.get("pstate"),
            core_offset_mhz=data.get("core_offset_mhz"),
            mem_offset_mhz=data.get("mem_offset_mhz"),
            max_core_offset_mhz=int(data.get("max_core_offset_mhz", DEFAULT_GPU_OC_MAX_CORE_MHZ)),
            max_mem_offset_mhz=int(data.get("max_mem_offset_mhz", DEFAULT_GPU_OC_MAX_MEM_MHZ)),
            gsync_status=data.get("gsync_status"),
            igpu_mode=data.get("igpu_mode"),
            gpu_working_mode=data.get("gpu_working_mode"),
            wmi_ctgp_w=data.get("wmi_ctgp_w"),
            wmi_power_boost_w=data.get("wmi_power_boost_w"),
            wmi_temp_limit_c=data.get("wmi_temp_limit_c"),
            wmi_gpu_to_cpu_boost_w=data.get("wmi_gpu_to_cpu_boost_w"),
            ext_module_loaded=bool(data.get("ext_module_loaded", False)),
        )


class _PersistentNvml:
    """Thread-safe process-wide NVML library & device handle manager."""

    _lock = threading.Lock()
    _lib: ctypes.CDLL | None = None
    _dev = ctypes.c_void_p()
    _initialized = False
    _atexit_registered = False

    @classmethod
    def acquire(cls) -> tuple[ctypes.CDLL | None, ctypes.c_void_p, bool]:
        with cls._lock:
            if not cls._atexit_registered:
                atexit.register(cls.shutdown)
                cls._atexit_registered = True
            if cls._initialized and cls._lib is not None:
                # Quick health probe in case the GPU transitioned across RTD3 suspend
                u = ctypes.c_uint()
                if cls._lib.nvmlDeviceGetTemperature(cls._dev, NVML_TEMPERATURE_GPU, ctypes.byref(u)) == NVML_SUCCESS:
                    return cls._lib, cls._dev, True
                try:
                    cls._lib.nvmlShutdown()
                except Exception:
                    pass
                cls._initialized = False
            try:
                if cls._lib is None:
                    cls._lib = ctypes.CDLL("libnvidia-ml.so.1")
                if cls._lib.nvmlInit_v2() == NVML_SUCCESS:
                    dev = ctypes.c_void_p()
                    if cls._lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev)) == NVML_SUCCESS:
                        cls._dev = dev
                        cls._initialized = True
                        return cls._lib, cls._dev, True
            except OSError:
                cls._lib = None
            cls._initialized = False
            return None, ctypes.c_void_p(), False

    @classmethod
    def shutdown(cls) -> None:
        with cls._lock:
            if cls._lib is not None and cls._initialized:
                try:
                    cls._lib.nvmlShutdown()
                except Exception:
                    pass
                cls._initialized = False


class _NvmlSession:
    def __init__(self) -> None:
        self.lib, self.dev, self.ok = _PersistentNvml.acquire()

    def close(self) -> None:
        self.ok = False

    def __enter__(self) -> "_NvmlSession":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _check_nvml_rc(rc: int, op: str) -> None:
    if rc == NVML_SUCCESS:
        return
    if rc == NVML_ERROR_NO_PERMISSION:
        raise HardwarePermissionError(
            f"NVML {op} requires root privileges. Run legionctld service or use sudo."
        )
    if rc == NVML_ERROR_NOT_SUPPORTED:
        raise HardwareUnsupportedError(f"NVML {op} is not supported in the current GPU state.")
    raise RuntimeError(f"NVML {op} failed with error code {rc}")


class GpuController:
    def get_temp_c(self) -> int | None:
        """Fast GPU temperature read via NVML without sysfs or WMI evaluations."""
        with _NvmlSession() as nv:
            if nv.ok and nv.lib:
                u = ctypes.c_uint()
                if nv.lib.nvmlDeviceGetTemperature(nv.dev, NVML_TEMPERATURE_GPU, ctypes.byref(u)) == NVML_SUCCESS:
                    return int(u.value)
        return None

    def get_status(self) -> GpuStatus:
        name = driver = pstate = None
        temp_c = gpu_clk = mem_clk = gpu_util = mem_used = mem_total = None
        pwr_draw = pwr_lim = pwr_def = pwr_min = pwr_max = None
        core_off = mem_off = None

        with _NvmlSession() as nv:
            if nv.ok and nv.lib:
                lib, dev = nv.lib, nv.dev
                buf = ctypes.create_string_buffer(96)
                if lib.nvmlDeviceGetName(dev, buf, 96) == NVML_SUCCESS:
                    name = buf.value.decode("utf-8", "replace")
                dbuf = ctypes.create_string_buffer(64)
                if lib.nvmlSystemGetDriverVersion(dbuf, 64) == NVML_SUCCESS:
                    driver = dbuf.value.decode("utf-8", "replace")

                u = ctypes.c_uint()
                if lib.nvmlDeviceGetTemperature(dev, NVML_TEMPERATURE_GPU, ctypes.byref(u)) == NVML_SUCCESS:
                    temp_c = int(u.value)
                if lib.nvmlDeviceGetPowerUsage(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pwr_draw = round(u.value / 1000.0, 2)
                if lib.nvmlDeviceGetEnforcedPowerLimit(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pwr_lim = round(u.value / 1000.0, 1)
                elif lib.nvmlDeviceGetPowerManagementLimit(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pwr_lim = round(u.value / 1000.0, 1)
                if lib.nvmlDeviceGetPowerManagementDefaultLimit(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pwr_def = round(u.value / 1000.0, 1)

                mn, mx = ctypes.c_uint(), ctypes.c_uint()
                if lib.nvmlDeviceGetPowerManagementLimitConstraints(dev, ctypes.byref(mn), ctypes.byref(mx)) == NVML_SUCCESS:
                    pwr_min = round(mn.value / 1000.0, 1)
                    pwr_max = round(mx.value / 1000.0, 1)

                if lib.nvmlDeviceGetClockInfo(dev, NVML_CLOCK_GRAPHICS, ctypes.byref(u)) == NVML_SUCCESS:
                    gpu_clk = int(u.value)
                if lib.nvmlDeviceGetClockInfo(dev, NVML_CLOCK_MEM, ctypes.byref(u)) == NVML_SUCCESS:
                    mem_clk = int(u.value)
                if lib.nvmlDeviceGetPerformanceState(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pstate = f"P{u.value}"

                util = _NvmlUtilization()
                if lib.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(util)) == NVML_SUCCESS:
                    gpu_util = int(util.gpu)
                mem = _NvmlMemory()
                if lib.nvmlDeviceGetMemoryInfo(dev, ctypes.byref(mem)) == NVML_SUCCESS:
                    mem_used = int(mem.used // (1024 * 1024))
                    mem_total = int(mem.total // (1024 * 1024))

                ci = ctypes.c_int()
                if hasattr(lib, "nvmlDeviceGetGpcClkVfOffset"):
                    if lib.nvmlDeviceGetGpcClkVfOffset(dev, ctypes.byref(ci)) == NVML_SUCCESS:
                        core_off = int(ci.value)
                if hasattr(lib, "nvmlDeviceGetMemClkVfOffset"):
                    if lib.nvmlDeviceGetMemClkVfOffset(dev, ctypes.byref(ci)) == NVML_SUCCESS:
                        mem_off = int(ci.value)

        ext = find_ext_module()
        gsync = read_int(ext / "gsync_status") if ext else None
        igpu = read_int(ext / "igpu_mode") if ext else None
        working_mode = self._decode_working_mode(gsync, igpu)

        return GpuStatus(
            name=name,
            driver_version=driver,
            temp_c=temp_c,
            power_draw_w=pwr_draw,
            power_limit_w=pwr_lim,
            power_default_w=pwr_def,
            power_min_w=pwr_min,
            power_max_w=pwr_max,
            gpu_clock_mhz=gpu_clk,
            mem_clock_mhz=mem_clk,
            gpu_util_pct=gpu_util,
            mem_used_mb=mem_used,
            mem_total_mb=mem_total,
            pstate=pstate,
            core_offset_mhz=core_off,
            mem_offset_mhz=mem_off,
            max_core_offset_mhz=DEFAULT_GPU_OC_MAX_CORE_MHZ,
            max_mem_offset_mhz=DEFAULT_GPU_OC_MAX_MEM_MHZ,
            gsync_status=gsync,
            igpu_mode=igpu,
            gpu_working_mode=working_mode,
            wmi_ctgp_w=read_int(ext / "gpu_ctgp") if ext else None,
            wmi_power_boost_w=read_int(ext / "gpu_power_boost") if ext else None,
            wmi_temp_limit_c=read_int(ext / "gpu_temp_limit") if ext else None,
            wmi_gpu_to_cpu_boost_w=read_int(ext / "gpu_to_cpu_boost") if ext else None,
            ext_module_loaded=ext is not None,
        )

    @staticmethod
    def _decode_working_mode(gsync: int | None, igpu: int | None) -> str | None:
        if gsync is None and igpu is None:
            return None
        # Live RGCN34WW polarity: GSyncState Off (0) = Hybrid; On (1) = dGPU-Only (MUX direct)
        if gsync == 1:
            return "dgpu-only (reboot if changed)"
        if igpu == 1:
            return "igpu-only"
        if igpu == 2:
            return "hybrid-auto"
        return "hybrid"

    def set_power_limit(self, watts: int) -> int:
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            mn, mx = ctypes.c_uint(), ctypes.c_uint()
            if nv.lib.nvmlDeviceGetPowerManagementLimitConstraints(
                nv.dev, ctypes.byref(mn), ctypes.byref(mx)
            ) == NVML_SUCCESS:
                min_w = int(mn.value // 1000)
                max_w = int(mx.value // 1000)
                if watts < min_w or watts > max_w:
                    raise ValueError(f"GPU power limit {watts}W out of range [{min_w}W..{max_w}W]")
            rc = nv.lib.nvmlDeviceSetPowerManagementLimit(nv.dev, ctypes.c_uint(int(watts * 1000)))
            _check_nvml_rc(rc, "SetPowerManagementLimit")
            return watts

    def set_overclock(
        self, core_mhz: int | None = None, mem_mhz: int | None = None
    ) -> tuple[int | None, int | None]:
        if core_mhz is not None and not (0 <= core_mhz <= DEFAULT_GPU_OC_MAX_CORE_MHZ):
            raise ValueError(
                f"Core offset {core_mhz} MHz outside factory-safe range [0..{DEFAULT_GPU_OC_MAX_CORE_MHZ}] MHz"
            )
        if mem_mhz is not None and not (0 <= mem_mhz <= DEFAULT_GPU_OC_MAX_MEM_MHZ):
            raise ValueError(
                f"Memory offset {mem_mhz} MHz outside factory-safe range [0..{DEFAULT_GPU_OC_MAX_MEM_MHZ}] MHz"
            )

        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            if core_mhz is not None:
                if not hasattr(nv.lib, "nvmlDeviceSetGpcClkVfOffset"):
                    raise HardwareUnsupportedError("Driver does not export nvmlDeviceSetGpcClkVfOffset")
                rc = nv.lib.nvmlDeviceSetGpcClkVfOffset(nv.dev, ctypes.c_int(int(core_mhz)))
                _check_nvml_rc(rc, "SetGpcClkVfOffset")
            if mem_mhz is not None:
                if not hasattr(nv.lib, "nvmlDeviceSetMemClkVfOffset"):
                    raise HardwareUnsupportedError("Driver does not export nvmlDeviceSetMemClkVfOffset")
                rc = nv.lib.nvmlDeviceSetMemClkVfOffset(nv.dev, ctypes.c_int(int(mem_mhz)))
                _check_nvml_rc(rc, "SetMemClkVfOffset")
        return core_mhz, mem_mhz

    def reset_overclock(self) -> None:
        self.set_overclock(0, 0)

    def set_working_mode(self, mode: str) -> str:
        """Set Lenovo MUX / GPU Working Mode via legion_wmi_ext (reboot required for MUX switch)."""
        ext = find_ext_module()
        if not ext:
            raise HardwareUnsupportedError(
                "legion_wmi_ext kernel module not loaded. Run scripts/install-system.sh first."
            )
        m = mode.strip().lower()
        if m in ("hybrid", "default"):
            write_text(ext / "gsync_status", "0")
            write_text(ext / "igpu_mode", "0")
            return "hybrid (reboot required if switching from dGPU-only)"
        if m in ("dgpu", "dgpu-only", "discrete", "gsync"):
            write_text(ext / "igpu_mode", "0")
            write_text(ext / "gsync_status", "1")
            return "dgpu-only (reboot required to switch MUX)"
        if m in ("igpu", "igpu-only"):
            write_text(ext / "gsync_status", "0")
            write_text(ext / "igpu_mode", "1")
            return "igpu-only (reboot may be required)"
        if m in ("auto", "hybrid-auto"):
            write_text(ext / "gsync_status", "0")
            write_text(ext / "igpu_mode", "2")
            return "hybrid-auto"
        raise ValueError(f"Unknown GPU mode '{mode}'. Valid: hybrid, dgpu, igpu, auto")

    def set_wmi_limit(self, name: str, value: int) -> None:
        ext = find_ext_module()
        if not ext:
            raise HardwareUnsupportedError(
                "legion_wmi_ext kernel module not loaded. Run scripts/install-system.sh first."
            )
        attr_map = {
            "ctgp": "gpu_ctgp",
            "boost": "gpu_power_boost",
            "ppab": "gpu_power_boost",
            "temp": "gpu_temp_limit",
            "temp_limit": "gpu_temp_limit",
            "gpu_to_cpu": "gpu_to_cpu_boost",
        }
        attr = attr_map.get(name.lower())
        if not attr:
            raise ValueError(f"Unknown GPU WMI setting '{name}'. Valid: ctgp, boost, temp, gpu_to_cpu")
        write_text(ext / attr, str(value))
