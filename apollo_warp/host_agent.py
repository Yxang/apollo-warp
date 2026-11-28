"""Single-instance HTTP companion for the Windows desktop session."""
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import AGENT_PORT, TOKEN_HEADER, TRUSTED, trusted
from .discovery import CHALLENGE_HEADER, PROOF_HEADER, host_details, http_proof, udp_listener
from .display_driver import DisplayError
from .provision_host import ApolloError

LOG = logging.getLogger("apollo-warp-agent")
MAX_BODY = 256 * 1024
HUD = Path(__file__).with_name("hud.html")


@contextlib.contextmanager
def single_instance(path):
    directory = Path(path).parent
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b", buffering=0) as lock:
        if os.name == "nt":
            import msvcrt
            acquire = lambda: msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            acquire = lambda: fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            acquire()
        except OSError as error:
            raise RuntimeError("Another apollo-warp-agent holds the instance lock") from error
        yield


class Agent:
    def __init__(self, display, pairing, restart, networks=TRUSTED, *, token="", details=None):
        self.display = display
        self.pairing = pairing
        self.restart = restart
        self.networks = tuple(ipaddress.ip_network(network) for network in networks)
        self.lock = threading.RLock()
        self.token = token
        self.details = host_details({}) if details is None else details
        self.port = AGENT_PORT

    def authorize(self, method, path, address, supplied_token):
        loopback = trusted(address)
        local_hook = method == "POST" and path == "/api/stream/hook" and loopback
        if self.token and (path == "/api" or path.startswith("/api/")) and not local_hook:
            if not hmac.compare_digest(self.token.encode(), supplied_token.encode()):
                return 401, {"error": "Invalid or missing X-Warp-Token"}
        if not self.token and not trusted(address, self.networks):
            return 403, {"error": "Source IP is outside the trusted networks"}
        if method == "POST" and path == "/api/stream/hook" and not loopback:
            return 403, {"error": "Stream hooks are local to Apollo"}
        return None

    def dispatch(self, method, path, data, address, token=""):
        denied = self.authorize(method, path, address, token)
        if denied:
            return denied
        if method == "GET" and path == "/api/discover":
            return 200, {**self.details, "port": self.port}
        try:
            if method == "POST" and path == "/api/pair/auto":
                accepted = self.pairing.submit(data.get("pin"), data.get("name"))
                return (200, {"accepted": True}) if accepted else (409, {"error": "No pending PIN request"})
            if method == "POST" and path == "/api/service/restart":
                self.restart()
                return 200, {"ok": True}
            with self.lock:
                status, payload = self.display_request(method, path, data)
                return status, payload
        except ValueError as error:
            return 400, {"error": str(error)}
        except (ApolloError, DisplayError) as error:
            return 502, {"error": str(error)}

    def display_request(self, method, path, data):
        if method == "GET" and path == "/api/status":
            return 200, self.display.status()
        if method == "GET" and path == "/api/display/secondary-frame":
            return 200, self.display.frame()
        if method == "POST":
            routes = {
                "/api/display/mode": lambda: self.display.set_privacy(data.get("privacy_mode")),
                "/api/display/resolution": lambda: self.display.set_resolution(data.get("preset")),
                "/api/display/virtual-monitors": lambda: self.display.set_monitors(data.get("count")),
                "/api/clipboard": lambda: self.display.clipboard(data.get("action"), data.get("text")),
                "/api/stream/hook": lambda: self.display.hook(
                    data.get("action"), data.get("app"), data.get("client_mode")),
            }
            if path in routes:
                return 200, routes[path]()
        return 404, {"error": "Unknown endpoint"}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, format_string, *args):
        LOG.info("%s %s", self.client_address[0], format_string % args)

    def send_payload(self, status, payload, content_type="application/json; charset=utf-8", *, proof=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if proof:
            self.send_header(PROOF_HEADER, proof)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def parse_request(self):
        if not super().parse_request():
            return False
        # Validate the authority against the address that received the connection.
        local_ip, local_port = self.connection.getsockname()[:2]
        allowed = {f"{local_ip}:{local_port}"}
        if local_ip == "127.0.0.1":
            allowed.add(f"localhost:{local_port}")
        if local_port == 80:
            allowed.update(host.split(":")[0] for host in tuple(allowed))
        authority = self.headers.get("Host")
        if authority not in allowed:
            self.send_payload(403, {"error": "Open the agent using its local IP address"})
            return False
        token_values = self.headers.get_all(TOKEN_HEADER, [])
        self.token = token_values[0] if len(token_values) == 1 else ""
        self.path = self.path.partition("?")[0]
        agent = self.server.agent
        denied = agent.authorize(self.command, self.path, self.client_address[0], self.token)
        if denied:
            proof = None
            if self.command == "GET" and self.path == "/api/discover" and denied[0] == 401:
                proof = http_proof(self.headers.get(CHALLENGE_HEADER), agent.token, local_ip)
            self.send_payload(*denied, proof=proof)
            return False
        return True

    def handle_api(self, method):
        if method == "GET" and self.path == "/hud":
            self.send_payload(200, HUD.read_bytes(), "text/html; charset=utf-8")
            return
        data = {}
        if method == "POST":
            authority = self.headers.get("Host")
            origin = self.headers.get("Origin")
            if origin and origin != f"http://{authority}":
                self.send_payload(403, {"error": "Cross-origin writes are denied"})
                return
            if self.headers.get_content_type() != "application/json":
                self.send_payload(415, {"error": "Expected application/json"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY:
                    self.send_payload(413, {"error": "Invalid request size"})
                    return
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError
            except (ValueError, TimeoutError, RecursionError):
                self.send_payload(400, {"error": "Expected a JSON object"})
                return
        try:
            status, result = self.server.agent.dispatch(
                method, self.path, data, self.client_address[0], self.token)
        except OSError:
            LOG.exception("Agent operation failed")
            status, result = 500, {"error": "Host operation failed"}
        media = "image/jpeg" if isinstance(result, bytes) else "application/json; charset=utf-8"
        self.send_payload(status, result, media)

    def do_GET(self):
        self.handle_api("GET")

    def do_POST(self):
        self.handle_api("POST")


def make_server(agent, bind="0.0.0.0", port=AGENT_PORT):
    server = ThreadingHTTPServer((bind, port), Handler)
    server.agent = agent
    agent.port = server.server_address[1]
    return server


def serve(agent, lock_path, bind="0.0.0.0", port=AGENT_PORT):
    with single_instance(lock_path), make_server(agent, bind, port) as server, \
            udp_listener(agent.token, agent.details, bind, agent.port):
        agent.display.recover()
        LOG.info("Listening on %s:%s", *server.server_address)
        try:
            server.serve_forever()
        finally:
            with agent.lock:
                try:
                    if agent.display.app:
                        agent.display.hook("stop", agent.display.app)
                finally:
                    agent.display.recover()
