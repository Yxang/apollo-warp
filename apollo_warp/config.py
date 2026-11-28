"""Platform paths and settings shared by the client and host."""
import base64
import binascii
import ipaddress
import json
import os
import re
import sys
import tempfile
from pathlib import Path

AGENT_PORT = 28495
APOLLO_PORT = 47990
GAMESTREAM_PORT = 47989
TRUSTED = ("127.0.0.0/8", "::1/128")
TOKEN_HEADER = "X-Warp-Token"
DESKTOP = "Warp Desktop"
MIRROR = "Physical Mirror"
PRESETS = {
    "retina_auto": None,
    "2560x1440@120": (2560, 1440, 120),
    "3840x2160@60": (3840, 2160, 60),
    "1920x1080@120": (1920, 1080, 120),
}
PLIST_DOMAIN = "com.moonlight-stream.Moonlight"
MOONLIGHT_ORG = "Moonlight Game Streaming Project"


def load_hosts(directory=None):
    return validate_hosts(read_json((directory or state_dir()) / "hosts.json", {}))


def validate_hosts(hosts):
    if not isinstance(hosts, dict):
        raise ValueError("hosts must be a JSON object")
    for name, host in hosts.items():
        if not name or not isinstance(host, dict):
            raise ValueError("Invalid host entry")
        if any(not isinstance(host.get(key, ""), str) for key in ("lan", "zerotier")):
            raise ValueError("Host addresses must be strings")
        if "port" in host and (type(host["port"]) is not int or not 1 <= host["port"] <= 65535):
            raise ValueError("Invalid host port")
        if not (host.get("lan") or host.get("zerotier")):
            raise ValueError("A host must have a LAN or ZeroTier address")
    return hosts


def resolve_host(target=None, lan=None, zerotier=None, directory=None):
    hosts = load_hosts(directory)
    if target is None and not (lan or zerotier):
        target = next(iter(hosts), None)
    if target is not None and target not in hosts:
        raise ValueError(f"Unknown host: {target}")
    meta = hosts.get(target, {}).copy()
    lan = meta.get("lan", "") if lan is None else lan
    zerotier = meta.get("zerotier", "") if zerotier is None else zerotier
    if not (lan or zerotier):
        raise ValueError("No host configured. Enroll and discover hosts, or specify --lan / --zerotier")
    return lan, zerotier, meta


def validate_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token):
        raise ValueError("Token must contain only printable ASCII without spaces")
    return token


def client_token(directory=None):
    directory = directory or state_dir()
    token = (os.environ.get("APOLLO_WARP_TOKEN")
             or read_json(directory / "client.json", {}).get("token")
             or read_json(directory / "agent.json", {}).get("token"))
    return validate_token(token) if token else ""


def scan_networks(subnets):
    if not isinstance(subnets, (list, tuple)) or any(not isinstance(value, str) for value in subnets):
        raise ValueError("scan_subnets must be a list of IPv4 networks")
    networks = []
    for value in subnets:
        network = ipaddress.IPv4Network(value, strict=False)
        if network.prefixlen < 24:
            raise ValueError("Use /24 or smaller discovery networks")
        networks.append(str(network))
    return list(dict.fromkeys(networks))


def decode_enrollment(value):
    if not value.startswith("warp://"):
        return {"token": validate_token(value)}
    encoded = value[len("warp://"):]
    try:
        document = json.loads(base64.b64decode(encoded + "=" * (-len(encoded) % 4),
                                               altchars=b"-_", validate=True))
    except (ValueError, binascii.Error, RecursionError) as error:
        raise ValueError("Invalid warp:// enrollment data") from error
    if not isinstance(document, dict):
        raise ValueError("Invalid warp:// enrollment data")
    return {"token": validate_token(document.get("token")),
            "hosts": validate_hosts(document.get("hosts", {})),
            "scan_subnets": scan_networks(document.get("scan_subnets", []))}


def encode_enrollment(token, hosts, subnets):
    document = {"token": validate_token(token), "hosts": validate_hosts(hosts),
                "scan_subnets": scan_networks(subnets)}
    return "warp://" + base64.urlsafe_b64encode(json.dumps(document).encode()).decode().rstrip("=")


def trusted(address, networks=TRUSTED):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in ipaddress.ip_network(network) for network in networks)


def state_dir():
    default = (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ApolloWarp"
               if sys.platform == "win32" else Path.home() / ".config" / "apollo-warp")
    return Path(os.environ.get("APOLLO_WARP_STATE_DIR", default))


def moonlight_paths(home=None, platform=None):
    home = Path.home() if home is None else Path(home)
    platform = platform or sys.platform
    qt_file = Path(MOONLIGHT_ORG) / "Moonlight.conf"
    if platform == "darwin":
        return [home / "Library/Preferences" / (PLIST_DOMAIN + ".plist"),
                home / ".config" / qt_file]
    if platform == "win32":
        return [Path(os.environ.get("APPDATA", home / "AppData/Roaming")) / qt_file]
    native = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / qt_file
    flatpak = home / ".var/app/com.moonlight_stream.Moonlight/config" / qt_file
    paths = [path for path in (native, flatpak) if path.exists()]
    return paths or [native]


def mode_tuple(value):
    if not isinstance(value, str):
        raise ValueError("Use WIDTHxHEIGHT@FPS")
    match = re.fullmatch(r"([0-9]{3,5})x([0-9]{3,5})@([0-9]{2,3})", value)
    if not match:
        raise ValueError("Use WIDTHxHEIGHT@FPS")
    width, height, fps = map(int, match.groups())
    if not (320 <= width <= 16384 and 240 <= height <= 16384 and 24 <= fps <= 360):
        raise ValueError("Display mode is out of range")
    return width, height, fps


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default


def write_json(path, value):
    atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())
