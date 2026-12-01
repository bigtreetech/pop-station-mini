import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from config_layout import AUTOSAVE_HEADER, Include, plan_config
from core import FeedSettings, SetupError, patch_config, patch_source, plan_apply, sha
from demo import Demo, STOCK_CONFIG, STOCK_SOURCE
from device import (DEFAULT_PASSWORD, FILTER_STATUS_SCRIPT, HostKeyChanged, Printer, SSHUnavailable,
                    VerificationPending, local_ip, marker_identity_command, transaction)
from i18n import system_language
from service import ApplyCheckError, apply, backup_data, inspect, inspect_report, matching_backup, prepare_restore, restore


@unittest.skipUnless(importlib.util.find_spec("tkinter"), "Tkinter required to import the desktop app")
class ProfileLoadingTests(unittest.TestCase):
    def test_normal_source_launch_loads_development_rules_and_packaged_launch_excludes_them(self):
        from app import load_profiles

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            released = [{"cfg_path": "/production/printer.cfg"}]
            development = [{"cfg_path": "/internal/printer.cfg"}]
            (directory / "profiles.json").write_text(json.dumps(released), encoding="utf-8")
            (directory / "development_profiles.json").write_text(json.dumps(development), encoding="utf-8")

            with patch("app.__file__", str(directory / "app.py")), patch.dict(os.environ):
                os.environ.pop("POPSTATION_PROFILES", None)
                with patch.object(sys, "frozen", False, create=True):
                    self.assertEqual(load_profiles(), released + development)
                with patch.object(sys, "frozen", True, create=True):
                    self.assertEqual(load_profiles(), released)

                os.environ["POPSTATION_PROFILES"] = str(directory / "development_profiles.json")
                self.assertEqual(load_profiles(), development)


