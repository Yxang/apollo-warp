"""Screen-edge controls backed by the same commands as the CLI."""
import os
import queue
import subprocess
import sys
import threading
from argparse import Namespace

from .config import DESKTOP, MIRROR, PRESETS, load_hosts, read_json


def menu_model(target=None, directory=None):
    hosts = list(load_hosts(directory))
    return {
        "button": "⚡ W",
        "edge": "right",
        "target": target or next(iter(hosts), ""),
        "hosts": hosts,
        "actions": [
            {"command": "discover", "label": "🔍 自动发现局域网/ZeroTier 主机 (Discover Hosts)"},
            {"command": "connect", "label": "Connect"},
            {"command": "disconnect", "label": "Disconnect"},
            {"command": "privacy", "label": "Screen privacy", "choices": ["on", "off"]},
            {"command": "resolution", "label": "Resolution", "choices": list(PRESETS)},
            {"command": "yuv444", "label": "YUV 4:4:4", "choices": ["on", "off"]},
            {"command": "monitors", "label": "Virtual monitors", "choices": [1, 2, 3]},
            {"command": "swap-keys", "label": "Cmd ⇄ Ctrl", "choices": ["on", "off"]},
            {"command": "clipboard", "label": "Sync clipboard", "choices": ["pull", "push"]},
            {"command": "restart", "label": "Restart streaming service"},
        ],
    }


def _action_args(cli_args, target, command, value):
    args = Namespace(**vars(cli_args))
    if target and target != cli_args.target:
        args.lan = args.zerotier = None
    args.target, args.command, args.value = target or None, command, value
    args.subnet = []
    args.dry_run = args.probe = args.no_pair = args.stdio = False
    args.app, args.preset, args.size = DESKTOP, None, None
    return args


BG, CARD, CONTROL = "#0e1117", "#171c26", "#222c3b"
TEXT, MUTED, ACCENT, DANGER = "#eff4ff", "#a7b4c7", "#6ce5da", "#ff8d9f"
PRESET_LABELS = {"retina_auto": "Match client", **{key: key for key in PRESETS if key != "retina_auto"}}


