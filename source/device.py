"""SSH transport for a user-authorized U1. All commands are fixed to this setup."""
import base64
import gzip
import hashlib
import ipaddress
import json
import re
import shlex
import socket
import sys
import time
import zlib
from contextlib import nullcontext
from io import BytesIO

from config_layout import MAX_CONFIG_BYTES, MAX_CONFIG_FILES
from core import SECTIONS, SOURCE_PATH, SetupError, Snapshot, error_message, sha
from i18n import message

DEBUG = "/oem/.debug"
CONFIG_PARSER_PATH = "/home/lava/klipper/klippy/configfile.py"
LOCK = "/tmp/biqu-popstation-setup.lock"
BACKUP_DIRECTORY = "/oem/.biqu-popstation-setup"
BACKUP_FILE = "backup.json"
DEBUG_OWNER_FILE = "debug-owner"
DEFAULT_USERNAME = "root"
DEFAULT_PASSWORD = "snapmaker"
SSH_PORT = 22
SSH_TCP_TIMEOUT = 4
SSH_BANNER_TIMEOUT = 12
SSH_HANDSHAKE_TIMEOUT = 20
VERIFY_TIMEOUT = 100
FILE_READ_TIMEOUT = 30
STATUS_ROUTE = "/printer/objects/query?print_stats=state&idle_timeout=state&configfile=settings"
SAFE_CONFIG = re.compile(r"/(?:[A-Za-z0-9_.-]+/)+printer\.cfg\Z")
MAX_FILE = 2 * 1024 * 1024
MAX_BACKUP = 8 * ((MAX_FILE + 2) // 3) + 8192
MAX_INCLUDE_OUTPUT = 4 * ((MAX_CONFIG_BYTES + 2) // 3) + MAX_CONFIG_FILES * 8192
READ_INCLUDE_SCRIPT = f"""import base64
import glob
import gzip
import hashlib
import json
import os
import stat
import sys

root, parent, pattern, mode = sys.argv[1:]
directory = os.path.dirname(root)
real_root = os.path.realpath(directory)
expression = os.path.join(os.path.dirname(parent), pattern)
if (not pattern or ".." in pattern.split("/")
        or os.path.commonpath([directory, os.path.abspath(expression)]) != directory):
    sys.exit("Unsupported include path")
paths = sorted(glob.glob(expression))
if len(paths) > {MAX_CONFIG_FILES} or (not paths and not glob.has_magic(expression)):
    sys.exit("Missing include or too many matches")
output = []
remaining = {MAX_CONFIG_BYTES}
for path in paths:
    absolute = os.path.abspath(path)
    real = os.path.realpath(absolute)
    if (os.path.commonpath([directory, absolute]) != directory
            or os.path.join(real_root, os.path.relpath(absolute, directory)) != real
            or not os.path.isfile(absolute)):
        sys.exit("Include is not a regular file under the configuration directory")
    with open(absolute, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            sys.exit("Include is not a regular file")
        data = handle.read(min(remaining, {MAX_FILE}) + 1)
    if len(data) > min(remaining, {MAX_FILE}):
        sys.exit("Include files exceed the size limit")
    remaining -= len(data)
    value = hashlib.sha256(data).hexdigest() if mode == "hashes" else base64.b64encode(gzip.compress(data)).decode("ascii")
    output.append([absolute, value])
print(json.dumps(output))
"""
FILTER_STATUS_SCRIPT = f"""import json
import sys

status = json.load(sys.stdin)["result"]["status"]
settings = status.get("configfile", {{}}).get("settings", {{}})
filtered = {{
    "print_stats": status.get("print_stats", {{}}),
    "idle_timeout": status.get("idle_timeout", {{}}),
    "configfile": {{"settings": {{
        name: {{"preload_length": settings.get(name, {{}}).get("preload_length")}} for name in {SECTIONS!r}
    }}}},
}}
json.dump({{"result": {{"status": filtered}}}}, sys.stdout)
"""
TRANSACTION_MESSAGES = {
    "busy": message("已有设置任务在执行，请稍后重试。", "Another setup task is running. Try again shortly."),
    "conflict": message("文件已变化，请重新检查。", "The files changed. Inspect the printer again."),
    "rollback": message("设备侧回滚失败，已保留临时备份。",
                        "The printer could not roll back the changes. It kept the temporary backups."),
}


class TrustRequired(SetupError):
    def __init__(self, fingerprint):
        self.fingerprint = fingerprint


class PasswordRequired(SetupError):
    pass


class SSHUnavailable(SetupError):
    pass


class HostKeyChanged(SSHUnavailable):
    def __init__(self, address, expected, actual):
        self.address = address
        self.actual = actual
        details = message("地址 {}\n原 SSH 指纹 {}\n当前 SSH 指纹 {}",
                          "Address {}\nPrevious SSH fingerprint {}\nCurrent SSH fingerprint {}",
                          address, expected, actual)
        super().__init__(message("暂时无法确认此地址上的 U1。请核对打印机屏幕上的 IP。",
                                 "Could not verify the U1 at this address. Check the IP on the printer screen."),
                         details=details)


class VerificationPending(SetupError):
    pass


def local_ip(value):
    try:
        ip = ipaddress.IPv4Address(value.strip())
    except ValueError as exc:
        raise SetupError(message("请输入 U1 屏幕显示的 IPv4 地址。", "Enter the IPv4 address shown on the U1.")) from exc
    lan = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12",
                                           "192.168.0.0/16", "169.254.0.0/16")))
    if not any(ip in net and ip not in (net.network_address, net.broadcast_address) for net in lan):
        raise SetupError(message("请输入打印机的局域网 IP。", "Enter the printer's local network IP address."))
    return str(ip)


def fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def uncompress_file(data, limit):
    try:
        with gzip.GzipFile(fileobj=BytesIO(data)) as handle:
            output = handle.read(limit + 1)
    except (OSError, EOFError, zlib.error) as exc:
        raise SetupError(message("设备文件传输不完整。", "The device file transfer was incomplete.")) from exc
    if len(output) > limit:
        raise SetupError(message("设备文件超出大小限制。", "The device file exceeds the size limit."))
    return output


class Printer:
    demo = False

    def __init__(self, ip, password, key, *, username=DEFAULT_USERNAME):
        self.ip = local_ip(ip)
        self.username = username
        self.password = password
        self.key = key
        self.verified_backup_sha256 = None
        self.keep_session = False
        self.ssh_client = None

    @property
    def connected(self):
        client = self.ssh_client
        transport = client.get_transport() if client is not None else None
        return transport is not None and transport.is_active() and transport.is_authenticated()

    def open_root_session(self):
        client = self.connection()
        try:
            if self.run("id -u", client=client).strip() != b"0":
                raise SetupError(message("此账户没有 Root 权限。请使用 U1 授权的 Root 账户。",
                                         "This account does not have root access. Use an authorized U1 root account."))
            client.get_transport().set_keepalive(25)
        except BaseException:
            client.close()
            raise
        return client

    def connect_session(self):
        if not self.connected:
            self.drop_transport()
            self.ssh_client = self.open_root_session()
        self.keep_session = True

    def drop_transport(self):
        if self.ssh_client is not None:
            client, self.ssh_client = self.ssh_client, None
            client.close()

    def disconnect(self):
        self.keep_session = False
        self.drop_transport()

    def session_context(self, client=None):
        if client is not None:
            return nullcontext(client)
        if not self.keep_session:
            return self.connection()
        self.connect_session()
        return nullcontext(self.ssh_client)

    def open_ssh_socket(self):
        try:
            return socket.create_connection((self.ip, SSH_PORT), timeout=SSH_TCP_TIMEOUT)
        except TimeoutError as exc:
            raise SSHUnavailable(message("连接 {}:{} 超时。尚未进入 SSH 握手或认证。",
                                     "Connecting to {}:{} timed out before SSH negotiation or authentication.",
                                     self.ip, SSH_PORT)) from exc
        except ConnectionRefusedError as exc:
            raise SSHUnavailable(message("{}:{} 拒绝了 TCP 连接。请核对 SSH 服务是否监听这个端口。",
                                     "{}:{} refused the TCP connection. Check which port the SSH service is listening on.",
                                     self.ip, SSH_PORT)) from exc
        except OSError as exc:
            raise SSHUnavailable(message("无法建立到 {}:{} 的 TCP 连接。{}",
                                     "Could not open a TCP connection to {}:{}. {}",
                                     self.ip, SSH_PORT, str(exc))) from exc

    def connection(self):
        try:
            import paramiko
        except ImportError as exc:
            if getattr(sys, "frozen", False):
                hint = message("无法加载 SSH 组件。请重新获取完整的免安装包。",
                               "Could not load the SSH components. Download a fresh copy of the portable app.")
            else:
                hint = message("当前 Python 环境缺少 SSH 组件。请打开 PopStation mini 免安装版。",
                               "This Python environment is missing SSH components. Open the portable app.")
            raise SetupError(hint, details=str(exc)) from exc
        printer = self

        class VerifyKey(paramiko.MissingHostKeyPolicy):
            def missing_host_key(self, client, hostname, key):
                actual = fingerprint(key)
                if printer.key is None:
                    raise TrustRequired(actual)
                if printer.key != actual:
                    raise HostKeyChanged(printer.ip, printer.key, actual)

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(VerifyKey())
        connection = self.open_ssh_socket()
        try:
            try:
                client.connect(self.ip, port=SSH_PORT, sock=connection, username=self.username, password=self.password,
                               timeout=SSH_HANDSHAKE_TIMEOUT, auth_timeout=5, banner_timeout=SSH_BANNER_TIMEOUT,
                               allow_agent=False, look_for_keys=False)
            except paramiko.BadAuthenticationType as exc:
                raise SetupError(message("SSH 已连通，设备拒绝密码认证。允许的方式：{}",
                                         "SSH is reachable. The device rejected password authentication. Allowed methods: {}",
                                         ", ".join(exc.allowed_types))) from exc
            except paramiko.AuthenticationException as exc:
                raise PasswordRequired(message("SSH 登录失败。请核对用户名和密码。{}",
                                                "SSH sign-in failed. Check the username and password. {}", str(exc))) from exc
            except (OSError, paramiko.SSHException) as exc:
                raise SSHUnavailable(message("{}:{} 的 TCP 已连通，但 SSH 会话未能建立。{}",
                                         "TCP connected to {}:{}, but the SSH session could not be established. {}",
                                         self.ip, SSH_PORT, str(exc) or type(exc).__name__)) from exc
        except BaseException:
            client.close()
            connection.close()
            raise
        return client

    def run(self, command, script=None, *, max_output=MAX_FILE, timeout=12, client=None):
        with self.session_context(client) as client:
            from paramiko import SSHException

            try:
                with client.get_transport().open_session(timeout=8) as channel:
                    channel.settimeout(timeout)
                    channel.set_combine_stderr(True)
                    channel.exec_command(command)
                    if script is not None:
                        channel.sendall(script.encode())
                    channel.shutdown_write()
                    with channel.makefile("rb") as pipe:
                        data = pipe.read(max_output + 1)
                    if len(data) > max_output:
                        raise SetupError(message("打印机返回的数据超过允许大小。",
                                                 "The printer returned more data than expected."))
                    if channel.recv_exit_status() != 0:
                        output = data.decode("utf-8", "replace")
                        code = re.search(r"^POPSTATION:(\w+)$", output, re.MULTILINE)
                        if code and code[1] in TRANSACTION_MESSAGES:
                            raise SetupError(TRANSACTION_MESSAGES[code[1]])
                        raise SetupError(message("打印机未完成操作。 {}", "The printer could not complete the operation. {}",
                                                 output[:500].strip()))
                    return data
            except (OSError, EOFError, SSHException) as exc:
                if client is self.ssh_client:
                    self.drop_transport()
                raise SSHUnavailable(message("与 {} 的 SSH 通信中断。{}",
                                             "SSH communication with {} was interrupted. {}",
                                             self.ip, str(exc) or type(exc).__name__)) from exc

    def moonraker(self, route, *, client=None):
        url = shlex.quote(route)
        fetch = "wget -qO- 'http://127.0.0.1:7125'" + url + " || wget -qO- 'http://127.0.0.1'" + url
        command = fetch
        if route == STATUS_ROUTE:
            filter_status = shlex.quote(FILTER_STATUS_SCRIPT)
            command = f"if command -v python3 >/dev/null; then ({fetch}) | python3 -B -c {filter_status}; else {fetch}; fi"
        data = self.run(command, timeout=FILE_READ_TIMEOUT if route == STATUS_ROUTE else 12, client=client)
        try:
            return json.loads(data)["result"]
        except (ValueError, KeyError, TypeError) as exc:
            raise SetupError(message("无法读取打印机的 Klipper 接口。",
                                     "Could not read the printer's Klipper API.")) from exc

    def read(self, *, client=None):
        with self.session_context(client) as client:
            return self.read_snapshot(client)

    def read_snapshot(self, client):
        info = self.moonraker("/printer/info", client=client)
        path = info.get("config_file", "")
        version = info.get("software_version", "")
        if (info.get("klipper_path") != "/home/lava/klipper"
                or not isinstance(path, str)
                or not SAFE_CONFIG.fullmatch(path) or ".." in path.split("/")):
            raise SetupError(message("未识别到预期的 U1 Klipper 安装路径或配置文件。",
                                     "The U1 Klipper installation path or configuration file is unexpected."))
        klipper_state = info.get("state")
        if klipper_state == "ready":
            status = self.moonraker(STATUS_ROUTE, client=client)["status"]
            idle = (status.get("print_stats", {}).get("state") in ("standby", "complete", "cancelled")
                    and status.get("idle_timeout", {}).get("state") in ("Idle", "Ready"))
            settings = status.get("configfile", {}).get("settings", {})
            lengths = tuple(settings.get(name, {}).get("preload_length") for name in SECTIONS)
        else:
            idle = False
            lengths = (None, None)
        boot = self.run("cat /proc/sys/kernel/random/boot_id", client=client).decode("ascii").strip()
        if not re.fullmatch(r"[a-f0-9-]{36}", boot):
            raise SetupError(message("无法取得重启验证所需的信息。",
                                     "Could not read the information needed to verify a restart."))
        source = self.read_file(SOURCE_PATH, client=client)
        config = self.read_file(path, client=client)
        parser_hash = self.run(f"if test -f {CONFIG_PARSER_PATH} && test ! -L {CONFIG_PARSER_PATH}; "
                               f"then sha256sum {CONFIG_PARSER_PATH}; fi", client=client)
        digest = re.match(rb"[0-9a-f]{64}(?=\s)", parser_hash)
        marker = self.run(f"test ! -L {DEBUG} && if test -f {DEBUG}; then printf 1; "
                          f"elif test ! -e {DEBUG}; then printf 0; else exit 1; fi", client=client)
        state = "idle" if idle else ("busy" if klipper_state == "ready" else "unready")
        return Snapshot(version if isinstance(version, str) else "", path, source, config, marker == b"1",
                        boot, state, lengths, digest[0].decode("ascii") if digest else None,
                        klipper_state if isinstance(klipper_state, str) else None)

    def read_file(self, path, *, client=None, limit=MAX_FILE, optional=False):
        file = shlex.quote(path)
        transfer = (f"if command -v gzip >/dev/null; then printf '\\001'; gzip -c < {file}; "
                    f"else printf '\\000'; cat {file}; fi")
        if optional:
            directory = shlex.quote(BACKUP_DIRECTORY)
            command = (f"test ! -L {directory} && test ! -L {file} && "
                       f"if test -f {file}; then {transfer}; elif test -e {file}; then exit 1; else printf '\\000'; fi")
        else:
            command = f"test -f {file} && test ! -L {file} && {transfer}"
        data = self.run(command, max_output=limit + 4096, timeout=FILE_READ_TIMEOUT, client=client)
        if data.startswith(b"\x01"):
            return uncompress_file(data[1:], limit)
        if data.startswith(b"\x00") and len(data) <= limit + 1:
            return data[1:]
        raise SetupError(message("设备文件传输无效或超出大小限制。",
                                 "The device file transfer was invalid or exceeded the size limit."))

    def read_backup(self, *, client=None):
        return self.read_file(f"{BACKUP_DIRECTORY}/{BACKUP_FILE}", client=client, limit=MAX_BACKUP, optional=True)

    def read_persistence_marker(self):
        directory = shlex.quote(BACKUP_DIRECTORY)
        marker = shlex.quote(DEBUG)
        owner = shlex.quote(f"{BACKUP_DIRECTORY}/{DEBUG_OWNER_FILE}")
        ownership = owned_marker_condition(marker, owner)
        data = self.run(f"if {empty_marker_condition(marker)}; then "
                        f"if test ! -L {directory} && {ownership}; then printf '1\\n'; else printf '0\\n'; fi; "
                        f"{marker_identity_command(marker)}; fi", max_output=512)
        if not data:
            return None
        owned, identity = data.decode("ascii").strip().split("\n", 1)
        return identity, owned == "1"

    def resolve_include(self, root, parent, pattern, *, hashes_only=False):
        mode = "hashes" if hashes_only else "files"
        command = "python3 -B - " + " ".join(shlex.quote(value) for value in (root, parent, pattern, mode))
        try:
            data = self.run(command, READ_INCLUDE_SCRIPT, max_output=MAX_INCLUDE_OUTPUT, timeout=FILE_READ_TIMEOUT)
            return tuple((path, content if hashes_only else uncompress_file(base64.b64decode(content, validate=True), MAX_FILE))
                         for path, content in json.loads(data))
        except SSHUnavailable:
            raise
        except (OSError, SetupError, ValueError, TypeError) as exc:
            raise SetupError(message("无法确认 {} 中的包含文件 {}。{}",
                                     "Could not verify include {1} from {0}. {2}",
                                     parent, pattern, error_message(exc))) from exc

    def check_includes(self, root, includes):
        for entry in includes:
            expected = tuple((path, sha(data)) for path, data in entry.files)
            if self.resolve_include(root, entry.parent, entry.pattern, hashes_only=True) != expected:
                raise SetupError(message("包含文件 {} 在检查后变化。请重新检查打印机。",
                                         "The include {} changed after inspection. Inspect the printer again.",
                                         entry.pattern))

    def commit(self, before, source, config, debug, recover=False, *, backup=None, includes=(),
               marker_backup=None, marker_identity=None):
        current = self.read()
        if current != before:
            raise SetupError(message("打印机状态或文件在检查后发生变化。请重新运行。",
                                     "The printer state or files changed after inspection. Run the operation again."))
        if not (recover and current.state == "unready"):
            current.require_idle()
        if not debug and current.debug and (not recover or not marker_backup or not marker_identity or backup is not None):
            raise SetupError(message("关闭文件持久化需要匹配的设备备份。",
                                     "A matching device backup is required to turn off file persistence."))
        self.check_includes(current.cfg_path, includes)
        body = transaction(current, source, config, debug, backup=backup, includes=includes,
                           marker_backup=marker_backup, marker_identity=marker_identity)
        self.run("sh -s", body, timeout=30)

    def reboot(self, before):
        current = self.read()
        if current.boot_id != before.boot_id:
            return
        if current.state == "busy" or current.config_parser_sha256 != before.config_parser_sha256:
            raise SetupError(message("打印机正在工作或配置解析实现已改变，已取消重启。",
                                     "The printer became busy or its configuration parser changed. Restart cancelled."))
        try:
            self.run("command -v reboot >/dev/null || exit 1; "
                     "(sleep 2; reboot) </dev/null >/dev/null 2>&1 &")
        finally:
            self.drop_transport()

    def check_verification_backup(self, expected, *, client=None):
        if expected is not None and self.read_backup(client=client) != expected:
            raise SSHUnavailable(message("在此地址找不到本次操作使用的备份。请核对 U1 屏幕上的 IP。",
                                         "The backup for this operation did not match. Check the IP on the U1 screen."))

    def reconnect_at(self, address, expected_backup, *, allow_key_reset=False, changed=None):
        if not self.key:
            raise SetupError(message("缺少原设备的 SSH 指纹。", "The original device's SSH fingerprint is unavailable."))
        previous_ip, previous_key = self.ip, self.key
        self.ip = local_ip(address)
        client = None
        open_session = self.open_root_session if self.keep_session else self.connection
        try:
            try:
                if changed is not None:
                    raise changed
                client = open_session()
            except HostKeyChanged as notice:
                # Only the published U1 defaults may be sent before proving device identity.
                if not (allow_key_reset and expected_backup and notice.address == self.ip and
                        self.username == DEFAULT_USERNAME and self.password == DEFAULT_PASSWORD):
                    raise
                self.key = notice.actual
                client = open_session()
            self.check_verification_backup(expected_backup, client=client)
        except BaseException:
            self.ip, self.key = previous_ip, previous_key
            if client is not None:
                client.close()
            raise
        if self.key != previous_key:
            self.verified_backup_sha256 = sha(expected_backup)
        if self.keep_session:
            self.drop_transport()
            self.ssh_client = client
        else:
            client.close()

    def verify(self, before, source, config, debug, lengths, *, reconnect=None, includes=(), expected_backup=None,
               allow_key_reset=False):
        while True:
            try:
                return self.wait_for_verification(before, source, config, debug, lengths, includes, expected_backup)
            except HostKeyChanged as changed:
                if allow_key_reset:
                    try:
                        self.reconnect_at(self.ip, expected_backup, allow_key_reset=True, changed=changed)
                    except (OSError, EOFError, SetupError) as exc:
                        if exc is not changed:
                            changed.details = message("{}\n{}", "{}\n{}", changed.details, error_message(exc))
                    else:
                        continue
                if reconnect is None:
                    raise VerificationPending(error_message(changed), details=changed.details) from changed
                last_error = changed
            except VerificationPending as pending:
                if reconnect is None:
                    raise
                last_error = pending.details
            while True:
                address = reconnect(self.ip, last_error)
                if address is None:
                    raise VerificationPending(message("可用 U1 屏幕上的地址重新读取设备设置。",
                                                      "Use the address on the U1 screen to read the device settings again."),
                                              details=last_error.details if isinstance(last_error, HostKeyChanged)
                                              else last_error)
                try:
                    self.reconnect_at(address, expected_backup, allow_key_reset=allow_key_reset)
                except HostKeyChanged as changed:
                    last_error = changed
                except (OSError, EOFError, SetupError) as exc:
                    last_error = error_message(exc)
                else:
                    break

    def wait_for_verification(self, before, source, config, debug, lengths, includes, expected_backup):
        deadline = time.monotonic() + VERIFY_TIMEOUT
        last_error = message("等待打印机重新上线。", "Waiting for the printer to reconnect.")
        observed_mismatch = False
        while time.monotonic() < deadline:
            time.sleep(2)
            observed_mismatch = False
            try:
                current = self.read()
            except HostKeyChanged:
                raise
            except (OSError, EOFError, SetupError) as exc:
                last_error = error_message(exc)
                continue
            if current.boot_id == before.boot_id:
                last_error = message("设备可连接，启动记录尚未变化。请重启 U1 后继续验证。",
                                     "The device is reachable, but its boot ID has not changed. Restart the U1 before resuming.")
                continue
            if (current.version, current.cfg_path, current.config_parser_sha256) != (
                before.version, before.cfg_path, before.config_parser_sha256
            ):
                raise SetupError(message("重启后固件或配置路径发生变化。",
                                         "The firmware or configuration path changed after restart."))
            if current.state == "idle" and (current.source, current.config, current.debug, current.lengths) == (
                source, config, debug, lengths
            ):
                try:
                    if expected_backup is not None:
                        self.check_verification_backup(expected_backup)
                    if includes:
                        self.check_includes(before.cfg_path, includes)
                except HostKeyChanged:
                    raise
                except (SSHUnavailable, OSError, EOFError) as exc:
                    last_error = error_message(exc)
                    continue
                return current
            if current.state == "busy":
                last_error = message("打印机正在工作。空闲后可继续验证。",
                                     "The printer is busy. Continue verification when it is idle.")
                continue
            if current.state == "unready" and current.klipper_state not in ("error", "shutdown"):
                last_error = message("Klipper 尚未就绪，稍后可继续验证。",
                                     "Klipper is still starting. Resume verification when it is ready.")
                continue
            observed_mismatch = True
            last_error = message("设备已重启，但文件、Klipper 状态或生效距离与预期不符。",
                                 "The printer restarted, but its files, Klipper state, or active lengths differ.")
        if observed_mismatch:
            raise SetupError(last_error)
        raise VerificationPending(message("等待重启验证超时。最后一次检查：{}",
                                          "Restart verification timed out. Last check: {}", last_error),
                                  details=last_error)


