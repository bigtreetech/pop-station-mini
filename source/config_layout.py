"""Locate the feeder options using Klipper's configuration parsing rules."""
import math
import re
from configparser import Error as ConfigError, RawConfigParser
from dataclasses import dataclass
from glob import has_magic
from uuid import uuid4

from i18n import message
from setup_error import SetupError

SECTIONS = ("filament_feed left", "filament_feed right")
OPTION = "preload_length"
FIELD = re.compile(rb"([ \t]*preload_length[ \t]*[:=][ \t]*)([^#;\r\n]*?)([ \t]*(?:[#;][^\r\n]*)?)(\r\n|\n|\r)?",
                   re.IGNORECASE)
NUMBER = re.compile(rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
AUTOSAVE_HEADER = (b"\n#*# <---------------------- SAVE_CONFIG ---------------------->\n"
                   b"#*# DO NOT EDIT THIS BLOCK OR BELOW. The contents are auto-generated.\n#*#\n")
AUTOSAVE_PATTERN = re.compile(rb"(?:\r\n|\n|\r)".join(map(re.escape, AUTOSAVE_HEADER.split(b"\n"))))
MAX_CONFIG_FILES = 128
MAX_CONFIG_BYTES = 8 * 1024 * 1024
MAX_CANDIDATES = 128


@dataclass(frozen=True)
class ConfigLine:
    path: str
    number: int
    offset: int
    raw: bytes


@dataclass(frozen=True)
class OptionLocation:
    line: ConfigLine
    start: int
    end: int
    value: float


@dataclass(frozen=True)
class Include:
    parent: str
    pattern: str
    files: tuple


@dataclass(frozen=True)
class ConfigPatch:
    data: bytes
    includes: tuple
    locations: tuple


def config_lines(path, data, *, start=0, number=1):
    for raw in data.splitlines(keepends=True):
        yield ConfigLine(path, number, start, raw)
        number += 1
        start += len(raw)


def parser():
    return RawConfigParser(strict=False, inline_comment_prefixes=(";", "#"))


def parse_fragment(target, lines, path):
    if lines:
        try:
            target.read_string("\n".join(lines), source=path)
        except ConfigError as exc:
            raise SetupError(message("无法按 Klipper 规则解析配置文件 {}。",
                                     "Could not parse {} using Klipper's configuration rules.", path)) from exc


def parser_line(raw):
    try:
        return raw.rstrip(b"\r\n").split(b"#", 1)[0].decode("utf-8")
    except UnicodeError as exc:
        raise SetupError(message("配置文件必须为有效的 UTF-8。", "The configuration file must be valid UTF-8.")) from exc


def split_autosave(data):
    # Klipper reads text with universal newlines. Match the header while keeping raw offsets.
    match = AUTOSAVE_PATTERN.search(data)
    if match is None:
        if any(line.startswith(b"#*# ") for line in data.splitlines()):
            raise SetupError(message("无法识别 SAVE_CONFIG 区块。", "The SAVE_CONFIG block could not be identified."))
        return data, b"", len(data)
    regular, autosave = data[:match.start()], data[match.end():].rstrip()
    if AUTOSAVE_PATTERN.search(data, match.end()) or any(line.startswith(b"#*# ") for line in regular.splitlines()):
        raise SetupError(message("无法识别 SAVE_CONFIG 区块。", "The SAVE_CONFIG block could not be identified."))
    return regular, autosave, match.end()


def fragments(path, data, read_include):
    regular, autosave, autosave_start = split_autosave(data)
    includes = []
    resolved = {}
    file_count = 1
    byte_count = len(data)

    def expand(filename, content, visited):
        nonlocal file_count, byte_count
        buffer = []
        for line in config_lines(filename, content):
            text = parser_line(line.raw)
            match = RawConfigParser.SECTCRE.match(text)
            section = match.group("header") if match else ""
            if not section.startswith("include "):
                # Indented include headers differ between firmware parsers. Require Klipper's layout.
                if section == "" and text.lstrip().startswith("[include "):
                    raise SetupError(message("{} 第 {} 行的 include 缩进存在歧义。",
                                             "The include on line {1} of {0} has ambiguous indentation.",
                                             filename, line.number))
                buffer.append(line)
                continue
            if buffer:
                yield buffer, False
                buffer = []
            pattern = section[8:].strip()
            if read_include is None:
                raise SetupError(message("无法解析 {} 中的包含文件 {}。",
                                         "Could not resolve include {1} from {0}.", filename, pattern))
            key = (filename, pattern)
            if key not in resolved:
                if len(includes) >= MAX_CONFIG_FILES:
                    raise SetupError(message("包含指令数量超出检查限制。",
                                             "The number of include directives exceeds the inspection limit."))
                resolved[key] = tuple(read_include(filename, pattern))
                includes.append(Include(filename, pattern, resolved[key]))
            files = resolved[key]
            if not files and not has_magic(pattern):
                raise SetupError(message("{} 中的包含文件 {} 不存在。",
                                         "Include {1} from {0} does not exist.", filename, pattern))
            for child, child_data in files:
                if child in visited:
                    raise SetupError(message("检测到循环包含文件 {}。", "Recursive include detected at {}.", child))
                file_count += 1
                byte_count += len(child_data)
                if file_count > MAX_CONFIG_FILES or byte_count > MAX_CONFIG_BYTES:
                    raise SetupError(message("包含文件数量或大小超出检查限制。",
                                             "The include files exceed the inspection size or count limit."))
                yield from expand(child, child_data, visited | {child})
        if buffer:
            yield buffer, False

    result = list(expand(path, regular, {path}))
    if autosave:
        saved_lines = []
        start_line = len(data[:autosave_start].splitlines()) + 1
        for line in config_lines(path, autosave, start=autosave_start, number=start_line):
            raw = line.raw.rstrip(b"\r\n")
            if raw == b"#*#":
                saved_lines.append(ConfigLine(path, line.number, line.offset + 3, line.raw[3:]))
                continue
            if not raw.startswith(b"#*# "):
                raise SetupError(message("SAVE_CONFIG 区块包含无法确认的行。",
                                         "The SAVE_CONFIG block contains an unrecognized line."))
            saved_lines.append(ConfigLine(path, line.number, line.offset + 4, line.raw[4:]))
        if saved_lines:
            result.append((saved_lines, True))
    return result, tuple(includes)


def option_number(raw, line):
    if NUMBER.fullmatch(raw):
        value = float(raw)
        if math.isfinite(value):
            return value
    raise SetupError(message("{} 第 {} 行的预进料距离必须是单行数字。",
                             "The preload length in {} on line {} must be a number on a single line.",
                             line.path, line.number))


def locate_options(data, path, read_include):
    parts, includes = fragments(path, data, read_include)
    occurrences = {name: [] for name in SECTIONS}
    expanded = parser()
    candidates = 0
    marker = f"BIQU_POPSTATION_{uuid4().hex}".encode("ascii")
    if any(marker in line.raw for lines, _ in parts for line in lines):
        raise SetupError(message("无法确认预进料参数来源。", "The preload length sources could not be verified."))
    marker_text = marker.decode("ascii")
    for lines, autosaved in parts:
        text = [parser_line(line.raw) for line in lines]
        if autosaved:
            saved = parser()
            parse_fragment(saved, text, lines[0].path)
            if any(saved.has_option(name, OPTION) for name in SECTIONS):
                raise SetupError(message("SAVE_CONFIG 区块包含送料参数。请先确认生效来源。",
                                         "The SAVE_CONFIG block contains feeder settings. Verify which settings are active."))
            continue
        for position, line in enumerate(lines):
            option = FIELD.fullmatch(line.raw)
            if option is None:
                continue
            candidates += 1
            if candidates > MAX_CANDIDATES:
                raise SetupError(message("预进料参数候选位置过多。", "Too many candidate preload locations."))
            # Stop at this line so shadowed settings are seen before later assignments override them.
            marked_line = parser_line(option[1] + marker + option[3])
            marked = parser()
            parse_fragment(marked, text[:position] + [marked_line], line.path)
            if marked.defaults().get(OPTION) == marker_text:
                continue
            for name in SECTIONS:
                if marked.get(name, OPTION, fallback=None) == marker_text:
                    location = OptionLocation(line, line.offset + option.start(2), line.offset + option.end(2),
                                              option_number(option[2], line))
                    occurrences[name].append(location)
        parse_fragment(expanded, text, lines[0].path)

    targets = []
    for name, matches in occurrences.items():
        if len(matches) != 1:
            places = ",".join(f" {item.line.path}:{item.line.number}" for item in matches)
            raise SetupError(message("{} 的预进料参数必须有一个明确来源。{}",
                                     "{} must have one unambiguous preload length.{}", name, places))
        location = matches[0]
        if location.line.path != path:
            raise SetupError(message("{} 的预进料参数位于 {} 第 {} 行，当前只支持修改主配置中的参数。",
                                     "The preload length for {} is in {} on line {}. This layout can only be inspected.",
                                     name, location.line.path, location.line.number))
        parsed = expanded.get(name, OPTION, fallback=None)
        if parsed is None or option_number(parsed.encode("utf-8"), location.line) != location.value:
            raise SetupError(message("{} 第 {} 行的预进料参数存在多行值或覆盖。",
                                     "The preload length in {} on line {} is multiline or overridden.",
                                     location.line.path, location.line.number))
        targets.append(location)

    # Verify the chosen lines win in the complete config, even when a shadowing value is identical.
    tags = {item.line: (item, marker + str(index).encode("ascii")) for index, item in enumerate(targets)}
    marked = parser()
    for lines, autosaved in parts:
        if autosaved:
            continue
        text = []
        for line in lines:
            raw = line.raw
            if line in tags:
                location, tag = tags[line]
                raw = raw[:location.start - line.offset] + tag + raw[location.end - line.offset:]
            text.append(parser_line(raw))
        parse_fragment(marked, text, lines[0].path)
    for name, location in zip(SECTIONS, targets):
        if marked.get(name, OPTION, fallback=None) != tags[location.line][1].decode("ascii"):
            raise SetupError(message("{} 第 {} 行的预进料参数被其他定义覆盖。",
                                     "The preload length in {} on line {} is overridden.",
                                     location.line.path, location.line.number))
    return tuple(targets), includes


def replace_spans(data, changes):
    output = bytearray()
    end = 0
    for start, stop, value in sorted(changes):
        if not end <= start < stop <= len(data):
            raise SetupError(message("无法唯一确认数字替换位置。", "The numeric edit locations could not be verified."))
        output.extend(data[end:start])
        output.extend(value)
        end = stop
    output.extend(data[end:])
    return bytes(output)


def plan_config(data, length, *, path="printer.cfg", active_lengths=None, read_include=None):
    locations, includes = locate_options(data, path, read_include)
    if active_lengths is not None and tuple(item.value for item in locations) != active_lengths:
        raise SetupError(message("当前生效的进料距离与配置文件不一致。程序未写入。",
                                 "The active preload lengths differ from the configuration file. No changes were made."))
    replacement = str(length).encode("ascii")
    patched = replace_spans(data, [(item.start, item.end, replacement) for item in locations])
    cached = {(item.parent, item.pattern): item.files for item in includes}
    checked, _ = locate_options(patched, path, lambda parent, pattern: cached[(parent, pattern)])
    for original, updated in zip(locations, checked):
        if updated.value != length or updated.line.number != original.line.number:
            raise SetupError(message("修改后的预进料参数预检失败。",
                                     "The staged preload length changes failed validation."))
    return ConfigPatch(patched, includes, locations)
