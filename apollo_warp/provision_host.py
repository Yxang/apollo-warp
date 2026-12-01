"""Generate Apollo configuration and submit PINs through Apollo's local API."""
import base64
import hashlib
import http.client
import json
import re
import secrets
import shlex
import ssl
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from .config import AGENT_PORT, APOLLO_PORT, DESKTOP, MIRROR, atomic_write, read_json, write_json

APOLLO_SETTINGS = {
    "hevc_mode": "2",
    "av1_mode": "2",
    "nvenc_preset": "1",  # Apollo stores NVENC P1 as the integer 1.
    "fec_percentage": "10",
    "headless_mode": "disabled",
    "origin_web_ui_allowed": "pc",
    "system_tray": "disabled",
}
APP_NAMESPACE = uuid.UUID("30c72138-719c-46de-b4c0-632f85709976")


def provision(directory, port=AGENT_PORT, python=None, windows=None, headless=False, credential_file=None):
    directory = Path(directory)
    windows = sys.platform == "win32" if windows is None else windows
    format_command = subprocess.list2cmdline if windows else shlex.join
    entry = Path(__file__).resolve().with_name("cli.py")
    settings = dict(APOLLO_SETTINGS)
    if credential_file is not None:
        settings["credentials_file"] = str(credential_file)
    if headless:
        settings["headless_mode"] = "enabled"
    conf = directory / "sunshine.conf"
    apps_file = directory / "apps.json"
    old_conf = conf.read_text(encoding="utf-8-sig") if conf.exists() else ""
    apps = read_json(apps_file, {"env": {}, "apps": []})
    if not isinstance(apps, dict) or not isinstance(apps.get("apps"), list):
        raise ValueError("Invalid Apollo apps.json")
    if any(not isinstance(app, dict) for app in apps["apps"]):
        raise ValueError("Invalid app entry in Apollo apps.json")

    def command(action, app):
        return format_command([str(python or sys.executable), str(entry), "--port",
                               str(port), "stream-hook", action, app])

    previous = {app.get("name"): app for app in apps["apps"]}
    entries = [app for app in apps["apps"] if app.get("name") not in (DESKTOP, MIRROR)]
    for name in (DESKTOP, MIRROR):
        app = dict(previous.get(name, {}))
        app.update({
            "name": name,
            "uuid": app.get("uuid") or str(uuid.uuid5(APP_NAMESPACE, name)),
            "virtual-display": name == DESKTOP,
            "prep-cmd": [{"do": command("start", name), "undo": command("stop", name)}],
            "state-cmd": [{"do": command("resume", name), "undo": command("pause", name)}],
        })
        entries.append(app)
    apps["apps"] = entries
    kept = [line for line in old_conf.splitlines()
            if line.partition("=")[0].strip() not in settings]
    output = "\n".join(kept + [f"{key} = {value}" for key, value in settings.items()]) + "\n"
    atomic_write(conf, output.encode())
    write_json(apps_file, apps)
    return {"sunshine_conf": str(conf), "apps_json": str(apps_file), "settings": settings}


class ApolloError(RuntimeError):
    pass


class ApolloAPI:
    def __init__(self, username, password, port=APOLLO_PORT, ca_file=None):
        self.username = username
        self.password = password
        self.port = port
        # Apollo generates a self-signed certificate. Only this fixed loopback
        # endpoint uses the opt-out, and it never follows redirects.
        self.context = (ssl.create_default_context(cafile=str(ca_file)) if ca_file
                        else ssl._create_unverified_context())

    def request(self, method, path, payload=None):
        if not self.username or not self.password:
            raise ApolloError("Apollo admin credentials are missing from the host agent settings")
        token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.context, timeout=5)
        headers = {"Authorization": "Basic " + token}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload)
        try:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            if response.status == 401:
                raise ApolloError("Apollo rejected the configured admin credentials")
            if response.status != 200:
                raise ApolloError(f"Apollo returned HTTP {response.status}")
            result = json.loads(response.read(65536))
            if not isinstance(result, dict):
                raise ValueError("Expected a JSON object")
            return result
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise ApolloError("No valid response from the local Apollo API") from error
        finally:
            conn.close()

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, payload):
        return self.request("POST", path, payload)

    def restart(self):
        if self.post("/api/restart", {}).get("status") is False:
            raise ApolloError("Apollo refused the restart")


class Pairing:
    """PIN submission is serialized. Optional state files are for simulation."""
    def __init__(self, api=None, state_file=None):
        if (api is None) == (state_file is None):
            raise ValueError("Select exactly one pairing backend")
        self.api = api
        self.state_file = state_file
        self.lock = threading.Lock()

    def submit(self, pin, name):
        if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{4}", pin):
            raise ValueError("PIN must contain four ASCII digits")
        if not isinstance(name, str) or not 1 <= len(name) <= 64 or not name.isprintable():
            raise ValueError("Client name must contain 1–64 printable characters")
        with self.lock:
            if self.state_file is not None:
                state = read_json(self.state_file, {})
                state[name] = {"submitted": True}
                write_json(self.state_file, state)
                return True
            if hasattr(self.api, "get"):
                try:
                    pending = self.api.get("/api/pin").get("pairings")
                except ApolloError:
                    pending = None
                if isinstance(pending, list):
                    if not pending:
                        return False
                    for item in reversed(pending):
                        pid = item.get("id") if isinstance(item, dict) else None
                        if isinstance(pid, str) and re.fullmatch(r"[0-9a-fA-F]{32}", pid):
                            if self.api.post("/api/pin", {"pairing_id": pid, "pin": pin, "name": name}).get("status") is True:
                                return True
                    return False
            return self.api.post("/api/pin", {"pin": pin, "name": name}).get("status") is True


def seed_credentials(path, username, password):
    """Generate Apollo's own credential format before its first start."""
    path = Path(path)
    if path.exists():
        return False
    if not username or not password or ":" in username:
        raise ValueError("Apollo requires a username and password")
    salt = secrets.token_hex(8)
    digest = hashlib.sha256((password + salt).encode()).hexdigest().upper()
    write_json(path, {"username": username, "salt": salt, "password": digest})
    return True
