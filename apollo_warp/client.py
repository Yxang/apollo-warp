"""Route selection, Moonlight preferences, and the desktop launch workflow."""
import ctypes
import http.client
import json
import os
import plistlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .config import (AGENT_PORT, DESKTOP, GAMESTREAM_PORT, MOONLIGHT_ORG,
                     PLIST_DOMAIN, PRESETS, TOKEN_HEADER, atomic_write, client_token, moonlight_paths)


class ClientError(RuntimeError):
    pass


class AgentHTTPError(ClientError):
    def __init__(self, status, detail):
        super().__init__(f"Host agent HTTP {status}: {detail}")
        self.status = status


@dataclass(frozen=True)
class Route:
    name: str
    host: str
    bitrate: int
    fps: int


def routes(lan, zerotier):
    candidates = (Route("lan", lan, 100000, 120), Route("zerotier", zerotier, 30000, 60))
    return {route.name: route for route in candidates if route.host}


def agent_request(host, port, path, payload=None, timeout=8, *, token=None):
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    method = "GET" if payload is None else "POST"
    headers = {} if payload is None else {"Content-Type": "application/json"}
    token = client_token() if token is None else token
    if token:
        headers[TOKEN_HEADER] = token
    try:
        conn.request(method, path, None if payload is None else json.dumps(payload), headers)
        response = conn.getresponse()
        data = json.loads(response.read(2 * 1024 * 1024))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        if response.status != 200:
            raise AgentHTTPError(response.status, data.get("error", "Request failed"))
        return data
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise ClientError(f"No valid response from host agent at {host}:{port}") from error
    finally:
        conn.close()


def probe_route(route, port, timeout=0.8, require_stream=False, *, token=None):
    try:
        started = time.monotonic()
        agent_request(route.host, port, "/api/status", timeout=timeout, token=token)
        elapsed = time.monotonic() - started
        if require_stream:
            with socket.create_connection((route.host, GAMESTREAM_PORT), timeout=timeout):
                return elapsed
        return elapsed
    except (OSError, ClientError):
        return None


def choose_route(candidates, port=AGENT_PORT, probe=probe_route):
    candidates = tuple(candidates)
    if not candidates:
        raise ClientError("No routes configured")
    with ThreadPoolExecutor(max_workers=len(candidates)) as pool:
        delays = list(pool.map(lambda route: probe(route, port), candidates))
    reachable = [(delay, index) for index, delay in enumerate(delays) if delay is not None]
    if not reachable:
        raise ClientError("Apollo and the host agent are unreachable over LAN and ZeroTier")
    _, index = min(reachable)
    return candidates[index]


def mac_display_pixels():
    if sys.platform != "darwin":
        return None
    core = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    core.CGMainDisplayID.restype = ctypes.c_uint32
    core.CGDisplayCopyDisplayMode.argtypes = [ctypes.c_uint32]
    core.CGDisplayCopyDisplayMode.restype = ctypes.c_void_p
    mode = core.CGDisplayCopyDisplayMode(core.CGMainDisplayID())
    if not mode:
        return None
    try:
        dimensions = []
        for name in ("CGDisplayModeGetPixelWidth", "CGDisplayModeGetPixelHeight"):
            size = getattr(core, name)
            size.argtypes = [ctypes.c_void_p]
            size.restype = ctypes.c_size_t
            dimensions.append(size(mode))
        return tuple(dimensions)
    finally:
        core.CGDisplayModeRelease.argtypes = [ctypes.c_void_p]
        core.CGDisplayModeRelease(mode)


def win_display_pixels():
    metrics = ctypes.windll.user32.GetSystemMetrics
    width, height = metrics(0), metrics(1)
    return (width, height) if width > 0 and height > 0 else None


