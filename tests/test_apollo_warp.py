"""Unit and end-to-end integration tests for ApolloWarp (Windows + macOS + Linux)."""
import hashlib
import http.client
import io
import json
import os
import plistlib
import re
import socket
import stat
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from pathlib import Path

from apollo_warp import cli, client, discovery
from apollo_warp.config import (DESKTOP, MIRROR, TOKEN_HEADER, decode_enrollment, encode_enrollment,
                                load_hosts, read_json, resolve_host, trusted, write_json)
from apollo_warp.display_driver import (
    DisplayController,
    DisplayError,
    LinuxDisplay,
    MacDisplay,
    PLACEHOLDER_JPEG,
    SimulatedDisplay,
    WindowsDisplay,
)
from apollo_warp.host_agent import Agent, make_server
from apollo_warp.provision_host import Pairing, provision, seed_credentials


TOKEN = "unit-test-key"
HOSTS = {
    "workstation": {"lan": "192.0.2.54", "zerotier": "198.51.100.54", "os": "windows"},
    "render-node": {"lan": "192.0.2.50", "zerotier": "198.51.100.50", "os": "linux-headless"},
}
DETAILS = {"name": "stream-host", "os": "linux", "gpu": "test GPU", "lan": "127.0.0.1", "zerotier": ""}


class FakeProcess:
    def __init__(self, code=None):
        self.code = code
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = 0

    def wait(self, timeout=None):
        self.code = 0
        return 0

    def kill(self):
        self.code = -9


class ApolloWarpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        config = patch.dict(os.environ, {"APOLLO_WARP_STATE_DIR": str(self.root), "APOLLO_WARP_TOKEN": ""})
        config.start()
        self.addCleanup(config.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_multi_host_resolution_and_trusted_networks(self):
        self.assertEqual(load_hosts(self.root), {})
        write_json(self.root / "hosts.json", HOSTS)
        lan, zt, meta = resolve_host("render-node", directory=self.root)
        self.assertEqual((lan, zt), ("192.0.2.50", "198.51.100.50"))
        self.assertEqual(meta["os"], "linux-headless")
        with self.assertRaises(ValueError):
            resolve_host("unknown-host", directory=self.root)
        self.assertTrue(trusted("127.0.0.1"))
        self.assertTrue(trusted("::ffff:127.0.0.1"))
        self.assertTrue(trusted("10.20.30.40", ("10.20.30.0/24",)))
        self.assertFalse(trusted("203.0.113.9"))
        self.assertFalse(trusted("not-an-ip"))

    def test_choose_route_selects_lowest_latency(self):
        candidates = list(client.routes("192.0.2.54", "198.51.100.54").values())
        delays = {"192.0.2.54": 0.015, "198.51.100.54": 0.002}
        chosen = client.choose_route(candidates, probe=lambda r, p: delays.get(r.host))
        self.assertEqual(chosen.name, "zerotier")
        self.assertEqual(chosen.host, "198.51.100.54")
        with self.assertRaises(client.ClientError):
            client.choose_route(candidates, probe=lambda r, p: None)

    def test_inject_preferences_preserves_sections_and_updates_plist(self):
        conf = self.root / "Moonlight.conf"
        conf.write_text("[Host]\nname=workstation\n\n[General]\noldkey=keep\nfps=30\n", encoding="utf-8")
        xml_plist = self.root / "com.moonlight-stream.Moonlight.plist"
        xml_plist.write_bytes(plistlib.dumps({"custom": "ok", "fps": 30}, fmt=plistlib.FMT_XML))
        bin_plist = self.root / "binary.plist"
        bin_plist.write_bytes(plistlib.dumps({"custom": "bin"}, fmt=plistlib.FMT_BINARY))

        route = client.routes("192.0.2.54", "")["lan"]
        values = client.profile(route, "2560x1440@120", yuv444=True, swap_keys=True)
        client.inject_preferences([conf, xml_plist, bin_plist], values, native=False)

        conf_text = conf.read_text(encoding="utf-8")
        self.assertIn("[Host]\nname=workstation", conf_text)
        self.assertIn("oldkey=keep", conf_text)
        self.assertIn("enableYUV444=true", conf_text)
        self.assertIn("swapWinAltKeys=true", conf_text)
        self.assertIn("fps=120", conf_text)
        self.assertIn("bitrate=100000", conf_text)

        xml_data = plistlib.loads(xml_plist.read_bytes())
        self.assertEqual(xml_data["custom"], "ok")
        self.assertIs(xml_data["enableYUV444"], True)
        self.assertIs(xml_data["swapWinAltKeys"], True)
        self.assertEqual(xml_data["resolution"], "2560x1440")
        self.assertTrue(bin_plist.read_bytes().startswith(b"bplist00"))

    def test_auto_pair_flow_with_retry_on_409(self):
        route = client.routes("192.0.2.54", "")["lan"]
        attempts = {"pin": 0, "apps": 0}

        def fake_request(host, port, path, payload=None, timeout=8):
            self.assertEqual(path, "/api/pair/auto")
            attempts["pin"] += 1
            if attempts["pin"] == 1:
                raise client.AgentHTTPError(409, "No pending PIN request")
            return {"accepted": True}

        def fake_apps(executable, host, timeout=7):
            attempts["apps"] += 1
            return None if attempts["apps"] < 2 else "Warp Desktop\n"

        proc = FakeProcess()
        paired = client.auto_pair(
            route, 28495, ["moonlight"],
            request=fake_request,
            popen=lambda *a, **kw: proc,
            apps=fake_apps,
            pause=lambda s: None,
        )
        self.assertTrue(paired)
        self.assertTrue(proc.terminated)

    def test_windows_linux_mac_and_simulated_display_backends(self):
        # 1. WindowsDisplay + DisplayController lifecycle
        win_calls = []

        def win_run(cmd, **kwargs):
            win_calls.append(cmd)
            out = PLACEHOLDER_JPEG if "capture" in cmd else ("clip-val" if "pull" in cmd else "")
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        win = WindowsDisplay(self.root / "helper.exe", self.root, run=win_run)
        ctrl = DisplayController(win)
        status = ctrl.hook("start", DESKTOP, "2560x1440@120")
        self.assertEqual(status["privacy_mode"], "on")
        self.assertEqual(status["backend"], "WindowsDisplay")
        ctrl.set_monitors(2)
        self.assertEqual(ctrl.frame(), PLACEHOLDER_JPEG)
        ctrl.set_resolution("3840x2160@60")
        self.assertEqual(ctrl.status()["mode"], (3840, 2160, 60))
        ctrl.hook("stop", DESKTOP)
        self.assertEqual(ctrl.status()["privacy_mode"], "off")
        self.assertEqual(ctrl.status()["virtual_monitors"], 1)

        # 2. LinuxDisplay headless render-node Xvfb + xrandr + fallback clipboard
        linux_cmds = []
        xvfb_proc = FakeProcess()
        ready = {"ok": False}

        def linux_run(cmd, **kwargs):
            linux_cmds.append(cmd)
            if cmd[0] == "xdpyinfo":
                if not ready["ok"]:
                    ready["ok"] = True
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
            if cmd[:2] == ["xrandr", "--current"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="Screen 0: current 2560 x 1440\n", stderr="")
            if cmd[:2] == ["xrandr", "--listmonitors"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="Monitors: 1\n", stderr="")
            if cmd[0] in ("wl-copy", "wl-paste", "xclip"):
                raise FileNotFoundError(cmd[0])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        linux = LinuxDisplay(self.root, display_env=":95", headless=True,
                             run=linux_run, popen=lambda *a, **kw: xvfb_proc)
        lctrl = DisplayController(linux)
        lctrl.hook("start", DESKTOP, "2560x1440@120")
        lctrl.set_monitors(2)
        self.assertEqual(lctrl.frame(), PLACEHOLDER_JPEG)
        self.assertEqual(lctrl.clipboard("push", "hello-gserver2"), {"ok": True})
        self.assertEqual(lctrl.clipboard("pull"), {"text": "hello-gserver2"})
        lctrl.hook("stop", DESKTOP)
        linux.close()
        self.assertTrue(xvfb_proc.terminated)

        # 3. MacDisplay privacy & resolution
        mac_cmds = []
        mac = MacDisplay(self.root, run=lambda cmd, **kw: (
            mac_cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        ))
        mac.privacy(True)
        mac.privacy(False)
        self.assertEqual(mac_cmds[0], ["pmset", "displaysleepnow"])
        self.assertEqual(mac_cmds[1], ["caffeinate", "-u", "-t", "1"])

    def test_agent_security_and_http_endpoints(self):
        sim = SimulatedDisplay()
        pairing = Pairing(state_file=self.root / "paired.json")
        agent = Agent(DisplayController(sim), pairing, lambda: sim.events.append(("restart",)),
                      token=TOKEN, details=DETAILS)

        # An unauthenticated external source gets the same denial as loopback.
        code, body = agent.dispatch("GET", "/api/status", {}, "203.0.113.9")
        self.assertEqual(code, 401)
        # Non-loopback IP cannot call /api/stream/hook
        code, body = agent.dispatch("POST", "/api/stream/hook", {"action": "start", "app": DESKTOP}, "192.0.2.40", TOKEN)
        self.assertEqual(code, 403)

        # Live HTTP server check
        with make_server(agent, bind="127.0.0.1", port=0) as server:
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Spoofed Host header -> 403
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/status", headers={"Host": "evil.example.com"})
                self.assertEqual(conn.getresponse().status, 403)
                conn.close()

                for token in ("", "wrong-key", TOKEN):
                    with self.subTest(token=token):
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        headers = {TOKEN_HEADER: token} if token else {}
                        conn.request("GET", "/api/status", headers=headers)
                        response = conn.getresponse()
                        data = json.loads(response.read())
                        self.assertEqual(response.status, 200 if token == TOKEN else 401)
                        if token != TOKEN:
                            self.assertEqual(data, {"error": "Invalid or missing X-Warp-Token"})
                        conn.close()

                # HUD page -> 200 HTML
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/hud")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertIn(b"ApolloWarp", resp.read())
                conn.close()

                # Full stream lifecycle & auto-pair over HTTP
                paired = client.agent_request("127.0.0.1", port, "/api/pair/auto", {"pin": "4821", "name": "test-client"}, token=TOKEN)
                self.assertTrue(paired["accepted"])
                hooked = client.agent_request("127.0.0.1", port, "/api/stream/hook",
                                              {"action": "start", "app": DESKTOP, "client_mode": "2560x1440@120"})
                self.assertEqual(hooked["privacy_mode"], "on")
                mon = client.agent_request("127.0.0.1", port, "/api/display/virtual-monitors", {"count": 2}, token=TOKEN)
                self.assertEqual(mon["virtual_monitors"], 2)
            finally:
                server.shutdown()

    def test_cli_end_to_end_dry_run_provision_and_overlay(self):
        # 1. provision-host + seed credentials
        settings = self.root / "agent.json"
        settings.write_text(json.dumps({"username": "apollo", "password": "secret-password"}), encoding="utf-8")
        prov = cli.invoke(cli.parser().parse_args([
            "--state-dir", str(self.root), "provision-host", str(self.root),
            "--headless", "--settings", str(settings),
        ]))
        self.assertTrue(prov["credentials_seeded"])
        self.assertEqual(prov["settings"]["headless_mode"], "enabled")
        apps = json.loads((self.root / "apps.json").read_text(encoding="utf-8"))
        self.assertEqual({a["name"] for a in apps["apps"]}, {DESKTOP, MIRROR})

        self.assertEqual(len(read_json(settings, {})["token"]), 32)
        write_json(self.root / "hosts.json", HOSTS)
        # 2. connect --dry-run with locally configured hosts
        for target, expected_ip in (("workstation", "192.0.2.54"), ("render-node", "192.0.2.50")):
            plan = cli.invoke(cli.parser().parse_args([
                "--state-dir", str(self.root), "--target", target,
                "connect", "--dry-run", "--size", "2560x1440", "--preset", "2560x1440@120",
            ]))
            self.assertEqual(plan["host"], expected_ip)
            self.assertIn("--yuv444", plan["command"])
            self.assertEqual(plan["preferences"]["fps"], 120)

        # 3. hosts and overlay --dump-model
        hosts_out = cli.invoke(cli.parser().parse_args(["hosts"]))
        self.assertIn("render-node", hosts_out)
        overlay_out = cli.invoke(cli.parser().parse_args(["--target", "render-node", "overlay", "--dump-model"]))
        self.assertEqual(overlay_out["target"], "render-node")
        self.assertEqual(overlay_out["button"], "⚡ W")


    def test_release_tree_contains_no_private_network_details(self):
        root = Path(__file__).resolve().parents[1]
        # Verify via SHA-256 digests so the public test file itself never embeds private identifiers.
        blocked_hashes = {
            "26f5bc86a19091003425148b78cb116fa16187b33a895bf9a3c42b621a4b671f",
            "83d23ff0a5c87918716fd0f1a8bf6fd8b9911bc6f199f2c8c9c24f8df7955753",
            "d429194127a736f0b0ca00c45753d20996401f5b8f38d4cf809826bc0d3e41f8",
            "c4ca0977df0e61c7ff26b25e5078f15c9e15fb2e9e9eb572494a4cf6bc6a59e7",
        }
        ip_pattern = re.compile(r"\b(?:192\.168\.(?!1\.)\d+\.\d+|10\.(?!20\.30\.)\d+\.\d+\.\d+)\b")
        for directory in (".github", "apollo_warp", "bin", "scripts", "src", "tests"):
            self.assertTrue(any((root / directory).iterdir()), directory)
        for path in root.rglob("*"):
            relative = path.relative_to(root)
            if any(part in {".git", "__pycache__"} for part in relative.parts):
                continue
            with self.subTest(file=str(relative)):
                if path.is_file() and (path.suffix in {".py", ".swift", ".cs", ".ps1", ".sh", ".html",
                                                       ".yml", ".yaml", ".md", ".json", ".plist", ".txt"}
                                       or relative.parts[0] == "bin"):
                    text = path.read_text(encoding="utf-8")
                    self.assertIsNone(ip_pattern.search(text))
                    words = {w.lower() for w in re.findall(r"[A-Za-z0-9_.-]+", text)}
                    for word in words:
                        digest = hashlib.sha256(word.encode("utf-8")).hexdigest()
                        self.assertNotIn(digest, blocked_hashes)

    def test_enroll_and_export_round_trip(self):
        subnets = ["10.20.30.0/24"]
        uri = encode_enrollment(TOKEN, HOSTS, subnets)
        self.assertTrue(uri.startswith("warp://"))
        self.assertEqual(decode_enrollment(uri), {"token": TOKEN, "hosts": HOSTS, "scan_subnets": subnets})
        write_json(self.root / "client.json", {"yuv444": False})
        result = cli.invoke(cli.parser().parse_args(["enroll", uri]))
        self.assertEqual(set(result["hosts"]), set(HOSTS))
        client_path = self.root / "client.json"
        self.assertEqual(read_json(client_path, {}), {"token": TOKEN, "yuv444": False, "scan_subnets": subnets})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(client_path.stat().st_mode), 0o600)
        self.assertEqual(load_hosts(self.root), HOSTS)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(["export-enroll"]), 0)
        self.assertEqual(decode_enrollment(output.getvalue().strip()), decode_enrollment(uri))
        cli.invoke(cli.parser().parse_args(["enroll", "new-token"]))
        self.assertEqual(read_json(client_path, {})["token"], "new-token")
        self.assertEqual(load_hosts(self.root), HOSTS)
        with self.assertRaises(ValueError):
            cli.invoke(cli.parser().parse_args(["enroll", "warp://%%%"]))

    def test_udp_discovery_ignores_wrong_token_and_stale_requests(self):
        with discovery.udp_listener(TOKEN, DETAILS, "127.0.0.1", 0) as port:
            self.assertEqual(list(discovery.broadcast_hosts("wrong-key", ["127.0.0.1"], port, 0.1)), [])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(0.1)
                with patch.object(discovery.time, "time", return_value=100):
                    stale = discovery.challenge(TOKEN)
                sock.sendto(json.dumps(stale).encode(), ("127.0.0.1", port))
                with self.assertRaises(TimeoutError):
                    sock.recvfrom(4096)
            found = dict(discovery.broadcast_hosts(TOKEN, ["127.0.0.1"], port, 0.15))
        self.assertEqual(found, {"stream-host": {"lan": "127.0.0.1", "os": "linux", "port": port}})

    def test_http_discover_merges_hosts_into_state(self):
        write_json(self.root / "hosts.json", {"offline": HOSTS["workstation"],
                                             "stream-host": {"lan": "127.0.0.1", "label": "lab"}})
        write_json(self.root / "client.json", {"token": TOKEN, "scan_subnets": ["127.0.0.1/32"]})
        agent = Agent(DisplayController(SimulatedDisplay()), None, None, token=TOKEN, details=DETAILS)
        with make_server(agent, bind="127.0.0.1", port=0) as server:
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.assertIsNone(discovery.probe_host("127.0.0.1", port, 0.3, "wrong-key"))
                response = client.agent_request("127.0.0.1", port, "/api/discover", token=TOKEN)
                self.assertEqual(response, {**DETAILS, "port": port})
                with patch.object(discovery, "interfaces", return_value=[]), \
                        patch.object(discovery, "command_output", return_value=""), \
                        patch.object(discovery, "broadcast_hosts", return_value=[]):
                    found = cli.invoke(cli.parser().parse_args(["--port", str(port), "discover", "--save"]))
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(found["stream-host"]["gpu"], "test GPU")
        self.assertEqual(load_hosts(self.root), {"offline": HOSTS["workstation"],
                                                "stream-host": {**found["stream-host"], "label": "lab"}})


if __name__ == "__main__":
    unittest.main()
