"""Country-aware ePDG egress coordination.

The control plane never edits host routes from its container namespace.  Instead it publishes a
small desired-state document under the shared data directory.  The host-side
``mdd-sim-gateway-orchestrator`` resolves each line's ePDG and owns the per-country sing-box TUN + /32
routes.  Engine startup waits for the corresponding line to become ready, preventing an IKE
attempt from leaking through the wrong country's default route.

The opt-in container transport instead consumes a separate, versioned SOCKS status.
That status confirms listener readiness only; it never claims a host route exists.
"""
from __future__ import annotations

import json
import importlib.util
import ipaddress
import os
import re
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from copy import deepcopy
from urllib.parse import unquote, urlsplit

from . import config as cfg
from .vowifi_support import epdg_fqdn, is_fake_ip_address, placeholder_epdg_address, unusable_epdg_address
from .egress_contract import current_status, socks_endpoint, proxy_fingerprint

_HERE = os.path.dirname(__file__)
_MCC_PATH = os.path.join(_HERE, "mcc_country.json")
_ORCH_DIR = os.path.join(cfg.DATA_DIR, "orchestrator")
_DESIRED = os.path.join(_ORCH_DIR, "desired.json")
_STATUS = os.path.join(_ORCH_DIR, "proxy-status.json")
_RESELECT = os.path.join(_ORCH_DIR, "exit-reselect.json")
_STALLED = os.path.join(_ORCH_DIR, "exit-stalled.json")
_TEST_REQUEST_DIR = os.path.join(_ORCH_DIR, "exit-test-requests")
# A line healthy at least this long has proved its exit node can carry IMS.
RESELECT_MIN_STABLE_SECONDS = float(os.environ.get("MDD_EXIT_RESELECT_MIN_STABLE", "600"))


class EgressError(RuntimeError):
    pass


# Reason code shared by the start path, the status machine and the WebUI.
EPDG_PLACEHOLDER = "epdg_placeholder"
EPDG_PLACEHOLDER_MESSAGE = (
    "The carrier publishes no public VoWiFi (ePDG) gateway for this SIM: its DNS answers "
    "with a placeholder address (such as 127.0.0.1). This is a carrier-side limitation, not a "
    "problem with the country exit. Set the carrier's real ePDG on the line if you know it.")
EPDG_UNROUTABLE_MESSAGE = (
    "The ePDG address configured on this line is a loopback or unroutable address and can "
    "never reach the carrier. Clear it or enter the carrier's real ePDG.")


class EpdgPlaceholderError(EgressError):
    """The ePDG name resolved, but only to addresses no carrier gateway can have.

    A subclass so callers that only know EgressError still fail closed, but distinct so the
    start path can report the carrier instead of blaming the exit (and never fail over)."""
    code = EPDG_PLACEHOLDER

    def __init__(self, message: str = EPDG_PLACEHOLDER_MESSAGE):
        super().__init__(message)


class UdpProbeUnanswered(EgressError):
    """The exit accepted the UDP relay, but no public DNS/STUN target answered through it.

    Weak evidence by nature: some proxies block STUN and port 53 yet carry IKE on UDP
    500/4500, which these probes never touch (issue #275). Callers present it as advisory.
    """


def udp_probe_targets() -> list[str]:
    """Public resolvers the UDP probe may use, in order.

    One hard-coded resolver made the probe a test of that address rather than of UDP: an
    exit whose provider blackholes 1.1.1.1, or whose panel routes port 53 somewhere of its
    own, failed a check it should have passed — and the exit it condemned carries IKE on
    UDP 500/4500, which has nothing to do with DNS. Any one answer proves the path.
    """
    raw = os.environ.get("MDD_UDP_PROBE_TARGETS", "1.1.1.1,8.8.8.8,9.9.9.9")
    targets = []
    for value in raw.split(","):
        value = value.strip()
        try:
            socket.inet_aton(value)
        except OSError:
            continue
        if value not in targets:
            targets.append(value)
    return targets or ["1.1.1.1"]


def stun_probe_targets() -> list[tuple[str, int]]:
    """STUN servers the UDP probe may use, in order.

    STUN is what the DNS probe should have been: a bare UDP round trip, on ports no
    resolver policy rewrites, answered by servers that exist to confirm exactly this.
    """
    raw = os.environ.get("MDD_UDP_STUN_TARGETS",
                         "stun.cloudflare.com:3478,stun.l.google.com:19302")
    targets = []
    for value in raw.split(","):
        value = value.strip()
        if not value:
            continue
        name, _, port = value.rpartition(":")
        if not name or not port.isdigit() or not 0 < int(port) <= 65535:
            continue
        if (name, int(port)) not in targets:
            targets.append((name, int(port)))
    return targets


def udp_probe_plan() -> list[tuple]:
    """DNS and STUN probes interleaved, so neither family decides the verdict alone.

    Interleaved rather than appended: a hard-coded resolver being unreachable must not push
    the STUN probes past the time budget, which is how one blocked address used to condemn
    an exit that carries IKE.
    """
    dns = [("dns", target, 53) for target in udp_probe_targets()]
    stun = [("stun", name, port) for name, port in stun_probe_targets()]
    plan = []
    for index in range(max(len(dns), len(stun))):
        if index < len(dns):
            plan.append(dns[index])
        if index < len(stun):
            plan.append(stun[index])
    return plan or [("dns", "1.1.1.1", 53)]


