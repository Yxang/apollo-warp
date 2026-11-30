"""Command-line entry points for the desktop client and host service."""
import argparse
import base64
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "apollo_warp"

from . import client
from .config import (AGENT_PORT, APOLLO_PORT, DESKTOP, MIRROR, PRESETS, client_token,
                     decode_enrollment, encode_enrollment, load_hosts, moonlight_paths, read_json,
                     resolve_host, scan_networks, state_dir, validate_token, write_json)
from .discovery import discover_hosts, host_details, merge_hosts
from .display_driver import (DisplayController, DisplayError, LinuxDisplay, MacDisplay,
                             SimulatedDisplay, WindowsDisplay)
from .host_agent import Agent, serve, single_instance
from .provision_host import ApolloAPI, Pairing, provision, seed_credentials


def parser():
    root = argparse.ArgumentParser(prog="apollo-warp")
    root.add_argument("--target", help="Host name from hosts.json")
    root.add_argument("--lan")
    root.add_argument("--zerotier")
    root.add_argument("--route", choices=("auto", "lan", "zerotier"), default="auto")
    root.add_argument("--port", type=int)
    root.add_argument("--moonlight")
    root.add_argument("--state-dir", type=Path, default=state_dir())
    root.add_argument("--config", type=Path, action="append", help="Override Moonlight config paths")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("hosts")
    commands.add_parser("enroll").add_argument("warp_uri_or_token")
    commands.add_parser("export-enroll")
    commands.add_parser("export-token")
    discovery = commands.add_parser("discover")
    discovery.add_argument("--subnet", action="append", default=[])
    discovery.add_argument("--save", action="store_true", help="Save discovered hosts (the default)")
    overlay = commands.add_parser("overlay")
    overlay.add_argument("--dump-model", action="store_true")
    overlay.add_argument("--headless-check", action="store_true")
    overlay.add_argument("--target", default=argparse.SUPPRESS)
    for name in ("status", "disconnect", "restart"):
        commands.add_parser(name)
    for name in ("connect", "configure-client"):
        command = commands.add_parser(name)
        command.add_argument("--target", default=argparse.SUPPRESS)
        command.add_argument("--dry-run", action="store_true")
        command.add_argument("--probe", action="store_true", help="Probe routes even in dry-run")
        command.add_argument("--app", choices=(DESKTOP, MIRROR), default=DESKTOP)
        command.add_argument("--preset", choices=PRESETS)
        command.add_argument("--size", help="Override automatic screen dimensions (WIDTHxHEIGHT)")
        command.add_argument("--no-pair", action="store_true")
    for name in ("privacy", "yuv444", "swap-keys"):
        commands.add_parser(name).add_argument("value", choices=("on", "off"))
    commands.add_parser("resolution").add_argument("value", choices=PRESETS)
    commands.add_parser("monitors").add_argument("value", type=int, choices=(1, 2, 3))
    clip = commands.add_parser("clipboard")
    clip.add_argument("value", choices=("pull", "push"))
    clip.add_argument("--stdio", action="store_true", help="Use stdin/stdout for clipboard text")
    command = commands.add_parser("provision-host")
    command.add_argument("directory", type=Path)
    command.add_argument("--headless", action="store_true", help="Force virtual for every app")
    command.add_argument("--settings", type=Path, help="Seed credentials from the agent settings file")
    command = commands.add_parser("serve-agent")
    command.add_argument("--bind", default="0.0.0.0")
    command.add_argument("--settings", type=Path)
    command.add_argument("--display-helper", type=Path)
    command.add_argument("--backend", choices=("auto", "windows", "linux", "macos", "simulate"), default="auto")
    command.add_argument("--simulate", action="store_true")
    command.add_argument("--headless", action="store_true", default=None,
                         help="Use Xvfb even when DISPLAY is set (Linux)")
    command = commands.add_parser("stream-hook")
    command.add_argument("action", choices=("start", "stop", "pause", "resume"))
    command.add_argument("app", choices=(DESKTOP, MIRROR))
    return root


