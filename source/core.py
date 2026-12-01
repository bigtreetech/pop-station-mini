"""Documented PopStation mini changes and their transaction boundaries."""
import ast
import hashlib
import math
import re
from dataclasses import dataclass
from io import BytesIO
from tokenize import detect_encoding

from config_layout import SECTIONS, locate_options, plan_config, replace_spans
from i18n import message
from setup_error import SetupError, error_message

STOCK_LENGTH = 950
SET_LENGTH = 1800
STOCK_LIMIT = 1500
SET_LIMIT = 2500
SOURCE_PATH = "/home/lava/klipper/klippy/extras/filament_feed.py"
INVALID_LENGTH = message("请输入有效的正整数毫米值。", "Enter valid positive whole numbers in millimeters.")
UNSUPPORTED_DEVICE = message("此设备尚未适配，暂不能应用新设置。",
                             "Applying new settings requires a verified device configuration.")
NO_COMPATIBILITY_RULES = message("此版本未包含实机适配规则，暂不能应用新设置。",
                                  "This build has no device compatibility rules for applying new settings.")


def sha(data):
    return hashlib.sha256(data).hexdigest()


class InvalidFeedSettings(SetupError):
    pass


@dataclass(frozen=True)
class FeedSettings:
    limit: int = SET_LIMIT
    length: int = SET_LENGTH

    @classmethod
    def from_text(cls, limit, length):
        try:
            return cls(int(limit), int(length))
        except ValueError as exc:
            raise InvalidFeedSettings(INVALID_LENGTH) from exc

    def __post_init__(self):
        for value in (self.limit, self.length):
            try:
                valid = type(value) is int and value > 0 and float(value) == value
            except OverflowError:
                valid = False
            if not valid:
                raise InvalidFeedSettings(INVALID_LENGTH)
        if self.length > self.limit:
            raise InvalidFeedSettings(message("预进料距离不能超过源码上限。",
                                              "The preload length must not exceed the source limit."))


def numeric_literal(node):
    try:
        value = ast.literal_eval(node)
    except ValueError:
        return None
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return None


def source_limit_options(data):
    tree = ast.parse(data)
    matches = [
        (call, kw.value) for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute) and call.func.attr == "getfloat"
        and call.args[:1] and isinstance(call.args[0], ast.Constant)
        and call.args[0].value == "preload_length"
        for kw in call.keywords if kw.arg == "maxval"
    ]
    if len(matches) != 1:
        raise SetupError(message("无法唯一确认预进料距离的代码上限。",
                                 "Could not identify a single preload length limit in the source."))
    call, limit = matches[0]
    if numeric_literal(limit) is None or limit.lineno != limit.end_lineno:
        raise SetupError(message("源码中的预进料上限必须是单行数字。",
                                 "The preload limit in the source must be a number on a single line."))
    minimum = next((numeric_literal(kw.value) for kw in call.keywords if kw.arg == "minval"), None)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    scope = []
    enclosing = parents.get(call)
    while enclosing is not None:
        if isinstance(enclosing, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope.append(enclosing.name)
        enclosing = parents.get(enclosing)
    return limit, minimum, ".".join(reversed(scope))


def replace_source_limit(data, limit, value):
    lines = data.splitlines(keepends=True)
    pos = limit.lineno - 1
    encoding, _ = detect_encoding(BytesIO(data).readline)
    if pos and encoding == "utf-8-sig":
        encoding = "utf-8"
    # AST column offsets count UTF-8 bytes even when the source declares another encoding.
    raw = lines[pos]
    line = raw.decode(encoding).encode("utf-8")
    number = line[limit.col_offset:limit.end_col_offset]
    if number and number.isascii():
        for match in re.finditer(re.escape(number), raw):
            try:
                column = len(raw[:match.start()].decode(encoding).encode("utf-8"))
            except UnicodeError:
                continue
            if column == limit.col_offset:
                offset = sum(map(len, lines[:pos]))
                return replace_spans(data, [(offset + match.start(), offset + match.end(), str(value).encode("ascii"))])
    raise SetupError(message("无法确认源码数字的字节位置。", "Could not verify the numeric byte position in the source."))


def patch_source(data, settings=FeedSettings()):
    limit, minimum, scope = source_limit_options(data)
    if minimum is not None and settings.length < minimum:
        raise InvalidFeedSettings(message("预进料距离不能低于固件要求的 {} mm。",
                                          "The firmware requires a preload length of at least {} mm.", minimum))
    patched = replace_source_limit(data, limit, settings.limit)
    new_limit, _, new_scope = source_limit_options(patched)
    if scope != new_scope or numeric_literal(new_limit) != settings.limit:
        raise SetupError(message("修改后的源码上限预检失败。", "The staged source limit change failed validation."))
    return patched


def config_lengths(data):
    locations, _ = locate_options(data, "printer.cfg", None)
    return tuple(item.value for item in locations)


def patch_config(data, length=SET_LENGTH, *, active_lengths=None):
    return plan_config(data, length, active_lengths=active_lengths).data


@dataclass(frozen=True)
class Snapshot:
    version: str
    cfg_path: str
    source: bytes
    config: bytes
    debug: bool
    boot_id: str
    state: str
    lengths: tuple
    config_parser_sha256: str | None = None
    klipper_state: str | None = None

    def require_idle(self):
        if self.state != "idle":
            raise SetupError(message("打印机未处于已确认的空闲状态。请先结束打印、暂停任务或机器操作。",
                                     "The printer is not confirmed idle. End any print, paused job, or machine operation first."))


def matches_config_parser(snapshot, profile):
    if "config_parser_sha256" in profile:
        return (snapshot.config_parser_sha256 is not None
                and profile["config_parser_sha256"] == snapshot.config_parser_sha256)
    return profile.get("version") == snapshot.version


def supported(snapshot, profiles):
    candidates = [
        profile
        for profile in profiles
        if profile["cfg_path"] == snapshot.cfg_path and profile.get("source_scope")
        and matches_config_parser(snapshot, profile)
    ]
    if not candidates:
        return False
    try:
        limit, _, scope = source_limit_options(snapshot.source)
        candidates = [profile for profile in candidates if profile["source_scope"] == scope]
        actual = sha(snapshot.source)
        if any(actual in (profile["source_sha256"], profile["patched_source_sha256"]) for profile in candidates):
            return True
        if not candidates:
            return False
        normalized = sha(replace_source_limit(snapshot.source, limit, SET_LIMIT))
    except (SetupError, SyntaxError, UnicodeError, LookupError):
        return False
    return any(normalized == profile["patched_source_sha256"] for profile in candidates)


def unsupported_device_reason(profiles):
    return UNSUPPORTED_DEVICE if profiles else NO_COMPATIBILITY_RULES


@dataclass(frozen=True)
class ApplyPlan:
    source: bytes
    config: bytes
    includes: tuple


def plan_apply(current, profiles, settings=FeedSettings(), *, read_include=None):
    if not supported(current, profiles):
        raise SetupError(unsupported_device_reason(profiles))
    current.require_idle()
    source = patch_source(current.source, settings)
    config = plan_config(current.config, settings.length, path=current.cfg_path, active_lengths=current.lengths,
                         read_include=read_include)
    if source == current.source and config.data == current.config:
        if current.debug or (settings.limit, settings.length) == (STOCK_LIMIT, STOCK_LENGTH):
            return None
    return ApplyPlan(source, config.data, config.includes)
