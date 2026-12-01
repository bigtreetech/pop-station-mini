"""PopStation mini portable desktop assistant."""
import json
import os
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

import desktop_style
from core import SET_LENGTH, SET_LIMIT, FeedSettings, SetupError, error_message
from demo import Demo
from device import (DEFAULT_PASSWORD, DEFAULT_USERNAME, HostKeyChanged, PasswordRequired, Printer, TrustRequired,
                    VerificationPending, local_ip)
from i18n import LANGUAGES, message, render, system_language
from service import (READING_LABELS, RECHECK_BEFORE_APPLY, RECHECK_SETTINGS, ApplyCheckError, apply,
                     inspect_report, restore)

TITLE = message("PopStation mini 设置助手", "PopStation mini Setup")
LOGO_PATH = Path(__file__).with_name("assets") / "logo.png"
GUIDE = message(
    "装好 PopStation mini，在 U1 开启 Root 权限，并将电脑接入同一局域网。",
    "Install PopStation mini, enable Root Access on the U1, and use the same network.",
)
DEMO_GUIDE = message("演示设置仅在本次运行中有效。", "Demo settings apply to this session only.")
EMPTY_READINGS = ("—",) * len(READING_LABELS)
PASSWORD_MASK = "•"
ACTION_FAILURE = {
    "connect": message("连接未完成", "Could not connect"),
    "apply": message("应用未完成", "Setup incomplete"),
    "restore": message("恢复未完成", "Restoration incomplete"),
    "inspect": message("读取设备失败", "Could not read device"),
}


def load_profiles():
    override = os.environ.get("POPSTATION_PROFILES")
    if override is not None:
        return json.loads(Path(override).read_text(encoding="utf-8"))

    directory = Path(__file__).parent
    profiles = json.loads((directory / "profiles.json").read_text(encoding="utf-8"))
    development_file = directory / "development_profiles.json"
    if not getattr(sys, "frozen", False) and development_file.is_file():
        profiles.extend(json.loads(development_file.read_text(encoding="utf-8")))
    return profiles


class ConnectionDialog(simpledialog.Dialog):
    def __init__(self, parent, title, prompt, language):
        self.prompt = prompt
        self.language = language
        super().__init__(parent, render(title, language))

    def body(self, parent):
        self.configure(background=desktop_style.PANEL)
        parent.configure(background=desktop_style.PANEL)
        ttk.Label(parent, text=render(self.prompt, self.language), wraplength=450,
                  justify="left").pack(padx=16, pady=(14, 10), anchor="w")
        return None

    def buttonbox(self):
        row = ttk.Frame(self, padding=(16, 2, 16, 14))
        row.pack(fill="x")
        label = message("信任并连接", "Trust and connect")
        ttk.Button(row, text=render(label, self.language), style="Primary.Action.TButton",
                   command=self.ok).pack(side="right")
        cancel = ttk.Button(row, text=render(message("取消", "Cancel"), self.language), style="Action.TButton",
                            command=self.cancel)
        cancel.pack(side="right", padx=(0, 8))
        self.initial_focus = cancel
        self.bind("<Escape>", self.cancel)

    def apply(self):
        self.result = True