def local_clipboard(action, text=None, directory=None):
    if directory is None:
        directory = state_dir()
    if sys.platform == "darwin":
        return MacDisplay(directory).clipboard(text if action == "push" else None)
    elif sys.platform == "win32":
        expression = ("Set-Clipboard -Value ([Console]::In.ReadToEnd())" if action == "push"
                      else "[Console]::Write([string](Get-Clipboard -Raw))")
        encoding = "[Console]::InputEncoding=[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
        command = ["powershell.exe", "-NoProfile", "-STA", "-Command", encoding + expression]
    elif sys.platform.startswith("linux"):
        return LinuxDisplay(directory, headless=False).clipboard(text if action == "push" else None)
    else:
        raise client.ClientError("Clipboard tool unavailable. Use clipboard --stdio")
    result = subprocess.run(command, input=text, stdout=subprocess.PIPE, check=True,
                            encoding="utf-8", timeout=5)
    return result.stdout


def ensure_agent_settings(path):
    with single_instance(path.with_suffix(".settings.lock")):
        settings = read_json(path, {})
        token = os.environ.get("APOLLO_WARP_TOKEN") or settings.get("token")
        token = validate_token(token) if token else secrets.token_urlsafe(24)
        username = settings.get("username") or "apollo"
        password = settings.get("password") or token
        if (settings.get("token") != token
                or settings.get("username") != username
                or settings.get("password") != password):
            settings["token"] = token
            settings["username"] = username
            settings["password"] = password
            write_json(path, settings)
        return settings


def run_host(args):
    directory = args.state_dir
    settings = ensure_agent_settings(args.settings or directory / "agent.json")
    backend = "simulate" if args.simulate else args.backend
    if backend == "auto":
        backend = {"win32": "windows", "darwin": "macos", "linux": "linux"}.get(sys.platform)
        if backend is None:
            raise ValueError(f"No display backend for {sys.platform}. Select --backend explicitly")
    if backend == "simulate":
        display = SimulatedDisplay()
        pairing = Pairing(state_file=directory / "paired-simulation.json")

        def restart():
            display.events.append(("restart",))
    else:
        api = ApolloAPI(settings.get("username"), settings.get("password"),
                        settings.get("apollo_port", APOLLO_PORT), settings.get("ca_file"))
        pairing = Pairing(api=api)
        restart = api.restart
        if backend == "windows":
            helper = args.display_helper or directory / "ApolloWarpWinDisplay.exe"
            display = WindowsDisplay(helper, directory)
            restart = windows_restart(settings.get("apollo_service", "ApolloService"))
        elif backend == "linux":
            display = LinuxDisplay(directory, display_env=settings.get("display", ":95"),
                                   headless=args.headless if args.headless is not None else settings.get("headless"))
        else:
            display = MacDisplay(directory)

    directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, filename=directory / "agent.log")
    try:
        serve(Agent(DisplayController(display), pairing, restart, token=settings["token"],
                    details=host_details(settings)), directory / "agent.lock",
              args.bind, args.port or AGENT_PORT)
    finally:
        if isinstance(display, LinuxDisplay):
            display.close()


def windows_restart(service):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", service):
        raise ValueError("Invalid Windows service name")
    script = f"Restart-Service -Name '{service}' -ErrorAction Stop"
    command = base64.b64encode(script.encode("utf-16-le")).decode()

    def restart():
        try:
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
                           check=True, capture_output=True, timeout=35)
        except (OSError, subprocess.SubprocessError) as error:
            raise DisplayError("Windows could not restart the Apollo service") from error

    return restart


