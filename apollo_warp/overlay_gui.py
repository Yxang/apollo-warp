"""Screen-edge controls backed by the same commands as the CLI."""
import os
import queue
import subprocess
import sys
import threading
from argparse import Namespace

from .config import DESKTOP, PRESETS, load_hosts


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


def run_overlay(cli_args):
    model = menu_model(cli_args.target, cli_args.state_dir)
    if (getattr(cli_args, "dump_model", False) or getattr(cli_args, "headless_check", False)
            or (sys.platform.startswith("linux")
                and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))):
        return model
    try:
        import tkinter as tk
        from tkinter import ttk
    except ImportError:
        return model
    try:
        root = tk.Tk()
    except tk.TclError:
        return model

    from .cli import invoke

    root.title("Apollo Warp")
    root.configure(bg="#162439")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", 0.94)
    except tk.TclError:
        pass

    panel = ttk.Frame(root, padding=10)
    target = tk.StringVar(root, value=model["target"])
    message = tk.StringVar(root)
    results = queue.Queue()
    busy = False
    expanded = False

    def dock():
        root.update_idletasks()
        x = max(0, root.winfo_screenwidth() - root.winfo_reqwidth())
        y = max(0, (root.winfo_screenheight() - root.winfo_reqheight()) // 2)
        root.geometry(f"+{x}+{y}")

    def toggle(event=None):
        nonlocal expanded
        expanded = not expanded
        if expanded:
            refresh_hosts()
            panel.pack(fill="both")
        else:
            panel.pack_forget()
        dock()

    def perform(action, value=None):
        nonlocal busy
        if busy:
            return
        args = _action_args(cli_args, target.get(), action["command"], value)
        busy = True
        message.set(f"{action['label']} · {args.target}…")

        def work():
            try:
                outcome = invoke(args)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                results.put((str(error), False))
            else:
                if action["command"] == "discover":
                    results.put((f"发现 {len(outcome)} 台主机", True))
                else:
                    results.put((f"{action['label']} · {args.target or ''} ✓", False))

        threading.Thread(target=work, daemon=True).start()
        dock()

    def refresh_hosts():
        hosts = list(load_hosts(cli_args.state_dir))
        host_picker.configure(values=hosts)
        if target.get() not in hosts:
            target.set(next(iter(hosts), ""))

    def poll():
        nonlocal busy
        try:
            detail, refresh = results.get_nowait()
            message.set(detail)
            if refresh:
                refresh_hosts()
        except queue.Empty:
            pass
        else:
            busy = False
            dock()
        root.after(100, poll)

    capsule = tk.Canvas(root, width=55, height=31, bg="#162439", highlightthickness=0,
                        cursor="hand2", takefocus=True)
    capsule.create_line(15, 15, 39, 15, width=26, capstyle=tk.ROUND, fill="#207d89")
    capsule.create_text(27, 15, text=model["button"], fill="white")
    capsule.pack(anchor="e")
    for event in ("<Button-1>", "<Return>", "<space>"):
        capsule.bind(event, toggle)
    root.bind("<Escape>", lambda event: toggle() if expanded else root.destroy())
    capsule.bind("<Button-3>", lambda event: root.destroy())
    ttk.Button(panel, text="×", width=3, command=root.destroy).grid(row=0, column=2, sticky="e")
    ttk.Label(panel, text="Target host").grid(row=0, column=0, sticky="w")
    host_picker = ttk.Combobox(panel, textvariable=target, values=model["hosts"], state="readonly", width=17)
    host_picker.grid(row=0, column=1, sticky="ew", padx=5, pady=3)
    for row, action in enumerate(model["actions"], 1):
        choices = action.get("choices")
        if choices:
            ttk.Label(panel, text=action["label"]).grid(row=row, column=0, sticky="w")
            choice = ttk.Combobox(panel, values=choices, state="readonly", width=17)
            choice.grid(row=row, column=1, columnspan=2, sticky="ew", padx=5, pady=3)
            choice.bind("<<ComboboxSelected>>", lambda event, item=action, box=choice, options=choices:
                        perform(item, options[box.current()]))
        else:
            ttk.Button(panel, text=action["label"], command=lambda item=action: perform(item)).grid(
                row=row, column=0, columnspan=3, sticky="ew", pady=3)
    ttk.Label(panel, textvariable=message, wraplength=275).grid(columnspan=3, sticky="w", pady=3)

    dock()
    poll()
    root.mainloop()
    return None
