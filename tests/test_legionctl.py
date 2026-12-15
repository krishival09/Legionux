"""Unit and integration tests for LegionCtl core, daemon RPC, and CLI."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from click.testing import CliRunner

from legionctl import installer
from legionctl.cli import main as cli_main
from legionctl.client import LegionClient
from legionctl.config import FanCurveConfig, FanCurvePoint, LegionConfig
from legionctl.core import sysfs
from legionctl.core.fan_curve import FanCurveEngine
from legionctl.core.gpu import GpuStatus
from legionctl.core.power_fan import FanChannelStatus, PowerFanStatus, PowerLimitAttr
from legionctl.core.system_ctrl import SystemStatus
from legionctl.core.telemetry import SystemSnapshot
from legionctl.daemon import LegionDaemon
from legionctl.errors import HardwarePermissionError, HardwarePolicyError


class FanCurveEngineTests(unittest.TestCase):
    def test_gradual_cooling_eventually_ramps_down(self) -> None:
        cfg = FanCurveConfig(
            enabled=True,
            hysteresis_c=3,
            cpu_points=[FanCurvePoint(45, 1800), FanCurvePoint(65, 3800)],
            gpu_points=[],
        )
        engine = FanCurveEngine(cfg)

        # Ramp up to 65°C -> 3800 RPM (anchor=65)
        cpu_rpm, _ = engine.compute_targets(65.0, None)
        self.assertEqual(cpu_rpm, 3800)

        # Gradual 1°C/poll cooling should hold 3800 until temp <= 62°C (anchor 65 - 3 = 62)
        cpu_rpm, _ = engine.compute_targets(64.0, None)
        self.assertEqual(cpu_rpm, 3800)
        cpu_rpm, _ = engine.compute_targets(63.0, None)
        self.assertEqual(cpu_rpm, 3800)

        # Reaches 62°C (65 - 62 >= 3°C): must step down cleanly (not stay stuck!)
        cpu_rpm, _ = engine.compute_targets(62.0, None)
        self.assertEqual(cpu_rpm, 3500)

        # Immediate ramp UP should never wait for hysteresis
        cpu_rpm, _ = engine.compute_targets(65.0, None)
        self.assertEqual(cpu_rpm, 3800)

        # Reset clears anchor state
        engine.reset()
        cpu_rpm, _ = engine.compute_targets(45.0, None)
        self.assertEqual(cpu_rpm, 1800)


class ConfigTests(unittest.TestCase):
    def test_apply_patch_validates_and_sorts(self) -> None:
        cfg = LegionConfig()
        cfg.fan_curve.apply_patch(
            enabled=True,
            hysteresis_c=4,
            cpu_points=[{"temp_c": 80, "rpm": 4500}, {"temp_c": 50, "rpm": 2100}],
        )
        self.assertTrue(cfg.fan_curve.enabled)
        self.assertEqual(cfg.fan_curve.hysteresis_c, 4)
        self.assertEqual([(p.temp_c, p.rpm) for p in cfg.fan_curve.cpu_points], [(50, 2100), (80, 4500)])

        with self.assertRaises(ValueError):
            cfg.fan_curve.apply_patch(cpu_points=[{"temp_c": 150, "rpm": 3000}])

        reloaded = LegionConfig.from_dict(cfg.to_dict())
        self.assertEqual(reloaded.fan_curve.cpu_points, cfg.fan_curve.cpu_points)


class SysfsCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_root = sysfs._SYS_ROOT
        sysfs.clear_sysfs_cache()

    def tearDown(self) -> None:
        sysfs._SYS_ROOT = self._orig_root
        sysfs.clear_sysfs_cache()

    def test_sysfs_path_cache_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hw0 = root / "class" / "hwmon" / "hwmon0"
            hw0.mkdir(parents=True)
            (hw0 / "name").write_text("k10temp\n", encoding="utf-8")

            sysfs._SYS_ROOT = root
            self.assertEqual(sysfs.find_hwmon("k10temp"), hw0)

            # Cached return even without needing to re-scan unless removed
            with mock.patch.object(sysfs, "_probe_hwmon", side_effect=AssertionError("should hit cache")):
                self.assertEqual(sysfs.find_hwmon("k10temp"), hw0)

            # Remove hwmon0 -> create hwmon1: self-healing invalidation re-probes
            shutil.rmtree(hw0)
            hw1 = root / "class" / "hwmon" / "hwmon1"
            hw1.mkdir(parents=True)
            (hw1 / "name").write_text("k10temp\n", encoding="utf-8")

            self.assertEqual(sysfs.find_hwmon("k10temp"), hw1)

            # Verify kbd backlight probe does not raise when missing or present
            self.assertIsNone(sysfs.find_kbd_backlight())
            kbd = root / "class" / "leds" / "platform::kbd_backlight"
            kbd.mkdir(parents=True)
            self.assertEqual(sysfs.find_kbd_backlight(), kbd)


class DaemonClientRpcTests(unittest.TestCase):
    def _dummy_snapshot(self) -> SystemSnapshot:
        return SystemSnapshot(
            bios_version="RGCN34WW",
            kernel_release="7.0.0-test",
            power_fan=PowerFanStatus(
                thermal_mode="balanced",
                thermal_mode_raw="balanced",
                available_modes=["quiet", "balanced"],
                cpu_temp_c=45.0,
                fans=[FanChannelStatus(1, "CPU Fan", 1800, 0, 1800, 5400)],
                fan_full_speed=False,
                cpu_limits={"ppt_pl1_spl": PowerLimitAttr("ppt_pl1_spl", "PL1", 45, 45, 15, 115, 1)},
                cpu_temp_limit_c=95,
                apu_sppt_limit_w=65,
                cpu_cross_load_w=85,
                ext_module_loaded=True,
                ac_online=False,
            ),
            gpu=GpuStatus(
                "RTX 5060 Mobile", "570.0", 42, 8.5, 115.0, 100.0, 5.0, 115.0,
                210, 405, 0, 512, 8192, "P8", 0, 0, 200, 400, 0, 0, "hybrid",
                100, 15, 87, 0, True,
            ),
            displays=[],
            system=SystemStatus(80, "Discharging", 12.5, False, "conservation", True, False, True, True, False, 1, 2, True, False, False),
            fan_curve=FanCurveConfig(enabled=True),
            gpu_oc_saved=LegionConfig().gpu_oc,
        )

    def test_rpc_error_propagation_and_unified_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "legionctld.sock"
            with mock.patch("legionctl.daemon.load_config", return_value=LegionConfig()):
                daemon = LegionDaemon(socket_path=str(sock_path))

            daemon._last_curve_targets = {"cpu_target_rpm": 2300, "gpu_target_rpm": 2400, "ec_step": 4}
            daemon.pf.set_thermal_mode = mock.Mock(
                side_effect=HardwarePolicyError("disabled on battery")
            )
            daemon.pf.set_fans_auto = mock.Mock(
                side_effect=HardwarePermissionError("root required")
            )
            daemon.disp.get_overdrive = mock.Mock(return_value=True)

            # Avoid real sysfs during boot settings
            with mock.patch.object(daemon, "apply_boot_settings"), mock.patch.object(
                daemon, "_fan_curve_loop"
            ), mock.patch("legionctl.daemon.collect_snapshot", return_value=self._dummy_snapshot()):
                t = threading.Thread(target=daemon.serve_forever, daemon=True)
                t.start()
                # Wait until socket binds
                for _ in range(50):
                    if sock_path.exists():
                        break
                    threading.Event().wait(0.02)
                try:
                    client = LegionClient(socket_path=str(sock_path))

                    # 1. HardwarePolicyError MUST NOT fall through to direct_fn()
                    with mock.patch.object(client.pf, "set_thermal_mode") as direct_mode:
                        with self.assertRaises(HardwarePolicyError):
                            client.set_thermal_mode("extreme")
                        direct_mode.assert_not_called()

                    # 2. HardwarePermissionError (an OSError subclass) MUST NOT fall through!
                    with mock.patch.object(client.pf, "set_fans_auto") as direct_auto:
                        with self.assertRaises(HardwarePermissionError):
                            client.set_fans_auto()
                        direct_auto.assert_not_called()

                    # 3. get_snapshot uses daemon get_status and preserves daemon_running + curve targets
                    snap = client.get_snapshot(include_display=False)
                    self.assertTrue(snap.daemon_running)
                    self.assertEqual(snap.last_curve_targets["ec_step"], 4)
                    self.assertEqual(snap.power_fan.thermal_mode, "balanced")
                finally:
                    daemon._stop_event.set()
                    t.join(timeout=3.0)

    def test_missing_socket_falls_back_to_direct(self) -> None:
        client = LegionClient(socket_path="/tmp/nonexistent-legionctld-test.sock")
        with mock.patch.object(client.pf, "set_fans_auto") as direct_auto:
            client.set_fans_auto()
            direct_auto.assert_called_once()


class InstallerTests(unittest.TestCase):
    def test_source_fingerprint_tracks_edits_and_ignores_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "legionctl").mkdir()
            (root / "legionctl" / "__init__.py").write_text("__version__ = '1'\n", encoding="utf-8")
            (root / "legionctl" / "__pycache__").mkdir()
            (root / "legionctl" / "__pycache__" / "foo.pyc").write_bytes(b"123")

            fp1 = installer.source_fingerprint(root)
            self.assertIsNotNone(fp1)
            (root / "legionctl" / "__pycache__" / "foo.pyc").write_bytes(b"456")
            self.assertEqual(installer.source_fingerprint(root), fp1)

            (root / "legionctl" / "__init__.py").write_text("__version__ = '2'\n", encoding="utf-8")
            self.assertNotEqual(installer.source_fingerprint(root), fp1)

    def test_check_install_detects_missing_stale_and_synced_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            (src / "legionctl").mkdir(parents=True)
            (src / "scripts").mkdir(parents=True)
            (src / "legionctl" / "__init__.py").write_text("__version__ = '1'\n", encoding="utf-8")
            (src / "scripts" / "install-system.sh").write_text("#!/bin/bash\n", encoding="utf-8")

            state_file = root / "etc" / "install.json"
            mods_root = root / "lib_modules"
            kver = "7.0.0-test"
            ko = mods_root / kver / "extra" / "legion_wmi_ext.ko"
            ko.parent.mkdir(parents=True)
            ko.write_bytes(b"\x00srcversion=ABC123DEF456\x00")

            sys_mod = root / "sys_module"
            sys_mod.mkdir()
            (sys_mod / "srcversion").write_text("ABC123DEF456\n", encoding="utf-8")
            ext_sysfs = root / "ext_sysfs"
            ext_sysfs.mkdir()

            fp = installer.source_fingerprint(src)
            assert fp is not None

            with mock.patch.object(installer, "STATE_FILE", state_file), mock.patch.object(
                installer, "MODULES_ROOT", mods_root
            ), mock.patch.object(installer, "SYS_MODULE_DIR", sys_mod), mock.patch.object(
                installer, "EXT_SYSFS_DIR", ext_sysfs
            ), mock.patch.object(
                installer.os, "uname", return_value=mock.Mock(release=kver)
            ), mock.patch.dict(
                installer.os.environ, {"LEGIONCTL_SOURCE": str(src)}
            ):
                # 1. Missing install.json -> needed
                c1 = installer.check_install()
                self.assertTrue(c1.needed)

                # 2. Synced state, matching ko + daemon fingerprint -> not needed
                installer.write_install_state(str(src), kver, "loaded", path=state_file)
                with mock.patch.object(installer, "_daemon_fingerprint", return_value=(True, fp)):
                    c2 = installer.check_install()
                    self.assertFalse(c2.needed, c2.reasons)

                # 3. Daemon running outdated code -> needed
                with mock.patch.object(installer, "_daemon_fingerprint", return_value=(True, "stale-fp")):
                    c3 = installer.check_install()
                    self.assertTrue(c3.needed)

                # 4. Source code edited -> needed
                (src / "legionctl" / "__init__.py").write_text("__version__ = '2'\n", encoding="utf-8")
                with mock.patch.object(installer, "_daemon_fingerprint", return_value=(True, fp)):
                    c4 = installer.check_install()
                    self.assertTrue(c4.needed)


class CliSmokeTests(unittest.TestCase):
    def test_new_cli_commands_help_and_json_status(self) -> None:
        runner = CliRunner()
        for args in (
            [],
            ["help"],
            ["--help"],
            ["--no-update", "--help"],
            ["update", "--help"],
            ["fan", "table", "--help"],
            ["fan", "curve", "--help"],
            ["cpu", "pl", "--help"],
            ["system", "flip-to-start", "--help"],
        ):
            res = runner.invoke(cli_main, args)
            self.assertEqual(res.exit_code, 0, f"failed args={args}: {res.output}")

        dummy = DaemonClientRpcTests()._dummy_snapshot()
        with mock.patch("legionctl.cli.LegionClient.get_snapshot", return_value=dummy), mock.patch(
            "legionctl.cli.LegionClient.daemon_available", return_value=False
        ):
            res = runner.invoke(cli_main, ["status", "--json"])
            self.assertEqual(res.exit_code, 0, res.output)
            payload = json.loads(res.output)
            self.assertEqual(payload["bios_version"], "RGCN34WW")
            self.assertIn("last_curve_targets", payload)


if __name__ == "__main__":
    unittest.main()