def invoke(args):
    name = args.command
    directory = args.state_dir
    settings_path = directory / "client.json"
    hosts_path = directory / "hosts.json"
    if name == "hosts":
        return load_hosts(directory)
    if name == "enroll":
        enrollment = decode_enrollment(args.warp_uri_or_token)
        with single_instance(directory / "client.lock"):
            saved = read_json(settings_path, {})
            saved.update({key: value for key, value in enrollment.items() if key != "hosts"})
            hosts = merge_hosts(load_hosts(directory), enrollment.get("hosts", {}))
            write_json(hosts_path, hosts)
            write_json(settings_path, saved)
        return {"enrolled": True, "hosts": list(hosts)}
    if name in ("export-enroll", "export-token"):
        token = client_token(directory)
        if not token:
            raise ValueError("No shared token configured. Enroll this client or provision a host first")
        if name == "export-token":
            return token
        hosts = load_hosts(directory)
        settings = read_json(directory / "agent.json", {})
        if settings.get("token") == token:
            details = host_details(settings)
            hostname = details.pop("name")
            if details["lan"] or details["zerotier"]:
                merge_hosts(hosts, {hostname: {**details, "port": args.port or AGENT_PORT}})
        return encode_enrollment(token, hosts, read_json(settings_path, {}).get("scan_subnets", []))
    if name == "discover":
        token = client_token(directory)
        if not token:
            raise ValueError("No shared token configured. Run apollo-warp enroll first")
        hosts = load_hosts(directory)
        saved_subnets = scan_networks(read_json(settings_path, {}).get("scan_subnets", []))
        known_ips = {host[key] for host in hosts.values() for key in ("lan", "zerotier") if host.get(key)}
        found = discover_hosts(token, subnets=[*saved_subnets, *args.subnet],
                               extra_ips=known_ips, port=args.port or AGENT_PORT)
        with single_instance(directory / "client.lock"):
            write_json(hosts_path, merge_hosts(load_hosts(directory), found))
        return found
    if name == "overlay":
        from .overlay_gui import run_overlay
        return run_overlay(args)
    if name == "serve-agent":
        return run_host(args)
    if name == "provision-host":
        settings = ensure_agent_settings(args.settings or directory / "agent.json")
        credentials = None
        seeded = False
        if args.settings:
            credentials = "warp-credentials.json"
            seeded = seed_credentials(args.directory / credentials, settings.get("username"), settings.get("password"))
        result = provision(args.directory, args.port or AGENT_PORT, headless=args.headless, credential_file=credentials)
        if credentials:
            result["credentials_seeded"] = seeded
        return result
    if name == "stream-hook":
        data = {"action": args.action, "app": args.app}
        env = os.environ
        if args.action in ("start", "resume") and env.get("SUNSHINE_CLIENT_WIDTH"):
            try:
                fps = round(float(env["SUNSHINE_CLIENT_FPS"]))
                data["client_mode"] = f'{int(env["SUNSHINE_CLIENT_WIDTH"])}x{int(env["SUNSHINE_CLIENT_HEIGHT"])}@{fps}'
            except (KeyError, ValueError, OverflowError):
                pass
        return client.agent_request("127.0.0.1", args.port or AGENT_PORT, "/api/stream/hook", data, timeout=45, token="")

    if name in ("yuv444", "swap-keys"):
        setting = {"yuv444": "yuv444", "swap-keys": "swap_keys"}[name]
        with single_instance(directory / "client.lock"):
            saved = read_json(settings_path, {})
            saved[setting] = args.value == "on"
            if name == "yuv444":
                values = {"enableYUV444": saved[setting], "yuv444": saved[setting]}
            else:
                values = {"swapWinAltKeys": saved[setting]}
            client.inject_preferences(args.config or moonlight_paths(), values, native=not args.config)
            write_json(settings_path, saved)
        return {setting: saved[setting]}

    offline = (name == "configure-client" or getattr(args, "dry_run", False)) and not getattr(args, "probe", False)
    hosts = load_hosts(directory)
    if args.target is None and not (args.lan or args.zerotier):
        args.target = next(iter(hosts), None)
    if name == "configure-client" and offline and not (args.target or args.lan or args.zerotier):
        # Preference initialization can run before a client has enrolled.
        args.lan = "127.0.0.1"
    lan, zerotier, meta = resolve_host(args.target, args.lan, args.zerotier, directory)
    available = client.routes(lan, zerotier)
    port = args.port or meta.get("port", AGENT_PORT)
    token = client_token(directory)

    def probe(route, port):
        return client.probe_route(route, port, token=token)

    last = read_json(directory / "last-session.json", {})
    if args.route != "auto":
        if args.route not in available:
            raise ValueError(f"No {args.route} address configured for this host")
        route = available[args.route]
    elif offline:
        route = next(iter(available.values()))
    elif (name not in ("connect", "configure-client") and last.get("route") in available
          and last.get("target") == args.target
          and last.get("host") == available[last["route"]].host):
        previous = available[last["route"]]
        candidates = (previous, *(route for route in available.values() if route != previous))
        route = previous if probe(previous, port) is not None else client.choose_route(candidates, port, probe)
    else:
        route = client.choose_route(available.values(), port, probe)

    def request(path, payload=None, timeout=8):
        return client.agent_request(route.host, port, path, payload, timeout, token=token)

    if name in ("connect", "configure-client"):
        executable = client.moonlight_command(args.moonlight)
        paths = args.config or moonlight_paths()
        preset = args.preset
        if preset is None and not offline:
            preset = request("/api/status").get("resolution")
        if preset not in PRESETS:
            preset = "retina_auto"
        pixels = None
        if args.size:
            match = re.fullmatch(r"([0-9]{3,5})x([0-9]{3,5})", args.size)
            if not match:
                raise ValueError("Size must be WIDTHxHEIGHT")
            pixels = tuple(map(int, match.groups()))
            if not (320 <= pixels[0] <= 16384 and 240 <= pixels[1] <= 16384):
                raise ValueError("Client size is out of range")
        else:
            pixels = client.native_display_pixels()
        if args.dry_run:
            saved = read_json(settings_path, {})
            values = client.profile(route, preset, pixels, saved.get("yuv444", True),
                                    saved.get("swap_keys", True))
            return client.launch_plan(route, executable, paths, values, args.app)
        with single_instance(directory / "client.lock"):
            saved = read_json(settings_path, {})
            values = client.profile(route, preset, pixels, saved.get("yuv444", True),
                                    saved.get("swap_keys", True))
            plan = client.launch_plan(route, executable, paths, values, args.app)
            client.inject_preferences(paths, values, native=not args.config)
            if name == "connect":
                if not args.no_pair:
                    client.auto_pair(route, port, executable,
                                     request=lambda _host, _port, path, payload: request(path, payload))
                with (directory / "moonlight.log").open("ab") as log:
                    child = subprocess.Popen(plan["command"], stdin=subprocess.DEVNULL,
                                             stdout=log, stderr=subprocess.STDOUT,
                                             start_new_session=True)
                write_json(directory / "last-session.json", {"route": route.name, "app": args.app,
                                                            "target": args.target, "host": route.host})
                plan.update({"pid": child.pid, "log": str(directory / "moonlight.log")})
        return plan
    if name == "disconnect":
        result = subprocess.run([*client.moonlight_command(args.moonlight), "quit", route.host],
                                check=True, timeout=25, capture_output=True)
        return {"host": route.host, "ok": result.returncode == 0}
    if name == "status":
        return {**request("/api/status"), "route": route.name, "host": route.host, "port": port}
    if name == "restart":
        return request("/api/service/restart", {}, timeout=40)
    if name == "privacy":
        return request("/api/display/mode", {"privacy_mode": args.value}, timeout=30)
    if name == "resolution":
        return request("/api/display/resolution", {"preset": args.value}, timeout=30)
    if name == "monitors":
        return request("/api/display/virtual-monitors", {"count": args.value}, timeout=30)
    if name == "clipboard":
        if args.value == "push":
            text = sys.stdin.read(256 * 1024 + 1) if args.stdio else local_clipboard("pull", directory=directory)
            return request("/api/clipboard", {"action": "push", "text": text})
        text = request("/api/clipboard", {"action": "pull"})["text"]
        if args.stdio:
            sys.stdout.write(text)
            return None
        local_clipboard("push", text, directory)
        return {"ok": True}


def main(argv=None):
    args = parser().parse_args(argv)
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        result = invoke(args)
        if isinstance(result, str):
            print(result)
        elif result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"apollo-warp: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
