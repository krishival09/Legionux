"""Shared error hierarchy for LegionCtl hardware, policy, and RPC layers."""

from __future__ import annotations


class HardwarePermissionError(PermissionError):
    """Raised when a hardware sysfs/NVML write requires root or legionctld."""


class HardwareUnsupportedError(RuntimeError):
    """Raised when a hardware control is not available on the current kernel/BIOS."""


class HardwarePolicyError(HardwareUnsupportedError):
    """Raised when an operation is blocked by active power policy (e.g. battery mode)."""


class DaemonConnectionError(ConnectionError):
    """Raised when the client cannot reach or parse a response from legionctld."""
