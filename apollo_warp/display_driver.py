"""Display policy with interchangeable native and simulated backends."""
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from .config import DESKTOP, MIRROR, PRESETS, atomic_write, mode_tuple, write_json


# Baseline 1×1 grayscale JPEG with a single zero-coefficient block.
PLACEHOLDER_JPEG = (
    b"\xff\xd8\xff\xdb\x00\x43\x00" + b"\x01" * 64
    + b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    + b"\xff\xc4\x00\x26" + (b"\x00\x01" + b"\x00" * 16)
    + (b"\x10\x01" + b"\x00" * 16)
    + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x3f\xff\xd9"
)


class DisplayError(RuntimeError):
    pass


class SimulatedDisplay:
    def __init__(self):
        self.events = []
        self.text = ""

    def privacy(self, enabled):
        self.events.append(("privacy", enabled))

    def resolution(self, mode):
        self.events.append(("resolution", mode))

    def monitors(self, old, new, mode):
        self.events.append(("monitors", old, new, mode))

    def clipboard(self, text=None):
        if text is not None:
            self.text = text
        return self.text

    def frame(self, slot):
        return PLACEHOLDER_JPEG


class WindowsDisplay:
    def __init__(self, helper, directory, run=subprocess.run):
        self.helper = str(helper)
        self.snapshot = str(Path(directory) / "display-restore.txt")
        self.monitor_journal = str(Path(directory) / "virtual-monitors.txt")
        self.run = run

    def command(self, *args, input_text=None):
        try:
            result = self.run([self.helper, *map(str, args)], input=input_text,
                              encoding="utf-8", capture_output=True, check=True, timeout=25)
        except subprocess.CalledProcessError as error:
            raise DisplayError(error.stderr.strip() or "Windows display operation failed") from error
        except (OSError, subprocess.TimeoutExpired) as error:
            raise DisplayError("Could not run the Windows display helper") from error
        return result.stdout

    def privacy(self, enabled):
        self.command("privacy", "on" if enabled else "off", self.snapshot)

    def resolution(self, mode):
        if mode is not None:
            self.command("resolution", *mode)

    def monitors(self, old, new, mode):
        self.command("monitors", old, new, *(mode or (1920, 1080, 60)), self.monitor_journal)

    def cleanup(self):
        self.command("cleanup", self.monitor_journal)

    def frame(self, slot):
        try:
            result = self.run([self.helper, "capture", str(slot), self.monitor_journal],
                              capture_output=True, check=True, timeout=3)
        except (OSError, subprocess.SubprocessError) as error:
            raise DisplayError("Could not capture the requested SudoVDA display") from error
        if not result.stdout.startswith(b"\xff\xd8") or not result.stdout.endswith(b"\xff\xd9"):
            raise DisplayError("The Windows display helper returned an invalid JPEG")
        return result.stdout

    def clipboard(self, text=None):
        output = self.command("clipboard", "pull" if text is None else "push", input_text=text)
        return output if text is None else text


class _CommandDisplay:
    def __init__(self, directory, run):
        self.directory = Path(directory)
        self.run = run
        self.env = dict(os.environ)
        self._clipboard_memory = ""

    def _command(self, *args, text=None, binary=False, timeout=5):
        return self.run(list(args), env=self.env, input=text, capture_output=True,
                        encoding=None if binary else "utf-8", check=True, timeout=timeout).stdout

    def command(self, *args):
        try:
            return self._command(*args)
        except (OSError, subprocess.SubprocessError) as error:
            detail = getattr(error, "stderr", None)
            raise DisplayError(detail.strip() if detail else f"Could not run {shlex.join(args)}") from error

    def _clipboard(self, commands, text):
        for command in commands:
            try:
                value = self._command(*command, text=text)
            except (OSError, subprocess.SubprocessError):
                continue
            if text is None:
                return value
            self._clipboard_memory = text
            return text
        if text is not None:
            self._clipboard_memory = text
        return self._clipboard_memory