class App:
    def __init__(self, root, demo=False):
        self.root = root
        self.demo = Demo() if demo else None
        self.profiles = self.demo.profiles if demo else load_profiles()
        self.hosts = {}
        self.messages = queue.Queue()
        self.device = None
        self.persistence_option = None
        self.persistence_blocker = None
        self.disable_persistence = tk.BooleanVar(root, value=False)
        self.apply_blocker = RECHECK_BEFORE_APPLY
        self.busy = False
        self.connecting = False
        self.pending_address = None
        self.pending_key_change = False
        self.recheck_address = None
        self.ip = tk.StringVar()
        self.username = tk.StringVar(value=DEFAULT_USERNAME)
        self.password = tk.StringVar(value=DEFAULT_PASSWORD)
        self.password_revealed = False
        self.source_limit = tk.StringVar(value=str(SET_LIMIT))
        self.preload_length = tk.StringVar(value=str(SET_LENGTH))
        self.status = tk.StringVar()
        self.status_message = message("尚未读取设备", "No device readings yet")
        self.status_tone = "neutral"
        self.feedback_message = ""
        self.details_message = None
        self.show_details = False
        self.details_copied = False
        self.readings = EMPTY_READINGS
        self.language = system_language()
        self.language_name = tk.StringVar(value=LANGUAGES[self.language])
        self.labels = []
        self.build()
        self.update_language()
        self.poll_timer = self.root.after(80, self.poll)

    def build(self):
        root = self.root
        root.geometry("768x622")
        root.configure(background=desktop_style.PAGE)
        root.protocol("WM_DELETE_WINDOW", self.close)
        font = desktop_style.configure(root)
        self.logo = tk.PhotoImage(master=root, file=str(LOGO_PATH))
        root.iconphoto(True, self.logo)
        self.build_header(root)
        page = ttk.Frame(root, style="Page.TFrame", padding=(24, 18))
        page.pack(expand=True, fill="both")
        self.build_connection(page, font)
        self.build_settings(page)
        self.build_result(page, font)
        if not self.demo:
            self.entry.focus_set()

    def build_header(self, root):
        header = ttk.Frame(root, style="Header.TFrame", padding=(24, 15))
        header.pack(fill="x")
        ttk.Label(header, image=self.logo, style="Logo.Header.TLabel").pack(side="left", padx=(0, 12))
        brand = ttk.Frame(header, style="Header.TFrame")
        brand.pack(side="left")
        ttk.Label(brand, text="PopStation mini", style="AppTitle.Header.TLabel").pack(anchor="w")
        subtitle = ttk.Label(brand, style="Header.TLabel")
        subtitle.pack(anchor="w")
        self.labels.append((subtitle, message("设置助手", "Setup Assistant")))

        language_controls = ttk.Frame(header, style="Header.TFrame")
        language_controls.pack(side="right", padx=(12, 0))
        picker = ttk.Combobox(language_controls, width=10, textvariable=self.language_name, state="readonly",
                              style="Header.TCombobox", values=tuple(LANGUAGES.values()))
        picker.pack(side="right")
        picker.bind("<<ComboboxSelected>>", self.update_language)
        language_label = ttk.Label(language_controls, style="Header.TLabel")
        language_label.pack(side="right", padx=(0, 8))
        self.labels.append((language_label, message("语言", "Language")))

    def build_settings(self, page):
        controls, form = desktop_style.card(page)
        controls.pack(fill="x", pady=(12, 0))
        header = ttk.Frame(form)
        header.pack(fill="x", pady=(0, 10))
        header.columnconfigure(1, weight=1)
        heading = ttk.Label(header, style="Section.TLabel")
        heading.grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.labels.append((heading, message("送料设置", "Feeder settings")))
        self.settings_hint = ttk.Label(header, style="Hint.TLabel", anchor="e", justify="right", wraplength=400)
        self.settings_hint.grid(row=0, column=1, sticky="ew")
        self.settings_hint.bind("<Configure>", lambda event: self.settings_hint.configure(wraplength=event.width))
        settings = ttk.Frame(form)
        settings.pack(fill="x", pady=(0, 11))
        self.setting_entries = []
        for column, (label, variable) in enumerate((
            (message("源码预进料上限", "Preload limit in source"), self.source_limit),
            (message("预进料距离（左右）", "Preload distance (left and right)"), self.preload_length),
        )):
            settings.columnconfigure(column, weight=1, uniform="feed")
            group = ttk.Frame(settings)
            group.grid(row=0, column=column, sticky="ew", padx=(0, 9) if column == 0 else (9, 0))
            field = ttk.Label(group, style="Field.TLabel")
            field.pack(anchor="w", pady=(0, 5))
            self.labels.append((field, label))
            input_row = ttk.Frame(group)
            input_row.pack(fill="x")
            ttk.Label(input_row, text="mm", style="Unit.TLabel").pack(side="right", padx=(8, 0))
            entry = ttk.Entry(input_row, textvariable=variable, width=10, style="Number.TEntry")
            entry.pack(side="left", fill="x", expand=True)
            self.setting_entries.append(entry)
            entry.bind("<Return>", lambda _event: self.start("apply"))

        actions = ttk.Frame(form)
        actions.pack(fill="x")
        self.read_button = self.action_button(actions, "inspect", RECHECK_SETTINGS)
        self.restore_button = self.action_button(actions, "restore", message("恢复原送料设置", "Restore feeder settings"))
        self.apply_button = self.action_button(actions, "apply", message("应用设置", "Apply settings"), primary=True)
        self.read_button.pack(side="left")
        self.apply_button.pack(side="right")
        self.restore_button.pack(side="right", padx=8)

        self.persistence_controls = ttk.Frame(form)
        self.persistence_check = ttk.Checkbutton(self.persistence_controls, variable=self.disable_persistence)
        self.persistence_check.pack(anchor="w")
        self.labels.append((self.persistence_check,
                            message("恢复时删除 .debug（关闭文件持久化）",
                                    "Remove .debug when restoring (turn off file persistence)")))
        self.persistence_hint = ttk.Label(self.persistence_controls, style="Hint.TLabel", justify="left",
                                          wraplength=500)
        self.persistence_hint.pack(fill="x", pady=(3, 0))
        self.persistence_hint.bind("<Configure>", lambda event: self.persistence_hint.configure(wraplength=event.width))

    def build_connection(self, page, font):
        outer, form = desktop_style.card(page)
        outer.pack(fill="x")
        header = ttk.Frame(form)
        header.pack(fill="x", pady=(0, 9))
        heading = ttk.Label(header, style="Section.TLabel")
        heading.pack(side="left")
        label = message("模拟连接", "Demo connection") if self.demo else message("SSH 连接", "SSH connection")
        self.labels.append((heading, label))
        self.connection_status = tk.StringVar()
        self.connection_badge = ttk.Label(header, textvariable=self.connection_status, style="neutral.Connection.TLabel")
        self.connection_badge.pack(side="right")

        fields = ttk.Frame(form)
        fields.pack(fill="x")
        entries = []
        self.connection_labels = []
        for column, (text, variable, width) in enumerate((
            (message("打印机 IP 地址", "Printer IP address"), self.ip, 16),
            (message("用户名", "Username"), self.username, 8),
            (message("密码", "Password"), self.password, 10),
        )):
            fields.columnconfigure(column, weight=2 if column == 0 else 1)
            label = ttk.Label(fields, style="Field.TLabel")
            label.grid(row=0, column=column, sticky="w", padx=(0, 10), pady=(0, 4))
            self.labels.append((label, text))
            self.connection_labels.append(label)
            if variable is self.password:
                field, entry = self.build_password_field(fields, font, width)
            else:
                field = entry = ttk.Entry(fields, textvariable=variable, width=width, font=font)
            field.grid(row=1, column=column, sticky="nsew", padx=(0, 10))
            entry.bind("<Return>", self.enter_connection)
            entries.append(entry)
        self.entry, self.username_entry, self.password_entry = entries
        self.connect_button = ttk.Button(fields, command=self.change_connection)
        self.connect_button.grid(row=1, column=3, sticky="ns")

        self.connection_hint = ttk.Label(form, style="Hint.TLabel", justify="left", wraplength=540)
        self.connection_hint.pack(fill="x", pady=(8, 0))
        self.connection_hint.bind("<Configure>", lambda event: self.connection_hint.configure(wraplength=event.width))

    def build_password_field(self, parent, font, width):
        field = self.password_field = ttk.Frame(parent, style="Password.TFrame", padding=(2, 2, 4, 2))
        entry = ttk.Entry(field, textvariable=self.password, width=width, font=font, show=PASSWORD_MASK,
                          style="Password.TEntry")
        self.password_toggle = ttk.Button(field, style="Password.TButton", width=5, command=self.toggle_password)
        self.password_toggle.pack(side="right", padx=(3, 0))
        entry.pack(side="left", fill="both", expand=True)
        for widget in (entry, self.password_toggle):
            widget.bind("<FocusIn>", lambda _event: field.state(["focus"]))
            widget.bind("<FocusOut>", lambda _event: field.state(["!focus"]))
        return field, entry

    def action_button(self, parent, action, label, *, primary=False):
        style = "Primary.Action.TButton" if primary else "Action.TButton"
        button = ttk.Button(parent, style=style, command=lambda: self.start(action))
        self.labels.append((button, label))
        return button

    def build_result(self, page, font):
        self.result_card, panel = desktop_style.card(page)
        self.result_card.pack(fill="x", pady=(12, 0))
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(2, weight=1)
        header = ttk.Frame(panel)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 9))
        header.columnconfigure(1, weight=1)
        self.status_dot = tk.Canvas(header, width=8, height=8, background=desktop_style.PANEL,
                                    borderwidth=0, highlightthickness=0)
        self.status_dot.create_oval(0, 0, 7, 7, width=0, tags="dot")
        self.status_dot.grid(row=0, column=0, padx=(0, 8))
        self.status_label = ttk.Label(header, textvariable=self.status, style="neutral.Status.TLabel")
        self.status_label.grid(row=0, column=1, sticky="ew")
        self.status_label.bind("<Configure>", lambda event: self.status_label.configure(wraplength=event.width))
        self.details_button = ttk.Button(header, style="Link.TButton", command=self.toggle_details)
        self.details_button.grid(row=0, column=2)
        self.copy_button = ttk.Button(header, style="Link.TButton", command=self.copy_details)
        self.copy_button.grid(row=0, column=3)
        self.pause_button = ttk.Button(header, style="Link.TButton", command=lambda: self.submit_address(pause=True))
        self.pause_button.grid(row=0, column=4)

        self.metrics = ttk.Frame(panel)
        self.metrics.grid(row=1, column=0, sticky="ew")
        self.metric_values = []
        for column, label in enumerate(READING_LABELS):
            self.metrics.columnconfigure(column, weight=1, uniform="reading")
            metric = ttk.Frame(self.metrics, style="Reading.TFrame", padding=(12, 8))
            metric.grid(row=0, column=column, sticky="ew", padx=(0, 8) if column < len(READING_LABELS) - 1 else 0)
            caption = ttk.Label(metric, style="Reading.TLabel")
            caption.pack(anchor="w")
            self.labels.append((caption, label))
            reading = ttk.Frame(metric, style="Reading.TFrame")
            reading.pack(fill="x", pady=(1, 0))
            value = ttk.Label(reading, style="Value.Reading.TLabel")
            value.pack(side="left", anchor="s")
            unit = ttk.Label(reading, text="mm", style="Reading.TLabel")
            self.metric_values.append((value, unit))

        result = self.feedback_panel = ttk.Frame(panel)
        result.grid(row=2, column=0, sticky="nsew", pady=(8, 0))
        result.columnconfigure(0, weight=1)
        result.rowconfigure(0, weight=1)
        scrollbar = ttk.Scrollbar(result, orient="vertical")
        scrollbar.grid(row=0, column=1, sticky="ns")

        def update_scrollbar(first, last):
            scrollbar.set(first, last)
            if float(first) == 0 and float(last) == 1:
                scrollbar.grid_remove()
            else:
                scrollbar.grid()

        self.feedback = tk.Text(result, wrap="word", relief="flat", height=2, width=1, borderwidth=0,
                                highlightthickness=0, background=desktop_style.PANEL,
                                foreground=desktop_style.MUTED, font=font, yscrollcommand=update_scrollbar)
        scrollbar.configure(command=self.feedback.yview)
        self.feedback.grid(row=0, column=0, sticky="nsew")
        self.feedback.configure(state="disabled")

    def update_language(self, _event=None):
        self.language = next(code for code, name in LANGUAGES.items() if name == self.language_name.get())
        self.root.title(render(TITLE, self.language))
        for widget, label in self.labels:
            widget.configure(text=render(label, self.language))
        if self.demo:
            self.ip.set("—")
        self.set_status(self.status_message, self.status_tone)
        self.render_feedback()
        self.refresh_controls()
        self.update_window_minimum()

    def update_window_minimum(self):
        self.root.update_idletasks()
        minimum_width = min(max(650, self.root.winfo_reqwidth()), max(650, self.root.winfo_screenwidth() - 40))
        minimum_height = min(self.root.winfo_reqheight(), self.root.winfo_screenheight() - 90)
        self.root.minsize(minimum_width, minimum_height)

    def set_status(self, status, tone="neutral"):
        self.status_message = status
        self.status_tone = tone
        self.status.set(render(status, self.language))
        self.status_label.configure(style=f"{tone}.Status.TLabel")
        self.status_dot.itemconfigure("dot", fill=desktop_style.TONES[tone][0])

    def show(self, feedback="", *, details=None, readings=()):
        self.feedback_message = feedback
        self.details_message = details
        self.readings = readings
        self.show_details = False
        self.details_copied = False
        self.render_feedback()
        self.update_window_minimum()

    def render_feedback(self):
        if self.show_details or not self.readings:
            self.metrics.grid_remove()
        else:
            self.metrics.grid()
            for (value, unit), reading in zip(self.metric_values, self.readings):
                text = render(reading, self.language)
                has_unit = text.endswith(" mm")
                value.configure(text=text.removesuffix(" mm"))
                if has_unit:
                    unit.pack(side="left", anchor="s", padx=(4, 0), pady=(0, 3))
                else:
                    unit.pack_forget()
        if self.details_message is None:
            self.details_button.grid_remove()
        else:
            label = message("返回结果", "Back to results") if self.show_details else message("详细信息", "Details")
            self.details_button.configure(text=render(label, self.language))
            self.details_button.grid()
        if self.show_details:
            label = message("已复制", "Copied") if self.details_copied else message("复制", "Copy")
            self.copy_button.configure(text=render(label, self.language))
            self.copy_button.grid()
        else:
            self.copy_button.grid_remove()
        feedback = self.details_message if self.show_details else self.feedback_message
        self.result_card.pack_configure(fill="both" if self.show_details else "x", expand=self.show_details)
        if feedback:
            self.feedback_panel.grid()
        else:
            self.feedback_panel.grid_remove()
        self.feedback.configure(state="normal", background=desktop_style.FIELD if self.show_details else desktop_style.PANEL,
                                padx=10 if self.show_details else 1, pady=6 if self.show_details else 0)
        self.feedback.delete("1.0", "end")
        self.feedback.insert("1.0", render(feedback, self.language))
        self.feedback.configure(state="disabled")
        self.feedback.yview_moveto(0)

    def toggle_details(self):
        if self.details_message is not None:
            self.show_details = not self.show_details
            self.details_copied = False
            self.render_feedback()
            self.update_window_minimum()

    def copy_details(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(render(self.details_message, self.language))
        self.details_copied = True
        self.render_feedback()

    def enter_connection(self, _event):
        if self.pending_address is not None or self.device is None:
            self.change_connection()

    def toggle_password(self):
        self.password_revealed = not self.password_revealed
        self.refresh_password_visibility()

    def refresh_password_visibility(self):
        label = message("隐藏", "Hide") if self.password_revealed else message("显示", "Show")
        self.password_entry.configure(show="" if self.password_revealed else PASSWORD_MASK)
        self.password_toggle.configure(text=render(label, self.language))

    def refresh_controls(self):
        can_operate = self.device is not None and not self.busy
        can_apply = can_operate and self.apply_blocker is None
        reconnecting = self.pending_address is not None
        settings_hint = self.apply_blocker if can_operate else None
        if not self.busy and self.device is None:
            settings_hint = message("连接打印机后检查能否应用。", "Connect the printer to check what can be applied.")
        self.settings_hint.configure(text=render(settings_hint, self.language) if settings_hint is not None else "")
        for button in (self.read_button, self.restore_button):
            button.state(["!disabled"] if can_operate else ["disabled"])
        self.apply_button.state(["!disabled"] if can_apply else ["disabled"])
        for entry in self.setting_entries:
            entry.state(["!disabled"] if can_apply else ["disabled"])
        if self.device is not None:
            option = self.persistence_option
            if option is None:
                hint = self.persistence_blocker or message("请重新检查设备设置。", "Recheck the device settings.")
            else:
                hint = message("关闭后，U1 重启时可能丢失依赖持久化的文件修改。",
                               "Turning this off may discard persistent file changes when the U1 restarts.")
                if option.was_enabled_before_apply:
                    hint = message("备份记录显示，应用前文件持久化已开启。\n{}",
                                   "The backup records file persistence as already on before applying.\n{}", hint)
                elif not option.ownership_verified:
                    hint = message("当前 .debug 的来源未记录。\n{}", "The origin of .debug is unknown.\n{}", hint)
            self.persistence_hint.configure(text=render(hint, self.language))
            self.persistence_check.state(["!disabled"] if can_operate and option is not None else ["disabled"])
            self.persistence_controls.pack(fill="x", pady=(9, 0))
        else:
            self.persistence_controls.pack_forget()
        if reconnecting:
            self.entry.configure(state="normal")
        elif self.busy:
            self.entry.configure(state="disabled")
        else:
            self.entry.configure(state="readonly" if self.demo or self.device else "normal")
        credential_state = "disabled" if self.busy else ("readonly" if self.demo or self.device else "normal")
        for entry in (self.username_entry, self.password_entry):
            entry.configure(state=credential_state)
        self.password_field.state(["disabled" if self.busy else "!disabled",
                                   "readonly" if credential_state == "readonly" else "!readonly"])
        can_reveal_password = not (self.busy or self.device is not None or reconnecting)
        if not can_reveal_password:
            self.password_revealed = False
        self.password_toggle.state(["!disabled"] if can_reveal_password else ["disabled"])
        self.refresh_password_visibility()
        for widget in (*self.connection_labels[1:], self.username_entry, self.password_field):
            if reconnecting:
                widget.grid_remove()
            else:
                widget.grid()
        span = 3 if reconnecting else 1
        self.connection_labels[0].grid_configure(columnspan=span)
        self.entry.grid_configure(columnspan=span)

        if self.pending_address is None:
            label = message("断开", "Disconnect") if self.device is not None else message("连接", "Connect")
            self.connect_button.state(["disabled"] if self.busy else ["!disabled"])
            self.pause_button.grid_remove()
            if self.demo:
                hint = DEMO_GUIDE
            else:
                hint = message("已确认 U1 账户具备 Root 权限。", "Root access confirmed.") if self.device else GUIDE
        else:
            if self.pending_key_change:
                label = message("重新连接并读取", "Reconnect and read")
                hint = message("确认 U1 屏幕上的 IP 后，重新连接并读取当前设置。",
                               "Check the IP on the U1 screen, then reconnect to read the current settings.")
            else:
                label = message("继续验证", "Resume verification")
                hint = message("输入 U1 屏幕上的当前 IP，然后继续本次验证。",
                               "Enter the IP on the U1 screen to resume this verification.")
            self.connect_button.state(["!disabled"])
            self.pause_button.configure(text=render(message("暂缓验证", "Pause verification"), self.language))
            self.pause_button.grid()
        primary = self.device is None or self.pending_address is not None
        style = "Primary.Action.TButton" if primary else "Action.TButton"
        self.connect_button.configure(text=render(label, self.language), style=style)
        self.connection_hint.configure(text=render(hint, self.language))
        self.update_connection_status()

    def update_connection_status(self):
        if self.pending_address is not None:
            status = (message("需要重新连接", "Reconnect needed") if self.pending_key_change
                      else message("等待新地址", "Waiting for address"))
            tone = "notice"
        elif self.connecting:
            status, tone = message("正在连接", "Connecting"), "working"
        elif self.device is None:
            status, tone = message("未连接", "Disconnected"), "neutral"
        elif self.device.demo or self.device.connected:
            status, tone = message("已连接", "Connected"), "success"
        else:
            status, tone = message("等待重新连接", "Waiting to reconnect"), "notice"
        shown = render(status, self.language)
        if shown != self.connection_status.get():
            self.connection_status.set(shown)
            self.connection_badge.configure(style=f"{tone}.Connection.TLabel")

    def change_connection(self):
        if self.pending_address is not None:
            self.submit_address(pause=self.pending_key_change, recheck=self.pending_key_change)
        elif not self.busy:
            if self.device is None:
                self.connect()
            else:
                self.close_connection()
                self.show(readings=EMPTY_READINGS)
                self.set_status(message("连接已断开", "Disconnected"))
                self.refresh_controls()

    def close_connection(self):
        self.apply_blocker = RECHECK_BEFORE_APPLY
        self.persistence_option = None
        self.persistence_blocker = None
        self.disable_persistence.set(False)
        if self.device is not None:
            device, self.device = self.device, None
            if not device.demo:
                device.disconnect()

    def connect(self, approved_ip=None):
        if self.busy or self.device is not None:
            return
        try:
            ip = self.demo.ip if self.demo else (approved_ip or local_ip(self.ip.get()))
        except SetupError as exc:
            self.set_status(message("请检查 IP 地址", "Check the IP address"), "error")
            self.show(error_message(exc))
            self.entry.focus_set()
            return
        username, password = self.username.get().strip(), self.password.get()
        if not self.demo and not username:
            self.set_status(message("请输入 SSH 用户名", "Enter the SSH username"), "error")
            self.username_entry.focus_set()
            return
        key = self.hosts.get(ip)
        self.busy = self.connecting = True
        self.set_status(message("正在连接打印机", "Connecting to the printer"), "working")
        self.show(readings=EMPTY_READINGS)
        self.refresh_controls()

        def worker():
            try:
                device = self.demo or Printer(ip, password, key, username=username)
                if not device.demo:
                    device.connect_session()
                event = ("connected", device)
            except TrustRequired as exc:
                event = ("trust", (ip, exc.fingerprint))
            except HostKeyChanged as exc:
                event = ("host_key_changed", exc)
            except PasswordRequired as exc:
                event = ("password", error_message(exc))
            except Exception as exc:
                event = ("error", ("connect", error_message(exc), getattr(exc, "details", None)))
            self.messages.put(event)

        threading.Thread(target=worker, daemon=True).start()

    def submit_address(self, *, pause=False, recheck=False):
        response = self.pending_address
        if response is None:
            return
        address = None
        if not pause or recheck:
            try:
                address = local_ip(self.ip.get())
            except SetupError as exc:
                self.show(error_message(exc))
                return
        if recheck:
            self.recheck_address = address
        self.pending_address = None
        self.pending_key_change = False
        self.refresh_controls()
        self.show(readings=EMPTY_READINGS)
        self.set_status(message("正在结束验证", "Closing verification") if pause
                        else message("正在核对设备", "Verifying device identity"), "working")
        response.put(None if pause else address)

    def start(self, action):
        if self.busy:
            return
        device = self.device
        if device is None:
            self.set_status(message("请先连接打印机", "Connect the printer first"), "notice")
            return
        ip = device.ip
        original_key = device.key
        settings = None
        if action == "apply":
            if self.apply_blocker is not None:
                return
            try:
                settings = FeedSettings.from_text(self.source_limit.get(), self.preload_length.get())
            except SetupError as exc:
                self.set_status(message("请检查送料数值", "Check the feeder values"), "error")
                self.show(error_message(exc))
                return
        elif action == "inspect":
            self.apply_blocker = RECHECK_BEFORE_APPLY
        selected_persistence = self.persistence_option if action == "restore" and self.disable_persistence.get() else None
        self.disable_persistence.set(False)
        self.busy = True
        self.show(readings=EMPTY_READINGS)
        self.set_status(message("正在读取设备", "Reading the device"), "working")
        self.refresh_controls()

        def worker():
            def ask_address(_current_ip, reason):
                response = queue.Queue(maxsize=1)
                self.messages.put(("reconnect", (reason, response)))
                return response.get()

            try:
                progress = lambda text: self.messages.put(("progress", text))
                if action == "apply":
                    result = apply(device, self.profiles, progress, settings, reconnect=ask_address)
                elif action == "restore":
                    result = restore(device, progress, reconnect=ask_address, profiles=self.profiles,
                                     disable_persistence=selected_persistence is not None,
                                     expected_persistence=selected_persistence)
                else:
                    result = inspect_report(device, self.profiles)
                event = ("done", result)
            except ApplyCheckError as exc:
                event = ("done", exc.report)
            except VerificationPending as exc:
                event = ("paused", (error_message(exc), exc.details))
            except HostKeyChanged as exc:
                event = ("host_key_changed", exc)
            except PasswordRequired as exc:
                event = ("password", error_message(exc))
            except Exception as exc:
                event = ("error", (action, error_message(exc), getattr(exc, "details", None)))
            if not device.demo and (device.ip != ip or device.key != original_key):
                self.messages.put(("address_changed", (device.ip, device.key)))
            self.messages.put(event)

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        while not self.messages.empty():
            kind, value = self.messages.get()
            if kind == "reconnect":
                reason, self.pending_address = value
                self.pending_key_change = isinstance(reason, HostKeyChanged)
                self.entry.configure(state="normal")
                self.entry.focus_set()
                if self.pending_key_change:
                    self.set_status(message("设置待验证", "Settings pending verification"), "notice")
                    self.show(error_message(reason), details=reason.details)
                else:
                    self.set_status(message("等待重新连接", "Waiting to reconnect"), "notice")
                    self.show(reason)
                self.refresh_controls()
                continue
            if kind == "address_changed":
                address, key = value
                self.hosts[address] = key
                self.ip.set(address)
                continue
            if kind == "progress":
                self.set_status(value, "working")
                continue
            self.busy = False
            self.connecting = False
            if self.device is not None and not self.device.demo and not self.device.connected:
                self.close_connection()
            if kind == "connected":
                self.device = value
                self.start("inspect")
                continue
            if kind == "trust":
                ip, key = value
                self.set_status(message("等待确认打印机", "Confirm the printer"), "notice")
                title = message("首次连接", "First connection")
                prompt = message(
                    "请核对 U1 屏幕上的 IP {0}。\nSSH 指纹 {1}\n\n信任仅在本次运行中有效。",
                    "Check that the U1 screen shows {0}.\nSSH fingerprint {1}\n\nTrust applies to this session only.",
                    ip, key,
                )
                if ConnectionDialog(self.root, title, prompt, self.language).result:
                    self.hosts[ip] = key
                    self.connect(ip)
                else:
                    self.set_status(message("连接已取消", "Connection cancelled"))
            elif kind == "host_key_changed":
                self.hosts.pop(value.address, None)
                self.set_status(message("需要重新连接", "Reconnect needed"), "notice")
                self.show(message("请核对 U1 屏幕上的 IP，再重新连接。",
                                  "Check the IP on the U1 screen, then reconnect."),
                          details=value.details)
            elif kind == "password":
                self.set_status(message("SSH 登录失败", "SSH sign-in failed"), "error")
                self.show(value)
                self.password_entry.focus_set()
            elif kind == "error":
                action, feedback, details = value
                self.persistence_option = None
                self.persistence_blocker = None
                if action == "apply":
                    self.apply_blocker = RECHECK_BEFORE_APPLY
                self.set_status(ACTION_FAILURE[action], "error")
                self.show(feedback, details=details)
            elif kind == "paused":
                if self.recheck_address is not None:
                    address, self.recheck_address = self.recheck_address, None
                    self.close_connection()
                    self.hosts.pop(address, None)
                    self.connect(address)
                    continue
                self.apply_blocker = RECHECK_BEFORE_APPLY
                self.persistence_option = None
                self.persistence_blocker = None
                feedback, details = value
                self.set_status(message("验证待完成", "Verification pending"), "notice")
                self.show(feedback, details=details)
            elif kind == "done":
                self.persistence_option = value.persistence_option if self.device is not None else None
                self.persistence_blocker = value.persistence_blocker if self.device is not None else None
                if value.can_apply is not None and self.device is not None:
                    self.apply_blocker = None if value.can_apply else value.apply_blocker or RECHECK_BEFORE_APPLY
                self.refresh_controls()
                self.set_status(value.title, value.tone)
                feedback = "" if value.note == value.apply_blocker else value.note or ""
                self.show(feedback, details=value.details, readings=value.readings)
                continue
            self.refresh_controls()
        if not self.busy and self.device is not None and not self.device.demo and not self.device.connected:
            self.close_connection()
            self.refresh_controls()
        else:
            self.update_connection_status()
        self.poll_timer = self.root.after(80, self.poll)

    def close(self):
        if self.pending_address is not None:
            self.pending_address.put(None)
        elif self.busy:
            warning = message("请等待当前操作结束。", "Wait for the current operation to finish.")
            messagebox.showinfo(render(TITLE, self.language), render(warning, self.language), parent=self.root)
            return
        self.close_connection()
        self.root.after_cancel(self.poll_timer)
        self.root.destroy()


def main():
    if "--self-test" in sys.argv:
        import paramiko

        tk.Tcl().eval("info patchlevel")
        if LOGO_PATH.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError("App logo is unreadable.")
        profiles = load_profiles()
        if "--require-profiles" in sys.argv and not profiles:
            raise RuntimeError("The package has no U1 profiles.")
        device = Demo()
        progress = lambda _line: None
        apply(device, device.profiles, progress)
        if device.read().lengths != (SET_LENGTH, SET_LENGTH):
            raise RuntimeError("Demo apply failed.")
        restore(device, progress)
        if device.read().lengths != (950, 950) or not device.read().debug:
            raise RuntimeError("Demo restore with persistence retained failed.")
        restore(device, progress, disable_persistence=True)
        if device.read().debug or not paramiko.SSHClient:
            raise RuntimeError("Demo restore failed.")
        return
    root = tk.Tk()
    App(root, demo="--demo" in sys.argv)
    root.mainloop()


if __name__ == "__main__":
    main()