class PatchTests(unittest.TestCase):
    def test_preserves_other_settings(self):
        source = STOCK_SOURCE + b"# maxval=1500"
        self.assertEqual(patch_source(source), source.replace(b"maxval=1500)", b"maxval=2500)"))
        config = STOCK_CONFIG.replace(b"\n", b"\r\n") + b"[other]\r\npreload_length: 950\r\n"
        self.assertEqual(patch_config(config), config.replace(b"950", b"1800", 2))

    def test_rejects_ambiguous_or_unsupported(self):
        with self.assertRaises(SetupError):
            patch_config(STOCK_CONFIG + b"preload_length: 950\n")
        with self.assertRaises(SetupError):
            patch_config(STOCK_CONFIG.replace(b"950", b"invalid", 1))
        with self.assertRaises(SetupError):
            patch_source(STOCK_SOURCE.replace(b"maxval=1500", b"maxval=LIMIT"))
        with self.assertRaises(SetupError):
            plan_apply(Demo().read(), [])

    def test_source_fingerprint_allows_changes_to_target_number_only(self):
        demo = Demo()
        snapshot = demo.read()
        changed = replace(snapshot, source=STOCK_SOURCE.replace(b"maxval=1500", b"maxval=+2_700.0"))
        self.assertIn(b"maxval=2500", plan_apply(changed, demo.profiles).source)
        for other_change in (
            replace(changed, source=changed.source.replace(b"minval=600", b"minval=601")),
            replace(changed, version="unknown"),
            replace(changed, cfg_path="/other/printer.cfg"),
        ):
            with self.subTest(snapshot=other_change), self.assertRaises(SetupError):
                plan_apply(other_change, demo.profiles)

    def test_parser_profile_matches_identical_implementation_across_versions(self):
        demo = Demo()
        digest = sha(b"verified parser")
        profile = {**demo.profiles[0], "config_parser_sha256": digest}
        current = replace(demo.read(), version="different version", config_parser_sha256=digest)
        self.assertIn(b"maxval=2500", plan_apply(current, [profile]).source)
        self.assertIsNotNone(plan_apply(replace(current, version=""), [profile]))
        for actual in (None, sha(b"changed parser")):
            with self.subTest(parser=actual), self.assertRaises(SetupError):
                plan_apply(replace(current, config_parser_sha256=actual), [profile])
        with self.assertRaises(SetupError):
            plan_apply(current, demo.profiles)

    def test_source_requires_matching_scope_and_preserves_raw_non_target_bytes(self):
        source = b"# coding: cp932\n" + STOCK_SOURCE.rstrip(b"\n") + b" # \x87\x90\n"
        patched = patch_source(source)
        self.assertEqual(patched, source.replace(b"maxval=1500", b"maxval=2500"))
        demo = Demo()
        current = replace(demo.read(), source=source)
        profile = {**demo.profiles[0], "source_sha256": sha(source), "patched_source_sha256": sha(patched)}
        self.assertEqual(plan_apply(current, [profile]).source, patched)
        with self.assertRaises(SetupError):
            plan_apply(current, [{**profile, "source_scope": "OtherClass.load"}])
        with self.assertRaises(SetupError):
            plan_apply(current, [{key: value for key, value in profile.items() if key != "source_scope"}])

    def test_config_uses_actual_sections_and_preserves_macro_text(self):
        macro = (b"[gcode_macro EXAMPLE]\n"
                 b"gcode:\n"
                 b"    {% if false %}\n"
                 b"    [filament_feed left]\n"
                 b"    preload_length: 9.50e2\n"
                 b"    {% endif %}\n")
        raw = macro + STOCK_CONFIG
        plan = plan_config(raw, 1800)
        self.assertEqual(plan.data, macro + STOCK_CONFIG.replace(b"950", b"1800"))
        self.assertEqual([item.line.number for item in plan.locations], [11, 14])
        with self.assertRaises(SetupError):
            patch_config(raw.replace(b"[filament_feed left]\npreload_length: 950\n", b"", 1))

    def test_include_override_and_save_config_target_are_blocked(self):
        root, child = "/cfg/printer.cfg", "/cfg/feed.cfg"
        before = STOCK_CONFIG + b"\n[include feed.cfg]\n"
        reader = lambda _parent, _pattern: ((child, b"[filament_feed left]\npreload_length: 950\n"),)
        with self.assertRaisesRegex(SetupError, "/cfg/feed.cfg:2"):
            plan_config(before, 1800, path=root, read_include=reader)
        hidden = lambda _parent, _pattern: ((child, b"[filament_feed left]\npreload_length\xc2\xa0: 950\n"),)
        with self.assertRaisesRegex(SetupError, "被其他定义覆盖"):
            plan_config(before, 950, path=root, read_include=hidden)
        included = before.replace(b"[filament_feed left]\npreload_length: 950\n", b"")
        with self.assertRaisesRegex(SetupError, "/cfg/feed.cfg"):
            plan_config(included, 1800, path=root, read_include=reader)
        autosave = AUTOSAVE_HEADER + b"#*# [filament_feed right]\n#*# preload_length = 950\n"
        with self.assertRaises(SetupError):
            plan_config((STOCK_CONFIG + autosave).replace(b"\n", b"\r\n"), 1800)

    def test_unrelated_includes_and_autosave_stay_byte_identical(self):
        root, child = "/cfg/printer.cfg", "/cfg/extra.cfg"
        prefix = b"[include extra.cfg]\r\n"
        autosave = (AUTOSAVE_HEADER + b"#*# [bed_mesh default]\n#*# points =\n#*# \t1, 2\n").replace(b"\n", b"\r\n")
        raw = prefix + STOCK_CONFIG.replace(b"\n", b"\r\n") + autosave
        files = ((child, b"[other]\npreload_length: 1700\n"),)
        plan = plan_config(raw, 1800, path=root, read_include=lambda _parent, _pattern: files)
        self.assertEqual(plan.includes, (Include(root, "extra.cfg", files),))
        self.assertEqual(plan.data, prefix + STOCK_CONFIG.replace(b"950", b"1800").replace(b"\n", b"\r\n") + autosave)

    def test_unreloaded_manual_config_blocks_writes(self):
        demo = Demo()
        before = demo.read()
        changed = replace(before, config=before.config.replace(b"950", b"1250", 1))
        with self.assertRaisesRegex(SetupError, "与配置文件不一致"):
            plan_apply(changed, demo.profiles)

    def test_lan_ip(self):
        self.assertEqual(local_ip(" 192.168.8.5 "), "192.168.8.5")
        for value in ("localhost", "127.0.0.1", "8.8.8.8", "10.0.0.0", "192.168.1.3:22"):
            with self.subTest(value=value), self.assertRaises(SetupError):
                local_ip(value)

    def test_validates_custom_preload_values(self):
        self.assertEqual(FeedSettings.from_text("2700", "2100"), FeedSettings(2700, 2100))
        for limit, length in (("", "2000"), ("2500", "2.5"), ("-1", "2000"), ("2400", "2500"), ("2500", "0")):
            with self.subTest(limit=limit, length=length), self.assertRaises(SetupError):
                FeedSettings.from_text(limit, length)
        with self.assertRaisesRegex(SetupError, "600"):
            plan_apply(Demo().read(), Demo().profiles, FeedSettings(1500, 599))


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.device = Demo()
        self.progress = lambda _message: None

    def apply(self, settings=FeedSettings()):
        return apply(self.device, self.device.profiles, self.progress, settings)

    def test_inspect_reports_the_source_limit_without_a_profile(self):
        original = self.device.read()
        source = original.source.replace(b"maxval=1500", b"maxval=2675.5")
        self.device.snapshot = replace(original, source=source)
        result = inspect(self.device, [])
        self.assertIn("源码预进料上限：2675.5 mm", result.render("zh-CN"))
        self.assertIn("Preload limit in source: 2675.5 mm", result.render("en"))
        self.assertIn("Active preload length (left / right): 950 / 950 mm", result.render("en"))
        self.assertIn("/oem/.debug: Absent", result.render("en"))
        self.device.snapshot = replace(original, source=original.source.replace(b"maxval=1500", b"maxval=LIMIT"))
        self.assertIn("Preload limit in source: Unconfirmed", inspect(self.device, []).render("en"))

    def test_apply_repeat_restore(self):
        applied_report = self.apply()
        self.assertIn("设置已应用", str(applied_report))
        self.assertTrue(applied_report.can_apply)
        self.assertEqual(self.device.read().lengths, (1800, 1800))
        applied = self.device.read()
        backup = self.device.read_backup()
        self.assertTrue(backup)
        repeated = self.apply()
        self.assertIn("Already configured", repeated.render("en"))
        self.assertTrue(repeated.can_apply)
        self.assertEqual(self.device.read(), applied)
        self.assertEqual(self.device.read_backup(), backup)
        restored = restore(self.device, self.progress, profiles=self.device.profiles)
        self.assertIn("已恢复", str(restored))
        self.assertTrue(restored.can_apply)
        self.assertEqual(restored.readings, ("1500 mm", "950 mm", "950 mm"))
        self.assertIn("File persistence remains on", restored.render("en"))
        self.assertTrue(self.device.read().debug)
        self.assertEqual(self.device.read().source, STOCK_SOURCE)
        self.assertEqual(self.device.read().config, STOCK_CONFIG)

    def test_unverified_device_distinguishes_reading_from_a_blocked_apply(self):
        before = self.device.read()
        read = inspect_report(self.device, [])
        self.assertEqual(read.title.render("zh-CN"), "仅可读取")
        self.assertFalse(read.can_apply)
        self.assertIn("此版本未包含实机适配规则", read.apply_blocker.render("zh-CN"))
        self.assertIn("此版本未包含实机适配规则", read.details.render("zh-CN"))
        with patch.object(self.device, "commit") as commit, self.assertRaises(ApplyCheckError) as blocked:
            apply(self.device, [], self.progress)
        commit.assert_not_called()
        self.assertEqual(blocked.exception.report.title.render("zh-CN"), "设置未应用")
        self.assertFalse(blocked.exception.report.can_apply)
        self.assertEqual(blocked.exception.report.readings, read.readings)
        self.assertIsNotNone(blocked.exception.report.details)
        self.assertEqual(self.device.read(), before)

    def test_inspection_shows_a_compatible_busy_device_cannot_apply_now(self):
        self.assertTrue(inspect_report(self.device, self.device.profiles).can_apply)
        self.device.snapshot = replace(self.device.read(), state="busy")
        report = inspect_report(self.device, self.device.profiles)
        self.assertEqual(report.title.render("zh-CN"), "暂不可应用")
        self.assertFalse(report.can_apply)
        self.device.snapshot = replace(self.device.read(), state="unready", lengths=(None, None))
        report = inspect_report(self.device, self.device.profiles)
        self.assertEqual(report.title.render("zh-CN"), "打印机尚未就绪")
        self.assertFalse(report.can_apply)

    def test_firmware_minimum_rejection_leaves_the_inputs_editable(self):
        with patch.object(self.device, "commit") as commit, self.assertRaises(ApplyCheckError) as blocked:
            self.apply(FeedSettings(1500, 599))
        commit.assert_not_called()
        self.assertIsNone(blocked.exception.report.can_apply)

    def test_inspection_blocks_apply_when_file_values_differ_from_active_values(self):
        self.device.snapshot = replace(self.device.read(), lengths=(800, 950))
        self.assertFalse(inspect_report(self.device, self.device.profiles).can_apply)

    def test_restoration_preserves_the_reason_new_settings_are_blocked(self):
        self.apply()
        report = restore(self.device, self.progress, profiles=[])
        self.assertEqual(report.readings, ("1500 mm", "950 mm", "950 mm"))
        self.assertFalse(report.can_apply)
        self.assertEqual(report.apply_blocker, inspect_report(self.device, []).apply_blocker)

    def test_restore_reports_an_existing_debug_marker_unchanged(self):
        self.device.snapshot = replace(self.device.read(), debug=True)
        self.apply()
        restored = restore(self.device, self.progress)
        self.assertIn("File persistence matches its state", restored.render("en"))
        self.assertTrue(self.device.read().debug)

    def test_opt_in_can_remove_the_marker_after_restoring_feeder_settings(self):
        self.apply()
        restore(self.device, self.progress)
        plan = prepare_restore(self.device)
        self.assertTrue(plan.persistence_option.ownership_verified)
        report = restore(self.device, self.progress, disable_persistence=True,
                         expected_persistence=plan.persistence_option)
        self.assertIn("File persistence is off", report.render("en"))
        self.assertEqual(report.readings, ("1500 mm", "950 mm", "950 mm"))
        self.assertEqual(self.device.read().source, STOCK_SOURCE)
        self.assertEqual(self.device.read().config, STOCK_CONFIG)
        self.assertFalse(self.device.read().debug)
        self.assertIsNone(prepare_restore(self.device).persistence_option)

    def test_restore_can_remove_a_preexisting_marker_when_selected(self):
        self.device.snapshot = replace(self.device.read(), debug=True)
        self.apply()
        report = inspect_report(self.device, self.device.profiles)
        self.assertTrue(report.persistence_option.was_enabled_before_apply)
        self.assertIsNone(report.persistence_blocker)

        restored = restore(self.device, self.progress, disable_persistence=True,
                           expected_persistence=report.persistence_option)
        self.assertEqual(restored.readings, ("1500 mm", "950 mm", "950 mm"))
        self.assertIn("File persistence is off as requested", restored.render("en"))
        self.assertIsNone(restored.persistence_option)
        self.assertFalse(self.device.read().debug)

    def test_existing_device_backup_can_opt_in_without_marker_ownership_evidence(self):
        self.apply()
        self.device.marker_owned = False
        old_option = inspect_report(self.device, []).persistence_option
        self.assertFalse(old_option.ownership_verified)
        report = restore(self.device, self.progress, disable_persistence=True, expected_persistence=old_option)
        self.assertIsNone(report.persistence_option)
        self.assertFalse(self.device.read().debug)

    def test_inspection_explains_why_persistence_removal_is_unavailable(self):
        report = inspect_report(self.device, self.device.profiles)
        self.assertIsNone(report.persistence_option)
        self.assertIn("already off", report.persistence_blocker.render("en"))
        self.device.snapshot = replace(self.device.read(), debug=True)
        report = inspect_report(self.device, self.device.profiles)
        self.assertIsNone(report.persistence_option)
        self.assertIn("no settings backup", report.persistence_blocker.render("en"))

        self.device = Demo()
        self.apply()
        with patch.object(self.device, "read_persistence_marker", return_value=None):
            report = inspect_report(self.device, self.device.profiles)
        self.assertIsNone(report.persistence_option)
        self.assertIn("removable empty file", report.persistence_blocker.render("en"))

    def test_restore_rejects_changes_since_the_inline_option_was_shown(self):
        for field in ("backup", "marker_identity"):
            with self.subTest(field=field):
                self.device = Demo()
                self.apply()
                option = inspect_report(self.device, self.device.profiles).persistence_option
                if field == "backup":
                    self.device.backup += b" "
                else:
                    self.device.marker_identity = "replaced"
                with patch.object(self.device, "commit") as commit, self.assertRaises(SetupError):
                    restore(self.device, self.progress, disable_persistence=True, expected_persistence=option)
                commit.assert_not_called()

    def test_rollback_after_verification_failure(self):
        with patch.object(self.device, "verify", side_effect=[SetupError("模拟失败"), None]):
            with self.assertRaisesRegex(SetupError, "已恢复本次应用前的送料设置"):
                self.apply()
        self.assertEqual(self.device.read().lengths, (950, 950))

    def test_lost_contact_preserves_written_settings_and_backup_until_verification(self):
        with patch.object(self.device, "verify", side_effect=VerificationPending("address changed")), patch.object(
            self.device, "commit", wraps=self.device.commit
        ) as commit, self.assertRaises(VerificationPending):
            self.apply()
        commit.assert_called_once()
        self.assertEqual(self.device.read().lengths, (1800, 1800))
        self.assertTrue(self.device.read_backup())

    def test_apply_and_restore_resume_verification_after_address_changes(self):
        class MovingPrinter(Demo, Printer):
            verify = Printer.verify

            def __init__(self):
                Demo.__init__(self)
                Printer.__init__(self, "192.168.1.2", "", self.key)
                self.ip = self.online_ip = "192.168.1.2"
                self.addresses_after_restart = iter(("192.168.1.3", "192.168.1.4"))

            def read(self):
                if self.ip != self.online_ip:
                    raise SSHUnavailable("old address unreachable")
                return Demo.read(self)

            def reboot(self, before):
                Demo.reboot(self, before)
                self.online_ip = next(self.addresses_after_restart)

            def connection(self):
                if self.ip not in (self.online_ip, "192.168.1.98"):
                    raise SSHUnavailable("wrong SSH fingerprint")
                return Mock()

            def read_backup(self, *, client=None):
                if self.ip == "192.168.1.98":
                    return b"backup from another printer"
                return Demo.read_backup(self)

        device = MovingPrinter()
        requests = []
        replies = iter(("192.168.1.99", "192.168.1.98", "192.168.1.3", "192.168.1.4"))

        def reconnect(old_address, reason):
            requests.append((old_address, str(reason)))
            return next(replies)

        elapsed = (0, 1, 101, 102, 103)
        with patch("device.time.sleep"), patch("device.time.monotonic", side_effect=elapsed), patch.object(
            device, "commit", wraps=device.commit
        ) as commit, patch.object(device, "reboot", wraps=device.reboot) as reboot:
            result = apply(device, device.profiles, self.progress, reconnect=reconnect)
        commit.assert_called_once()
        reboot.assert_called_once()
        self.assertEqual(result.readings, ("2500 mm", "1800 mm", "1800 mm"))
        self.assertEqual(device.ip, "192.168.1.3")
        self.assertEqual(requests[:2], [("192.168.1.2", "old address unreachable"),
                                        ("192.168.1.2", "wrong SSH fingerprint")])
        self.assertEqual(requests[2][0], "192.168.1.2")
        self.assertIn("找不到本次操作使用的备份", requests[2][1])

        with patch("device.time.sleep"), patch("device.time.monotonic", side_effect=elapsed), patch.object(
            device, "commit", wraps=device.commit
        ) as commit, patch.object(device, "reboot", wraps=device.reboot) as reboot:
            result = restore(device, self.progress, reconnect=reconnect, disable_persistence=True)
        commit.assert_called_once()
        reboot.assert_called_once()
        self.assertEqual(result.readings, ("1500 mm", "950 mm", "950 mm"))
        self.assertFalse(device.read().debug)
        self.assertEqual(device.ip, "192.168.1.4")
        self.assertEqual(requests[-1], ("192.168.1.3", "old address unreachable"))

    def test_apply_and_restore_manually_changed_values_without_a_backup(self):
        original_source = STOCK_SOURCE.replace(b"maxval=1500", b"maxval=2700.0")
        original_config = STOCK_CONFIG.replace(b"preload_length: 950", b"preload_length: 1512.5 # left", 1)
        original_config = original_config.replace(b"preload_length: 950", b"PRELOAD_LENGTH = 1.62e3 ; right")
        self.device.snapshot = replace(self.device.read(), source=original_source, config=original_config,
                                       lengths=(1512.5, 1620))
        self.assertIsNone(self.device.read_backup())
        self.apply()
        updated = self.device.read()
        self.assertIn(b"maxval=2500", updated.source)
        self.assertIn(b"preload_length: 1800 # left", updated.config)
        self.assertIn(b"PRELOAD_LENGTH = 1800 ; right", updated.config)
        self.assertEqual(updated.lengths, (1800, 1800))
        restored = restore(self.device, self.progress)
        self.assertEqual(restored.readings, ("2700 mm", "1512.5 mm", "1620 mm"))
        self.assertEqual(self.device.read().source, original_source)
        self.assertEqual(self.device.read().config, original_config)
        self.assertEqual(self.device.read().lengths, (1512.5, 1620))

    def test_reapply_custom_values_and_restore_first_backup(self):
        first = FeedSettings(2600, 2100)
        self.assertIn("2600 mm", self.apply(first).render("en"))
        applied = self.device.read()
        backup = self.device.read_backup()
        self.assertIn(b"maxval=2600", applied.source)
        self.assertEqual(applied.lengths, (2100, 2100))
        self.assertTrue(inspect_report(self.device, self.device.profiles).can_apply)
        self.assertIn("Already configured", self.apply(first).render("en"))
        self.assertEqual(self.device.read(), applied)
        self.assertEqual(self.device.read_backup(), backup)

        second = FeedSettings(2800, 2200)
        with patch.object(self.device, "verify", side_effect=[SetupError("模拟失败"), None]):
            with self.assertRaisesRegex(SetupError, "已恢复本次应用前的送料设置"):
                self.apply(second)
        self.assertEqual(self.device.read().source, applied.source)
        self.assertEqual(self.device.read().lengths, (2100, 2100))
        self.apply(second)
        self.assertEqual(self.device.read().lengths, (2200, 2200))
        restore(self.device, self.progress)
        self.assertEqual(self.device.read().source, STOCK_SOURCE)
        self.assertEqual(self.device.read().config, STOCK_CONFIG)
        self.assertEqual(self.device.read().lengths, (950, 950))

    def test_busy_blocks_write_and_unrelated_change_blocks_restore(self):
        self.device.snapshot = replace(self.device.read(), state="busy")
        with self.assertRaises(SetupError):
            self.apply()
        self.assertIsNone(self.device.read_backup())
        self.device.snapshot = replace(self.device.read(), state="idle")
        self.apply()
        current = self.device.read()
        self.device.snapshot = replace(current, config=current.config + b"\n# user edit\n")
        with self.assertRaisesRegex(SetupError, "找不到"):
            restore(self.device, self.progress)

    def test_backup_failure_does_not_write_settings(self):
        initial = self.device.read()
        with patch.object(self.device, "commit", side_effect=SetupError("Backup failed")):
            with self.assertRaisesRegex(SetupError, "Backup failed"):
                self.apply()
        self.assertEqual(self.device.read(), initial)
        self.assertIsNone(self.device.read_backup())

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("sh"), "U1 transaction requires a Linux shell environment")
    def test_shell_write_and_conflict(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        source = root / "filament_feed.py"
        config = root / "printer.cfg"
        marker = root / ".debug"
        lock = root / "lock"
        backups = root / "backups"
        source.write_bytes(STOCK_SOURCE)
        config.write_bytes(STOCK_CONFIG)
        source.chmod(0o640)
        initial = replace(self.device.read(), cfg_path=str(config))
        new_source, new_config = patch_source(STOCK_SOURCE), patch_config(STOCK_CONFIG)
        backup = backup_data(self.device, initial, new_source, new_config)
        with patch.multiple("device", SOURCE_PATH=str(source), DEBUG=str(marker), LOCK=str(lock),
                            BACKUP_DIRECTORY=str(backups)):
            command = transaction(initial, new_source, new_config, True, backup=backup)
            backups.write_text("simulate an unusable backup path")
            result = subprocess.run(["sh", "-s"], input=command, text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(source.read_bytes(), STOCK_SOURCE)
            self.assertEqual(config.read_bytes(), STOCK_CONFIG)
            self.assertFalse(marker.exists())
            self.assertFalse(lock.exists())
            backups.unlink()
        result = subprocess.run(["sh", "-s"], input=command, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(source.read_bytes(), new_source)
        self.assertEqual(source.stat().st_mode & 0o777, 0o640)
        self.assertEqual(config.read_bytes(), new_config)
        self.assertTrue(marker.exists())
        owner = backups / "debug-owner"
        self.assertTrue(marker.samefile(owner))
        self.assertFalse(lock.exists())
        self.assertEqual(backups.stat().st_mode & 0o777, 0o700)
        self.assertEqual((backups / "backup.json").stat().st_mode & 0o777, 0o600)
        printer = Printer("192.168.1.2", "", self.device.key)
        with patch("device.BACKUP_DIRECTORY", str(backups)), patch.object(
            printer, "run", side_effect=lambda command, **_options: subprocess.check_output(["sh", "-c", command])
        ):
            self.assertEqual(printer.read_backup(), backup)
        result = subprocess.run(["sh", "-s"], input=command, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(config.read_bytes(), new_config)
        self.assertFalse(lock.exists())

        current = replace(initial, source=new_source, config=new_config, debug=True, lengths=(1800, 1800))
        def removal_command():
            identity = subprocess.check_output(["sh", "-c", marker_identity_command(shlex.quote(str(marker)))],
                                               text=True).strip()
            with patch.multiple("device", SOURCE_PATH=str(source), DEBUG=str(marker), LOCK=str(lock),
                                BACKUP_DIRECTORY=str(backups)):
                return transaction(current, STOCK_SOURCE, STOCK_CONFIG, False, marker_backup=backup,
                                   marker_identity=identity)

        remove = removal_command()
        marker.unlink()
        marker.touch()
        result = subprocess.run(["sh", "-s"], input=remove, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(source.read_bytes(), new_source)
        self.assertEqual(config.read_bytes(), new_config)
        self.assertTrue(marker.exists())

        inode = marker.stat().st_ino
        interrupted = removal_command().replace('removed_debug=1; rm "$debug"\ndone=1',
                                                'removed_debug=1; rm "$debug"\nfalse\ndone=1')
        result = subprocess.run(["sh", "-s"], input=interrupted, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(marker.stat().st_ino, inode)
        self.assertEqual(source.read_bytes(), new_source)
        self.assertEqual(config.read_bytes(), new_config)

        result = subprocess.run(["sh", "-s"], input=removal_command(), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(lock.exists())
        self.assertEqual(source.read_bytes(), STOCK_SOURCE)
        self.assertEqual(config.read_bytes(), STOCK_CONFIG)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("sh") and shutil.which("python3"),
                         "U1 transaction requires a Linux shell environment with python3")
    def test_shell_rejects_a_changed_include_after_planning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, config = root / "filament_feed.py", root / "printer.cfg"
            marker = root / ".debug"
            config.write_bytes(b"[include *.extra.cfg]\n" + STOCK_CONFIG)
            dependency = root / "one.extra.cfg"
            dependency.write_bytes(b"[other]\npreload_length: 950\n")
            source.write_bytes(STOCK_SOURCE)
            printer = Printer("192.168.1.2", "", self.device.key)
            original = replace(self.device.read(), cfg_path=str(config), config=config.read_bytes())

            def run_local(command, script=None, **_options):
                return subprocess.check_output(shlex.split(command), input=script.encode("utf-8"))

            with patch.object(printer, "run", side_effect=run_local):
                files = printer.resolve_include(str(config), str(config), "*.extra.cfg")
            self.assertEqual(files, ((str(dependency), dependency.read_bytes()),))
            includes = (Include(str(config), "*.extra.cfg", files),)
            with patch.object(printer, "run", side_effect=run_local):
                printer.check_includes(str(config), includes)
            changed = root / "two.extra.cfg"
            changed.write_bytes(b"[another]\nvalue: 2\n")
            with patch.object(printer, "run", side_effect=run_local), self.assertRaises(SetupError):
                printer.check_includes(str(config), includes)
            changed.unlink()
            lock = root / "lock"
            parser_file = root / "configfile.py"
            parser_file.write_bytes(b"verified parser")
            original = replace(original, config_parser_sha256=sha(parser_file.read_bytes()))
            with patch.multiple("device", SOURCE_PATH=str(source), DEBUG=str(marker), LOCK=str(lock),
                                CONFIG_PARSER_PATH=str(parser_file)):
                planned = plan_config(original.config, 1800, path=str(config), read_include=lambda *_: files)
                command = transaction(original, patch_source(STOCK_SOURCE), planned.data, True, includes=includes)
            parser_file.write_bytes(b"updated parser")
            result = subprocess.run(["sh", "-s"], input=command, text=True, capture_output=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "POPSTATION:conflict\n", ""))
            self.assertEqual(source.read_bytes(), original.source)
            self.assertEqual(config.read_bytes(), original.config)
            parser_file.write_bytes(b"verified parser")
            dependency.write_bytes(b"[other]\npreload_length: 1000\n")
            result = subprocess.run(["sh", "-s"], input=command, text=True, capture_output=True)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "POPSTATION:conflict\n", ""))
            self.assertEqual(source.read_bytes(), original.source)
            self.assertEqual(config.read_bytes(), original.config)
            self.assertFalse(marker.exists())
            self.assertFalse(lock.exists())


class ConnectionTests(unittest.TestCase):
    def test_remote_status_filter_keeps_only_the_fields_needed_for_setup(self):
        state = {"print_stats": {"state": "printing"}, "idle_timeout": {"state": "Printing"},
                 "configfile": {"settings": {"filament_feed left": {"preload_length": 950, "other": 1},
                                             "filament_feed right": {"preload_length": 1400},
                                             "gcode_macro OTHER": {"gcode": "verbose" * 1000}}}}
        response = json.dumps({"result": {"status": state}}).encode("utf-8")
        trimmed = subprocess.check_output([sys.executable, "-B", "-c", FILTER_STATUS_SCRIPT], input=response)
        self.assertNotIn(b"gcode_macro", trimmed)
        output = json.loads(trimmed)["result"]["status"]
        self.assertEqual(output["print_stats"], state["print_stats"])
        self.assertEqual(output["idle_timeout"], state["idle_timeout"])
        self.assertEqual(output["configfile"]["settings"], {"filament_feed left": {"preload_length": 950},
                                                             "filament_feed right": {"preload_length": 1400}})

    def test_connected_session_reuses_one_client_and_refreshes_after_loss(self):
        printer = Printer("192.168.1.2", "fixture", "trusted-key", username="admin")
        first, second = Mock(), Mock()
        for client in (first, second):
            client.get_transport().is_active.return_value = True
            client.get_transport().is_authenticated.return_value = True
        with patch.object(printer, "connection", side_effect=(first, second)) as handshake, patch.object(
            printer, "run", return_value=b"0\n"
        ) as command:
            printer.connect_session()
            with printer.session_context() as reading, printer.session_context() as writing:
                self.assertIs(reading, first)
                self.assertIs(writing, first)
            handshake.assert_called_once_with()
            command.assert_called_once_with("id -u", client=first)
            first.close.assert_not_called()
            first.get_transport().is_active.return_value = False
            with printer.session_context() as reconnected:
                self.assertIs(reconnected, second)
            self.assertEqual(handshake.call_count, 2)
            first.close.assert_called_once_with()
            printer.disconnect()
            self.assertFalse(printer.connected)
            self.assertFalse(printer.keep_session)
            second.close.assert_called_once_with()

    def test_account_without_root_cannot_enable_operations(self):
        printer = Printer("192.168.1.2", "fixture", "trusted-key")
        client = Mock()
        with patch.object(printer, "connection", return_value=client), patch.object(
            printer, "run", return_value=b"1000\n"
        ), self.assertRaises(SetupError):
            printer.connect_session()
        self.assertFalse(printer.connected)
        client.close.assert_called_once_with()

    def test_tcp_errors_identify_the_failed_endpoint_and_stage(self):
        printer = Printer("192.168.50.10", "", None)
        for failure, expected in ((TimeoutError(), "timed out before SSH"),
                                  (ConnectionRefusedError(), "refused the TCP connection"),
                                  (OSError("No route"), "Could not open a TCP connection")):
            with self.subTest(failure=type(failure).__name__), patch(
                "device.socket.create_connection", side_effect=failure
            ) as connect, self.assertRaises(SetupError) as result:
                printer.open_ssh_socket()
            connect.assert_called_once_with(("192.168.50.10", 22), timeout=4)
            self.assertIn("192.168.50.10:22", result.exception.args[0].render("en"))
            self.assertIn(expected, result.exception.args[0].render("en"))

    def test_snapshot_reuses_the_same_authenticated_ssh_session(self):
        printer = Printer("192.168.50.11", "", None)
        session = object()
        path = "/home/lava/printer_data/config/printer.cfg"
        info = {"klipper_path": "/home/lava/klipper", "config_file": path, "state": "ready"}
        state = {"status": {"print_stats": {"state": "standby"}, "idle_timeout": {"state": "Idle"},
                            "configfile": {"settings": {}}}}
        replies = (b"00000000-0000-0000-0000-000000000001", b"\x00" + STOCK_SOURCE, b"\x00" + STOCK_CONFIG,
                   b"a" * 64 + b"  parser", b"0")
        with patch.object(printer, "connection", return_value=nullcontext(session)) as connect, patch.object(
            printer, "moonraker", side_effect=(info, state)
        ) as api, patch.object(printer, "run", side_effect=replies) as command:
            actual = printer.read()
        connect.assert_called_once_with()
        self.assertEqual(actual.cfg_path, path)
        self.assertTrue(all(call.kwargs["client"] is session for call in api.call_args_list + command.call_args_list))

    def test_restart_timeout_reports_reachable_device_with_unchanged_boot_id(self):
        printer = Printer("192.168.50.10", "", None)
        before = Demo().read()
        with patch.object(printer, "read", return_value=before), patch("device.time.sleep"), patch(
            "device.time.monotonic", side_effect=(0, 1, 101)
        ), self.assertRaises(SetupError) as result:
            printer.verify(before, before.source, before.config, before.debug, before.lengths)
        self.assertIn("Restart verification timed out", result.exception.args[0].render("en"))
        self.assertIn("boot ID has not changed", result.exception.args[0].render("en"))

    def test_pause_does_not_connect_to_another_address_or_confirm_verification(self):
        printer = Printer("192.168.1.2", "", "trusted-key")
        before = Demo().read()
        pending = VerificationPending("lost connection", details="waiting for U1")
        with patch.object(printer, "wait_for_verification", side_effect=pending), patch.object(
            printer, "connection"
        ) as connect, self.assertRaises(VerificationPending):
            printer.verify(before, before.source, before.config, before.debug, before.lengths,
                           reconnect=lambda _address, _reason: None)
        connect.assert_not_called()
        self.assertEqual(printer.ip, "192.168.1.2")

    def test_changed_host_key_pauses_verification_without_retrying_or_accepting_it(self):
        printer = Printer("192.168.1.2", "", "original")
        before = Demo().read()
        changed = HostKeyChanged(printer.ip, printer.key, "new")
        request = Mock(return_value=None)
        with patch.object(printer, "read", side_effect=changed) as read, patch("device.time.sleep"), patch(
            "device.time.monotonic", side_effect=(0, 1)
        ), patch.object(printer, "reconnect_at") as reconnect, self.assertRaises(VerificationPending) as pending:
            printer.verify(before, before.source, before.config, before.debug, before.lengths, reconnect=request)
        read.assert_called_once_with()
        request.assert_called_once_with(printer.ip, changed)
        reconnect.assert_not_called()
        self.assertEqual(pending.exception.details, changed.details)
        self.assertEqual(printer.key, "original")

    def test_expected_key_reset_reconnects_and_verifies_the_same_backup_without_prompting(self):
        printer = Printer("192.168.1.2", DEFAULT_PASSWORD, "original")
        printer.keep_session = True
        before = replace(Demo().read(), debug=True)
        after = replace(before, debug=False, boot_id="1")
        backup = backup_data(printer, after, after.source, after.config)
        changed = HostKeyChanged(printer.ip, printer.key, "new")
        client = Mock()
        prompt = Mock()
        with patch.object(printer, "read", side_effect=[changed, after]), patch.object(
            printer, "read_backup", return_value=backup
        ), patch.object(printer, "open_root_session", return_value=client) as connect, patch(
            "device.time.sleep"
        ), patch("device.time.monotonic", side_effect=(0, 1, 2, 3)):
            actual = printer.verify(before, after.source, after.config, False, after.lengths,
                                    expected_backup=backup, reconnect=prompt, allow_key_reset=True)
        self.assertEqual(actual, after)
        connect.assert_called_once_with()
        prompt.assert_not_called()
        self.assertEqual(printer.key, "new")
        self.assertEqual(matching_backup(printer, after, backup), after)
        self.assertIsNone(matching_backup(printer, after, backup + b" "))

    def test_key_reset_rejects_a_different_backup_before_accepting_the_new_key(self):
        printer = Printer("192.168.1.2", DEFAULT_PASSWORD, "original")
        printer.keep_session = True
        client = Mock()
        changed = HostKeyChanged(printer.ip, printer.key, "new")
        with patch.object(printer, "open_root_session", return_value=client), patch.object(
            printer, "read_backup", return_value=b"another device's backup"
        ), self.assertRaises(SSHUnavailable):
            printer.reconnect_at(printer.ip, b"this operation's backup", allow_key_reset=True, changed=changed)
        client.close.assert_called_once_with()
        self.assertEqual(printer.key, "original")
        self.assertIsNone(printer.verified_backup_sha256)

    def test_key_reset_does_not_send_a_custom_password_to_an_unverified_host(self):
        printer = Printer("192.168.1.2", "custom-test-password", "original")
        printer.keep_session = True
        changed = HostKeyChanged(printer.ip, printer.key, "new")
        with patch.object(printer, "open_root_session") as connect, self.assertRaises(HostKeyChanged):
            printer.reconnect_at(printer.ip, b"this operation's backup", allow_key_reset=True, changed=changed)
        connect.assert_not_called()
        self.assertEqual(printer.key, "original")


class LanguageTests(unittest.TestCase):
    def test_default_from_windows_ui_language(self):
        if sys.platform != "win32":
            self.skipTest("Windows UI language API required")
        with patch("i18n.ctypes.windll.kernel32.GetUserDefaultUILanguage", return_value=0x0804):
            self.assertEqual(system_language(), "zh-CN")
        with patch("i18n.ctypes.windll.kernel32.GetUserDefaultUILanguage", return_value=0x040C):
            self.assertEqual(system_language(), "en")

    def test_default_from_system_locale(self):
        with patch("i18n.sys.platform", "linux"), patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}, clear=True):
            self.assertEqual(system_language(), "zh-CN")
        with patch("i18n.sys.platform", "linux"), patch.dict(
            os.environ, {"LC_ALL": "C", "LANG": "zh_CN.UTF-8", "LANGUAGE": "zh_CN"}, clear=True
        ):
            self.assertEqual(system_language(), "en")
        preferences = subprocess.CompletedProcess([], 0, stdout='(\n    "fr-FR",\n    "zh-Hans-CN"\n)')
        with patch("i18n.sys.platform", "darwin"), patch("i18n.subprocess.run", return_value=preferences):
            self.assertEqual(system_language(), "zh-CN")


if __name__ == "__main__":
    unittest.main()
