"""Apply and restore feeder settings with a backup on the connected device."""
import base64
import json
import math
import os
import sys
import uuid
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from config_layout import SECTIONS, locate_options
from core import (FeedSettings, InvalidFeedSettings, SetupError, Snapshot, error_message, numeric_literal, plan_apply,
                  sha, source_limit_options, supported, unsupported_device_reason)
from device import SSHUnavailable, VerificationPending
from i18n import Message, message


READING_LABELS = (
    message("源码上限", "Source limit"),
    message("左侧预进料", "Left preload"),
    message("右侧预进料", "Right preload"),
)
RECHECK_SETTINGS = message("重新检查设备设置", "Recheck device settings")
RECHECK_BEFORE_APPLY = message("请重新检查设备设置。", "Recheck the device settings before applying.")


@dataclass(frozen=True)
class PersistenceOption:
    backup_sha256: str
    marker_identity: str
    ownership_verified: bool


@dataclass(frozen=True)
class Report:
    title: Message
    readings: tuple
    note: Message | None = None
    details: Message | None = None
    tone: str = "success"
    can_apply: bool | None = None
    apply_blocker: Message | None = None
    persistence_option: PersistenceOption | None = None
    persistence_blocker: Message | None = None

    def as_message(self):
        rows = [self.title]
        rows.extend(message("{}  {}", "{}  {}", label, value)
                    for label, value in zip(READING_LABELS, self.readings))
        if self.note is not None:
            rows.append(self.note)
        if self.apply_blocker is not None and self.apply_blocker != self.note:
            rows.append(self.apply_blocker)
        template = "\n".join("{}" for _ in rows)
        return message(template, template, *rows)

    def render(self, language):
        return self.as_message().render(language)

    def __str__(self):
        return self.render("zh-CN")


class ApplyCheckError(SetupError):
    def __init__(self, report):
        super().__init__(report.note, details=report.details)
        self.report = report


def mm(value):
    if value is None:
        return message("未知", "Unknown")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return f"{value} mm"


def describe_source(source):
    try:
        limit, _, scope = source_limit_options(source)
        return numeric_literal(limit), f"{scope or '<module>'}, {limit.lineno}"
    except (SetupError, SyntaxError, UnicodeError):
        return None, message("无法确认", "Unconfirmed")


def readings(limit, lengths):
    return (mm(limit), *(mm(value) for value in lengths))


def summary(snapshot, compatible, profiles):
    outcome = (message("设备匹配适配规则", "Device matches the compatibility rules") if compatible
               else message("仅可读取。{}", "Read only. {}", unsupported_device_reason(profiles)))
    lengths = tuple(value if value is not None else message("未知", "Unknown") for value in snapshot.lengths)
    version = message("模拟固件", "Demo firmware") if snapshot.version == "demo" else (
        snapshot.version or message("未知", "Unknown"))
    parser_digest = snapshot.config_parser_sha256 or message("无法确认", "Unconfirmed")
    debug_status = message("存在", "Present") if snapshot.debug else message("不存在", "Absent")
    limit, source_location = describe_source(snapshot.source)
    source_limit = mm(limit) if limit is not None else message("无法确认", "Unconfirmed")
    return message("{}\nKlipper 版本：{}\n配置路径：{}\n源码 SHA-256：{}\n配置解析器 SHA-256：{}\n"
                   "源码预进料上限：{}\n上限所在作用域和行号：{}\n"
                   "当前预进料距离（左 / 右）：{} / {} mm\n/oem/.debug：{}",
                   "{}\nKlipper version: {}\nConfig path: {}\nSource SHA-256: {}\nConfiguration parser SHA-256: {}\n"
                   "Preload limit in source: {}\n"
                   "Source limit scope and line: {}\n"
                   "Active preload length (left / right): {} / {} mm\n/oem/.debug: {}",
                   outcome, version, snapshot.cfg_path, sha(snapshot.source), parser_digest,
                   source_limit, source_location, *lengths, debug_status)


def config_at(device, path, data, lengths):
    locations, includes = locate_options(data, path, partial(device.resolve_include, path))
    if tuple(item.value for item in locations) != lengths:
        raise SetupError(message("送料距离与定位到的配置值不一致。",
                                 "The feeder lengths do not match the located configuration values."))
    return locations, includes


