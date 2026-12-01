from dataclasses import replace
from uuid import uuid4

from core import Snapshot, SetupError, config_lengths, patch_source, sha
from i18n import message

STOCK_SOURCE = b"""def load(config):
    return config.getfloat('preload_length', 950, minval=600, maxval=1500)
"""
STOCK_CONFIG = b"""[printer]
kinematics: cartesian

[filament_feed left]
preload_length: 950

[filament_feed right]
preload_length: 950
"""


class Demo:
    key = "demo-device"
    ip = "demo"
    demo = True

    def __init__(self):
        self.snapshot = Snapshot("demo", "/demo/printer.cfg", STOCK_SOURCE,
                                 STOCK_CONFIG, False, "0", "idle", (950, 950))
        self.backup = None
        self.marker_owned = False
        self.marker_identity = uuid4().hex
        self.profiles = [{
            "version": self.snapshot.version,
            "cfg_path": self.snapshot.cfg_path,
            "source_sha256": sha(STOCK_SOURCE),
            "patched_source_sha256": sha(patch_source(STOCK_SOURCE)),
            "source_scope": "load",
        }]

    def read(self):
        return self.snapshot

    def read_backup(self, *, client=None):
        return self.backup

    def read_persistence_marker(self):
        return (self.marker_identity, self.marker_owned) if self.snapshot.debug else None

    def resolve_include(self, root, parent, pattern):
        raise SetupError(message("演示模式没有包含文件。", "Demo mode has no include files."))

    def commit(self, before, source, config, debug, recover=False, *, backup=None, includes=(),
               marker_backup=None, marker_identity=None):
        if self.snapshot != before:
            raise SetupError(message("模拟文件已变化。", "The demo files changed."))
        if before.debug and not debug:
            if not recover or not marker_backup or self.backup != marker_backup or marker_identity != self.marker_identity:
                raise SetupError(message("无法核对持久化标记。", "The persistence marker could not be checked."))
            self.marker_owned = False
        elif debug and not before.debug:
            self.marker_owned = backup is not None
            self.marker_identity = uuid4().hex
        if backup is not None:
            self.backup = backup
        self.snapshot = replace(before, source=source, config=config, debug=debug)

    def reboot(self, before):
        current = self.snapshot
        self.snapshot = replace(current, boot_id=str(int(current.boot_id) + 1),
                                lengths=config_lengths(current.config))

    def verify(self, before, source, config, debug, lengths, *, reconnect=None, includes=(), expected_backup=None,
               allow_key_reset=False):
        current = self.snapshot
        if (current.boot_id == before.boot_id or current.source != source
                or current.config != config or current.debug != debug
                or current.lengths != lengths):
            raise SetupError(message("模拟设备重启验证失败。", "The demo restart could not be verified."))
        return current