def _recv_exact(stream: socket.socket, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.recv(remaining)
        if not chunk:
            raise EgressError("SOCKS5 proxy closed the UDP negotiation")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _dns_name(value: str) -> bytes:
    labels = value.rstrip(".").encode("idna").split(b".")
    if not labels or any(not label or len(label) > 63 for label in labels):
        raise EgressError("invalid ePDG DNS name")
    return b"".join(bytes([len(label)]) + label for label in labels) + b"\x00"


def _dns_ipv4_answer(message: bytes, transaction: bytes) -> str:
    if len(message) < 12 or message[:2] != transaction or not (message[2] & 0x80) \
            or message[3] & 0x0f:
        raise EgressError("ePDG DNS response was invalid")
    questions, answers = struct.unpack("!HH", message[4:8])

    def skip_name(offset):
        while offset < len(message):
            length = message[offset]
            if length & 0xc0 == 0xc0:
                return offset + 2
            offset += 1
            if length == 0:
                return offset
            offset += length
        raise EgressError("ePDG DNS response was truncated")

    offset = 12
    for _ in range(questions):
        offset = skip_name(offset) + 4
    rejected = []
    for _ in range(answers):
        offset = skip_name(offset)
        if offset + 10 > len(message):
            break
        record_type, record_class, _ttl, length = struct.unpack(
            "!HHIH", message[offset:offset + 10])
        offset += 10
        value = message[offset:offset + length]
        if record_type == 1 and record_class == 1 and length == 4:
            address = socket.inet_ntoa(value)
            if not unusable_epdg_address(address):
                return address
            rejected.append(address)
        offset += length
    if rejected and all(placeholder_epdg_address(address) for address in rejected):
        # The zone exists and answered, but only with a dummy (3HK publishes 127.0.0.1).
        raise EpdgPlaceholderError()
    if rejected:
        raise EgressError("ePDG DNS returned a synthetic address")
    raise EgressError("ePDG DNS response had no IPv4 address")


def _udp_probe_once(host: str, port: int, probe: tuple, timeout: float,
                    username: str = "", password: str = "") -> int | str:
    """One complete SOCKS5 UDP ASSOCIATE carrying `probe`, returning the round trip in ms.

    `probe` is (kind, target_host, target_port): "dns" sends an A query, "stun" a Binding
    Request. The target may be a name — the relay resolves it, which is also what a real
    exit has to do.
    """
    kind, target_host, target_port, *parameters = probe
    if kind == "stun":
        transaction = os.urandom(12)
        payload = struct.pack("!HH", 0x0001, 0) + b"\x21\x12\xa4\x42" + transaction
    else:
        transaction = os.urandom(2)
        query_name = parameters[0] if parameters else "cloudflare.com"
        payload = transaction + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" \
            + _dns_name(query_name) + b"\x00\x01\x00\x01"

    started = time.monotonic()
    with socket.create_connection((host, int(port)), timeout=timeout) as stream:
        stream.settimeout(timeout)
        methods = b"\x00\x02" if username or password else b"\x00"
        stream.sendall(b"\x05" + bytes([len(methods)]) + methods)
        method = _recv_exact(stream, 2)
        if method == b"\x05\x02":
            user, secret = username.encode(), password.encode()
            if not user or len(user) > 255 or len(secret) > 255:
                raise EgressError("SOCKS5 username or password is invalid")
            stream.sendall(b"\x01" + bytes([len(user)]) + user
                           + bytes([len(secret)]) + secret)
            if _recv_exact(stream, 2) != b"\x01\x00":
                raise EgressError("SOCKS5 username or password was rejected")
        elif method != b"\x05\x00":
            raise EgressError("SOCKS5 proxy rejected UDP test negotiation")
        stream.sendall(b"\x05\x03\x00\x01\x00\x00\x00\x00\x00\x00")
        head = _recv_exact(stream, 4)
        if head[:2] != b"\x05\x00":
            raise EgressError(f"SOCKS5 proxy rejected UDP associate (code {head[1]})")
        atyp = head[3]
        if atyp == 1:
            relay_host = socket.inet_ntoa(_recv_exact(stream, 4))
        elif atyp == 3:
            relay_host = _recv_exact(stream, _recv_exact(stream, 1)[0]).decode("ascii")
        elif atyp == 4:
            relay_host = socket.inet_ntop(socket.AF_INET6, _recv_exact(stream, 16))
        else:
            raise EgressError("SOCKS5 proxy returned an invalid UDP relay address")
        relay_port = struct.unpack("!H", _recv_exact(stream, 2))[0]
        if relay_host in {"0.0.0.0", "::"}:
            relay_host = host

        try:
            destination = b"\x01" + socket.inet_aton(target_host)
        except OSError:
            name = target_host.encode("idna")
            destination = b"\x03" + bytes([len(name)]) + name
        packet = b"\x00\x00\x00" + destination + struct.pack("!H", target_port) + payload
        family = socket.AF_INET6 if ":" in relay_host else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as udp:
            udp.settimeout(timeout)
            udp.sendto(packet, (relay_host, relay_port))
            try:
                response, _ = udp.recvfrom(4096)
            except socket.timeout as exc:
                # The SOCKS handshake and relay both worked; only this target stayed silent.
                raise UdpProbeUnanswered("timed out") from exc
        if len(response) < 10 or response[0:3] != b"\x00\x00\x00":
            raise EgressError("SOCKS5 proxy returned an invalid UDP response")
        # Skip the variable SOCKS destination header before reading the answer itself.
        response_atyp = response[3]
        offset = 4 + (4 if response_atyp == 1 else 16 if response_atyp == 4
                      else 1 + response[4] if response_atyp == 3 else -100) + 2
        if offset < 6:
            raise EgressError("SOCKS5 proxy returned an invalid UDP response")
        answer = response[offset:]
        if kind == "stun":
            # Binding Success, same magic cookie and transaction id.
            if len(answer) < 20 or answer[0:2] != b"\x01\x01" \
                    or answer[4:8] != b"\x21\x12\xa4\x42" or answer[8:20] != transaction:
                raise EgressError("STUN response did not match the test request")
        elif len(answer) < 4 or answer[0:2] != transaction or not (answer[2] & 0x80):
            raise EgressError("UDP DNS response did not match the test request")
        if kind == "resolve":
            return _dns_ipv4_answer(answer, transaction)
    return max(1, round((time.monotonic() - started) * 1000))


def resolve_ipv4_via_socks(proxy_url: str, name: str, timeout: float = 8.0) -> str:
    """Resolve an ePDG through a public resolver reached from the selected country exit."""
    parsed = urlsplit(proxy_url)
    if parsed.scheme != "socks5" or not parsed.hostname or parsed.port is None:
        raise EgressError("invalid internal SOCKS endpoint")
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    failures = []
    placeholder = None
    for resolver in udp_probe_targets():
        try:
            return str(_udp_probe_once(parsed.hostname, parsed.port,
                                      ("resolve", resolver, 53, name), timeout,
                                      username, password))
        except EpdgPlaceholderError as exc:
            # A real answer, not a transport failure. Ask the remaining resolvers anyway (an
            # exit could rewrite one of them), but never return the placeholder itself.
            placeholder = exc
        except (EgressError, OSError, ValueError, struct.error) as exc:
            failures.append(str(exc))
    if placeholder is not None:
        raise placeholder
    raise EgressError("ePDG DNS resolution failed through country exit: " + "; ".join(failures))


def require_usable_epdg_literal(address: str) -> str:
    """A user-entered ePDG IP literal is honoured unless it can never be a carrier gateway."""
    if placeholder_epdg_address(address):
        raise EpdgPlaceholderError(EPDG_UNROUTABLE_MESSAGE)
    if unusable_epdg_address(address):
        raise EgressError(EPDG_UNROUTABLE_MESSAGE)
    return address


def test_udp_proxy(host: str, port: int, timeout: float = 24.0,
                   username: str = "", password: str = "") -> int:
    """Prove a SOCKS5 listener carries UDP, and return the round trip in ms.

    Country exits expose a loopback-only SOCKS5 listener. Testing that listener checks
    the complete configured outbound, including the UDP path VoWiFi IKE actually requires.

    DNS alone was the wrong question to ask. VoWiFi carries IKE on UDP 500/4500 and never
    queries these resolvers, while port 53 is among the most intercepted, redirected and
    rewritten ports there is — a panel with a DNS rule of its own, or a provider hijacking
    53, failed exits that carry IMS perfectly well. STUN probes are therefore interleaved
    with the DNS ones: they answer the actual question (does a UDP round trip survive this
    exit) on a port nobody rewrites. Any single answer passes.

    Each probe gets its own ASSOCIATE: a relay binds to the source port of the first
    datagram it sees, so a second target sent through the same session is discarded rather
    than answered. A completely silent first pass is repeated once. In the field, a country
    exit that had just been started sometimes dropped its first UDP generation and passed an
    immediate manual retry; doing that bounded confirmation here avoids turning a cold-start
    race into an operator-visible failure while two fully silent passes still fail closed.
    """
    plan = udp_probe_plan()
    attempts = 2
    per_probe = max(2.0, timeout / (len(plan) * attempts))
    failures: dict[tuple, tuple[str, int]] = {}
    unanswered = True
    for attempt in range(attempts):
        for probe in plan:
            try:
                return _udp_probe_once(host, port, probe, per_probe, username, password)
            except (EgressError, OSError, ValueError, struct.error) as exc:
                if not isinstance(exc, UdpProbeUnanswered):
                    unanswered = False
                previous = failures.get(probe)
                message = previous[0] if previous and isinstance(exc, UdpProbeUnanswered) else str(exc)
                failures[probe] = (message, (previous[1] if previous else 0) + 1)
        if attempt + 1 < attempts:
            time.sleep(.4)
    detail = []
    for probe in plan:
        error, count = failures[probe]
        suffix = f" ({count} attempts)" if count > 1 else ""
        detail.append(f"{probe[0]}/{probe[1]}: {error}{suffix}")
    error = UdpProbeUnanswered if unanswered else EgressError
    raise error("UDP test failed — " + "; ".join(detail))


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _write_private_json(path: Path, value: dict):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _process_detail(process: subprocess.Popen | None, limit: int = 300) -> str:
    """Whatever the test proxy printed before giving up, trimmed to one readable line.

    Both streams are drained: sing-box reports on stderr while Xray-core writes its log to
    stdout, so reading only one of them left whichever engine actually failed unquoted.
    Call this only after the process has been stopped — these reads run to EOF.
    """
    if not process:
        return ""
    lines: list[str] = []
    for stream in (process.stdout, process.stderr):
        if not stream:
            continue
        try:
            text = stream.read() or ""
        except (OSError, ValueError):
            continue
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        lines += [line.strip() for line in text.splitlines() if line.strip()]
    return " | ".join(lines[-3:])[:limit]


def _wait_tcp(port: int, process: subprocess.Popen, timeout: float = 4.0, what: str = "proxy"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            # The reason the process printed is the whole diagnosis; discarding it left the
            # operator with a generic failure for a node their other clients accept.
            detail = _process_detail(process)
            raise EgressError(f"{what} exited during startup"
                              + (f": {detail}" if detail else ""))
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=.2):
                return
        except OSError:
            time.sleep(.08)
    raise EgressError(f"{what} did not become ready")


def _stop_process(process: subprocess.Popen | None):
    if not process or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _config_error(summary: str, completed) -> str:
    """Attach the checker's own complaint; it names the field an operator must fix."""
    text = ((completed.stderr or "") + "\n" + (completed.stdout or "")).strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    detail = " | ".join(lines[-2:])[:300]
    return f"{summary}: {detail}" if detail else summary


def _orchestrator_module():
    path = Path(__file__).resolve().parents[2] / "host" / "mdd_orchestrator.py"
    # The control container runs from /app/control, with host/ mounted separately.
    # The loaded module imports host.modem_probe, so make its package root importable.
    package_root = str(path.parent.parent)
    if package_root not in sys.path:
        sys.path.insert(0, package_root)
    spec = importlib.util.spec_from_file_location("mdd_proxy_test_orchestrator", path)
    if not spec or not spec.loader:
        raise EgressError("proxy protocol support is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def describe_proxy_profile(profile: dict) -> dict:
    """Summarize how the gateway understood a pasted node, with no secret in the result.

    "It works in my other client" is only answerable by showing what this gateway parsed:
    a missing obfs or an SNI read from the wrong parameter is invisible otherwise. Server
    host, ports, passwords, UUIDs and keys are deliberately absent — only whether they are
    present, and the switches that decide whether the node can carry IKE at all.
    """
    kind = str(profile.get("type") or "").lower()
    if kind == "socks5":
        return {"protocol": "socks5", "udp_capable": True}
    value = str(profile.get("value") or "").strip()
    if not value:
        return {"error": "node share link is empty"}
    try:
        helper = _orchestrator_module()
        if value.startswith("{") or value.split("://", 1)[0].lower() in ("socks", "socks5"):
            outbound = helper.parse_manual_outbound(value, "describe")
            node = {}
        else:
            node = helper.parse_share_link(value)
            # Only to read TLS/transport back out for display. A node carried by Xray is
            # not describable through the sing-box converter, and refusing to describe it
            # would hide the very summary that explains why it goes to Xray.
            outbound = helper.clash_outbound({**node, "encryption": "none"}, "describe")
    except (ValueError, EgressError) as exc:
        return {"error": str(exc)}
    tls = outbound.get("tls") or {}
    # Report the algorithm family only; the value itself is client key material.
    encryption = str((node or {}).get("encryption") or "none")
    encryption = "" if encryption.lower() in ("", "none") else encryption.split(".")[0]
    summary = {
        "protocol": str(outbound.get("type") or ""),
        "transport": str(node.get("network") or "tcp") if node else "",
        "tls": bool(tls.get("enabled")),
        "sni": str(tls.get("server_name") or ""),
        "alpn": list(tls.get("alpn") or []),
        "skip_cert_verify": bool(tls.get("insecure")),
        "reality": bool((tls.get("reality") or {}).get("enabled")),
        "utls_fingerprint": str((tls.get("utls") or {}).get("fingerprint") or ""),
        "obfs": str((outbound.get("obfs") or {}).get("type") or ""),
        "obfs_password_set": bool((outbound.get("obfs") or {}).get("password")),
        "flow": str(outbound.get("flow") or ""),
        "encryption": encryption,
        "udp_capable": helper.outbound_supports_udp(outbound),
        # Which engine actually carries this node — the answer to "my other client works".
        "engine": "xray" if node and helper.node_needs_xray(node) else "sing-box",
    }
    return {key: value for key, value in summary.items() if value not in ("", [], False)} \
        | {"udp_capable": summary["udp_capable"], "protocol": summary["protocol"],
           "engine": summary["engine"]}


def test_proxy_profile(profile: dict, timeout: float = 24.0) -> int:
    """Test a node/SOCKS5 profile without assigning it to or changing a country exit."""
    kind = str(profile.get("type") or "").lower()
    if kind == "socks5":
        host = str(profile.get("server") or "").strip()
        port = int(profile.get("port") or 1080)
        if not host or not 0 < port <= 65535:
            raise EgressError("SOCKS5 server or port is invalid")
        return test_udp_proxy(host, port, timeout, str(profile.get("username") or ""),
                              str(profile.get("password") or ""))
    if kind != "node":
        raise EgressError("only individual nodes and SOCKS5 proxies can be tested here")

    value = str(profile.get("value") or "").strip()
    if not value:
        raise EgressError("node share link is empty")
    singbox = shutil.which(os.environ.get("MDD_SINGBOX_BIN", "sing-box"))
    if not singbox:
        raise EgressError("sing-box executable not found")
    helper = _orchestrator_module()
    node = helper.parse_share_link(value) if value.lower().startswith("vless://") else None
    # REALITY and XHTTP are Xray protocols; testing them through sing-box measured sing-box's
    # compatibility with the server's Xray build rather than whether the node works.
    via_xray = bool(node and helper.node_needs_xray(node))
    local_port, bridge_port = _free_loopback_port(), _free_loopback_port()
    if via_xray:
        # Use the same pre-TUN TCP DNS path as the permanent country bridge. Letting the
        # temporary Xray resolve this name through host UDP/Fake-IP DNS can recurse into
        # an existing country TUN, making the library test fail while that exit works.
        original_server = str(node.get("server") or "").strip()
        node = {**node, "servername": node.get("servername") or original_server}
        try:
            node["server"] = str(ipaddress.ip_address(original_server))
        except ValueError:
            try:
                addresses, _ttl = helper.resolve_ipv4_direct_dns_tcp(original_server)
                node["server"] = addresses[0]
            except (RuntimeError, ValueError, IndexError) as exc:
                raise EgressError("proxy node DNS lookup failed before UDP test") from exc
        outbound = {"type": "socks", "tag": "test-out", "version": "5",
                    "server": "127.0.0.1", "server_port": bridge_port}
    else:
        outbound = (helper.clash_outbound(node, "test-out") if node
                    else helper.parse_manual_outbound(value, "test-out"))
    if not helper.outbound_supports_udp(outbound):
        raise EgressError("this node protocol does not support UDP")

    sing_config = {
        "log": {"level": "warn"},
        "inbounds": [{"type": "socks", "tag": "test-in", "listen": "127.0.0.1",
                      "listen_port": local_port}],
        "outbounds": [outbound],
        "route": {"rules": [{"inbound": ["test-in"], "outbound": "test-out"}],
                  "auto_detect_interface": True},
    }
    sing_process = xray_process = None
    with tempfile.TemporaryDirectory(prefix="mdd-proxy-test-") as directory:
        root = Path(directory)
        sing_path = root / "sing-box.json"
        _write_private_json(sing_path, sing_config)
        check = subprocess.run([singbox, "check", "-c", str(sing_path)], text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
        if check.returncode:
            raise EgressError(_config_error("node configuration is invalid", check))
        try:
            if via_xray:
                xray = shutil.which(os.environ.get("MDD_XRAY_BIN", "xray"))
                if not xray:
                    raise EgressError("Xray-core executable not found for this node")
                xray_config = {
                    "log": {"loglevel": "warning"},
                    "inbounds": [{"listen": "127.0.0.1", "port": bridge_port,
                                  "protocol": "socks", "tag": "test-in",
                                  "settings": {"auth": "noauth", "udp": True,
                                               "ip": "127.0.0.1"}}],
                    "outbounds": [helper.xray_outbound(node, "test-out")],
                    "routing": {"domainStrategy": "AsIs", "rules": [{"type": "field",
                                "inboundTag": ["test-in"], "outboundTag": "test-out"}]},
                }
                xray_path = root / "xray.json"
                _write_private_json(xray_path, xray_config)
                xcheck = subprocess.run([xray, "run", "-test", "-config", str(xray_path)],
                                        text=True, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, timeout=8)
                if xcheck.returncode:
                    raise EgressError(
                        _config_error("Xray node configuration is invalid", xcheck))
                xray_process = subprocess.Popen([xray, "run", "-config", str(xray_path)],
                                                stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE, text=True)
                _wait_tcp(bridge_port, xray_process, what="Xray-core")
            sing_process = subprocess.Popen([singbox, "run", "-c", str(sing_path)],
                                            stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, text=True)
            _wait_tcp(local_port, sing_process, what="sing-box")
            try:
                return test_udp_proxy("127.0.0.1", local_port, timeout)
            except EgressError as exc:
                # The proxy is up but the node did not carry the probe. What the engines
                # logged while trying (handshake refused, auth rejected, no activity) is the
                # difference between "your node is wrong" and "we built it wrong". The node's
                # own engine is quoted first: for a REALITY node that is Xray, and a bare
                # "timed out" with sing-box's silence behind it explains nothing.
                _stop_process(sing_process)
                _stop_process(xray_process)
                details = [text for text in (_process_detail(xray_process),
                                             _process_detail(sing_process)) if text]
                raise type(exc)(
                    f"{exc}" + (f" — {' ;; '.join(details)}" if details else "")) from exc
        finally:
            _stop_process(sing_process)
            _stop_process(xray_process)


def _atomic_json(path: str, value: dict):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _mcc_map() -> dict[str, str]:
    return _read_json(_MCC_PATH)


def normalize_country(value: str | None) -> str:
    value = str(value or "").strip().lower().replace("_", "-")
    # Accept en-GB / zh_US style locale values but store ISO-3166 alpha-2 only.
    if "-" in value:
        value = value.rsplit("-", 1)[-1]
    return value if len(value) == 2 and value.isalpha() else ""


def country_for_mcc(mcc: str | int | None) -> str:
    return normalize_country(_mcc_map().get(str(mcc or "").zfill(3)))


def line_country(inst: dict) -> str:
    """Per-line override wins; otherwise infer the SIM home country from its MCC."""
    return normalize_country(inst.get("proxy_country")) or country_for_mcc(inst.get("mcc"))


def epdg_for(inst: dict) -> str:
    explicit = cfg.epdg_address(inst)
    if explicit:
        return explicit
    mcc = str(inst.get("mcc") or "").strip()
    mnc_value = inst.get("mnc")
    mnc = str(mnc_value).zfill(2) if type(mnc_value) is int or mnc_value == "0" else str(mnc_value or "").strip()
    # MNC 00/000 is valid (for example 454-00); missing and all-zero are not synonyms.
    if (not re.fullmatch(r"[0-9]{3}", mcc) or mcc == "000"
            or not re.fullmatch(r"[0-9]{2,3}", mnc)):
        return ""
    return epdg_fqdn(mcc, mnc)


def country_exit_revision(proxy: dict, country: str) -> str:
    return _orchestrator_module().country_exit_revision(proxy, country)


def country_connection_revision(proxy: dict, country: str) -> str:
    return _orchestrator_module().country_connection_revision(proxy, country)


def confirmed_line_route(inst: dict, settings: dict | None = None) -> dict | None:
    """Read the current assignment's resolved route without a host DNS query."""
    settings = cfg.get_settings() if settings is None else settings
    proxy = settings.get("proxy") or {}
    country = line_country(inst)
    if not proxy.get("enabled") or not country:
        return None
    route = (status().get("lines") or {}).get(str(inst.get("id"))) or {}
    if (not route.get("ready") or route.get("mode") in {"disabled", "direct", "legacy"}
            or route.get("config_revision") != country_exit_revision(proxy, country)
            or route.get("epdg") != epdg_for(inst)
            or route.get("interface") != f"mdd-{country}"):
        return None
    try:
        addresses = route.get("addresses") or []
        if not addresses or not all(ipaddress.IPv4Address(str(ip)).is_global
                                    and not unusable_epdg_address(ip) for ip in addresses):
            return None
    except ipaddress.AddressValueError:
        return None
    return route


def desired_document(instances: list[dict], settings: dict) -> dict:
    proxy = deepcopy(settings.get("proxy") or {})
    lines = []
    for inst in instances:
        lines.append({
            "id": str(inst.get("id", "")),
            "name": inst.get("name", ""),
            "enabled": bool(inst.get("enabled", True)),
            "mcc": str(inst.get("mcc", "")),
            "mnc": str(inst.get("mnc", "")),
            "country": line_country(inst),
            "epdg": epdg_for(inst),
        })
    return {"version": 1, "updated_at": int(time.time()), "proxy": proxy,
            "hardware": deepcopy(settings.get("hardware") or {}), "lines": lines}


def publish(instances: list[dict] | None = None, settings: dict | None = None) -> dict:
    instances = instances if instances is not None else cfg.list_instances()
    settings = settings if settings is not None else cfg.get_settings()
    document = desired_document(instances, settings)
    _atomic_json(_DESIRED, document)
    return document


def request_test(country: str, ttl: float = 45.0) -> tuple[str, float]:
    """Temporarily ask the host to run one configured country exit.

    An exit normally exists only while at least one VoWiFi line needs it.  The settings page
    must still be able to test a newly configured exit before that line is enabled, so publish
    a short-lived, country-scoped request instead of making every configured exit permanent.
    The opaque token prevents an older HTTP request from cancelling a newer test of the same
    country in its ``finally`` block.
    """
    country = normalize_country(country)
    if not country:
        raise ValueError("invalid country exit")
    now = time.time()
    token = secrets.token_hex(12)
    path = os.path.join(_TEST_REQUEST_DIR, f"{country}.json")
    _atomic_json(path, {
        "version": 1,
        "country": country,
        "token": token,
        "requested_at": now,
        "expires_at": now + max(10.0, min(float(ttl), 90.0)),
    })
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token, now


def finish_test(country: str, token: str) -> bool:
    """Release a temporary exit test without cancelling a newer request."""
    country = normalize_country(country)
    if not country or not token:
        return False
    path = os.path.join(_TEST_REQUEST_DIR, f"{country}.json")
    if str(_read_json(path).get("token") or "") != str(token):
        return False
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def status() -> dict:
    if transport() == "socks5":
        return _read_json(os.path.join(_ORCH_DIR, "socks-egress-status.json"))
    return _read_json(_STATUS)


def transport() -> str:
    value = os.environ.get("MDD_EGRESS_TRANSPORT", "host").strip()
    if value not in {"host", "socks5"}:
        raise EgressError("MDD_EGRESS_TRANSPORT must be host or socks5")
    return value


def _ensure_socks_exit(country, proxy, timeout):
    deadline = time.monotonic() + max(1.0, timeout)
    reason = "container egress status is missing, stale or for a different configuration"
    while time.monotonic() < deadline:
        state = status()
        if current_status(state, proxy, time.time()):
            exits = state.get("exits")
            last = exits.get(country) if isinstance(exits, dict) else None
            if isinstance(last, dict):
                if last.get("ready") is True:
                    if last.get("transport") == "direct" and last.get("mode") == "direct":
                        # Only an explicit country setting can authorize direct access.
                        selected = proxy["exits"][country]
                        if selected.get("mode") == "direct" and not selected.get("profile_id"):
                            return {"ready": True, "mode": "direct", "transport": "direct"}
                    elif last.get("transport") == "socks5" and last.get("mode") != "direct":
                        try:
                            endpoint = socks_endpoint(last)
                        except ValueError:
                            raise EgressError("invalid container egress endpoint") from None
                        return {**last, "proxy_url": endpoint}
                    raise EgressError("container egress transport does not match configuration")
                if last.get("terminal"):
                    raise EgressError(f"{country.upper()} container exit configuration rejected")
                reason = "container country exit is not ready"
        time.sleep(0.4)
    raise EgressError(f"{country.upper()} exit unavailable: {reason}")


def runtime_probe_context(inst: dict, settings: dict) -> dict | None:
    """Monitor manual and single-node exits too. An unverified exit has no endpoint."""
    return _probe_context(inst, settings, automatic=False)


def exit_probe_context(inst: dict, settings: dict) -> dict | None:
    """Only an automatic selector with alternatives is eligible for reselection."""
    return _probe_context(inst, settings, automatic=True)


def _probe_context(inst: dict, settings: dict, *, automatic: bool) -> dict | None:
    proxy = settings.get("proxy") or {}
    country = line_country(inst)
    configured = (proxy.get("exits") or {}).get(country) or {}
    if (not country or not proxy.get("enabled") or not configured.get("enabled")
            or configured.get("mode") == "direct"):
        return None
    selected_transport = transport()
    fingerprint = proxy_fingerprint(proxy)
    context = {"country": country, "config_fingerprint": fingerprint, "transport": selected_transport}
    unknown = None if automatic else context
    state = status()
    selected = (state.get("exits") or {}).get(country) or {}
    if selected.get("ready") is not True or selected.get("mode") == "direct":
        return unknown
    if selected.get("mode") == "subscription" and not selected.get("node"):
        return unknown
    if automatic and (selected.get("mode") != "subscription"
                      or selected.get("selection") == "manual"
                      or len(selected.get("candidates") or []) < 2
                      or selected["node"] not in selected["candidates"]):
        return None
    if selected_transport == "socks5":
        if not current_status(state, proxy, time.time()) or selected.get("transport") != "socks5":
            return unknown
    else:
        stamp = state.get("updated_at")
        if (state.get("enabled") is not True or state.get("config_fingerprint") != fingerprint
                or type(stamp) not in (int, float) or not -5 <= time.time() - stamp <= 60
                or selected.get("config_revision") != country_exit_revision(proxy, country)
                or selected.get("proxy_host") != "127.0.0.1"):
            return unknown
    try:
        socks_endpoint(selected)
    except ValueError:
        return unknown
    if automatic:
        context.update(config_revision=country_connection_revision(proxy, country),
                       assignment_revision=country_exit_revision(proxy, country),
                       candidates=list(selected["candidates"]))
    return {**context, **{key: selected.get(key) for key in
                         ("node", "node_tag", "proxy_host", "proxy_port")}}


def probe_current_exit(inst: dict, settings: dict) -> dict | None:
    """Prove independent DNS/STUN reachability after a failed Engine start.

    Reuse the normal interleaved probe and its bounded cold-start confirmation. Never
    expose raw probe exceptions or charge a result to a replaced selector/configuration.
    """
    context = exit_probe_context(inst, settings)
    if context is None:
        return None
    unanswered = False
    try:
        test_udp_proxy(context["proxy_host"], context["proxy_port"], timeout=8.0)
        reachable = True
    except UdpProbeUnanswered:
        reachable = False
        unanswered = True
    except EgressError:
        reachable = False
    # Probing blocks while the selector/configuration may change. Evidence from the old
    # node must not be charged to its replacement, even when both use the same listener.
    if exit_probe_context(inst, cfg.get_settings()) != context:
        return None
    return {"context": context, "reachable": reachable, "unanswered": unanswered}


def request_reselect(inst: dict, reason: str, stable_for: float = 0.0,
                     *, probe_context: dict | None = None) -> str:
    """Ask the host to move this SIM's country exit to a different node.

    Registration failures can reveal an unusable path even when a latency test passes.
    A failed recovery start can also provide independent DNS/STUN evidence against the
    current exit. The orchestrator owns sing-box and performs the change; this records
    the request, binding verified startup probes to their exact node and assignment.

    ``stable_for`` is how long the line was healthy before it broke. Past a threshold the exit
    has demonstrably carried IMS, so the failure belongs to something else — a carrier-side
    problem, or a rekey a marginal path failed to survive. Moving the exit then costs another
    tunnel teardown, changes nothing, and evicts a node the operator may have pinned.

    Returns the country whose exit was asked to move, or "" when there is nothing to ask.
    """
    if stable_for >= RESELECT_MIN_STABLE_SECONDS:
        return ""
    country = line_country(inst)
    current = (status().get("exits") or {}).get(country) or {}
    if probe_context is not None:
        if exit_probe_context(inst, cfg.get_settings()) != probe_context:
            return ""
        # The host must consume this exact observation, even if selection changes after
        # publication. It can discard a stale request without cooling down a new node.
        current = probe_context
    # A locked exit is a deliberate operator choice — including while it is failing — and a
    # country routed direct has no node to move. A "preferred" pin still allows the move: the
    # host applies the preference when it picks the replacement. The orchestrator enforces
    # this too; skipping here keeps the file quiet.
    if not country or current.get("selection") == "manual" or current.get("mode") == "direct":
        return ""
    document = _read_json(_RESELECT)
    countries = document.get("countries")
    if not isinstance(countries, dict):
        countries = {}
    countries[country] = {"ts": time.time(), "reason": reason,
                          # The node that was in use when the line failed, so the orchestrator
                          # can put it in a cooldown instead of picking it again immediately.
                          "node": str(current.get("node") or ""),
                          "line": str(inst.get("id") or "")}
    if probe_context is not None:
        countries[country].update(expected_node=probe_context["node"],
                                  config_revision=probe_context["assignment_revision"])
    _atomic_json(_RESELECT, {"version": 1, "countries": countries})
    return country


def report_stalled_exit(country: str, node: str, reason: str, line: str, *,
                        config_revision: str = "") -> bool:
    """Tell the host this country's exit is holding connections that carry nothing.

    Deliberately weaker than request_reselect: that one says "this node is bad, move off it",
    which tears down every tunnel on it. This says "the node may well be fine — but the
    sessions pinned to it are dead, close them so the next packet dials again".

    It exists because a stalled session cannot time out on its own. sing-box retires a UDP
    session on an IDLE timer, and a line rebuilding its tunnel retransmits IKE every few
    seconds; each retransmit refreshes the timer on the very session whose outbound already
    died. The line then retries forever against a connection that can never carry a packet.

    The caller must have attributed the failure to the exit AND established that no sibling
    line is registered over it, so this never disturbs a working tunnel. Returns True when a
    report was written.
    """
    country = str(country or "").strip().lower()
    if not country:
        return False
    document = _read_json(_STALLED)
    countries = document.get("countries")
    if not isinstance(countries, dict):
        countries = {}
    countries[country] = {"ts": time.time(), "reason": str(reason or ""),
                          "node": str(node or ""), "line": str(line or ""),
                          "config_revision": str(config_revision or "")}
    _atomic_json(_STALLED, {"version": 1, "countries": countries})
    return True


def ensure_line(inst: dict, settings: dict, timeout: float = 18.0) -> dict:
    """Publish desired state and wait for the selected transport's readiness contract.

    Proxy routing is opt-in globally.  With it enabled, missing/unhealthy exits fail closed unless
    the country entry explicitly selects ``direct``.  That is intentional: silently using the
    host default route can expose the wrong geography to an operator ePDG.
    """
    proxy = settings.get("proxy") or {}
    selected_transport = transport()
    if is_fake_ip_address(cfg.epdg_address(inst)):
        raise EgressError(EPDG_UNROUTABLE_MESSAGE)
    publish(settings=settings)
    if not proxy.get("enabled", False):
        return {"ready": True, "mode": "legacy"}
    country = line_country(inst)
    if not country:
        raise EgressError("cannot determine SIM country from MCC; set a line country override")
    exits = proxy.get("exits") or {}
    exit_cfg = exits.get(country) or {}
    if not exit_cfg.get("enabled", False):
        raise EgressError(f"no enabled proxy exit configured for country {country.upper()}")
    if selected_transport == "socks5":
        return _ensure_socks_exit(country, proxy, timeout)
    deadline = time.monotonic() + max(1.0, timeout)
    iid = str(inst.get("id", ""))
    revision = country_exit_revision(proxy, country)
    last = {}
    while time.monotonic() < deadline:
        state = status()
        last = (state.get("lines") or {}).get(iid) or {}
        if last.get("mode") == "disabled" and not inst.get("enabled", True):
            return last
        if (last.get("config_revision") != revision
                or (last.get("epdg") and last.get("epdg") != epdg_for(inst))):
            last = {"error": "country exit has not applied the current line configuration yet"}
            time.sleep(0.4)
            continue
        if last.get("ready"):
            mode = str(last.get("mode") or "")
            if mode in {"direct", "legacy"}:
                return last
            if mode == "disabled":
                if not inst.get("enabled", True):
                    return last
                # A newly discovered eSIM profile is first published as a disabled draft,
                # then promoted and enabled a few milliseconds later. The orchestrator may
                # still expose that draft snapshot when Engine startup begins. Returning it
                # made engine.start reject the empty address list immediately; a manual retry
                # seconds later worked after reconciliation. Treat only this enabled/disabled
                # disagreement as pending and keep the existing bounded wait.
                last = {**last, "error": "country exit has not applied the enabled line yet"}
            public = []
            for value in last.get("addresses") or []:
                try:
                    address = ipaddress.IPv4Address(str(value))
                except ipaddress.AddressValueError:
                    continue
                if address.is_global and not unusable_epdg_address(address):
                    public.append(str(address))
            if public:
                return {**last, "addresses": public}
            # A service restart may leave one ready snapshot containing the Fake-IP that caused
            # the previous failure. Wait for the host reconciler to publish its proxy-DoH answer
            # instead of creating an Engine that can only repeat the same broken lookup.
            last = {**last, "error": "country exit has not published a public ePDG address yet"}
        # A terminal config error should be returned immediately; DNS/probe errors may recover.
        if last.get("terminal"):
            break
        time.sleep(0.4)
    if last.get("error_code") == EPDG_PLACEHOLDER:
        # The host resolved the ePDG to placeholders only and refused to route them. The
        # exit is fine; the carrier has no public ePDG.
        raise EpdgPlaceholderError()
    reason = last.get("error") or "country egress route was not ready before engine startup"
    raise EgressError(f"{country.upper()} exit unavailable: {reason}")