def linux_display_pixels():
    try:
        result = subprocess.run(["xrandr", "--current"], capture_output=True,
                                text=True, check=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return 2560, 1440
    current = re.search(r"\bcurrent\s+(\d+)\s*x\s*(\d+)", result.stdout)
    if not current:
        current = re.search(r"^\s+(\d+)x(\d+)\s+[^\n]*\*", result.stdout, re.MULTILINE)
    return tuple(map(int, current.groups())) if current else (2560, 1440)


def native_display_pixels():
    if sys.platform == "win32":
        return win_display_pixels()
    if sys.platform == "darwin":
        return mac_display_pixels()
    if sys.platform.startswith("linux"):
        return linux_display_pixels()
    return None


def profile(route, preset="retina_auto", pixels=None, yuv444=True, swap_keys=True):
    width, height, fps = PRESETS[preset] or (*(pixels or (1920, 1080)), route.fps)
    fps = min(fps, route.fps)
    return {
        # The lowercase keys are read by Moonlight Qt. The companion keys
        # describe the same values for the launcher and its dry-run output.
        "width": width, "height": height, "fps": fps, "bitrate": route.bitrate,
        "autoadjustbitrate": True, "yuv444": yuv444, "framepacing": True,
        "capturesyskeys": 2, "quitAppAfter": True, "defaultver": 2,
        "enableYUV444": yuv444, "framePacing": True, "captureSysKeysMode": "always",
        "swapWinAltKeys": swap_keys, "bitrateKbps": route.bitrate,
        "resolution": f"{width}x{height}",
    }


def qt_value(value):
    return str(value).lower() if isinstance(value, bool) else str(value)


def update_conf(path, values):
    # QSettings stores its root keys under [General]. Preserve unrelated
    # sections, case, escaped values, and comments verbatim.
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    section = None
    output = []
    written = False
    for line in lines:
        if line.lstrip().startswith("[") and line.strip().endswith("]"):
            if section == "[General]" and not written:
                output.extend(f"{key}={qt_value(value)}" for key, value in values.items())
                written = True
            section = line.strip()
        if section == "[General]" and line.partition("=")[0].strip() in values and "=" in line:
            continue
        output.append(line)
    if not written:
        if section != "[General]":
            output.extend(["", "[General]"] if output else ["[General]"])
        output.extend(f"{key}={qt_value(value)}" for key, value in values.items())
    atomic_write(path, ("\n".join(output) + "\n").encode())


def inject_preferences(paths, values, native=True):
    for path in map(Path, paths):
        if path.suffix != ".plist":
            update_conf(path, values)
            continue
        if native and sys.platform == "darwin" and path == moonlight_paths()[0]:
            for key, value in values.items():
                kind = {bool: "bool", int: "int", str: "string"}[type(value)]
                subprocess.run(["/usr/bin/defaults", "write", PLIST_DOMAIN, key, f"-{kind}",
                                qt_value(value)], check=True, capture_output=True, timeout=5)
            continue
        existing = path.read_bytes() if path.exists() else b""
        data = plistlib.loads(existing) if existing else {}
        data.update(values)
        fmt = plistlib.FMT_BINARY if existing.startswith(b"bplist00") else plistlib.FMT_XML
        atomic_write(path, plistlib.dumps(data, fmt=fmt))
    if native and sys.platform == "win32":
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\{MOONLIGHT_ORG}\Moonlight") as key:
            for name, value in values.items():
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, qt_value(value))


def moonlight_command(override=None):
    configured = override or os.environ.get("APOLLO_WARP_MOONLIGHT")
    if configured:
        return [configured]
    if sys.platform == "darwin":
        for root in (Path("/Applications"), Path.home() / "Applications"):
            path = root / "Moonlight.app/Contents/MacOS/Moonlight"
            if path.is_file():
                return [str(path)]
    if sys.platform == "win32":
        for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            location = os.environ.get(variable)
            if location:
                for directory in ("Moonlight Game Streaming", "Moonlight"):
                    path = Path(location) / directory / "Moonlight.exe"
                    if path.is_file():
                        return [str(path)]
    for binary in ("moonlight-qt", "moonlight", "Moonlight"):
        if shutil.which(binary):
            return [binary]
    if sys.platform.startswith("linux") and shutil.which("flatpak"):
        try:
            result = subprocess.run(["flatpak", "info", "com.moonlight_stream.Moonlight"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.SubprocessError):
            result = None
        if result and result.returncode == 0:
            return ["flatpak", "run", "com.moonlight_stream.Moonlight"]
    return ["Moonlight"]


def launch_plan(route, executable, paths, values, app=DESKTOP):
    args = [*executable, "stream", route.host, app, "--resolution", values["resolution"],
            "--fps", str(values["fps"]), "--bitrate", str(values["bitrate"]),
            "--capture-system-keys", "always", "--frame-pacing", "--quit-after",
            "--yuv444" if values["yuv444"] else "--no-yuv444"]
    return {"route": route.name, "host": route.host, "command": args,
            "config_paths": [str(path) for path in paths], "preferences": values}


def moonlight_apps(executable, host, timeout=7):
    try:
        result = subprocess.run([*executable, "list", host], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    except OSError as error:
        raise ClientError("Moonlight Qt executable was not found") from error
    return result.stdout if result.returncode == 0 else None


def auto_pair(route, port, executable, request=agent_request, popen=subprocess.Popen,
              apps=moonlight_apps, pause=time.sleep, deadline=18):
    if apps(executable, route.host) is not None:
        return False
    pin = f"{secrets.randbelow(10000):04d}"
    name = socket.gethostname()[:64] or "ApolloWarp"
    try:
        child = popen([*executable, "pair", route.host, "--pin", pin],
                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as error:
        raise ClientError("Moonlight Qt executable was not found") from error
    try:
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            try:
                reply = request(route.host, port, "/api/pair/auto", {"pin": pin, "name": name})
                if reply.get("accepted") is not True:
                    raise ClientError("The host did not accept the pairing PIN")
                break
            except AgentHTTPError as error:
                if error.status != 409:
                    raise
            if child.poll() is not None:
                raise ClientError("Moonlight exited before submitting a pairing request")
            pause(0.25)
        else:
            raise ClientError("Apollo did not receive a pending pairing request from Moonlight")
        while time.monotonic() < end:
            if apps(executable, route.host, timeout=min(4, max(0.1, end - time.monotonic()))) is not None:
                return True
            pause(0.25)
        raise ClientError("Moonlight did not verify pairing after Apollo accepted the PIN")
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