def backup_script(backup):
    if len(backup) > MAX_BACKUP:
        raise SetupError(message("备份超过允许大小。", "The backup exceeds the size limit."))
    encoded = base64.encodebytes(backup).decode("ascii")
    return f"""backup_dir={shlex.quote(BACKUP_DIRECTORY)}
backup_file="$backup_dir/{BACKUP_FILE}"
test ! -L "$backup_dir"
(umask 077; mkdir -p "$backup_dir")
chmod 700 "$backup_dir"
test ! -L "$backup_file"
test ! -e "$backup_file" || test -f "$backup_file"
backup_tmp=$(mktemp "$backup_dir/.pending.XXXXXX")
chmod 600 "$backup_tmp"
base64 -d > "$backup_tmp" <<'BIQU_BACKUP'
{encoded}BIQU_BACKUP
test "$(hash "$backup_tmp")" = {sha(backup)}
mv -f "$backup_tmp" "$backup_file"
sync
unchanged || {{ echo 'POPSTATION:conflict'; exit 1; }}
"""


def empty_marker_condition(marker):
    return f"test -f {marker} && test ! -L {marker} && test ! -s {marker}"


def owned_marker_condition(marker, owner):
    return f"test -f {owner} && test ! -L {owner} && test {marker} -ef {owner}"


