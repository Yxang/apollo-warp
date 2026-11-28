"""Discover enrolled ApolloWarp agents on IPv4 LAN and ZeroTier networks."""
import contextlib
import hashlib
import hmac
import http.client
import ipaddress
import json
import platform
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .client import ClientError, agent_request
from .config import AGENT_PORT, scan_networks, validate_token

CHALLENGE_HEADER = "X-Warp-Discovery-Challenge"
PROOF_HEADER = "X-Warp-Discovery-Proof"
MAX_PACKET = 4096


def signature(token, purpose, data):
    message = json.dumps([purpose, data], sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(token.encode(), message, hashlib.sha256).hexdigest()


def matches_signature(value, expected):
    return isinstance(value, str) and hmac.compare_digest(value.encode(), expected.encode())


def challenge(token):
    request = {"op": "discover", "ts": int(time.time()), "nonce": secrets.token_hex(16)}
    return {**request, "sig": signature(token, "request", request)}


def valid_challenge(request, token):
    if not isinstance(request, dict):
        return False
    op, ts, nonce = (request.get(key) for key in ("op", "ts", "nonce"))
    return (op == "discover" and type(ts) is int and abs(int(time.time()) - ts) <= 60
            and isinstance(nonce, str) and re.fullmatch(r"[0-9a-fA-F]{16,128}", nonce)
            and matches_signature(request.get("sig"), signature(
                token, "request", {"op": op, "ts": ts, "nonce": nonce})))


def http_proof(header, token, local_ip):
    try:
        ts, nonce, sig = header.split(":")
        request = {"op": "discover", "ts": int(ts), "nonce": nonce, "sig": sig}
    except (AttributeError, ValueError):
        return None
    if valid_challenge(request, token):
        return signature(token, "http-response", [nonce, local_ip])
    return None


def command_output(command):
    try:
        return subprocess.check_output(command, stderr=subprocess.DEVNULL, text=True,
                                       errors="replace", timeout=2)
    except (OSError, subprocess.SubprocessError):
        return ""


def interfaces():
    """Return (adapter name, IPv4 interface) pairs."""
    if sys.platform == "win32":
        output = command_output(["powershell.exe", "-NoProfile", "-Command",
                                 "Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object "
                                 "{ '{0}|{1}/{2}' -f $_.InterfaceAlias,$_.IPAddress,$_.PrefixLength }"])
        rows = [line.split("|", 1) for line in output.splitlines() if "|" in line]
    else:
        output = command_output(["ip", "-o", "-4", "addr"])
        rows = re.findall(r"^\s*\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", output, re.M)
        if not rows:
            adapter = ""
            for line in command_output(["ifconfig"]).splitlines():
                name = re.match(r"^(\S+?):?\s", line)
                if name:
                    adapter = name[1]
                match = re.search(r"\binet (?:addr:)?([\d.]+)\s+(?:netmask |Mask:)(0x[\da-fA-F]+|[\d.]+)", line)
                if match:
                    mask = str(ipaddress.IPv4Address(int(match[2], 16))) if match[2].startswith("0x") else match[2]
                    rows.append((adapter, f"{match[1]}/{mask}"))
    result = []
    for adapter, address in rows:
        try:
            interface = ipaddress.IPv4Interface(address.strip())
        except ValueError:
            continue
        if not interface.ip.is_loopback and not interface.ip.is_link_local:
            result.append((adapter.strip(), interface))
    if not result:
        try:
            addresses = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        except OSError:
            addresses = []
        for address in dict.fromkeys(detail[4][0] for detail in addresses):
            ip = ipaddress.IPv4Address(address)
            if not ip.is_loopback and not ip.is_link_local:
                result.append(("", ipaddress.IPv4Interface(f"{ip}/32")))
    return result


def host_details(settings):
    adapters = interfaces()
    lan = ""
    zerotier = ""
    for adapter, interface in adapters:
        label = adapter.lower()
        if label.startswith("zt") or "zerotier" in label:
            zerotier = zerotier or str(interface.ip)
        elif not label.startswith(("docker", "veth", "br-", "virbr", "feth", "utun")):
            lan = lan or str(interface.ip)
    if not zerotier and sys.platform == "darwin":
        try:
            networks = json.loads(command_output(["zerotier-cli", "-j", "listnetworks"]) or "[]")
            zerotier = next((str(interface.ip) for _, interface in adapters if any(
                str(interface) in network.get("assignedAddresses", []) for network in networks)), "")
        except (ValueError, TypeError, AttributeError):
            pass
    return {"name": settings.get("name") or socket.gethostname(),
            "os": settings.get("os") or {"Darwin": "macos"}.get(platform.system(), platform.system().lower()),
            "gpu": settings.get("gpu") or "",
            "lan": settings.get("lan") or lan,
            "zerotier": settings.get("zerotier") or zerotier}


@contextlib.contextmanager
def udp_listener(token, details, bind="0.0.0.0", port=AGENT_PORT):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((bind, port))
        sock.settimeout(0.1)
        stopped = threading.Event()

        def listen():
            while not stopped.is_set():
                try:
                    packet, peer = sock.recvfrom(MAX_PACKET)
                    request = json.loads(packet)
                    if not token or not valid_challenge(request, token):
                        continue
                    reply = {key: details.get(key, "") for key in ("name", "os", "lan", "zerotier")}
                    reply.update(port=sock.getsockname()[1], nonce=request["nonce"])
                    reply["sig"] = signature(token, "udp-response", reply)
                    sock.sendto(json.dumps(reply).encode(), peer)
                except (OSError, ValueError, RecursionError):
                    continue

        thread = threading.Thread(target=listen, name="warp-discovery", daemon=True)
        thread.start()
        try:
            yield sock.getsockname()[1]
        finally:
            stopped.set()
            thread.join()


def discovered_host(details, source, port):
    if not isinstance(details.get("name"), str) or not details["name"]:
        return None
    host = {"port": port}
    for key in ("lan", "zerotier"):
        try:
            host[key] = str(ipaddress.IPv4Address(details.get(key, "")))
        except ValueError:
            pass
    if source not in host.values():
        # Use the address that actually answered when the agent's reported
        # interfaces omit this network.
        host["zerotier" if host.get("lan") and not host.get("zerotier") else "lan"] = source
    for key in ("os", "gpu"):
        if isinstance(details.get(key), str) and details[key]:
            host[key] = details[key]
    return details["name"], host


def broadcast_hosts(token, broadcasts, port, timeout):
    request = challenge(token)
    packet = json.dumps(request).encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for address in broadcasts:
            try:
                sock.sendto(packet, (address, port))
            except OSError:
                continue
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            sock.settimeout(max(0.001, end - time.monotonic()))
            try:
                payload, peer = sock.recvfrom(MAX_PACKET)
            except (TimeoutError, socket.timeout, OSError):
                break
            try:
                reply = json.loads(payload)
                if not isinstance(reply, dict):
                    continue
                sig = reply.pop("sig", None)
                if (reply.get("nonce") == request["nonce"] and reply.get("port") == port
                        and matches_signature(sig, signature(token, "udp-response", reply))):
                    host = discovered_host(reply, peer[0], port)
                    if host:
                        yield host
            except (ValueError, RecursionError):
                continue


def probe_host(address, port, timeout, token):
    # Prove the service knows the secret before sending it to a scan candidate.
    request = challenge(token)
    header = "{ts}:{nonce}:{sig}".format(**request)
    connection = http.client.HTTPConnection(address, port, timeout=timeout)
    try:
        connection.request("GET", "/api/discover", headers={CHALLENGE_HEADER: header})
        response = connection.getresponse()
        if response.status != 401 or not matches_signature(response.getheader(PROOF_HEADER),
                signature(token, "http-response", [request["nonce"], address])):
            return None
        details = agent_request(address, port, "/api/discover", timeout=timeout, token=token)
        return discovered_host(details, address, port)
    except (OSError, http.client.HTTPException, ClientError):
        return None
    finally:
        connection.close()


def merge_hosts(saved, found):
    for name, details in found.items():
        saved[name] = {**saved.get(name, {}), **details}
    return saved


def discover_hosts(token, subnets=(), extra_ips=(), port=AGENT_PORT, timeout=0.6):
    token = validate_token(token)
    explicit = [ipaddress.IPv4Network(net) for net in scan_networks(subnets)]
    adapters = [interface for _, interface in interfaces() if interface.ip.is_private]
    local = [ipaddress.IPv4Network((interface.ip, max(24, interface.network.prefixlen)), strict=False)
             for interface in adapters]
    broadcasts = {"255.255.255.255", *(str(interface.network.broadcast_address) for interface in adapters
                                       if interface.network.prefixlen <= 30)}
    candidates = {str(address) for network in set(explicit + local) for address in network.hosts()}
    neighbors = command_output(["arp", "-a"])
    extra_ips = set(extra_ips)
    for value in set(re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", neighbors)) | extra_ips:
        try:
            address = ipaddress.IPv4Address(value)
        except ValueError:
            continue
        if not (address.is_multicast or address.is_unspecified) and (value in extra_ips or address.is_private):
            candidates.add(str(address))
    found = {}
    with ThreadPoolExecutor(max_workers=64) as pool:
        udp = pool.submit(lambda: list(broadcast_hosts(token, broadcasts, port, timeout)))
        probes = pool.map(lambda address: probe_host(address, port, timeout, token), sorted(candidates))
        for name, details in udp.result():
            merge_hosts(found, {name: details})
        for result in probes:
            if result:
                name, details = result
                merge_hosts(found, {name: details})
    return found