def backup_data(device, before, source, config, original=None):
    original = original or before
    return json.dumps({
        "id": uuid.uuid4().hex,
        "key": device.key,
        "version": before.version,
        "config_parser_sha256": before.config_parser_sha256,
        "cfg_path": before.cfg_path,
        "lengths": list(original.lengths),
        "debug": original.debug,
        "source": base64.b64encode(original.source).decode(),
        "config": base64.b64encode(original.config).decode(),
        "source_before": sha(original.source),
        "config_before": sha(original.config),
        "source_previous": sha(before.source),
        "config_previous": sha(before.config),
        "source_after": sha(source),
        "config_after": sha(config),
    }).encode()


def legacy_backups(device):
    """Read backups made by earlier previews so existing users can still restore."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    directory = base / "BIQU" / "PopStationSetup" / sha(device.key.encode())
    for path in directory.glob("*.json"):
        yield path.read_bytes()


def matching_backup(device, current, data):
    try:
        record = json.loads(data)
        source = base64.b64decode(record["source"], validate=True)
        config = base64.b64decode(record["config"], validate=True)
        source_hash, config_hash = sha(source), sha(config)
        lengths = tuple(record["lengths"])
        debug = record["debug"]
        identity_matches = (device.key == record["key"] or
                            getattr(device, "verified_backup_sha256", None) == sha(data))
        if (
            identity_matches and (current.version, current.cfg_path) == (record["version"], record["cfg_path"])
            and current.config_parser_sha256 == record.get("config_parser_sha256", current.config_parser_sha256)
            and len(lengths) == 2
            and all(type(value) in (int, float) and math.isfinite(value) for value in lengths)
            and type(debug) is bool
            and source_hash == record.get("source_before", source_hash)
            and config_hash == record.get("config_before", config_hash)
            and sha(current.source) in (source_hash, record["source_after"], record.get("source_previous"))
            and sha(current.config) in (config_hash, record["config_after"], record.get("config_previous"))
        ):
            return replace(current, source=source, config=config, debug=debug, lengths=lengths)
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def check_persistence(device, current, data=None):
    if not current.debug:
        return message("文件持久化已关闭。", "File persistence is already off.")
    try:
        if data is None:
            data = device.read_backup()
        if not data:
            return message("设备上没有设置备份。", "There is no settings backup on the printer.")
        original = matching_backup(device, current, data)
        if original is None:
            return message("设备备份与当前设置不匹配。", "The printer backup does not match the current settings.")
        if original.debug:
            return message("应用前已开启文件持久化。", "File persistence was already on before applying.")
        marker = device.read_persistence_marker()
        if marker is None:
            return message("无法确认 /oem/.debug 是可删除的空文件。",
                           "Could not confirm that /oem/.debug is a removable empty file.")
        identity, owned = marker
        return PersistenceOption(sha(data), identity, owned)
    except (OSError, EOFError, SetupError, ValueError):
        # Checking the extra restore option should not prevent reading the feeder values.
        return message("无法核对持久化状态。请重新检查设备设置。",
                       "Could not verify file persistence. Recheck the device settings.")


def with_persistence_check(report, device, current, data=None):
    result = check_persistence(device, current, data)
    if isinstance(result, PersistenceOption):
        return replace(report, persistence_option=result)
    return replace(report, persistence_blocker=result)


def reboot_and_verify(device, before, source, config, debug, lengths, *, includes, reconnect, expected_backup,
                      allow_key_reset=False):
    try:
        device.reboot(before)
    except (SSHUnavailable, OSError, EOFError) as exc:
        if reconnect is None:
            raise VerificationPending(message("无法确认重启。请用 U1 屏幕上的地址重新检查。",
                                              "Restart could not be confirmed. Check again using the IP on the U1 screen."),
                                      details=error_message(exc)) from exc
    return device.verify(before, source, config, debug, lengths, reconnect=reconnect, includes=includes,
                         expected_backup=expected_backup, allow_key_reset=allow_key_reset)


def restore_backup(device, current, backup, progress, *, reconnect=None, expected_backup=None, remove_marker=None):
    source, config, lengths = backup.source, backup.config, backup.lengths
    debug = backup.debug or (current.debug and remove_marker is None)
    debug_retained = debug and not backup.debug
    if (current.source, current.config, current.lengths, current.debug) == (source, config, lengths, debug):
        return debug_retained, False
    _, includes = config_at(device, current.cfg_path, config, lengths)
    progress(message("正在恢复送料设置", "Restoring feeder settings"))
    device.commit(current, source, config, debug, recover=True, includes=includes,
                  marker_backup=expected_backup if remove_marker else None,
                  marker_identity=remove_marker.marker_identity if remove_marker else None)
    progress(message("正在重启并验证恢复结果", "Restarting the printer and verifying restoration"))
    reboot_and_verify(device, current, source, config, debug, lengths, includes=includes, reconnect=reconnect,
                      expected_backup=expected_backup, allow_key_reset=remove_marker is not None)
    return debug_retained, True


def marker_note(debug_retained, disable_persistence):
    if disable_persistence:
        return message("文件修改持久化已关闭，与应用前一致。",
                       "File persistence is off, matching its state before applying.")
    if debug_retained:
        return message("文件修改持久化仍开启（应用前关闭）。",
                       "File persistence remains on. It was off before applying.")
    return message("文件修改持久化状态与应用前一致。",
                   "File persistence matches its state before applying.")


def restoration_report(backup, debug_retained, title, *, can_apply=None, apply_blocker=None, disable_persistence=False):
    limit, _ = describe_source(backup.source)
    return Report(title, readings(limit, backup.lengths), marker_note(debug_retained, disable_persistence),
                  can_apply=can_apply, apply_blocker=apply_blocker)


def find_backup(device, current, data):
    backup = matching_backup(device, current, data) if data else None
    if backup is None and not device.demo:
        for data in legacy_backups(device):
            backup = matching_backup(device, current, data)
            if backup is not None:
                break
    return backup


def inspect_report(device, profiles):
    current = device.read()
    report = inspect_snapshot(device, current, profiles)
    return with_persistence_check(report, device, current)


def inspect_snapshot(device, current, profiles):
    compatible = supported(current, profiles)
    details = summary(current, compatible, profiles)
    limit, _ = describe_source(current.source)
    values = readings(limit, current.lengths)
    if current.state == "unready":
        return Report(message("打印机尚未就绪", "Printer not ready"), values,
                      details=details, tone="notice", can_apply=False,
                      apply_blocker=message("待 U1 就绪后重新检查。", "Recheck when the U1 is ready."))
    try:
        locations, _ = config_at(device, current.cfg_path, current.config, current.lengths)
    except SetupError as exc:
        return Report(message("暂不可应用", "Setup unavailable"), values, error_message(exc),
                      message("{}\n{}", "{}\n{}", details, error_message(exc)), "notice", can_apply=False,
                      apply_blocker=message("配置检查未通过，原因见下方。", "See the result below for the configuration issue."))
    positions = "\n".join(f"{name}: {item.line.path}:{item.line.number}" for name, item in zip(SECTIONS, locations))
    details = message("{}\n{}", "{}\n{}", details, positions)
    if not compatible:
        return Report(message("仅可读取", "Read only"), values, details=details, tone="notice",
                      can_apply=False, apply_blocker=unsupported_device_reason(profiles))
    if current.state != "idle":
        return Report(message("暂不可应用", "Setup temporarily unavailable"), values,
                      details=details, tone="notice", can_apply=False,
                      apply_blocker=message("打印机空闲后请重新检查。", "Recheck when the printer is idle."))
    return Report(message("可应用设置", "Ready to apply"), values, details=details, can_apply=True)


def inspect(device, profiles):
    return inspect_report(device, profiles).details


@dataclass(frozen=True)
class RestorePlan:
    current: Snapshot
    backup: Snapshot
    device_backup: bytes | None
    persistence_option: PersistenceOption | None


def prepare_restore(device):
    current = device.read()
    if current.state == "busy":
        current.require_idle()
    data = device.read_backup()
    device_backup = matching_backup(device, current, data) if data else None
    backup = device_backup or find_backup(device, current, None)
    if backup is None:
        raise SetupError(message("找不到与当前文件匹配的备份。程序未写入设备。",
                                 "No backup matches the current files. No changes were made to the printer."))
    persistence = check_persistence(device, current, data or b"")
    option = persistence if isinstance(persistence, PersistenceOption) else None
    return RestorePlan(current, backup, data, option)


def restore(device, progress, *, reconnect=None, profiles=None, disable_persistence=False, expected_persistence=None):
    plan = prepare_restore(device)
    option = plan.persistence_option
    if disable_persistence and (option is None or (expected_persistence is not None and option != expected_persistence)):
        raise SetupError(message("持久化状态或备份无法核对。请重新检查设备设置后再试。",
                                 "The persistence state or backup could not be checked. Recheck the device settings."))
    backup = plan.backup
    debug_retained, restored = restore_backup(device, plan.current, backup, progress, reconnect=reconnect,
                                              expected_backup=plan.device_backup or None,
                                              remove_marker=option if disable_persistence else None)
    can_apply = None
    apply_blocker = None
    if profiles is not None:
        if not supported(backup, profiles):
            can_apply = False
            apply_blocker = unsupported_device_reason(profiles)
        elif restored:
            can_apply = True
    report = restoration_report(backup, debug_retained,
                                message("原送料设置已恢复", "Original feeder settings restored"),
                                can_apply=can_apply, apply_blocker=apply_blocker,
                                disable_persistence=disable_persistence)
    verified = replace(backup, debug=backup.debug or debug_retained)
    return with_persistence_check(report, device, verified, plan.device_backup or b"")


def apply(device, profiles, progress, settings=FeedSettings(), *, reconnect=None):
    progress(message("正在检查打印机", "Checking the printer"))
    before = device.read()
    try:
        planned = plan_apply(before, profiles, settings, read_include=partial(device.resolve_include, before.cfg_path))
    except SetupError as exc:
        limit, _ = describe_source(before.source)
        compatible = supported(before, profiles)
        invalid_input = isinstance(exc, InvalidFeedSettings)
        blocker = RECHECK_BEFORE_APPLY if compatible else unsupported_device_reason(profiles)
        report = Report(message("设置未应用", "Settings not applied"), readings(limit, before.lengths),
                        error_message(exc), summary(before, compatible, profiles), "notice",
                        can_apply=None if invalid_input else False, apply_blocker=None if invalid_input else blocker)
        raise ApplyCheckError(with_persistence_check(report, device, before)) from exc
    values = readings(settings.limit, (settings.length, settings.length))
    if planned is None:
        report = Report(message("当前值已与目标一致", "Already configured"), values, can_apply=True)
        return with_persistence_check(report, device, before)
    source, config = planned.source, planned.config
    original = find_backup(device, before, device.read_backup())
    saved_backup = backup_data(device, before, source, config, original)
    committed = False
    try:
        progress(message("正在备份原文件并应用设置", "Backing up the original files and applying settings"))
        device.commit(before, source, config, True, backup=saved_backup, includes=planned.includes)
        committed = True
        progress(message("正在重启打印机并验证设置", "Restarting the printer and verifying settings"))
        verified = reboot_and_verify(device, before, source, config, True, (settings.length, settings.length),
                                     includes=planned.includes, reconnect=reconnect, expected_backup=saved_backup)
    except VerificationPending:
        raise
    except Exception as exc:
        try:
            same_backup = device.read_backup() == saved_backup
            if same_backup:
                current = device.read()
                if matching_backup(device, current, saved_backup) is None:
                    raise SetupError(message("备份与当前固件或文件不匹配，已停止恢复。",
                                             "The backup does not match the current firmware or files. Restoration was stopped."))
                debug_retained, _ = restore_backup(device, current, before, progress, reconnect=reconnect,
                                                   expected_backup=saved_backup)
            elif committed:
                raise SetupError(message("设备备份已在操作期间发生变化。",
                                         "The backup on the printer changed during the operation."))
        except VerificationPending as pending:
            raise VerificationPending(message("应用验证失败，原送料设置的恢复仍待验证。",
                                              "Setup verification failed. Verification of the restoration is still pending."),
                                      details=pending.details) from exc
        except Exception as restore_error:
            raise SetupError(message("应用未完成。{}\n自动恢复未完成。{}",
                                     "Setup did not complete. {}\nAutomatic restoration did not complete. {}",
                                     error_message(exc), error_message(restore_error))) from exc
        if not same_backup:
            raise
        report = restoration_report(before, debug_retained, message(
            "已恢复本次应用前的送料设置", "Feeder settings restored to their values before this attempt"))
        raise SetupError(message("{}\n\n{}", "{}\n\n{}", error_message(exc), report.as_message())) from exc
    note = None if device.demo else message("请在 U1 面板逐路试进料。", "Test each feed path from the U1 screen.")
    report = Report(message("设置已应用", "Settings applied"), values, note, can_apply=True)
    return with_persistence_check(report, device, verified, saved_backup)