class LinuxDisplay(_CommandDisplay):
    DEFAULT_SIZE = (2560, 1440)

    def __init__(self, directory, display_env=":95", headless=None,
                 run=subprocess.run, popen=subprocess.Popen):
        super().__init__(directory, run)
        self.headless = not self.env.get("DISPLAY") if headless is None else headless
        self.display_env = display_env if self.headless else (self.env.get("DISPLAY") or display_env)
        self.env.update(DISPLAY=self.display_env, LC_ALL="C")
        self.popen = popen
        self.xvfb = None
        self.privacy_enabled = False
        self.framebuffer = self.DEFAULT_SIZE if self.headless else None
        self.regions = {}

    def _display_ready(self):
        for probe in (("xdpyinfo",), ("xrandr", "--current")):
            try:
                self._command(*probe, timeout=1)
                return True
            except FileNotFoundError:
                continue
            except (OSError, subprocess.SubprocessError):
                return False
        raise DisplayError("Install xdpyinfo or xrandr to check Xvfb readiness")

    def ensure_display(self):
        if not self.headless or self._display_ready():
            return
        try:
            if self.xvfb is None or self.xvfb.poll() is not None:
                self.xvfb = self.popen(
                    ["Xvfb", self.display_env, "-screen", "0", "2560x1440x24",
                     "-nolisten", "tcp", "-noreset"], env=self.env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if self._display_ready():
                    return
                if self.xvfb.poll() is not None:
                    break
                time.sleep(0.05)
        except OSError as error:
            raise DisplayError("Could not launch Xvfb") from error
        self.close()
        raise DisplayError(f"Xvfb {self.display_env} did not become ready")

    def close(self):
        if self.xvfb is not None and self.xvfb.poll() is None:
            self.xvfb.terminate()
            try:
                self.xvfb.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.xvfb.kill()
                self.xvfb.wait()
        self.xvfb = None

    def privacy(self, enabled):
        if not self.headless:
            self.command("xset", "dpms", "force", "off" if enabled else "on")
        self.privacy_enabled = enabled

    def _query(self):
        try:
            return self._command("xrandr", "--current")
        except FileNotFoundError as error:
            if self.headless:
                return ""
            raise DisplayError("Install xrandr to manage the X11 display") from error
        except (OSError, subprocess.SubprocessError) as error:
            raise DisplayError("Could not query the X11 display") from error

    def resolution(self, mode):
        if mode is None:
            return
        self.ensure_display()
        width, height, fps = mode
        size = f"{width}x{height}"
        query = self._query()
        current = re.search(r"\bcurrent\s+(\d+)\s*x\s*(\d+)", query)
        if current:
            self.framebuffer = tuple(map(int, current.groups()))
        if self.headless and not query:
            return  # Xvfb's launch size remains available without xrandr.
        if not self.headless:
            outputs = re.findall(r"^(\S+) connected (primary )?\d+x\d+", query, re.MULTILINE)
            if outputs:
                output, _ = max(outputs, key=lambda entry: bool(entry[1]))
                try:
                    self.command("xrandr", "--output", output, "--mode", size, "--rate", str(fps))
                except DisplayError:
                    self.command("xrandr", "--fb", size)
            else:
                self.command("xrandr", "--fb", size)
        elif (width, height) != self.framebuffer:
            try:
                self.command("xrandr", "--fb", size)
            except DisplayError:
                # Xvfb commonly exposes a fixed-size framebuffer. Keep it alive
                # so that the desktop session and capture source survive a mode change.
                return
        self.framebuffer = (width, height)

    def _layout(self, regions):
        for slot, (width, height, x) in regions.items():
            geometry = f"{width}/{max(1, width * 254 // 960)}x{height}/{max(1, height * 254 // 960)}+{x}+0"
            self.command("xrandr", "--setmonitor", f"Warp-{slot}", geometry, "none")

    def monitors(self, old, new, mode):
        self.ensure_display()
        query = self._query()
        current = re.search(r"\bcurrent\s+(\d+)\s*x\s*(\d+)", query)
        width, height = (tuple(map(int, current.groups())) if current
                         else self.framebuffer or self.DEFAULT_SIZE)
        # RandR monitors share an X screen. Partition the framebuffer so that
        # every monitor fits even when the server has a fixed maximum size.
        edges = [width * index // new for index in range(new + 1)]
        regions = {slot: (edges[slot] - edges[slot - 1], height, edges[slot - 1])
                   for slot in range(1, new + 1)} if new > 1 else {}
        listed = self.command("xrandr", "--listmonitors") if query else ""
        existing = {int(slot) for slot in re.findall(r"\bWarp-([1-3])\b", listed)}
        try:
            if query:
                self._layout(regions)
                for slot in sorted(existing - regions.keys()):
                    self.command("xrandr", "--delmonitor", f"Warp-{slot}")
            write_json(self.directory / "virtual-monitors.json",
                       {"count": new, "mode": mode, "framebuffer": (width, height), "randr": bool(query)})
        except (OSError, DisplayError):
            if query:
                for slot in sorted(regions.keys() - existing):
                    try:
                        self.command("xrandr", "--delmonitor", f"Warp-{slot}")
                    except DisplayError:
                        pass
                self._layout(self.regions)
            raise
        self.regions = regions
        self.framebuffer = (width, height)

    def cleanup(self):
        self.monitors(1, 1, None)

    def clipboard(self, text=None):
        commands = []
        if not self.headless and self.env.get("WAYLAND_DISPLAY"):
            commands.append(("wl-paste", "--no-newline") if text is None else ("wl-copy",))
        commands.append(("xclip", "-selection", "clipboard", "-out" if text is None else "-in"))
        return self._clipboard(commands, text)

    def frame(self, slot):
        region = self.regions.get(slot)
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg and region:
            width, height, x = region
            try:
                frame = self._command(ffmpeg, "-loglevel", "error", "-f", "x11grab",
                                      "-video_size", f"{width}x{height}", "-i", f"{self.display_env}+{x},0",
                                      "-frames:v", "1", "-f", "image2pipe", "-c:v", "mjpeg", "-",
                                      binary=True, timeout=3)
                if isinstance(frame, bytes) and frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9"):
                    return frame
            except (OSError, subprocess.SubprocessError):
                pass
        return PLACEHOLDER_JPEG


class MacDisplay(_CommandDisplay):
    def __init__(self, directory, run=subprocess.run):
        super().__init__(directory, run)

    def privacy(self, enabled):
        if enabled:
            self.command("pmset", "displaysleepnow")
        else:
            self.command("caffeinate", "-u", "-t", "1")

    def resolution(self, mode):
        if mode is None:
            return
        tool = shutil.which("displayplacer")
        if tool:
            width, height, fps = mode
            listing = self.command(tool, "list")
            configurations = next((shlex.split(line)[1:] for line in listing.splitlines()
                                   if line.startswith("displayplacer ")), [])
            if configurations:
                primary = next((index for index, config in enumerate(configurations)
                                if "origin:(0,0)" in config), 0)
                config = re.sub(r"\s+(?:res|hz|mode):\S+", "", configurations[primary])
                configurations[primary] = f"{config} res:{width}x{height} hz:{fps}"
            else:
                match = re.search(r"^Persistent screen id: (\S+)", listing, re.MULTILINE)
                if not match:
                    raise DisplayError("displayplacer did not report an active display")
                configurations = [f"id:{match[1]} res:{width}x{height} hz:{fps}"]
            self.command(tool, *configurations)
        write_json(self.directory / "display-mode.json", {"mode": mode, "applied": bool(tool)})

    def monitors(self, old, new, mode):
        write_json(self.directory / "virtual-monitors.json", {"count": new, "mode": mode})

    def clipboard(self, text=None):
        return self._clipboard([("pbpaste" if text is None else "pbcopy",)], text)


class DisplayController:
    """State changes are published only after the backend succeeds."""
    def __init__(self, backend):
        self.backend = backend
        self.privacy_mode = False
        self.preset = "retina_auto"
        self.client_mode = None
        self.active_mode = None
        self.virtual_monitors = 1
        self.app = None
        self.streaming = False
        self.privacy_preference = not isinstance(self.backend, MacDisplay)

    def status(self):
        return {"privacy_mode": "on" if self.privacy_mode else "off",
                "resolution": self.preset, "mode": self.active_mode,
                "virtual_monitors": self.virtual_monitors,
                "streaming": self.streaming, "app": self.app,
                "backend": type(self.backend).__name__,
                "simulated": isinstance(self.backend, SimulatedDisplay)}

    def _privacy(self, enabled, force=False):
        if force or self.privacy_mode != enabled:
            self.backend.privacy(enabled)
            self.privacy_mode = enabled

    def set_privacy(self, value):
        if value not in ("on", "off"):
            raise ValueError("Privacy mode must be on or off")
        enabled = value == "on"
        if enabled and self.app == MIRROR:
            raise ValueError("Privacy requires Warp Desktop")
        self._privacy(enabled, force=isinstance(self.backend, (LinuxDisplay, MacDisplay)))
        self.privacy_preference = enabled
        return self.status()

    def set_resolution(self, preset):
        if not isinstance(preset, str) or preset not in PRESETS:
            raise ValueError("Unknown display preset")
        mode = PRESETS[preset] or self.client_mode
        if self.streaming and self.app != MIRROR and mode != self.active_mode:
            self.backend.resolution(mode)
            if isinstance(self.backend, LinuxDisplay) and self.virtual_monitors > 1:
                self.backend.monitors(self.virtual_monitors, self.virtual_monitors, mode)
        self.preset, self.active_mode = preset, mode
        return self.status()

    def set_monitors(self, count):
        if type(count) is not int or count not in (1, 2, 3):
            raise ValueError("Virtual monitor count must be 1, 2 or 3")
        if count != self.virtual_monitors:
            if count > 1 and isinstance(self.backend, (WindowsDisplay, LinuxDisplay)) and self.app != DESKTOP:
                raise ValueError("Start Warp Desktop before adding virtual monitors")
            self.backend.monitors(self.virtual_monitors, count, self.active_mode)
            self.virtual_monitors = count
        return self.status()

    def hook(self, action, app, client_mode=None):
        if action not in ("start", "stop", "pause", "resume") or app not in (DESKTOP, MIRROR):
            raise ValueError("Unknown stream event or app")
        mode = mode_tuple(client_mode) if client_mode is not None else None
        if action in ("stop", "pause"):
            if self.app == app:
                self._privacy(False)
                if action == "stop":
                    self.set_monitors(1)
                    self.app, self.client_mode = None, None
                    self.active_mode = PRESETS[self.preset]
                    self.privacy_preference = not isinstance(self.backend, MacDisplay)
                self.streaming = False
            return self.status()
        if action == "resume" and self.app != app:
            return self.status()
        if action == "start" and self.app and self.app != app:
            self.hook("stop", self.app)

        mode = mode or self.client_mode
        requested = PRESETS[self.preset] or mode
        native_mode = isinstance(self.backend, (LinuxDisplay, MacDisplay))
        if isinstance(self.backend, MacDisplay):
            self.backend.privacy(False)
        if app == DESKTOP and requested and (
                (native_mode and (not self.streaming or requested != self.active_mode))
                or (PRESETS[self.preset] and requested != mode)):
            self.backend.resolution(requested)
        self._privacy(app == DESKTOP and self.privacy_preference)
        self.app, self.streaming = app, True
        self.client_mode, self.active_mode = mode, requested
        return self.status()

    def clipboard(self, action, text=None):
        if action == "pull":
            return {"text": self.backend.clipboard()}
        if action != "push" or not isinstance(text, str) or "\0" in text:
            raise ValueError("Expected clipboard pull or push with plain text")
        self.backend.clipboard(text)
        return {"ok": True}

    def frame(self):
        if self.app != DESKTOP or not self.streaming or self.virtual_monitors < 2:
            raise ValueError("Enable the second monitor in Warp Desktop first")
        if not isinstance(self.backend, (WindowsDisplay, LinuxDisplay, SimulatedDisplay)):
            raise DisplayError("Monitor preview is unavailable for this display backend")
        return self.backend.frame(2)

    def recover(self):
        self.backend.privacy(False)
        self.privacy_mode = False
        if isinstance(self.backend, (WindowsDisplay, LinuxDisplay)):
            self.backend.cleanup()