def marker_identity_command(marker):
    return f"LC_ALL=C stat -c '%d:%i:%s:%y:%z' {marker}"


def transaction(current, source, config, debug, *, backup=None, includes=(), marker_backup=None, marker_identity=None):
    # Paths are fixed or validated before entering the command; contents are base64.
    source64 = base64.encodebytes(source).decode("ascii")
    config64 = base64.encodebytes(config).decode("ascii")
    path = shlex.quote(current.cfg_path)
    set_marker = finalize_marker = ":"
    marker_guard = ""
    if debug and not current.debug:
        if backup is None:
            set_marker = '(set -C; : > "$debug"); made_debug=1'
        else:
            # Keep a private link to the exact empty file created by this application.
            set_marker = '''test ! -L "$debug_owner"
test ! -e "$debug_owner" || test -f "$debug_owner"
marker_tmp=$(mktemp "$owner_dir/.marker.XXXXXX")
chmod 644 "$marker_tmp"
ln -T "$marker_tmp" "$debug"
made_debug=1'''
            finalize_marker = 'mv -f "$marker_tmp" "$debug_owner"'
    elif not debug and current.debug:
        if not marker_backup or not marker_identity or backup is not None:
            raise SetupError(message("无法核对持久化标记。", "The persistence marker could not be checked."))
        empty_marker = empty_marker_condition('"$debug"')
        identity = marker_identity_command('"$debug"')
        marker_guard = (f' &&\n  test ! -L "$owner_dir" && test -f "$owner_backup" && test ! -L "$owner_backup" &&\n'
                        f'  test "$(hash "$owner_backup")" = {sha(marker_backup)} &&\n'
                        f'  {empty_marker} && test "$({identity})" = {shlex.quote(marker_identity)}')
        finalize_marker = '''marker_unchanged || { echo "POPSTATION:conflict"; exit 1; }
marker_tmp=$(mktemp "$owner_dir/.marker.XXXXXX")
rm "$marker_tmp"
ln -T "$debug" "$marker_tmp"
test -f "$marker_tmp" && test ! -L "$marker_tmp" && test ! -s "$marker_tmp" &&
  test ! -L "$debug" && test "$debug" -ef "$marker_tmp" || { echo "POPSTATION:conflict"; exit 1; }
removed_debug=1; rm "$debug"'''
    marker_condition = 'test -f "$debug"' if current.debug else 'test ! -e "$debug"'
    dependency_files = {name: data for entry in includes for name, data in entry.files}
    dependency_hashes = {name: sha(data) for name, data in dependency_files.items()}
    if current.config_parser_sha256:
        dependency_hashes[CONFIG_PARSER_PATH] = current.config_parser_sha256
    dependency_checks = ""
    for name, expected_hash in dependency_hashes.items():
        filename = shlex.quote(name)
        dependency_checks += (f' &&\n  test -f {filename} && test ! -L {filename} && '
                              f'test "$(hash {filename})" = {shlex.quote(expected_hash)}')
    return f"""set -eu
src={shlex.quote(SOURCE_PATH)}
cfg={path}
debug={shlex.quote(DEBUG)}
owner_dir={shlex.quote(BACKUP_DIRECTORY)}
debug_owner="$owner_dir/{DEBUG_OWNER_FILE}"
owner_backup="$owner_dir/{BACKUP_FILE}"
lock={shlex.quote(LOCK)}
mkdir "$lock" || {{ echo 'POPSTATION:busy'; exit 1; }}
src_tmp=
cfg_tmp=
src_old=
cfg_old=
backup_tmp=
marker_tmp=
updated_src=0
updated_cfg=0
made_debug=0
removed_debug=0
done=0
cleanup() {{
  status=$?
  trap - EXIT HUP INT TERM
  if [ "$done" -eq 0 ]; then
    result=0
    if [ "$updated_src" -eq 1 ]; then mv -f "$src_old" "$src" || result=1; fi
    if [ "$updated_cfg" -eq 1 ]; then mv -f "$cfg_old" "$cfg" || result=1; fi
    if [ "$made_debug" -eq 1 ]; then
      if [ -z "$marker_tmp" ] || test "$debug" -ef "$marker_tmp" || test "$debug" -ef "$debug_owner"; then
        rm -f "$debug" || result=1
      fi
    fi
    if [ "$removed_debug" -eq 1 ] && test ! -e "$debug" && test ! -L "$debug"; then
      ln -T "$marker_tmp" "$debug" || result=1
    fi
    if [ "$result" -ne 0 ]; then
      echo 'POPSTATION:rollback'
      exit 1
    fi
  fi
  if [ -n "$src_tmp" ]; then rm -f "$src_tmp"; fi
  if [ -n "$cfg_tmp" ]; then rm -f "$cfg_tmp"; fi
  if [ -n "$src_old" ]; then rm -f "$src_old"; fi
  if [ -n "$cfg_old" ]; then rm -f "$cfg_old"; fi
  if [ -n "$backup_tmp" ]; then rm -f "$backup_tmp"; fi
  if [ -n "$marker_tmp" ]; then rm -f "$marker_tmp"; fi
  rmdir "$lock"
  exit "$status"
}}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
hash() {{ sha256sum "$1" | cut -d ' ' -f 1; }}
marker_unchanged() {{
  :{marker_guard}
}}
unchanged() {{
  test -f "$src" && test ! -L "$src" && test -f "$cfg" && test ! -L "$cfg" &&
  test ! -L "$debug" && {marker_condition} &&
  test "$(hash "$src")" = {sha(current.source)} &&
  test "$(hash "$cfg")" = {sha(current.config)}{dependency_checks} &&
  marker_unchanged
}}
unchanged || {{ echo 'POPSTATION:conflict'; exit 1; }}
src_old=$(mktemp "$src.biqu-old.XXXXXX")
cfg_old=$(mktemp "$cfg.biqu-old.XXXXXX")
cp -p "$src" "$src_old"
cp -p "$cfg" "$cfg_old"
src_tmp=$(mktemp "$src.biqu.XXXXXX")
cfg_tmp=$(mktemp "$cfg.biqu.XXXXXX")
cp -p "$src" "$src_tmp"
cp -p "$cfg" "$cfg_tmp"
base64 -d > "$src_tmp" <<'BIQU_SOURCE'
{source64}BIQU_SOURCE
base64 -d > "$cfg_tmp" <<'BIQU_CONFIG'
{config64}BIQU_CONFIG
test "$(hash "$src_tmp")" = {sha(source)}
test "$(hash "$cfg_tmp")" = {sha(config)}
unchanged || {{ echo 'POPSTATION:conflict'; exit 1; }}
{backup_script(backup) if backup is not None else ''}
{set_marker}
updated_src=1; mv -f "$src_tmp" "$src"
updated_cfg=1; mv -f "$cfg_tmp" "$cfg"
{finalize_marker}
done=1
"""