class Overlay:
    def __init__(self, tk, root, cli_args, model, invoke):
        self.tk, self.root, self.args, self.invoke = tk, root, cli_args, invoke
        self.target = model["target"]
        self.hosts, self.host_buttons = {}, {}
        self.settings, self.state = {}, {}
        self.results = queue.Queue()
        self.busy = self.checking = self.expanded = False
        self.revision = 0
        self.message = tk.StringVar(root, value="Select a computer or enroll this client.")
        self.session = tk.StringVar(root)
        self.code = tk.StringVar(root)
        root.title("ApolloWarp")
        root.configure(bg=BG)
        root.overrideredirect(True)
        root.attributes("-topmost", True)

        capsule = tk.Canvas(root, width=64, height=38, bg=BG, highlightthickness=0,
                            cursor="hand2", takefocus=True)
        capsule.create_line(16, 19, 48, 19, width=31, capstyle=tk.ROUND, fill=ACCENT)
        capsule.create_text(32, 19, text="⚡ W", fill=BG, font=("TkDefaultFont", 11, "bold"))
        capsule.pack(anchor="e")
        for event in ("<Button-1>", "<Return>", "<space>"):
            capsule.bind(event, self.toggle)
        capsule.bind("<FocusIn>", lambda event: capsule.config(highlightthickness=1, highlightcolor=ACCENT))
        capsule.bind("<FocusOut>", lambda event: capsule.config(highlightthickness=0))
        root.bind("<Escape>", lambda event: self.toggle() if self.expanded else None)

        self.panel = tk.Frame(root, bg=BG, highlightbackground=CONTROL, highlightthickness=1, padx=16, pady=12)
        header = tk.Frame(self.panel, bg=BG)
        header.pack(fill="x", pady=(0, 10))
        self.label(header, "ApolloWarp", size=15, bold=True).pack(side="left")
        self.button(header, "Quit", root.destroy).pack(side="right")
        self.button(header, "Hide", self.toggle).pack(side="right", padx=5)

        row = tk.Frame(self.panel, bg=BG)
        row.pack(fill="x")
        self.label(row, "Computers", size=12, bold=True).pack(side="left")
        self.scan = self.button(row, "Scan Network", lambda: self.perform("discover", "Scanning network"))
        self.scan.pack(side="right")
        host_list = tk.Frame(self.panel, bg=BG)
        host_list.pack(fill="x", pady=(5, 8))
        self.host_canvas = tk.Canvas(host_list, bg=BG, height=98, width=354, highlightthickness=0)
        scroll = tk.Scrollbar(host_list, orient="vertical", command=self.host_canvas.yview)
        scroll.pack(side="right", fill="y")
        self.host_canvas.pack(side="left", fill="x", expand=True)
        self.host_canvas.config(yscrollcommand=scroll.set)
        self.host_rows = tk.Frame(self.host_canvas, bg=BG)
        host_window = self.host_canvas.create_window(0, 0, window=self.host_rows, anchor="nw")
        self.host_canvas.bind("<Configure>", lambda e: self.host_canvas.itemconfigure(host_window, width=e.width))
        self.host_rows.bind("<Configure>", lambda e: self.host_canvas.config(scrollregion=self.host_canvas.bbox("all")))
        self.label(self.panel, var=self.session, color=ACCENT, bold=True).pack(fill="x", pady=(0, 7))

        grid = tk.Frame(self.panel, bg=BG)
        grid.pack(fill="x")
        self.cards = {}
        for index, (key, title) in enumerate((
            ("privacy", "Privacy"), ("monitors", "Virtual displays"),
            ("yuv444", "YUV 4:4:4"), ("swap-keys", "Cmd ⇄ Ctrl"),
            ("resolution", "Resolution"),
        )):
            card = tk.Frame(grid, bg=CARD, padx=7, pady=5)
            card.grid(row=index // 2, column=index % 2, columnspan=2 if key == "resolution" else 1,
                      sticky="ew", padx=2, pady=2)
            self.label(card, title, bg=CARD, color=MUTED).pack(anchor="w")
            self.cards[key] = self.button(card, "", lambda k=key, t=title: self.change(k, t))
            self.cards[key].pack(fill="x", pady=(3, 0))
        for column in range(2):
            grid.columnconfigure(column, weight=1, uniform="cards")

        self.clipboard = tk.Frame(self.panel, bg=BG)
        self.clipboard.pack(fill="x", pady=(9, 5))
        self.label(self.clipboard, "Clipboard").pack(side="left")
        self.pull = self.button(self.clipboard, "Pull", lambda: self.perform("clipboard", "Pulling clipboard", "pull"))
        self.push = self.button(self.clipboard, "Push", lambda: self.perform("clipboard", "Pushing clipboard", "push"))
        self.pull.pack(side="right")
        self.push.pack(side="right", padx=5)

        self.label(self.panel, "Enroll / Share Code", color=MUTED).pack(anchor="w", pady=(4, 2))
        enrollment = tk.Frame(self.panel, bg=BG)
        enrollment.pack(fill="x")
        self.entry = tk.Entry(enrollment, textvariable=self.code, show="•", bg=CONTROL, fg=TEXT,
                              insertbackground=TEXT, relief="flat", highlightthickness=1,
                              highlightbackground=CONTROL, highlightcolor=ACCENT, width=18)
        self.entry.pack(side="left", fill="both", expand=True, padx=(0, 5), ipady=3)
        self.entry.bind("<Return>", lambda event: self.enroll())
        self.enroll_button = self.button(enrollment, "Enroll", self.enroll)
        self.enroll_button.pack(side="left", padx=(0, 4))
        self.share = self.button(enrollment, "Copy code", lambda: self.perform("export-enroll", "Exporting share code"))
        self.share.pack(side="right")
        actions = tk.Frame(self.panel, bg=BG)
        actions.pack(fill="x", pady=(10, 4))
        self.connect = self.button(actions, "Connect", lambda: self.perform("connect", "Launching Moonlight"), ACCENT)
        self.disconnect = self.button(actions, "Disconnect", lambda: self.perform("disconnect", "Disconnecting"), DANGER)
        self.restart = self.button(actions, "Restart host service", self.confirm_restart)
        self.connect.pack(side="left")
        self.disconnect.pack(side="left", padx=5)
        self.restart.pack(side="right")
        self.notice = self.label(self.panel, var=self.message, wrap=350, color=MUTED)
        self.notice.pack(fill="x", pady=(4, 0))
        self.refresh_hosts()
        self.render()
        self.dock()
        self.poll()
        self.refresh_status()

    def label(self, parent, text="", var=None, bg=BG, color=TEXT, size=10, bold=False, wrap=0):
        return self.tk.Label(parent, text=text, textvariable=var, bg=bg, fg=color, anchor="w", justify="left",
                             wraplength=wrap, font=("TkDefaultFont", size, "bold" if bold else "normal"))

    def button(self, parent, text, command, accent=None):
        return self.tk.Button(parent, text=text, command=command, bg=accent or CONTROL,
                              fg=BG if accent else TEXT, activebackground="#344359" if not accent else accent,
                              activeforeground=TEXT if not accent else BG, disabledforeground="#8491a5",
                              relief="flat", highlightthickness=1, highlightbackground=parent["bg"],
                              highlightcolor=ACCENT, padx=8, pady=4, cursor="hand2")

    def dock(self):
        self.root.update_idletasks()
        width, height = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        x = max(0, self.root.winfo_screenwidth() - width - 8)
        y = max(0, (self.root.winfo_screenheight() - height) // 2)
        self.root.geometry(f"+{x}+{y}")

    def toggle(self, event=None):
        self.expanded = not self.expanded
        if self.expanded:
            self.panel.pack(fill="both")
            self.refresh_hosts()
            self.check_status()
        else:
            self.panel.pack_forget()
        self.dock()

    def report(self, text, error=False):
        self.notice.config(fg=DANGER if error else MUTED)
        self.message.set(text)

    def refresh_hosts(self):
        try:
            self.settings = read_json(self.args.state_dir / "client.json", {})
            hosts = load_hosts(self.args.state_dir)
        except (OSError, ValueError, RuntimeError) as error:
            self.report(str(error), True)
            return
        if self.args.lan or self.args.zerotier:
            if not self.args.target:
                hosts = {"": {"os": "Direct address"}, **hosts}
        if self.target not in hosts:
            self.target = next(iter(hosts), "")
            self.state = {}
            self.revision += 1
        if hosts == self.hosts and self.host_rows.winfo_children():
            self.render()
            return
        self.hosts = hosts
        self.host_buttons.clear()
        for widget in self.host_rows.winfo_children():
            widget.destroy()
        for name, host in hosts.items():
            detail = " / ".join(str(host[field]) for field in ("os", "gpu") if host.get(field))
            card = self.button(self.host_rows, f"{name or 'Direct address'}   ·   {detail or 'Saved host'}",
                               lambda selected=name: self.select(selected))
            card.configure(anchor="w", wraplength=325)
            card.pack(fill="x", pady=2)
            self.host_buttons[name] = card
        if not hosts:
            self.label(self.host_rows, "No computers yet. Enroll or scan the network.", color=MUTED,
                       wrap=325).pack(fill="x", pady=12)
        self.render()

    def select(self, target):
        if self.target != target:
            self.target, self.state = target, {}
            self.revision += 1
        self.render()
        self.check_status()

    def render(self):
        state = self.state
        values = {"privacy": state.get("privacy_mode", "—").upper(),
                  "monitors": (f"{state['virtual_monitors']} screens" if "virtual_monitors" in state else "—"),
                  "resolution": PRESET_LABELS.get(state.get("resolution"), "—"),
                  "yuv444": "ON" if self.settings.get("yuv444", True) else "OFF",
                  "swap-keys": "ON" if self.settings.get("swap_keys", True) else "OFF"}
        self.session.set("●  " + ("Streaming" if state.get("streaming") else "Online" if state else
                                  getattr(self, "availability", {}).get(self.target, "Awaiting status")
                                  if self.target in self.hosts else "No computer selected"))
        for name, button in self.host_buttons.items():
            button.config(bg=ACCENT if name == self.target else CONTROL,
                          fg=BG if name == self.target else TEXT)
        for key, button in self.cards.items():
            available = key in ("yuv444", "swap-keys") or bool(state)
            if key == "privacy" and state.get("app") == MIRROR and state.get("privacy_mode") != "on":
                available = False
            if key == "monitors" and state.get("backend") in ("WindowsDisplay", "LinuxDisplay"):
                available = available and state.get("app") == DESKTOP
            button.config(text=values[key], state="normal" if available and not self.busy else "disabled")
        for button in (self.scan, self.enroll_button, self.share):
            button.config(state="disabled" if self.busy else "normal")
        for button in (self.connect, self.disconnect, self.pull, self.push, self.restart):
            button.config(state="normal" if self.target in self.hosts and not self.busy else "disabled")

    def change(self, key, label):
        if key in ("yuv444", "swap-keys"):
            value = "off" if self.settings.get(key.replace("-", "_"), True) else "on"
        elif key == "privacy":
            value = "off" if self.state.get("privacy_mode") == "on" else "on"
        elif key == "monitors":
            value = self.state.get("virtual_monitors", 0) % 3 + 1
        else:
            presets = list(PRESETS)
            current = self.state.get("resolution")
            value = presets[(presets.index(current) + 1) % len(presets)] if current in presets else presets[0]
        self.perform(key, label, value)

    def enroll(self):
        code = self.code.get().strip()
        if not self.busy and code:
            self.code.set("")
            self.perform("enroll", "Enrolling client", code)

    def confirm_restart(self):
        if self.restart["text"] == "Confirm restart":
            self.restart.config(text="Restart host service")
            self.perform("restart", "Restarting host service")
        else:
            self.restart.config(text="Confirm restart")
            self.root.after(4000, lambda: self.restart.config(text="Restart host service"))

    def dispatch(self, command, title, value=None):
        target, revision = self.target, self.revision
        args = _action_args(self.args, target, command, value)
        if command == "enroll":
            args.warp_uri_or_token = value

        def work():
            try:
                result = self.invoke(args)
            except Exception as error:
                error_text = ("Could not enroll. Check the share code or token." if command == "enroll" else str(error))
                self.results.put((target, revision, command, title, None, error_text))
            else:
                self.results.put((target, revision, command, title, result, None))

        threading.Thread(target=work, daemon=True).start()

    def perform(self, command, title, value=None):
        if self.busy:
            return
        self.busy = True
        self.revision += 1
        self.report(f"{title}…")
        self.render()
        self.dispatch(command, title, value)

    def check_status(self):
        if self.expanded and not (self.busy or self.checking) and self.target in self.hosts:
            self.checking = True
            self.dispatch("status", "Checking host")

    def refresh_status(self):
        self.check_status()
        self.root.after(4000, self.refresh_status)

    def poll(self):
        while True:
            try:
                target, revision, command, title, result, error = self.results.get_nowait()
            except queue.Empty:
                break
            if command == "status":
                self.checking = False
                if revision == self.revision:
                    self.state = result or {}
                    self.availability = {target: "Unavailable" if error else "Online"}
            else:
                self.busy = False
                if not error:
                    if command in ("privacy", "monitors", "resolution") and target == self.target:
                        self.state = result
                    if command in ("discover", "enroll", "yuv444", "swap-keys"):
                        self.refresh_hosts()
                    if command == "export-enroll":
                        try:
                            self.root.clipboard_clear()
                            self.root.clipboard_append(result)
                        except self.tk.TclError as clipboard_error:
                            error = str(clipboard_error)
                    label = {"discover": f"Found {len(result or {})} computers",
                             "connect": "Moonlight launched. Waiting for the host.",
                             "export-enroll": "Share code copied to clipboard"}.get(command, f"{title} · complete")
                self.report(error or label, bool(error))
                self.check_status()
            self.render()
            self.dock()
        self.root.after(100, self.poll)


def run_overlay(cli_args):
    model = menu_model(cli_args.target, cli_args.state_dir)
    if (getattr(cli_args, "dump_model", False) or getattr(cli_args, "headless_check", False)
            or (sys.platform.startswith("linux")
                and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))):
        return model
    try:
        import tkinter as tk
        root = tk.Tk()
    except (ImportError, tk.TclError):
        return model

    from .cli import invoke

    Overlay(tk, root, cli_args, model, invoke)
    root.mainloop()
    return None
