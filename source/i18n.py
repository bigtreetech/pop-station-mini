"""Messages and display language selection for the desktop app."""
import ctypes
import locale
import os
import re
import subprocess
import sys
from dataclasses import dataclass


LANGUAGES = {"zh-CN": "简体中文", "en": "English"}


def system_language():
    if sys.platform == "win32":
        get_language = ctypes.windll.kernel32.GetUserDefaultUILanguage
        get_language.restype = ctypes.c_ushort
        language_id = get_language()
        languages = [locale.windows_locale.get(language_id, "")]
    elif sys.platform == "darwin":
        try:
            result = subprocess.run(["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
                                    capture_output=True, text=True, timeout=2, check=True)
            languages = re.findall(r"[a-zA-Z0-9_-]+", result.stdout)
        except (OSError, subprocess.SubprocessError):
            languages = []
        languages.append(locale.getlocale()[0] or "")
    else:
        active = next((os.environ[name] for name in ("LC_ALL", "LC_MESSAGES", "LANG")
                       if os.environ.get(name)), "")
        languages = [] if active in ("C", "POSIX") else os.environ.get("LANGUAGE", "").split(":")
        languages.append(active)
    for language in languages:
        code = re.split(r"[-_.@]", language, maxsplit=1)[0].lower()
        if code == "zh":
            return "zh-CN"
        if code == "en":
            return "en"
    return "en"


@dataclass(frozen=True)
class Message:
    chinese: str
    english: str
    values: tuple = ()

    def render(self, language):
        template = self.chinese if language == "zh-CN" else self.english
        return template.format(*(render(value, language) for value in self.values)) if self.values else template

    def __str__(self):
        return self.render("zh-CN")


def message(chinese, english, *values):
    return Message(chinese, english, values)


def render(value, language):
    return value.render(language) if isinstance(value, Message) else str(value)
