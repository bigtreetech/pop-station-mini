"""Shared styles for the Tk desktop window and its dialogs."""
import tkinter as tk
from tkinter import font, ttk

PAGE = "#EDF2F4"
PANEL = "#FFFFFF"
INK = "#142B37"
MUTED = "#4F6570"
BORDER = "#D4DFE3"
FIELD = "#F4F7F8"
HEADER = "#E0EAF3"
HEADER_FIELD = "#F1F6FA"
HEADER_BORDER = "#B3C7D7"
ACCENT = "#087365"
HOVER = "#065C51"

TONES = {
    "neutral": ("#4F6570", "#EBF0F2"),
    "working": ("#24578B", "#EAF2FA"),
    "success": ("#176343", "#E7F4EB"),
    "notice": ("#805019", "#FBF0DF"),
    "error": ("#A32936", "#FBEBED"),
}


def configure(root):
    style = ttk.Style(root)
    style.theme_use("clam")
    family = font.nametofont("TkDefaultFont", root=root).actual("family")
    normal = (family, 10)
    emphasis = (family, 10, "bold")

    style.configure(".", font=normal, foreground=INK, background=PANEL)
    style.configure("Page.TFrame", background=PAGE)
    style.configure("Header.TFrame", background=HEADER)
    style.configure("Header.TLabel", background=HEADER, foreground=MUTED)
    style.configure("AppTitle.Header.TLabel", foreground=INK, font=(family, 23, "bold"))
    style.configure("Logo.Header.TLabel", padding=4)
    style.configure("Section.TLabel", font=(family, 13, "bold"))
    style.configure("Hint.TLabel", foreground=MUTED)
    style.configure("Field.TLabel", font=emphasis)
    style.configure("Unit.TLabel", foreground=MUTED)
    style.configure("Reading.TFrame", background=FIELD)
    style.configure("Reading.TLabel", background=FIELD, foreground=MUTED)
    style.configure("Value.Reading.TLabel", foreground=INK, font=(family, 21, "bold"))
    for tone, (foreground, background) in TONES.items():
        style.configure(f"{tone}.Connection.TLabel", foreground=foreground, background=background,
                        padding=(10, 4), font=(family, 9, "bold"))
        style.configure(f"{tone}.Status.TLabel", foreground=INK if tone == "neutral" else foreground,
                        font=(family, 13, "bold"))

    style.configure("TEntry", padding=(10, 7), fieldbackground=PANEL, bordercolor=BORDER,
                    lightcolor=PANEL, darkcolor=PANEL, insertcolor=INK,
                    selectbackground="#C8E7E0", selectforeground=INK)
    style.map("TEntry", bordercolor=[("focus", ACCENT)],
              fieldbackground=[("disabled", FIELD), ("readonly", FIELD)],
              foreground=[("disabled", MUTED), ("readonly", MUTED)])
    style.layout("Password.TFrame", [("Entry.field", {"sticky": "nswe"})])
    style.configure("Password.TFrame", bordercolor=BORDER, fieldbackground=PANEL, lightcolor=PANEL)
    style.map("Password.TFrame", bordercolor=[("disabled", BORDER), ("focus", ACCENT)],
              fieldbackground=[("disabled", FIELD), ("readonly", FIELD)],
              lightcolor=[("disabled", FIELD), ("readonly", FIELD)])
    style.layout("Password.TEntry", [
        ("Entry.padding", {"sticky": "nswe", "children": [("Entry.textarea", {"sticky": "nswe"})]}),
    ])
    style.configure("Password.TEntry", padding=(9, 6, 3, 6))
    style.map("Password.TEntry", background=[("disabled", FIELD), ("readonly", FIELD)])
    style.configure("Number.TEntry", font=(family, 14, "bold"), padding=(11, 5))
    style.configure("Header.TCombobox", padding=(8, 5), fieldbackground=HEADER_FIELD, background=HEADER_FIELD,
                    bordercolor=HEADER_BORDER, arrowcolor=MUTED, foreground=INK,
                    lightcolor=HEADER_FIELD, darkcolor=HEADER_FIELD)
    style.map("Header.TCombobox", fieldbackground=[("readonly", HEADER_FIELD)],
              background=[("active", "#D4E3EE")], bordercolor=[("focus", ACCENT)],
              selectbackground=[("readonly", HEADER_FIELD)], selectforeground=[("readonly", INK)])
    style.configure("Vertical.TScrollbar", background="#CBD9DF", troughcolor=FIELD, bordercolor=FIELD,
                    lightcolor="#CBD9DF", darkcolor="#CBD9DF", arrowcolor=MUTED)

    style.configure("Action.TButton", font=emphasis, padding=(15, 8), relief="flat", borderwidth=1,
                    background=PANEL, foreground=INK, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                    focuscolor=ACCENT)
    style.map("Action.TButton", background=[("disabled", FIELD), ("pressed", "#E6EEF0"), ("active", FIELD)],
              bordercolor=[("disabled", BORDER), ("focus", ACCENT), ("active", "#9CB4BC")],
              foreground=[("disabled", MUTED)])
    style.configure("Primary.Action.TButton", background=ACCENT, foreground=PANEL, bordercolor=ACCENT,
                    lightcolor=ACCENT, darkcolor=ACCENT, focuscolor=PANEL)
    style.map("Primary.Action.TButton", background=[("disabled", "#E5ECEE"), ("active", HOVER)],
              bordercolor=[("disabled", "#E5ECEE"), ("focus", HOVER), ("active", HOVER)],
              lightcolor=[("disabled", "#E5ECEE"), ("active", HOVER)],
              darkcolor=[("disabled", "#E5ECEE"), ("active", HOVER)],
              foreground=[("disabled", MUTED), ("!disabled", PANEL)])
    style.configure("Link.TButton", padding=(8, 4), borderwidth=0, relief="flat",
                    background=PANEL, foreground=ACCENT, focuscolor=ACCENT)
    style.map("Link.TButton", background=[("active", FIELD)], foreground=[("disabled", MUTED)])
    style.configure("Password.TButton", font=(family, 9, "bold"), padding=(6, 3), borderwidth=0,
                    relief="flat", background="#E5F1EE", foreground=ACCENT, focuscolor=ACCENT)
    style.map("Password.TButton", background=[("disabled", FIELD), ("pressed", "#CAE2DD"), ("active", "#D4EAE5")],
              foreground=[("disabled", MUTED)])
    return normal


def card(parent):
    outer = ttk.Frame(parent, style="Page.TFrame")
    surface = tk.Canvas(outer, background=PAGE, borderwidth=0, highlightthickness=0)
    surface.place(relwidth=1, relheight=1)
    outline = surface.create_polygon(0, 0, 0, 0, fill=PANEL, outline=BORDER, smooth=True, splinesteps=14)

    def resize(event):
        w, h = event.width - 1, event.height - 1
        r = min(14, w // 2, h // 2)
        surface.coords(outline, 0, r, 0, 0, r, 0, w - r, 0, w, 0, w, r,
                       w, h - r, w, h, w - r, h, r, h, 0, h, 0, h - r)

    surface.bind("<Configure>", resize)
    inner = ttk.Frame(outer)
    inner.pack(fill="both", expand=True, padx=20, pady=15)
    return outer, inner
