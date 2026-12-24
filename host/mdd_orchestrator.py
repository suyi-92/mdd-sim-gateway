#!/usr/bin/env python3
"""Host-side country egress and modem/VPCD orchestrator.

The manager writes ``data/orchestrator/desired.json``.  This process owns the host network
namespace, sing-box process, ePDG host routes, USB-modem discovery and the VPCD bridge children.
Native PC/SC readers are deliberately ignored.
"""
from __future__ import annotations

import argparse
import base64
import collections
from copy import deepcopy
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from host import modem_probe
    from host.vpcd_modem_bridge import BridgeRecoveryBudget, SIM_ACCESS_CLEANUP_EXIT, SIM_ACCESS_RECOVERY_EXIT
except ImportError:  # run as host/mdd_orchestrator.py, with host/ itself on the path
    import modem_probe
    from vpcd_modem_bridge import BridgeRecoveryBudget, SIM_ACCESS_CLEANUP_EXIT, SIM_ACCESS_RECOVERY_EXIT

try:
    import serial
except ImportError:  # pragma: no cover - host installer provides pyserial
    serial = None

try:
    import yaml
except ImportError:  # pragma: no cover - installer provides PyYAML
    yaml = None


def load_yaml_text(text: str) -> dict:
    """Parse with libyaml when PyYAML has it: the same safe schema, far less CPU. The country
    egress re-reads a subscription of hundreds of nodes every few seconds."""
    loader = getattr(yaml, "CSafeLoader", None) or yaml.SafeLoader
    return yaml.load(text, Loader=loader) or {}

# 0x8C7B (35963) is vpcd's own default port, which the distribution package hands to its
# "Virtual PCD" reader. Two pcscd readers cannot listen on one port, so sharing that base
# made the modem readers and the packaged reader fight over it — directory order decided
# who won and the loser never bound at all. Stay off it, and below the ephemeral range so
# an outbound socket cannot squat a slot either.
BASE_VPCD_PORT = 0x3C00
VPCD_PORT_STRIDE = 0x100
VPCD_PORT_SLOTS = 64
# Slots the upstream libifdvpcd is compiled for (--enable-vpcdslots, default 2). Assumed when
# the installer has not recorded a rebuilt driver, because asking for slots the driver does not
# have is what leaves a bridge thread dialling a socket that never appears.
VPCD_PACKAGED_SLOTS = 2
VPCD_DRIVER_DIRS = ("/usr/lib", "/usr/local/lib")
# Logical channels the bridge implements, one per slot. It rejects anything above this on its
# command line, so a larger configured or driver-provided count must not reach it: the bridge
# would exit at startup and be respawned every cycle. The installer deliberately builds the
# driver with a spare slot, so this is the binding limit rather than the driver's.
VPCD_CHANNEL_CAPACITY = 3
# The reader definition shipped by the vsmartcard-vpcd package, renamed out of the way
# (pcsc-lite skips dot files) rather than deleted, so an operator can restore it.
DISTRO_VPCD_READER = "vpcd"
DISTRO_VPCD_READER_DISABLED = ".vpcd.mdd-disabled"
MANAGED_ROUTE_PROTO = "186"
CLASH_API = os.environ.get("MDD_CLASH_API", "127.0.0.1:19090")
BACKUP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}\.tar\.gz\Z")
BACKUP_OPERATION_ID = re.compile(r"[0-9a-f]{16}\Z")
DEVICE_RESCAN_OPERATION_ID = re.compile(r"[0-9a-f]{16}\Z")
DEVICE_RESCAN_BRIDGE_READY_SECONDS = 15.0
SERVICE_RESTART_SETTLE_SECONDS = {"services": 300, "host": 1800}
DEVICE_STATE_VERSION = 3
DEFAULT_DEVICE_CAPABILITIES = {
    "cellular_enabled": False,
    "vowifi_enabled": True,
    "flight_mode": True,
}
# ModemManager OwnNumbers is only a hint and may omit the international ``+``. Add it only
# where the SIM's home MCC and the reported leading digits independently agree. Keep this map
# deliberately narrow: an unmatched value is preserved for IMS/manual confirmation rather than
# guessing that an arbitrary national number is already international.
MCC_CALLING_PREFIXES = {"515": "63"}


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def atomic_json(path: Path, value: dict):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def country_exit_revision(proxy: dict, country: str) -> str:
    """Identify one saved assignment without publishing its link or credentials.

    Ignore unrelated countries/profiles so an idle-host, country-scoped test has the same
    identity as the full settings document. Include legacy inputs still used by the builder.
    """
    exit_cfg = (proxy.get("exits") or {}).get(str(country).lower()) or {}
    profile = (proxy.get("profiles") or {}).get(str(exit_cfg.get("profile_id") or ""))
    value = {"country": str(country).lower(),
             "enabled": bool(proxy.get("enabled")), "exit": exit_cfg, "profile": profile,
             "subscription_url": proxy.get("subscription_url"),
             "refresh_minutes": proxy.get("refresh_minutes"),
             "existing_singbox_config": proxy.get("existing_singbox_config")}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def country_connection_revision(proxy: dict, country: str) -> str:
    """Assignment identity excluding a node's display-only name and URI fragment."""
    scoped = dict(proxy)
    profiles = {key: dict(value) for key, value in (proxy.get("profiles") or {}).items()}
    for profile in profiles.values():
        profile.pop("name", None)
        value = profile.get("value")
        if profile.get("type") == "node" and isinstance(value, str) and "://" in value:
            profile["value"] = value.split("#", 1)[0].strip()
    scoped["profiles"] = profiles
    return country_exit_revision(scoped, country)


def append_jsonl(path: Path, record: dict, limit: int = 500):
    """Append one bounded diagnostic record, trimming to the newest ``limit`` lines.

    Rewriting the file keeps it from growing without bound on a Pi's SD card. These records
    exist to correlate a line's failure window with exit-node changes, so only the recent
    tail has any value.
    """
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lines = []
        if path.exists():
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        lines.append(json.dumps(record, sort_keys=True))
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text("\n".join(lines[-limit:]) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        # Diagnostics must never take the orchestrator's reconcile loop down.
        pass


def run(args, *, check=False, capture=True, timeout=None):
    return subprocess.run(args, check=check, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None,
                          **({"timeout": timeout} if timeout is not None else {}))


def slug(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]", "-", value).strip("-") or "modem"


def tun_name(country: str) -> str:
    return f"mdd-{country.lower()}"[:15]


def parse_proxy_url(url: str, tag: str) -> dict:
    from urllib.parse import unquote, urlsplit
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("socks", "socks5") or not parsed.hostname:
        raise ValueError("VoWiFi requires UDP; manual proxy must be a UDP-capable socks5:// URL")
    out = {"type": "socks", "tag": tag, "version": "5",
           "server": parsed.hostname, "server_port": parsed.port or 1080}
    if parsed.username:
        out["username"] = unquote(parsed.username)
    if parsed.password:
        out["password"] = unquote(parsed.password)
    return out


def b64_padded(value: str) -> str:
    """Decode base64 that share links emit without padding, in either alphabet."""
    text = value.strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(text + "=" * (-len(text) % 4)).decode("utf-8", errors="replace")


# Transports this converter can actually render into a working outbound. A link naming
# anything else (grpc, h2, httpupgrade, quic, splithttp) must be refused rather than
# silently downgraded to plain TCP.
SUPPORTED_LINK_TRANSPORTS = {"", "tcp", "ws", "xhttp"}


def parse_share_link(url: str) -> dict:
    """Convert one protocol share link into the Clash-style node dict clash_outbound() takes.

    Reusing that converter — rather than emitting sing-box outbounds directly — keeps pasted
    nodes on exactly the same code path as subscription nodes, including the UDP admission
    rules that decide whether a node may carry IKE at all.
    """
    from urllib.parse import parse_qs, unquote, urlsplit
    text = url.strip()
    scheme = text.split("://", 1)[0].lower() if "://" in text else ""

    if scheme == "vmess":
        # vmess links are a base64 JSON blob rather than a URL.
        payload = json.loads(b64_padded(text.split("://", 1)[1].split("#", 1)[0]))
        node = {"type": "vmess", "server": payload.get("add"), "port": payload.get("port"),
                "uuid": payload.get("id"), "alterId": payload.get("aid") or 0,
                "cipher": payload.get("scy") or "auto",
                "tls": str(payload.get("tls") or "").lower() in ("tls", "true"),
                "servername": payload.get("sni") or payload.get("host") or "",
                "network": str(payload.get("net") or "tcp")}
        if node["network"] == "ws":
            host = payload.get("host")
            node["ws-opts"] = {"path": payload.get("path") or "/",
                               "headers": {"Host": host} if host else {}}
        return node

    if scheme == "ss":
        # Either ss://base64(method:password)@host:port or ss://base64(method:password@host:port)
        body = text.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0]
        if "@" in body:
            credentials, _, hostport = body.rpartition("@")
            credentials = b64_padded(credentials)
        else:
            credentials, _, hostport = b64_padded(body).rpartition("@")
        method, _, password = credentials.partition(":")
        host, _, port = hostport.rpartition(":")
        return {"type": "ss", "server": host, "port": port,
                "cipher": method, "password": password}

    parsed = urlsplit(text)
    if not parsed.hostname or not parsed.port:
        raise ValueError("node link is missing a host or port")
    query = {key: value[0] for key, value in parse_qs(parsed.query).items()}
    # Hysteria2 carries its whole auth string in userinfo, and that string is allowed to
    # contain a colon ("user:pass"). Reading only .username silently truncated it, so the
    # server rejected an authentication the operator had pasted correctly.
    userinfo = unquote(parsed.username or "")
    if parsed.password is not None:
        userinfo = userinfo + ":" + unquote(parsed.password)
    node = {"server": parsed.hostname, "port": parsed.port,
            "network": query.get("type") or query.get("network") or "tcp",
            "servername": query.get("sni") or query.get("peer") or query.get("host") or "",
            "skip-cert-verify": str(query.get("allowInsecure")
                                    or query.get("insecure") or "").lower() in ("1", "true")}
    if scheme == "vless":
        node.update({"type": "vless", "uuid": userinfo, "flow": query.get("flow") or "",
                     # VLESS Encryption (Xray 26.7+): the server declares a `decryption` and
                     # the client must echo the matching `encryption`. Dropping it produced a
                     # client that connected and could not be understood — every request
                     # timed out with nothing logged.
                     "encryption": unquote(query.get("encryption") or "") or "none",
                     "tls": str(query.get("security") or "").lower()
                     in ("tls", "reality", "xtls")})
        if str(query.get("security") or "").lower() == "reality":
            node["reality-opts"] = {"public-key": query.get("pbk") or query.get("publicKey") or "",
                                    "short-id": query.get("sid") or query.get("shortId") or "",
                                    "spider-x": unquote(query.get("spx") or "")}
            node["client-fingerprint"] = query.get("fp") or "chrome"
        if node["network"] == "xhttp":
            try:
                extra = json.loads(unquote(query.get("extra") or "{}"))
            except (TypeError, ValueError):
                extra = {}
            node["xhttp-opts"] = {"host": query.get("host") or "",
                                  "path": unquote(query.get("path") or "/"),
                                  "mode": query.get("mode") or "auto",
                                  "extra": extra if isinstance(extra, dict) else {}}
            node["packet-encoding"] = query.get("packetEncoding") or "xudp"
    elif scheme == "trojan":
        node.update({"type": "trojan", "password": userinfo})
    elif scheme in ("hysteria2", "hy2"):
        # QUIC-based, so it has no stream transport to describe.
        node.update({"type": "hysteria2", "password": userinfo, "network": "tcp"})
        # A server expecting salamander discards every unobfuscated packet without a word,
        # so a link whose obfs parameters are dropped here produces an exit that looks
        # configured and never carries a byte.
        if query.get("obfs"):
            node["obfs"] = query["obfs"]
            node["obfs-password"] = unquote(
                query.get("obfs-password") or query.get("obfs_password")
                or query.get("obfsParam") or "")
    else:
        raise ValueError(f"unsupported node link scheme {scheme or text[:12]!r}")
    # alpn belongs to the TLS layer every one of these protocols shares; it used to be read
    # for VLESS only, which quietly dropped the h3 an hysteria2 node may require.
    if query.get("alpn"):
        node["alpn"] = [x for x in unquote(query["alpn"]).split(",") if x]
    if node["network"] == "ws":
        host = query.get("host")
        node["ws-opts"] = {"path": unquote(query.get("path") or "/"),
                           "headers": {"Host": host} if host else {}}
    elif node["network"] not in SUPPORTED_LINK_TRANSPORTS:
        # Anything else was previously dropped on the floor: the outbound came out as a
        # plain TCP one, passed every check, and then never completed a handshake. Name the
        # transport instead, so the operator knows the gateway cannot carry this node.
        raise ValueError(
            f"node transport {node['network']!r} is not supported for VoWiFi exits "
            "(supported: tcp, ws, xhttp)")
    return node


def parse_manual_outbound(value, tag: str) -> dict:
    """Build one exit outbound from whatever an operator pasted.

    Three accepted forms: a socks5:// URL, a protocol share link (the format nodes are
    normally handed out in), or a raw sing-box outbound object. All three are checked for UDP
    capability here, because a TCP-only exit otherwise stays invisible until IKE times out.
    """
    if isinstance(value, dict):
        outbound = dict(value)
        outbound["tag"] = tag
    else:
        text = str(value or "").strip()
        if not text:
            raise ValueError("no node link or proxy URL provided")
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise ValueError(f"node configuration is not valid JSON: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("node configuration must be a single outbound object")
            outbound = {**parsed, "tag": tag}
        elif text.split("://", 1)[0].lower() in ("socks", "socks5"):
            outbound = parse_proxy_url(text, tag)
        else:
            outbound = clash_outbound(parse_share_link(text), tag)
    if not outbound_supports_udp(outbound):
        raise ValueError(f"node type {outbound.get('type') or 'unknown'!r} cannot carry the "
                         "UDP traffic VoWiFi IKE requires")
    return outbound


UDP_PROXY_TYPES = {"ss", "shadowsocks", "trojan", "vless", "vmess", "hysteria2", "hy2"}
# Carrier ePDG names rotate their A record every ~30 seconds. Routing only the newest answer
# pulls the route out from under a tunnel that is still talking to the previous address, which
# drops that traffic onto the host default route — the wrong country, and the carrier drops the
# IKE SA. Addresses are therefore retained well beyond one DNS answer.
EPDG_ADDRESS_TTL = float(os.environ.get("MDD_EPDG_ADDRESS_TTL", "21600"))
EPDG_ADDRESS_MAX = int(os.environ.get("MDD_EPDG_ADDRESS_MAX", "64"))
# Clash-style Fake-IP DNS answers are routing tokens, not Internet destinations. A proxy-aware
# host resolver can make even an explicit query
# to 1.1.1.1 return one of these addresses. Resolve through the already selected country exit
# when that happens; otherwise the fake address is handed to the outbound node and IKE can only
# retransmit forever.
EPDG_FAKE_IP_NETWORKS = (ipaddress.ip_network("198.18.0.0/15"),)
EPDG_DOH_HOST = os.environ.get("MDD_EPDG_DOH_HOST", "cloudflare-dns.com")
EPDG_DOH_FALLBACK_HOST = os.environ.get("MDD_EPDG_DOH_FALLBACK_HOST", "dns.google")
EPDG_DOH_TIMEOUT = float(os.environ.get("MDD_EPDG_DOH_TIMEOUT", "8"))
EPDG_DOH_CACHE_TTL = float(os.environ.get("MDD_EPDG_DOH_CACHE_TTL", "60"))
# Xray is a separate process beside sing-box. Once a country TUN exists, UDP resolver
# traffic from that process can enter the TUN and be sent back to the same Xray SOCKS
# bridge, recursively preventing the VLESS server name from ever resolving. Resolve its
# dial address over TCP DNS first; REALITY/TLS still receives the original name.
PROXY_SERVER_DNS_IPS = tuple(value.strip() for value in os.environ.get(
    "MDD_PROXY_SERVER_DNS_IPS", "1.1.1.1,8.8.8.8").split(",") if value.strip())
PROXY_SERVER_DNS_TIMEOUT = float(os.environ.get("MDD_PROXY_SERVER_DNS_TIMEOUT", "5"))
PROXY_SERVER_DNS_CACHE_TTL = float(os.environ.get(
    "MDD_PROXY_SERVER_DNS_CACHE_TTL", "300"))


def unusable_epdg_address(address: str) -> bool:
    """Loopback/unspecified/link-local/multicast/reserved: never a carrier ePDG. Mirrors
    control/app/vowifi_support.unusable_epdg_address (this host script stands alone)."""
    try:
        ip = ipaddress.ip_address(str(address).strip())
    except ValueError:
        return True
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local
                or ip.is_reserved
                or any(ip in network for network in EPDG_FAKE_IP_NETWORKS)
                or (ip.version == 4 and ip in ipaddress.ip_network("0.0.0.0/8")))


# How long a node that just failed a line is kept out of the candidate pool.
EXIT_RESELECT_COOLDOWN = float(os.environ.get("MDD_EXIT_RESELECT_COOLDOWN", "900"))
EXIT_RESELECT_MAX_AGE = float(os.environ.get("MDD_EXIT_RESELECT_MAX_AGE", "600"))
EXIT_RESELECT_RETRY_SECONDS = float(os.environ.get("MDD_EXIT_RESELECT_RETRY", "60"))
EXIT_RESELECT_MAX_ATTEMPTS = int(os.environ.get("MDD_EXIT_RESELECT_ATTEMPTS", "3"))
EXIT_PROBE_URL = os.environ.get("MDD_EXIT_PROBE_URL", "https://www.gstatic.com/generate_204")
EXIT_PROBE_TIMEOUT_MS = int(os.environ.get("MDD_EXIT_PROBE_TIMEOUT_MS", "3000"))
# Probes of a pinned node before giving up on it, so one spike cannot void the preference.
EXIT_PREFERRED_PROBE_ATTEMPTS = int(os.environ.get("MDD_EXIT_PREFERRED_PROBE_ATTEMPTS", "2"))
# Ranking a sing-box that has only just started measures its cold start rather than the nodes:
# a QUIC outbound must complete a fresh handshake and loses to TCP candidates that are slower
# in steady state. Wait for the process to settle before believing any measurement.
EXIT_RANK_WARMUP_SECONDS = float(os.environ.get("MDD_EXIT_RANK_WARMUP", "25"))
EXIT_TEST_MAX_AGE_SECONDS = 90.0
# A full reconcile shells out to mmcli and ip about fifteen times. At the base interval that
# was the largest source of process creation on the box, and almost all of it re-derived a
# state that had not changed. When a cycle finds nothing to do the loop backs off, while still
# waking on a short stat-only interval so a profile-switch bridge request is not delayed by
# the three-second full-reconcile cadence. This path launches no subprocesses.
IDLE_INTERVAL_SECONDS = float(os.environ.get("MDD_IDLE_INTERVAL", "15"))
INPUT_WAKE_POLL_SECONDS = max(
    0.1, float(os.environ.get("MDD_INPUT_WAKE_POLL_INTERVAL", "0.5")))
# SIM recovery is unfinished work even when USB assignments and device settings
# are unchanged. Keep advancing MM discovery and the bridge handshake until terminal.
BRIDGE_RECOVERY_POLL_SECONDS = 1.0
# A modem is plugged in so its SIM can be read; cellular data is a per-device capability, not
# the box's route to the internet. Set this when the modem genuinely IS the only uplink.
MODEM_MAY_PROVIDE_DEFAULT_ROUTE = os.environ.get(
    "MDD_MODEM_ALLOW_DEFAULT_ROUTE", "").strip().lower() in {"1", "true", "yes", "on"}
# How long a tty may stay unclaimed before the bridge stops waiting for ModemManager and talks
# to the serial port itself. ModemManager needs on the order of ten to thirty seconds to probe
# an EC25-class module, so this is set far beyond any healthy first pass: reaching it means
# ModemManager has decided not to manage this hardware, not that it is still working on it.
MM_CLAIM_GRACE_SECONDS = float(os.environ.get("MDD_MM_CLAIM_GRACE", "180"))
MODEMMANAGER_QUERY_TIMEOUT_SECONDS = 10.0
# Fast sampling helps an explicit radio/data request converge, but a rejected or
# permanently unavailable network must not keep full reconciles running each second.
CAPABILITY_POLL_BUDGET_SECONDS = 180.0
# A bridge that exits is respawned, but blindly and instantly respawning turned one broken
# serial port into a fifteen-second crash loop that device status reported as a running
# bridge. Retries double from base to ceiling; a bridge that survives the stable window has
# its failure history forgotten; and a freshly spawned process only counts as running once
# it has outlived the settle window when there is a recorded failure to live down.
BRIDGE_RETRY_BASE_SECONDS = 15.0
BRIDGE_IDENTITY_RETIRE_COOLDOWN_SECONDS = 5.0
BRIDGE_RETRY_CEILING_SECONDS = 600.0
BRIDGE_STABLE_SECONDS = 60.0
BRIDGE_SETTLE_SECONDS = 5.0
BRIDGE_TERMINAL_FAILURE_ATTEMPTS = 3
# A ModemManager-backed bridge can already be inside one 10-second AT command when SIGTERM
# arrives, then must close three owned logical channels through the same serialized path.
# Eight seconds killed it before that cleanup and leaked channels across every managed update.
# Keep the force-kill fallback bounded below systemd's 90-second service stop timeout, but give
# the child enough time to publish its stopped generation and release only its own channels.
BRIDGE_STOP_GRACE_SECONDS = 75.0
BRIDGE_REBUILD_QUEUE_TIMEOUT_SECONDS = 300.0
BRIDGE_REBUILD_TIMEOUT_SECONDS = 45.0
UIM_READY_TIMEOUT_SECONDS = 8.0
ESIM_CELLULAR_RECOVERY_SECONDS = float(
    os.environ.get("MDD_ESIM_CELLULAR_RECOVERY_SECONDS", "600"))
ESIM_CELLULAR_IDENTITY_WAIT_SECONDS = float(
    os.environ.get("MDD_ESIM_CELLULAR_IDENTITY_WAIT_SECONDS", "120"))
NETWORK_REJECT_MAX_AGE_SECONDS = float(
    os.environ.get("MDD_NETWORK_REJECT_MAX_AGE", "900"))
NETWORK_REJECT_BIND_SECONDS = 15.0
# Control runs natively under systemd in the VMware edition. Keep its diagnostic SOCKS entry on
# loopback, removing the old Docker-Control bridge dependency and keeping the TCP control stream
# and UDP relay on one unambiguous local path.
COUNTRY_PROXY_LISTEN = os.environ.get("MDD_COUNTRY_PROXY_LISTEN", "127.0.0.1")
COUNTRY_PROXY_PORT_BASE = int(os.environ.get("MDD_COUNTRY_PROXY_PORT_BASE", "22000"))


def country_proxy_port(country: str) -> int:
    """Stable, collision-free port for two-letter ISO codes (22000..22675 by default)."""
    code = str(country).lower()
    if not re.fullmatch(r"[a-z]{2}", code):
        raise ValueError("country must be a two-letter ISO code")
    return COUNTRY_PROXY_PORT_BASE + (ord(code[0]) - 97) * 26 + ord(code[1]) - 97


def _recv_exact(stream: socket.socket, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.recv(remaining)
        if not chunk:
            raise RuntimeError("SOCKS5 proxy closed the DNS connection")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _socks5_connect(proxy_host: str, proxy_port: int, target_host: str,
                    target_port: int, timeout: float) -> socket.socket:
    """Open one unauthenticated SOCKS5 CONNECT stream without resolving the target locally."""
    stream = socket.create_connection((proxy_host, int(proxy_port)), timeout=timeout)
    stream.settimeout(timeout)
    try:
        stream.sendall(b"\x05\x01\x00")
        if _recv_exact(stream, 2) != b"\x05\x00":
            raise RuntimeError("country exit rejected the DNS SOCKS5 negotiation")
        encoded = str(target_host).encode("idna")
        if not encoded or len(encoded) > 255:
            raise RuntimeError("DoH hostname is invalid")
        stream.sendall(b"\x05\x01\x00\x03" + bytes([len(encoded)]) + encoded
                       + int(target_port).to_bytes(2, "big"))
        head = _recv_exact(stream, 4)
        if head[0] != 5 or head[1] != 0:
            code = head[1] if len(head) > 1 else -1
            raise RuntimeError(f"country exit rejected the DNS connection (code {code})")
        atyp = head[3]
        if atyp == 1:
            _recv_exact(stream, 4)
        elif atyp == 3:
            _recv_exact(stream, _recv_exact(stream, 1)[0])
        elif atyp == 4:
            _recv_exact(stream, 16)
        else:
            raise RuntimeError("country exit returned an invalid SOCKS5 address")
        _recv_exact(stream, 2)
        return stream
    except Exception:
        stream.close()
        raise


class EpdgPlaceholderError(RuntimeError):
    pass


def _parse_doh_ipv4(document: dict) -> tuple[list[str], float]:
    try:
        status = int(document.get("Status", -1))
    except (TypeError, ValueError):
        status = -1
    if status != 0:
        raise RuntimeError(f"proxy DoH resolver returned DNS status {status}")
    addresses, ttls = set(), []
    placeholders = []
    saw_fake = False
    for answer in document.get("Answer") or []:
        if not isinstance(answer, dict) or answer.get("type") != 1:
            continue
        try:
            address = ipaddress.IPv4Address(str(answer.get("data") or ""))
        except ipaddress.AddressValueError:
            continue
        if unusable_epdg_address(address):
            if any(address in network for network in EPDG_FAKE_IP_NETWORKS):
                saw_fake = True
            else:
                placeholders.append(str(address))
            continue
        if not address.is_global:
            continue
        addresses.add(str(address))
        try:
            ttls.append(float(answer.get("TTL")))
        except (TypeError, ValueError):
            pass
    if not addresses and placeholders and not saw_fake:
        raise EpdgPlaceholderError("ePDG DNS returned only placeholder addresses: "
                                   + ", ".join(placeholders))
    if not addresses:
        raise RuntimeError("proxy DoH resolver returned no public IPv4 ePDG address")
    ttl = min(ttls) if ttls else EPDG_DOH_CACHE_TTL
    return sorted(addresses), max(15.0, min(ttl, 300.0))


def _skip_dns_name(message: bytes, offset: int) -> int:
    """Return the first byte after one possibly compressed DNS name."""
    while offset < len(message):
        length = message[offset]
        if length & 0xC0 == 0xC0:
            if offset + 2 > len(message):
                break
            return offset + 2
        offset += 1
        if length == 0:
            return offset
        if length > 63 or offset + length > len(message):
            break
        offset += length
    raise RuntimeError("direct TCP DNS returned an invalid name")


def resolve_ipv4_direct_dns_tcp(host: str, timeout: float = PROXY_SERVER_DNS_TIMEOUT
                                ) -> tuple[list[str], float]:
    """Resolve a proxy dial host without the UDP path captured by a country TUN."""
    encoded = str(host).encode("idna")
    labels = encoded.rstrip(b".").split(b".")
    if not labels or any(not label or len(label) > 63 for label in labels):
        raise RuntimeError("proxy node DNS name is invalid")
    transaction = os.urandom(2)
    question = b"".join(bytes([len(label)]) + label for label in labels) \
        + b"\x00\x00\x01\x00\x01"
    query = transaction + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + question
    last_error = None
    for resolver in PROXY_SERVER_DNS_IPS:
        try:
            ipaddress.IPv4Address(resolver)
            with socket.create_connection((resolver, 53), timeout=timeout) as stream:
                stream.settimeout(timeout)
                stream.sendall(len(query).to_bytes(2, "big") + query)
                size = int.from_bytes(_recv_exact(stream, 2), "big")
                response = _recv_exact(stream, size)
            if len(response) < 12 or response[:2] != transaction \
                    or not response[2] & 0x80 or response[3] & 0x0F:
                raise RuntimeError("direct TCP DNS returned an invalid response")
            questions = int.from_bytes(response[4:6], "big")
            answers = int.from_bytes(response[6:8], "big")
            offset = 12
            for _ in range(questions):
                offset = _skip_dns_name(response, offset) + 4
                if offset > len(response):
                    raise RuntimeError("direct TCP DNS question is truncated")
            addresses, ttls = set(), []
            for _ in range(answers):
                offset = _skip_dns_name(response, offset)
                if offset + 10 > len(response):
                    raise RuntimeError("direct TCP DNS answer is truncated")
                kind = int.from_bytes(response[offset:offset + 2], "big")
                record_class = int.from_bytes(response[offset + 2:offset + 4], "big")
                ttl = int.from_bytes(response[offset + 4:offset + 8], "big")
                length = int.from_bytes(response[offset + 8:offset + 10], "big")
                offset += 10
                data = response[offset:offset + length]
                if len(data) != length:
                    raise RuntimeError("direct TCP DNS record is truncated")
                offset += length
                if kind == 1 and record_class == 1 and length == 4:
                    address = ipaddress.IPv4Address(data)
                    if address.is_global:
                        addresses.add(str(address))
                        ttls.append(float(ttl))
            if not addresses:
                raise RuntimeError("direct TCP DNS returned no public IPv4 address")
            ttl = min(ttls) if ttls else PROXY_SERVER_DNS_CACHE_TTL
            return sorted(addresses), max(15.0, min(ttl, 300.0))
        except (OSError, UnicodeError, ValueError, RuntimeError) as exc:
            last_error = exc
    raise RuntimeError("direct TCP DNS lookup failed") from last_error


def _doh_endpoints() -> list[tuple[str, str]]:
    """Ordered unique (host, path) DoH JSON endpoints for proxy-side ePDG lookup."""
    endpoints: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in (EPDG_DOH_HOST, EPDG_DOH_FALLBACK_HOST):
        spec = str(raw or "").strip()
        if not spec:
            continue
        if "/" in spec:
            doh_host, rest = spec.split("/", 1)
            doh_host = doh_host.strip()
            doh_path = "/" + rest.lstrip("/")
        else:
            doh_host = spec
            doh_path = "/resolve" if doh_host.lower() == "dns.google" else "/dns-query"
        if not doh_host:
            continue
        pair = (doh_host, doh_path)
        if pair not in seen:
            seen.add(pair)
            endpoints.append(pair)
    return endpoints or [("cloudflare-dns.com", "/dns-query")]


def _query_doh_ipv4(host: str, doh_host: str, doh_path: str,
                    proxy_host: str, proxy_port: int,
                    timeout: float) -> tuple[list[str], float]:
    query = urllib.parse.urlencode({"name": str(host), "type": "A"})
    request = (f"GET {doh_path}?{query} HTTP/1.1\r\n"
               f"Host: {doh_host}\r\n"
               "Accept: application/dns-json\r\n"
               "User-Agent: mdd-sim-gateway\r\n"
               "Connection: close\r\n\r\n").encode("ascii")
    try:
        with _socks5_connect(proxy_host, proxy_port, doh_host, 443, timeout) as stream:
            context = ssl.create_default_context()
            with context.wrap_socket(stream, server_hostname=doh_host) as tls:
                tls.sendall(request)
                response = http.client.HTTPResponse(tls, method="GET")
                response.begin()
                if response.status != 200:
                    raise RuntimeError(f"proxy DoH resolver ({doh_host}) returned HTTP {response.status}")
                body = response.read(131073)
                response.close()
        if len(body) > 131072:
            raise RuntimeError(f"proxy DoH response ({doh_host}) is too large")
        document = json.loads(body.decode("utf-8"))
    except RuntimeError:
        raise
    except (OSError, http.client.HTTPException, UnicodeError, ValueError) as exc:
        raise RuntimeError(f"proxy DoH lookup ({doh_host}) failed: {exc}") from exc
    if not isinstance(document, dict):
        raise RuntimeError(f"proxy DoH resolver ({doh_host}) returned an invalid document")
    return _parse_doh_ipv4(document)


def resolve_ipv4_via_socks_doh(host: str, proxy_host: str, proxy_port: int,
                                timeout: float = EPDG_DOH_TIMEOUT) -> tuple[list[str], float]:
    """Resolve an ePDG over HTTPS inside its country exit, bypassing host Fake-IP DNS.

    Falls back across configured DoH JSON resolvers (e.g. cloudflare-dns.com -> dns.google)
    when the primary returns a transient failure or a CNAME-only NODATA answer with no A
    records, while preserving terminal carrier placeholder errors immediately.
    """
    endpoints = _doh_endpoints()
    deadline = time.monotonic() + max(0.5, float(timeout))
    last_error: RuntimeError | None = None
    for index, (doh_host, doh_path) in enumerate(endpoints):
        left = len(endpoints) - index
        remaining = max(0.5, deadline - time.monotonic())
        attempt_timeout = remaining if left == 1 else max(0.5, remaining / left)
        try:
            return _query_doh_ipv4(host, doh_host, doh_path, proxy_host, proxy_port, attempt_timeout)
        except EpdgPlaceholderError:
            raise
        except RuntimeError as exc:
            last_error = exc
    raise last_error or RuntimeError("proxy DoH lookup failed")


def node_keyword_matches(name: str, keyword: str) -> bool:
    name, keyword = str(name).lower(), str(keyword).lower().strip()
    if not keyword:
        return False
    # ISO/country abbreviations must be standalone tokens: GB must not match a quota such as
    # "58.5GB", and US must not match an unrelated longer word.
    if re.fullmatch(r"[a-z0-9]{2,3}", keyword):
        return re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", name) is not None
    return keyword in name


def clash_node_supports_udp(node: dict) -> bool:
    """Conservative subscription admission check for IKE UDP 500/4500.

    Clash's `udp` flag is optional for protocols that inherently support UDP, so only an
    explicit false rejects them. Shadowsocks SIP003 plugins are TCP-only in this converter.
    Unsupported node/transport types are rejected before they can poison the whole pool.
    """
    kind = str(node.get("type") or "").lower()
    if kind not in UDP_PROXY_TYPES or node.get("udp") is False:
        return False
    if kind in {"ss", "shadowsocks"} and node.get("plugin"):
        return False
    network = str(node.get("network") or "").lower()
    return network in {"", "tcp", "ws", "xhttp"}


def node_needs_xray(node: dict) -> bool:
    """True when this node is better served by Xray-core than by sing-box.

    REALITY is an Xray protocol and its wire details move with Xray. When a server runs a
    build newer than the one sing-box's implementation targets, sing-box fails the handshake
    with "reality verification failed" while Xray clients on the same server connect — a
    difference that reads to an operator as a broken gateway. Handing REALITY to the engine
    that defines it removes a whole class of version skew; XHTTP already went this way.
    """
    if str(node.get("type") or "").lower() != "vless":
        return False
    if str(node.get("network") or "").lower() == "xhttp":
        return True
    if str(node.get("encryption") or "none").lower() not in ("", "none"):
        return True
    return bool((node.get("reality-opts") or {}).get("public-key"))


def xray_outbound(node: dict, tag: str) -> dict:
    """Convert a VLESS node to Xray-core's native outbound form (raw/ws/xhttp)."""
    if str(node.get("type") or "").lower() != "vless":
        raise ValueError("the Xray path currently requires a VLESS node")
    network = str(node.get("network") or "tcp").lower() or "tcp"
    reality = node.get("reality-opts") or {}
    if network == "xhttp" and not reality.get("public-key"):
        raise ValueError("Reality XHTTP node is missing its public key (pbk)")
    user = {"id": str(node.get("uuid") or ""),
            "encryption": str(node.get("encryption") or "none"),
            "flow": str(node.get("flow") or "")}
    # XUDP is how Xray clients carry UDP inside VLESS, and UDP is the whole point of these
    # exits — IKE cannot run without it. The XHTTP path already defaulted to it while the
    # raw/ws path sent nothing, so identical nodes were built two different ways.
    user["packetEncoding"] = str(node.get("packet-encoding") or "xudp")
    server_name = node.get("servername") or node.get("server")
    fingerprint = str(node.get("client-fingerprint") or "") or "chrome"
    # Xray names the plain TCP transport "raw"; "tcp" remains accepted as its alias.
    stream = {"network": "raw" if network == "tcp" else network}
    if reality.get("public-key"):
        stream["security"] = "reality"
        stream["realitySettings"] = {
            "serverName": server_name,
            "fingerprint": fingerprint,
            "publicKey": reality.get("public-key"),
            "shortId": reality.get("short-id") or "",
        }
        if reality.get("spider-x"):
            stream["realitySettings"]["spiderX"] = str(reality["spider-x"])
    elif node.get("tls"):
        stream["security"] = "tls"
        stream["tlsSettings"] = {"serverName": server_name,
                                 "allowInsecure": bool(node.get("skip-cert-verify", False)),
                                 "fingerprint": fingerprint}
        if node.get("alpn"):
            stream["tlsSettings"]["alpn"] = list(node["alpn"])
    else:
        stream["security"] = "none"
    if network == "xhttp":
        xhttp = node.get("xhttp-opts") or {}
        stream["xhttpSettings"] = {"host": xhttp.get("host") or "",
                                   "path": xhttp.get("path") or "/",
                                   "mode": xhttp.get("mode") or "auto"}
        if isinstance(xhttp.get("extra"), dict) and xhttp["extra"]:
            stream["xhttpSettings"]["extra"] = xhttp["extra"]
    elif network == "ws":
        ws = node.get("ws-opts") or {}
        stream["wsSettings"] = {"path": ws.get("path") or "/",
                                "headers": ws.get("headers") or {}}
    return {"protocol": "vless", "tag": tag,
            "settings": {"vnext": [{"address": node.get("server"),
                                     "port": int(node.get("port") or 0), "users": [user]}]},
            "streamSettings": stream}



def outbound_supports_udp(outbound: dict) -> bool:
    kind = str(outbound.get("type") or "").lower()
    if outbound.get("network") == "tcp":
        return False
    if kind == "socks":
        return str(outbound.get("version") or "5") == "5"
    return kind in {"shadowsocks", "trojan", "vless", "vmess", "hysteria", "hysteria2",
                    "tuic", "wireguard"}


def clash_outbound(node: dict, tag: str) -> dict:
    """Convert the common Clash subscription node types used by the gateway."""
    kind = str(node.get("type", "")).lower()
    base = {"type": kind, "tag": tag, "server": node.get("server"),
            "server_port": int(node.get("port") or 0)}
    if not base["server"] or not base["server_port"]:
        raise ValueError("subscription node lacks server/port")
    if kind == "trojan":
        base["password"] = node.get("password", "")
    elif kind == "vless":
        if str(node.get("encryption") or "none").lower() not in ("", "none"):
            raise ValueError(
                "this node uses VLESS Encryption, which only Xray-core carries — "
                "install Xray so the gateway can run it")
        base["uuid"] = node.get("uuid", "")
        base["flow"] = node.get("flow", "")
    elif kind == "vmess":
        base["uuid"] = node.get("uuid", "")
        base["security"] = node.get("cipher") or "auto"
        base["alter_id"] = int(node.get("alterId") or 0)
    elif kind in ("ss", "shadowsocks"):
        base["type"] = "shadowsocks"
        base["method"] = node.get("cipher", "")
        base["password"] = node.get("password", "")
    elif kind in ("hysteria2", "hy2"):
        base["type"] = "hysteria2"
        base["password"] = node.get("password") or node.get("auth", "")
    else:
        raise ValueError(f"unsupported subscription node type {kind!r}")
    if node.get("tls") is True or kind in ("trojan", "hysteria2", "hy2"):
        tls = {"enabled": True,
               "server_name": node.get("servername") or node.get("sni") or node["server"],
               "insecure": bool(node.get("skip-cert-verify", False))}
        if node.get("alpn"):
            tls["alpn"] = list(node["alpn"])
        fingerprint = str(node.get("client-fingerprint") or "")
        reality = node.get("reality-opts") or {}
        if reality:
            # Dropping these produced an outbound that looked valid and simply never
            # completed a handshake — the server cannot answer a client that omits them.
            tls["reality"] = {"enabled": True,
                              "public_key": reality.get("public-key", ""),
                              "short_id": reality.get("short-id", "")}
            # REALITY authenticates the server through its own key exchange, and sing-box
            # requires uTLS alongside it.
            tls["insecure"] = False
            fingerprint = fingerprint or "chrome"
        if fingerprint:
            tls["utls"] = {"enabled": True, "fingerprint": fingerprint}
        base["tls"] = tls
    if kind in ("hysteria2", "hy2") and node.get("obfs"):
        # A server expecting salamander silently discards unobfuscated packets, so the client
        # only ever sees "no recent network activity".
        base["obfs"] = {"type": str(node["obfs"]),
                        "password": str(node.get("obfs-password") or "")}
    network = node.get("network")
    if network == "ws":
        ws = node.get("ws-opts") or {}
        base["transport"] = {"type": "ws", "path": ws.get("path", "/"),
                             "headers": ws.get("headers") or {}}
    return {k: v for k, v in base.items() if v not in (None, "")}


class Orchestrator:
    def __init__(self, data: Path, repo: Path, interval: float = 3.0, dry_run=False,
                 state: Path | None = None, backup: Path | None = None):
        self.data, self.repo, self.interval, self.dry_run = data, repo, interval, dry_run
        self.state = state or Path(os.environ.get("MDD_STATE_DIR", "/etc/mdd-sim-gateway"))
        self.backup = backup or Path(
            os.environ.get("MDD_BACKUP_DIR", "/var/backups/mdd-sim-gateway"))
        self.root = data / "orchestrator"
        self.desired_path = self.root / "desired.json"
        self.status_path = self.root / "proxy-status.json"
        self.hw_state_path = self.root / "hardware-state.json"
        self.device_desired_path = self.root / "devices-desired.json"
        self.device_status_path = self.root / "devices-status.json"
        self.bridge_restart_request_dir = self.root / "bridge-restart-requests"
        self.bridge_restart_status_dir = self.root / "bridge-restart-status"
        self.cellular_recovery_path = self.root / "esim-cellular-recovery.json"
        self.bridge_recovery_path = self.root / "bridge-recovery.json"
        self.sim_access_recovery = BridgeRecoveryBudget(
            self.root / "sim-access-recovery-budget.json")
        self.network_rejection_path = self.root / "network-rejections.json"
        self.exit_test_request_dir = self.root / "exit-test-requests"
        self.backup_operation_request_path = self.root / "backup-operation-request.json"
        self.device_rescan_request_path = self.root / "device-rescan-request.json"
        self.device_rescan_status_path = self.root / "device-rescan-status.json"
        # USB devices that look like a modem but match no model, and operator-requested tests.
        self.usb_candidates = modem_probe.CandidateScanner(self.root / "usb-candidates.json")
        self.modem_probes = modem_probe.ProbeRequests(self.root)
        self.generated = self.root / "sing-box.json"
        self.xray_generated = self.root / "xray.json"
        self.cache = self.root / "subscription.yaml"
        # The selector process is our child, so a service restart also restarts sing-box.
        # Recover the last observed choices before rendering its new defaults; otherwise a
        # preferred pin that just failed wins again merely because the orchestrator restarted.
        prior_exits = (read_json(self.status_path).get("exits") or {})
        if not isinstance(prior_exits, dict):
            prior_exits = {}
        # "<country>:<epdg host>" -> {address: time it may stop being routed}
        self.epdg_seen: dict[str, dict[str, float]] = {}
        # "<host>:<local country SOCKS endpoint>" -> (expiry, real A records). Only populated
        # when the inherited host resolver returns a Clash-style Fake-IP.
        self.epdg_proxy_dns: dict[str, tuple[float, list[str]]] = {}
        self.epdg_fake_dns_reported: set[str] = set()
        self.epdg_refresh_degraded: set[str] = set()
        # Proxy server names must be resolved before Xray sends UDP through a country TUN.
        # Keep a stable address while it remains in DNS to avoid restarting a healthy exit.
        self.proxy_server_dns: dict[str, tuple[float, str, str]] = {}
        self.exit_connection_revisions: dict[str, str] = {}
        # Last node change per country, so the UI can say why the exit is not the pinned one.
        self.exit_last_change: dict[str, dict] = {
            str(country): dict(state["last_change"])
            for country, state in prior_exits.items()
            if isinstance(state, dict) and isinstance(state.get("last_change"), dict)
        }
        # When sing-box last (re)started; measurements before it settles are cold-start
        # numbers, not node quality.
        self.singbox_started_at = 0.0
        # Country tuns whose systemd-resolved registration has not been undone yet.
        self.exit_node_history = self.root / "exit-node-history.jsonl"
        self.reselect_path = self.root / "exit-reselect.json"
        self.reselect_handled_path = self.root / "exit-reselect-handled.json"
        # Reports that a country's exit is carrying connections the control plane has proven
        # dead. Separate from a reselect: the node is not being blamed, its sessions are.
        self.stalled_path = self.root / "exit-stalled.json"
        self.stalled_handled_path = self.root / "exit-stalled-handled.json"
        self.last_exit_node: dict[str, str] = {
            str(country): str(state.get("node") or "")
            for country, state in prior_exits.items()
            if isinstance(state, dict) and state.get("ready") and state.get("node")
        }
        # country -> {node name: time it may be chosen again}
        self.exit_cooldown: dict[str, dict[str, float]] = {}
        # country -> timestamp of the newest reselect request already served. This must survive
        # an orchestrator restart: exit-reselect.json is deliberately written by another process
        # and retained for diagnostics, so an in-memory watermark would replay old failures.
        handled = (read_json(self.reselect_handled_path).get("countries") or {})
        self.handled_reselect: dict[str, float] = {}
        if isinstance(handled, dict):
            for country, requested_at in handled.items():
                try:
                    self.handled_reselect[str(country)] = float(requested_at)
                except (TypeError, ValueError):
                    pass
        # Same watermark discipline for stalled-connection reports: the file is written by the
        # control plane and kept for diagnostics, so a restart must not re-close sessions for a
        # failure that was already dealt with.
        stalled = (read_json(self.stalled_handled_path).get("countries") or {})
        self.handled_stalled: dict[str, float] = {}
        if isinstance(stalled, dict):
            for country, requested_at in stalled.items():
                try:
                    self.handled_stalled[str(country)] = float(requested_at)
                except (TypeError, ValueError):
                    pass
        # country -> retry state for the current request. Ranking is synchronous and each
        # unreachable member can consume five seconds, so retrying on every reconcile cycle would
        # starve modem/SIM work. This state is intentionally ephemeral; the persistent handled
        # watermark still prevents a completed/abandoned request replay after restart.
        self.reselect_retries: dict[str, dict] = {}
        # Countries whose selector has not been ranked since sing-box last (re)started.
        self.exit_unranked: set[str] = set()
        # Countries whose freshly rendered config already defaults to the node
        # currently carrying their tunnels, so a restart needs no re-ranking.
        self.exit_resume: dict[str, str] = {}
        self.singbox = None
        self.xray = None
        self.last_xray_fingerprint = ""
        self.next_xray_config = None
        self._xray_inbounds: list[dict] = []
        self._xray_outbounds: list[dict] = []
        self._xray_rules: list[dict] = []
        self._xray_ports: dict[str, int] = {}
        self.bridges: dict[str, subprocess.Popen] = {}
        self.bridge_ports: dict[str, int] = {}
        self.last_proxy_fingerprint = ""
        self.last_proxy_config: dict | None = None
        self.applied_cellular_backend: bool | None = None
        self.radio_states: dict[str, bool] = {}
        self.cellular_states: dict[str, dict] = {}
        self._capability_poll: dict[str, tuple[tuple, float]] = {}
        self.data_attempt_at: dict[str, float] = {}
        # Profiles already re-stamped with modem_profile_policy() this process. Correcting a
        # legacy profile is a one-off; without this the data-off path would shell out to nmcli
        # on every reconcile to rewrite settings that already say what we want.
        self.modem_profile_policed: set[str] = set()
        # Cleared whenever the cellular backend is up, so standing it back down re-sweeps.
        self.modem_profiles_swept = False
        self.applied_timezone = ""
        self.obsolete_services_retired = False
        self.reader_config_path = Path(os.environ.get(
            "MDD_VPCD_READER_CONFIG", "/etc/reader.conf.d/mdd-sim-gateway-modems"))
        try: self.last_reader_config = self.reader_config_path.read_text(encoding="utf-8")
        except OSError: self.last_reader_config = ""
        self.stop = False
        # Keep idle reconciliation low-frequency while allowing SIGTERM to wake shutdown
        # immediately instead of inheriting the whole polling interval.
        self._stop_event = threading.Event()
        # What the previous cycle concluded, for deciding whether this one changed anything.
        self._last_conclusion = ""
        # ---------------------------------------------------------- support diagnostics
        # Everything below exists so the redacted support bundle can answer host-side
        # questions on its own. Without it a modem/ModemManager fault is invisible to the
        # control plane, which only ever sees the documents this process publishes.
        self.host_diagnostics_path = self.root / "host-diagnostics.json"
        # Our own recent output. journalctl is unreachable from the control-plane container,
        # so the bundle would otherwise carry no trace of what this loop decided.
        self._log_ring: collections.deque[str] = collections.deque(maxlen=200)
        # Populated only while a tty stays unclaimed; a healthy gateway pays nothing for it.
        self._claim_evidence: dict = {}
        self._virtualization: str | None = None
        # tty -> when it was first seen unclaimed, for the grace period below.
        self._unclaimed_since: dict[str, float] = {}
        # device id -> why its bridge talks to the serial port instead of ModemManager.
        self._degraded: dict[str, str] = {}
        # device id -> when its bridge process was spawned, and the record of its exits.
        # Together these are what keep a crash-looping bridge visible: without them the
        # status document reported every freshly respawned process as a running bridge.
        self._bridge_started: dict[str, float] = {}
        self._bridge_failures: dict[str, dict] = {}
        self._bridge_identity_retired_at: dict[str, float] = {}
        bridge_recovery = read_json(self.bridge_recovery_path)
        self._bridge_terminal: dict[str, dict] = (
            bridge_recovery.get("devices") or {}
            if isinstance(bridge_recovery.get("devices"), dict) else {})
        # 1.9.4-vmware.25 labelled every terminal direct-serial PhoneFailure as a
        # two-path failure, even when flight mode meant ModemManager was never started.
        # Those records contain no durable evidence that the MM path ran, so migrate them
        # to the narrower claim on load. New records carry attempted_paths and retain the
        # two-path label only when this process observed both failures.
        migrated_bridge_terminal = False
        for device_id, value in list(self._bridge_terminal.items()):
            if not isinstance(value, dict):
                self._bridge_terminal.pop(device_id, None)
                migrated_bridge_terminal = True
                continue
            if (value.get("error_code") == "sim_access_failed_both_paths"
                    and not value.get("attempted_paths")):
                self._bridge_terminal[device_id] = {
                    **value,
                    "error_code": "sim_access_failed_direct",
                    "attempted_paths": ["direct-serial"],
                }
                migrated_bridge_terminal = True
            elif (value.get("error_code") == "sim_access_failed_direct"
                  and not value.get("attempted_paths")):
                self._bridge_terminal[device_id] = {
                    **value, "attempted_paths": ["direct-serial"]}
                migrated_bridge_terminal = True
        if migrated_bridge_terminal:
            self._persist_bridge_terminal()
        # device id -> ModemManager's "failed" verdict on it: reason, since when, and the
        # module reboots tried. Cleared once ModemManager reports any other state.
        self._modem_failed: dict[str, dict] = {}
        # Whether this gateway is configured VoWiFi-only (hardware.modem_backend = serial).
        self._serial_mode = False
        # device id -> the exact command its bridge runs, for the support bundle.
        self._bridge_commands: dict[str, list] = {}
        # request id -> restart handshake. Separate request/status files let independent
        # modems switch profiles concurrently without overwriting a singleton document.
        self._bridge_restarts: dict[str, dict] = {}
        self._bridge_restart_mono: dict[str, float] = {}
        for path in self.bridge_restart_status_dir.glob("*.json"):
            value = read_json(path)
            request_id = str(value.get("request_id") or "")
            if request_id and value.get("state") not in {"channels_ready", "failed"}:
                self._bridge_restarts[request_id] = value
        cellular_recovery = read_json(self.cellular_recovery_path)
        self._cellular_recoveries: dict[str, dict] = (
            cellular_recovery.get("devices") or {}
            if isinstance(cellular_recovery.get("devices"), dict) else {})
        rejection_doc = read_json(self.network_rejection_path)
        self._network_rejections: dict[str, dict] = (
            rejection_doc.get("devices") or {}
            if isinstance(rejection_doc.get("devices"), dict) else {})
        self._network_reject_cursor_us = int(rejection_doc.get("cursor_us") or 0)
        self._network_reject_invocation = str(rejection_doc.get("invocation_id") or "")
        self._network_reject_events: dict[str, dict] = {}
        self._network_reject_scan_at = 0.0

    def _persist_cellular_recoveries(self) -> None:
        atomic_json(self.cellular_recovery_path, {
            "version": 1, "updated_at": int(time.time()),
            "devices": self._cellular_recoveries,
        })

    def _persist_bridge_terminal(self) -> None:
        atomic_json(self.bridge_recovery_path, {
            "version": 1, "updated_at": int(time.time()),
            "devices": self._bridge_terminal,
        })

    def _persist_network_rejections(self) -> None:
        atomic_json(self.network_rejection_path, {
            "version": 1, "updated_at": int(time.time()),
            "cursor_us": self._network_reject_cursor_us,
            "invocation_id": self._network_reject_invocation,
            "devices": self._network_rejections,
        })

    @staticmethod
    def _usb_generation(node: Path) -> str:
        """A non-secret token that changes when the same USB path re-enumerates."""
        values = [node.name]
        for field in ("busnum", "devnum"):
            try:
                values.append(node.joinpath(field).read_text().strip())
            except OSError:
                values.append("")
        return hashlib.sha256(":".join(values).encode()).hexdigest()[:16]

    def _set_cellular_recovery(self, device_id: str, state: str, **fields) -> dict:
        previous = self._cellular_recoveries.get(device_id) or {}
        value = {**previous, **fields, "device_id": device_id, "state": state,
                 "updated_at": time.time()}
        if state == "waiting_flight_mode":
            value["deadline_at"] = 0.0
        elif (previous.get("state") == "waiting_flight_mode"
              and state not in {"ready", "failed", "cancelled"}):
            value["deadline_at"] = time.time() + ESIM_CELLULAR_RECOVERY_SECONDS
            # A completed UIM cycle remains completed; only its identity wait resumes.
            value["identity_deadline_at"] = (
                time.time() + ESIM_CELLULAR_IDENTITY_WAIT_SECONDS
                if value.get("power_cycle_completed") else 0.0)
            value["next_attempt_at"] = 0.0
        self._cellular_recoveries[device_id] = value
        self._persist_cellular_recoveries()
        return value

    @staticmethod
    def _recovery_public(value: dict | None) -> dict:
        value = value or {}
        allowed = ("operation_id", "state", "phase", "error_code", "requested_at",
                   "updated_at", "deadline_at", "attempts")
        return {key: value[key] for key in allowed if key in value}

    def _current_cellular_recovery(self, device_id: str, assignment: dict) -> dict:
        """Publish only the recovery for this USB/card, retaining old private audit state."""
        value = self._cellular_recoveries.get(device_id) or {}
        if not value:
            return {}
        generation = str(value.get("usb_generation") or "")
        if generation and generation != str(assignment.get("usb_generation") or ""):
            return {}
        if value.get("state") == "ready":
            current = self.cellular_states.get(device_id) or {}
            iccid = str(current.get("sim_iccid") or "")
            if (not iccid or not current.get("sim_present") or not current.get("subscription_available")
                    or hashlib.sha256(iccid.encode()).hexdigest() != value.get("expected_iccid_sha256")):
                return {}
        return self._recovery_public(value)

    def _bridge_restart_status(self, request: dict, state: str, **extra) -> dict:
        value = {**request, **extra, "state": state, "updated_at": time.time()}
        request_id = str(value["request_id"])
        atomic_json(self.bridge_restart_status_dir / f"{request_id}.json", value)
        self._bridge_restarts[request_id] = value
        return value

    @classmethod
    def _qmi_port_for_assignment(cls, assignment: dict) -> str:
        """Find the QMI control node belonging to one USB modem, without guessing a port."""
        usb_path = str(assignment.get("usb_path") or "").strip()
        if not re.fullmatch(r"\d+-\d+(?:\.\d+)*", usb_path) or not shutil.which("qmicli"):
            return ""
        usb = Path("/sys/bus/usb/devices") / usb_path
        generation = assignment.get("usb_generation")
        if not generation or cls._usb_generation(usb) != generation:
            return ""
        for node in sorted(Path("/sys/class/usbmisc").glob("cdc-wdm*")):
            try:
                # MBIM also creates cdc-wdm nodes. Match the owning USB interface and driver.
                interface = (node / "device").resolve(strict=True)
                port = Path("/dev") / node.name
                if (interface.parent == usb.resolve(strict=True)
                        and (interface / "driver").resolve(strict=True).name == "qmi_wwan"
                        and port.is_char_device()):
                    return str(port)
            except OSError:
                continue
        return ""

    def _uim_power_cycle(self, assignment: dict) -> tuple[bool, str]:
        """Reset only the modem's UIM slot, using QMI card evidence rather than CFUN."""
        port = self._qmi_port_for_assignment(assignment)
        if not port:
            return False, "qmi_device_unavailable"
        qmi = ["qmicli", "--device-open-proxy", "-d", port]
        base = ["timeout", "25s", *qmi]
        try:
            status = run([*base, "--uim-get-card-status"])
        except (OSError, subprocess.SubprocessError):
            return False, "uim_status_failed"
        text = status.stdout or ""
        slot_match = re.search(r"Primary GW:\s+slot\s+'([1-8])'", text)
        if not slot_match:
            slot_match = re.search(r"Logical slot:\s+([1-8])", text)
        if status.returncode or not slot_match:
            return False, "uim_slot_unconfirmed"
        slot = slot_match.group(1)
        off = None
        on = None
        try:
            off = run([*base, f"--uim-sim-power-off={slot}"])
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            # The bridge must never be left without a powered card after a failed off call.
            try:
                on = run([*base, f"--uim-sim-power-on={slot}"])
            except (OSError, subprocess.SubprocessError):
                on = None
        if off is None or off.returncode or on is None or on.returncode:
            return False, "uim_power_cycle_failed"
        # Power-on acknowledgement precedes card insertion. A sibling slot cannot
        # establish readiness for the slot whose sessions we just reset.
        deadline = time.monotonic() + UIM_READY_TIMEOUT_SECONDS
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                status = run([*qmi, "--uim-get-card-status"], timeout=min(2.0, remaining))
            except OSError:
                return False, "uim_status_failed"
            except subprocess.SubprocessError:
                status = None
            if status and not status.returncode:
                text = status.stdout or ""
                states = re.findall(r"Slot \[(\d+)\]:\s+Card state:\s+'([^']+)'", text)
                if (slot, "present") in states:
                    return True, ""
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        return False, "uim_ready_timeout"

    def _restore_bridge_exit_evidence(self, modem: dict) -> bool:
        """Recover a child's durable failure if the supervisor died before recording it."""
        device_id = str(modem.get("id") or "")
        metadata = read_json(self.data / "modems" / f"{device_id}.json")
        generation = str(modem.get("usb_generation") or "")
        if (not generation or metadata.get("hardware_id") != device_id
                or metadata.get("usb_generation") != generation):
            return True
        error = metadata.get("channel_error_code")
        if error == "sim_access_cleanup_incomplete":
            if (self._bridge_terminal.get(device_id) or {}).get("error_code") != error:
                self._bridge_terminal[device_id] = {
                    "state": "failed", "error_code": error, "usb_generation": generation,
                    "updated_at": time.time(), "attempts": 0,
                }
                # If this fails, the caller cannot spawn; the child's metadata survives.
                self._persist_bridge_terminal()
            return False
        if (error == "sim_access_runtime_failed"
                and device_id not in self.sim_access_recovery.records):
            self.sim_access_recovery.record_exit(device_id, SIM_ACCESS_RECOVERY_EXIT)
        return True

    def _acknowledge_bridge_cleanup_retry(self, device_id: str) -> None:
        """An explicit device rescan may retry this stopped child's unclosed sessions."""
        path = self.data / "modems" / f"{device_id}.json"
        metadata = read_json(path)
        if metadata.get("channel_error_code") == "sim_access_cleanup_incomplete":
            atomic_json(path, {**metadata, "channel_error_code": "operator_retry_acknowledged",
                               "channel_cleanup_pending": False, "channel_status": "stopped"})

    def process_bridge_restart_requests(self):
        """Consume scoped requests and stop only the selected modem bridge.

        Completion is deliberately deferred until ``finish_bridge_restart_requests`` sees
        metadata from the newly spawned PID with ready logical channels and the requested
        ICCID. Merely terminating the old process or seeing a persistent pcscd reader name is
        not proof that card access recovered.
        """
        self.bridge_restart_request_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in sorted(self.bridge_restart_request_dir.glob("*.json")):
            request = read_json(path)
            try:
                path.unlink()
            except OSError:
                pass
            request_id = str(request.get("request_id") or "")
            device_id = str(request.get("device_id") or "")
            expected_iccid_sha256 = str(request.get("expected_iccid_sha256") or "")
            cellular_refresh = request.get("cellular_refresh", True)
            uim_reset = request.get("uim_reset", False)
            if (not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", request_id)
                    or request_id != path.stem
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", device_id)
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_iccid_sha256)
                    or not isinstance(cellular_refresh, bool)
                    or not isinstance(uim_reset, bool)):
                if request_id and re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", request_id):
                    self._bridge_restart_status(
                        {"request_id": request_id, "device_id": device_id}, "failed",
                        error="invalid bridge restart request")
                continue
            try:
                requested_at = float(request.get("requested_at") or time.time())
            except (TypeError, ValueError):
                requested_at = time.time()
            assignment = (read_json(self.hw_state_path).get("assignments") or {}).get(device_id) or {}
            generation = str(assignment.get("usb_generation") or "")
            expected_generation = str(request.get("usb_generation") or "")
            if expected_generation and expected_generation != generation:
                self._bridge_restart_status(request, "failed", error="device generation changed")
                continue
            if device_id not in self.bridges and not self._restore_bridge_exit_evidence(
                    {**assignment, "id": device_id}):
                self._bridge_restart_status(request, "failed", error="sim_access_cleanup_incomplete")
                continue
            terminal = self._bridge_terminal.get(device_id) or {}
            if (terminal.get("error_code") == "sim_access_cleanup_incomplete"
                    and terminal.get("usb_generation") == generation):
                self._bridge_restart_status(
                    request, "failed", error="sim_access_cleanup_incomplete")
                continue
            request = {
                "request_id": request_id,
                "device_id": device_id,
                "expected_iccid_sha256": expected_iccid_sha256,
                "cellular_refresh": cellular_refresh,
                "uim_reset": uim_reset,
                "requested_at": requested_at,
                "started_at": time.time(),
                "usb_generation": generation,
            }
            self._bridge_restart_status(request, "stopping")
            self.log("eSIM bridge restart accepted queue_ms="
                     f"{max(0, request['started_at'] - requested_at) * 1000:.0f}")
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / "pcsc-maintenance").write_text(
                str(int(time.time())), encoding="ascii")
            proc = self.bridges.pop(device_id, None)
            self.bridge_ports.pop(device_id, None)
            self._bridge_started.pop(device_id, None)
            self._bridge_failures.pop(device_id, None)
            if device_id in self._bridge_terminal:
                self._bridge_terminal.pop(device_id, None)
                self._persist_bridge_terminal()
            self._stop_bridge_process(proc)
            if proc and getattr(proc, "returncode", None) == SIM_ACCESS_CLEANUP_EXIT:
                self._record_bridge_exit(device_id, proc, 0.0)
                self._bridge_restart_status(
                    request, "failed", error="sim_access_cleanup_incomplete")
                continue
            self.log(f"stopped VPCD bridge for eUICC profile refresh: {device_id}")
            if uim_reset:
                self._bridge_restart_status(request, "resetting_uim")
                ok, error = self._uim_power_cycle(assignment)
                if not ok:
                    self._bridge_restart_status(request, "failed", error=error)
                    self.log(f"eSIM UIM reset failed for device {device_id}: {error}")
                    continue
                self.cellular_states.pop(device_id, None)
                self.log(f"eSIM UIM reset completed for device {device_id}")
            # Other modems may still need a full stop/UIM cycle before reconciliation.
            self._bridge_restart_mono[request_id] = time.monotonic()
            self._bridge_restart_status(request, "resetting_uim" if uim_reset else "stopped",
                                        rebuild_started_at=time.time())
            if cellular_refresh:
                now = time.time()
                self._set_cellular_recovery(
                    device_id, "pending", phase="baseband_initialization",
                    operation_id=request_id,
                    expected_iccid_sha256=expected_iccid_sha256,
                    usb_generation=str(assignment.get("usb_generation") or ""),
                    requested_at=requested_at, deadline_at=now + ESIM_CELLULAR_RECOVERY_SECONDS,
                    attempts=int(uim_reset), power_cycle_completed=uim_reset,
                    identity_deadline_at=0.0,
                    next_attempt_at=0.0, error_code="",
                )

    def process_cellular_recoveries(
        self,
        discovered: list[dict],
        desired_devices: dict,
        through_modemmanager: bool,
    ) -> set[str]:
        """Advance durable post-switch baseband initialization for the target modem only.

        The bridge proves the eUICC profile, not that the baseband consumed REFRESH.  A UIM
        slot cycle is therefore scheduled independently and survives service restarts.  RF
        enable is blocked until the same USB generation exposes the target SIM identity.
        """
        now = time.time()
        current = {str(item.get("id") or ""): item for item in discovered}
        blocked: set[str] = set()
        for device_id, recovery in list(self._cellular_recoveries.items()):
            state = str(recovery.get("state") or "")
            wanted = desired_devices.get(device_id) or {}
            flight_mode = bool(wanted.get("flight_mode"))
            if state in {"ready", "cancelled"}:
                continue
            if state == "failed":
                if not flight_mode:
                    blocked.add(device_id)
                continue
            modem = current.get(device_id)
            generation = str((modem or {}).get("usb_generation") or "")
            expected_generation = str(recovery.get("usb_generation") or "")
            if modem and expected_generation and generation != expected_generation:
                self._set_cellular_recovery(
                    device_id, "cancelled", phase="baseband_initialization",
                    error_code="device_generation_changed")
                continue
            if modem and not expected_generation:
                recovery = self._set_cellular_recovery(
                    device_id, state or "pending", usb_generation=generation)
            if flight_mode:
                self._set_cellular_recovery(
                    device_id, "waiting_flight_mode", phase="baseband_initialization")
                continue
            blocked.add(device_id)
            if state == "waiting_flight_mode":
                recovery = self._set_cellular_recovery(
                    device_id, "pending", phase="baseband_initialization")
            deadline = float(recovery.get("deadline_at") or 0)
            if deadline and now >= deadline:
                self._set_cellular_recovery(
                    device_id, "failed", phase="baseband_initialization",
                    error_code="initialization_timeout")
                continue
            if not modem:
                self._set_cellular_recovery(
                    device_id, "waiting_device", phase="baseband_initialization")
                continue
            if not through_modemmanager:
                self._set_cellular_recovery(
                    device_id, "waiting_modemmanager", phase="baseband_initialization")
                continue

            if device_id not in self.bridges and not self._restore_bridge_exit_evidence(modem):
                self._set_cellular_recovery(
                    device_id, "failed", phase="baseband_initialization",
                    error_code="sim_access_cleanup_incomplete")
                continue
            try:
                snapshot = self.modem_snapshot(modem)
            except (OSError, subprocess.SubprocessError) as exc:
                self._set_cellular_recovery(
                    device_id, "failed", phase="baseband_identity",
                    error_code=("modemmanager_timeout" if isinstance(exc, subprocess.TimeoutExpired)
                                else "modemmanager_unavailable"))
                continue
            if snapshot.get("query_error_code"):
                self._set_cellular_recovery(
                    device_id, "failed", phase="baseband_identity",
                    error_code=snapshot["query_error_code"])
                continue
            actual = str(snapshot.get("sim_iccid") or "")
            expected = str(recovery.get("expected_iccid_sha256") or "")
            if (actual and hashlib.sha256(actual.encode()).hexdigest() == expected
                    and snapshot.get("sim_present") is True
                    and snapshot.get("subscription_available") is True
                    and not snapshot.get("failed_reason")):
                self._set_cellular_recovery(
                    device_id, "ready", phase="automatic_selection", error_code="")
                blocked.discard(device_id)
                continue

            if recovery.get("power_cycle_completed"):
                identity_deadline = float(recovery.get("identity_deadline_at") or 0)
                if not identity_deadline:
                    self._set_cellular_recovery(
                        device_id, "waiting_identity", phase="baseband_identity",
                        identity_deadline_at=now + ESIM_CELLULAR_IDENTITY_WAIT_SECONDS)
                elif now >= identity_deadline:
                    self._set_cellular_recovery(
                        device_id, "failed", phase="baseband_identity",
                        error_code=("subscription_unavailable" if actual and hashlib.sha256(actual.encode()).hexdigest() == expected
                                    else "sim_identity_mismatch" if actual
                                    else "sim_identity_unavailable"))
                else:
                    self._set_cellular_recovery(
                        device_id, "waiting_identity", phase="baseband_identity")
                continue
            if now < float(recovery.get("next_attempt_at") or 0):
                continue

            obj = str(snapshot.get("mm_object") or "")
            if not re.fullmatch(r"/org/freedesktop/ModemManager1/Modem/[0-9]+", obj):
                self._set_cellular_recovery(
                    device_id, "waiting_modemmanager", phase="baseband_initialization")
                continue
            try:
                detail = run(["mmcli", "-m", obj, "--output-keyvalue"],
                             timeout=MODEMMANAGER_QUERY_TIMEOUT_SECONDS)
            except (OSError, subprocess.SubprocessError) as exc:
                self._set_cellular_recovery(
                    device_id, "failed", phase="baseband_initialization",
                    error_code=("modemmanager_timeout" if isinstance(exc, subprocess.TimeoutExpired)
                                else "modemmanager_unavailable"))
                continue
            port = self._kv(detail.stdout or "", "modem.generic.primary-port")
            slot = self._kv(detail.stdout or "", "modem.generic.primary-sim-slot")
            if (detail.returncode or not re.fullmatch(r"cdc-wdm[0-9]+", port)
                    or not re.fullmatch(r"[1-8]", slot)):
                self._set_cellular_recovery(
                    device_id, "waiting_qmi", phase="baseband_initialization")
                continue

            # Stop only this bridge before the UIM session changes.  Do not use generic
            # Modem.Reset/CFUN reboot: 2c7c:0125 does not establish an EC25 command contract.
            self.stop_bridge(device_id)
            if (self._bridge_terminal.get(device_id) or {}).get("error_code") == "sim_access_cleanup_incomplete":
                self._set_cellular_recovery(
                    device_id, "failed", phase="baseband_initialization",
                    error_code="sim_access_cleanup_incomplete")
                continue
            attempts = int(recovery.get("attempts") or 0) + 1
            self._set_cellular_recovery(
                device_id, "resetting_sim", phase="baseband_initialization",
                attempts=attempts)
            self.cellular_states.pop(device_id, None)
            self.radio_states.pop(device_id, None)
            qmi = ["timeout", "25s", "qmicli", "--device-open-proxy", "-d", f"/dev/{port}"]
            off = None
            try:
                off = run([*qmi, f"--uim-sim-power-off={slot}"])
            finally:
                power_on = run([*qmi, f"--uim-sim-power-on={slot}"])
            if off is not None and not off.returncode and not power_on.returncode:
                self._set_cellular_recovery(
                    device_id, "waiting_identity", phase="baseband_identity",
                    power_cycle_completed=True,
                    identity_deadline_at=now + ESIM_CELLULAR_IDENTITY_WAIT_SECONDS)
            elif attempts >= 2:
                self._set_cellular_recovery(
                    device_id, "failed", phase="baseband_initialization",
                    error_code="sim_power_cycle_failed")
            else:
                self._set_cellular_recovery(
                    device_id, "retry_wait", phase="baseband_initialization",
                    next_attempt_at=now + 15)
        return blocked

    def finish_bridge_restart_requests(self, present_ids: set[str]):
        """Advance stopped requests only when the replacement bridge is authoritative."""
        for request_id, request in list(self._bridge_restarts.items()):
            state = str(request.get("state") or "")
            if state in {"channels_ready", "failed"}:
                self._bridge_restarts.pop(request_id, None)
                self._bridge_restart_mono.pop(request_id, None)
                continue
            device_id = str(request.get("device_id") or "")
            if device_id not in present_ids:
                self._bridge_restart_status(
                    request, "failed", error="modem disappeared during bridge rebuild")
                continue
            proc = self.bridges.get(device_id)
            alive = proc is not None and proc.poll() is None
            now, mono = time.time(), time.monotonic()
            if alive and state != "spawned":
                self._bridge_restart_mono[request_id] = mono
                request = self._bridge_restart_status(
                    request, "spawned", bridge_pid=int(proc.pid), spawned_at=now)
            if request.get("state") == "spawned":
                started = request.get("spawned_at", request.get("updated_at", request.get("started_at")))
                timeout = BRIDGE_REBUILD_TIMEOUT_SECONDS
            else:
                started = request.get("rebuild_started_at", request.get("started_at"))
                timeout = BRIDGE_REBUILD_QUEUE_TIMEOUT_SECONDS
            # Reconstruct the current phase clock only on orchestrator restart.
            if request_id not in self._bridge_restart_mono:
                elapsed = max(0, now - float(started)) if started is not None else timeout
                self._bridge_restart_mono[request_id] = mono - elapsed
            if mono - self._bridge_restart_mono[request_id] >= timeout:
                self._bridge_restart_status(
                    request, "failed", error="timed out rebuilding the VPCD bridge and SIM identity")
                continue
            if not alive:
                continue
            identity = read_json(self.data / "modems" / f"{device_id}.json")
            if int(identity.get("bridge_pid") or 0) != int(proc.pid):
                continue
            if identity.get("channel_status") != "ready":
                continue
            if int(identity.get("channel_allocated") or 0) < 1:
                continue
            if (identity.get("iccid_verified") is not True
                    or identity.get("iccid_source") != "card"
                    or not 0 <= now - float(identity.get("updated_at") or 0) <= 180):
                continue
            expected = str(request.get("expected_iccid_sha256") or "")
            actual = str(identity.get("iccid") or "")
            if expected and hashlib.sha256(actual.encode()).hexdigest() != expected:
                continue
            cellular_recovery = self._recovery_public(
                self._cellular_recoveries.get(device_id)) if request.get("cellular_refresh") else {}
            self._bridge_restart_status(
                request, "channels_ready", bridge_pid=int(proc.pid),
                channel_allocated=int(identity.get("channel_allocated") or 0),
                cellular_recovery=cellular_recovery)
            self.log(f"VPCD bridge ready after eUICC profile refresh: {device_id}")

    @staticmethod
    def service_active(name: str) -> bool:
        return run(["systemctl", "is-active", "--quiet", name]).returncode == 0

    def process_device_rescan_request(self) -> dict | None:
        """Rebuild all discovery backends, or only the backend owning one device."""
        request = read_json(self.device_rescan_request_path)
        if not request:
            return None
        try:
            self.device_rescan_request_path.unlink()
        except OSError:
            pass

        operation_id = str(request.get("operation_id") or "")
        requested_at = request.get("requested_at")
        scope = str(request.get("scope") or "")
        device_id = str(request.get("device_id") or "")
        device_type = str(request.get("device_type") or "")
        safe_request = {"operation_id": operation_id,
                        "requested_at": requested_at if isinstance(requested_at, int) else 0,
                        "scope": scope, "device_id": device_id,
                        "device_type": device_type}

        def publish(state: str, **fields):
            atomic_json(self.device_rescan_status_path, {
                **safe_request, "state": state, "updated_at": int(time.time()), **fields,
            })

        if (set(request) != {"operation_id", "requested_at", "scope",
                            "device_id", "device_type"}
                or not DEVICE_RESCAN_OPERATION_ID.fullmatch(operation_id)
                or not isinstance(requested_at, int)
                or scope not in {"all", "device"}
                or (scope == "all" and (device_id or device_type))
                or (scope == "device" and (
                    not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", device_id)
                    or device_type not in {"modem", "reader"}))):
            publish("failed", error_code="rescan.error.invalid_request")
            return None
        if self.dry_run:
            publish("failed", error_code="rescan.error.dry_run")
            return None

        publish("running")
        self.log("full hardware rediscovery requested" if scope == "all" else
                 f"device hardware rediscovery requested: {device_id}")
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "pcsc-maintenance").write_text(
            str(int(time.time())), encoding="ascii")
        retry_devices = (set(self._cellular_recoveries) if scope == "all"
                         else {device_id} if device_type == "modem" else set())
        for retry_device in retry_devices:
            recovery = self._cellular_recoveries.get(retry_device) or {}
            if recovery.get("state") in {"failed", "waiting_device", "waiting_modemmanager",
                                         "waiting_qmi", "retry_wait"}:
                self._set_cellular_recovery(
                    retry_device, "pending", phase="baseband_initialization",
                    error_code="", attempts=0, power_cycle_completed=False,
                    identity_deadline_at=0.0, next_attempt_at=0.0,
                    deadline_at=time.time() + ESIM_CELLULAR_RECOVERY_SECONDS)
        assignments = read_json(self.hw_state_path).get("assignments") or {}
        if scope == "device" and device_type == "modem" and device_id not in assignments:
            publish("failed", error_code="rescan.error.device_not_present")
            return None
        if scope == "all":
            for retry_device in assignments:
                self._acknowledge_bridge_cleanup_retry(retry_device)
            if self._bridge_terminal:
                self._bridge_terminal.clear()
                self._persist_bridge_terminal()
            self.stop_bridges()
        elif device_type == "modem":
            self._acknowledge_bridge_cleanup_retry(device_id)
            if self._bridge_terminal.pop(device_id, None) is not None:
                self._persist_bridge_terminal()
            self.stop_bridge(device_id)
        # A rediscovery must never republish identity or registration sampled from the
        # previous physical card generation while the fresh probes are still running.
        maps = (self.cellular_states, self.radio_states, self._degraded,
                self._bridge_failures, self._bridge_started, self._bridge_commands)
        if scope == "all":
            for value in maps:
                value.clear()
            self._claim_evidence = {}
            self._unclaimed_since.clear()
            self.modem_profiles_swept = False
        elif device_type == "modem":
            for value in maps:
                value.pop(device_id, None)
            target_tty = str((assignments.get(device_id) or {}).get("tty") or "")
            if target_tty:
                self._unclaimed_since.pop(target_tty, None)
            self._claim_evidence = {}
        if scope == "all" or device_type == "modem":
            self.applied_cellular_backend = None
        self._last_conclusion = ""

        failures = []

        def required(args: list[str], label: str):
            result = run(args)
            if result.returncode:
                detail = " ".join((result.stderr or result.stdout or "").split())[:240]
                failures.append(f"{label}: {detail or 'command failed'}")

        required(["udevadm", "control", "--reload-rules"], "udev reload")
        for subsystem in ("tty", "usbmisc", "net"):
            required(["udevadm", "trigger", "--action=add",
                      f"--subsystem-match={subsystem}"], f"udev {subsystem}")
        required(["udevadm", "settle"], "udev settle")
        if scope == "all" or device_type == "reader":
            required(["systemctl", "restart", "pcscd.service"], "pcscd restart")
        if not self._serial_mode and (scope == "all" or device_type == "modem"):
            action = "restart" if scope == "all" else "start"
            required(["systemctl", action, "ModemManager.service"],
                     f"ModemManager {action}")
            required(["mmcli", "--scan-modems"], "ModemManager scan")
        if failures:
            publish("failed", error_code="rescan.error.failed",
                    error="; ".join(failures)[:600])
            return None
        return request

    def _wait_rescan_bridges_settled(self, request: dict | None, discovered: list[dict], *,
                                     timeout: float = DEVICE_RESCAN_BRIDGE_READY_SECONDS) -> bool:
        """Wait boundedly for freshly spawned rescan bridge(s) to finish initial allocation.

        reconcile_hardware() launches vpcd_modem_bridge.py asynchronously. Publishing
        device-rescan-status=success before the new bridge opens the AT port, proves EF_ICCID
        and allocates logical channels causes Control to observe empty VPCD slots and report
        'No SIM present' while the bridge is still initializing.
        """
        if not request:
            return False
        scope = str(request.get("scope") or "all")
        device_id = str(request.get("device_id") or "")
        device_type = str(request.get("device_type") or "")
        if scope == "device":
            if device_type != "modem" or not device_id:
                return False
            targets = [device_id]
        else:
            targets = [str(item.get("id") or "") for item in discovered if item.get("id")]
        pending = {
            did: proc for did in targets
            for proc in [self.bridges.get(did)]
            if proc is not None and proc.poll() is None
        }
        if not pending:
            return False
        deadline = time.monotonic() + max(0.0, float(timeout))
        while pending:
            for did, proc in list(pending.items()):
                if proc.poll() is not None:
                    pending.pop(did, None)
                    continue
                identity = read_json(self.data / "modems" / f"{did}.json")
                if (int(identity.get("bridge_pid") or 0) == int(proc.pid)
                        and str(identity.get("channel_status") or "") in {"ready", "error", "stopped"}):
                    pending.pop(did, None)
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        return True

    def finish_device_rescan(self, request: dict | None, discovered: list[dict],
                             assignments: dict, *, error: str = ""):
        if not request:
            return
        state = "failed" if error else "success"
        scope = str(request.get("scope") or "all")
        device_id = str(request.get("device_id") or "")
        value = {
            **request, "state": state, "updated_at": int(time.time()),
            "modems_detected": (int(any(str(item.get("id")) == device_id
                                        for item in discovered))
                                 if scope == "device" and device_id else len(discovered)),
            "pcsc_active": self.service_active("pcscd.service"),
            "modemmanager_active": self.service_active("ModemManager.service"),
        }
        if error:
            value.update(error_code="rescan.error.failed", error=str(error)[:600])
        atomic_json(self.device_rescan_status_path, value)
        self.log((f"full hardware rediscovery {state}: modems={len(discovered)} "
                  f"assignments={len(assignments)}") if scope == "all" else
                 f"device hardware rediscovery {state}: {device_id}")

    def process_service_restart_request(self):
        """Restart the gateway's own services, or the host, when the control plane asks.

        The control plane is unprivileged and is itself restarted in every scope, so it can
        only state the intent.  ``control`` is safe to run inline — it does not touch this
        process, so the SIM bridges and engine containers stay up — while ``services``
        restarts this very process and therefore has to outlive it in a transient unit.
        """
        request_path = self.root / "service-restart-request.json"
        request = read_json(request_path)
        if not request:
            return
        try:
            request_path.unlink()
        except OSError:
            pass
        status_path = self.root / "service-restart-status.json"
        scope = str(request.get("scope") or "")
        operation_id = str(request.get("operation_id") or "")
        requested_at = request.get("requested_at")

        def publish(state: str, **fields):
            atomic_json(status_path, {"state": state, "scope": scope,
                                      "operation_id": operation_id,
                                      "requested_at": requested_at,
                                      "orchestrator_pid": os.getpid(),
                                      "updated_at": int(time.time()), **fields})

        if (scope not in {"control", "services", "host"}
                or not re.fullmatch(r"[0-9a-f]{16}", operation_id)
                or not isinstance(requested_at, int)):
            publish("failed", error_code="restart.error.invalid_scope")
            return
        if self.dry_run:
            publish("failed", error_code="restart.error.dry_run")
            return
        publish("running")
        self.log(f"restarting on request: scope={scope}")
        if scope == "control":
            result = run(["systemctl", "restart", "mdd-sim-gateway-control"])
            if result.returncode:
                publish("failed", error_code="restart.error.failed",
                        error=(result.stderr or result.stdout or "").strip()[:400])
            # systemctl returning only proves the process was spawned. Leave the operation
            # running until settle_service_restart observes both systemd and HTTPS healthy.
            return
        if scope == "host":
            # systemd owns the shutdown from here; this process is torn down with everything
            # else, so there is no completion to publish.
            result = run(["systemctl", "reboot"])
            if result.returncode:
                publish("failed", error_code="restart.error.failed",
                        error=(result.stderr or result.stdout or "").strip()[:400])
            return
        run(["systemctl", "reset-failed", "mdd-sim-gateway-restart.service"])
        result = run(["systemd-run", "--unit", "mdd-sim-gateway-restart", "--collect",
                      "--property=Type=exec",
                      "--description", "MDD Sim Gateway service restart",
                      "/usr/local/sbin/mddctl", "restart"])
        if result.returncode:
            publish("failed", error_code="restart.error.launch",
                    error=(result.stderr or result.stdout or "").strip()[:400])

    def process_backup_operation_request(self):
        """Launch mddctl backup/restore outside both gateway service cgroups."""
        request = read_json(self.backup_operation_request_path)
        if not request:
            return
        status_path = self.state / "backup-operation-status.json"

        def fail(error_code: str):
            atomic_json(status_path, {
                "state": "failed", "error_code": error_code, "updated_at": int(time.time()),
            })

        try:
            self.backup_operation_request_path.unlink()
        except OSError:
            fail("backup.error.request_failed")
            return
        operation_id = str(request.get("operation_id") or "")
        action = str(request.get("action") or "")
        backup_name = str(request.get("backup_name") or "")
        if (set(request) != {"operation_id", "action", "backup_name", "requested_at"}
                or not BACKUP_OPERATION_ID.fullmatch(operation_id)
                or action not in {"create", "restore"}
                or not BACKUP_NAME.fullmatch(backup_name)
                or not isinstance(request.get("requested_at"), int)):
            fail("backup.error.invalid_request")
            return
        if self.dry_run:
            fail("backup.error.dry_run")
            return
        worker = (self.repo / "scripts" / "mdd_backup_worker.py").resolve()
        if worker.parent != (self.repo / "scripts").resolve() or not worker.is_file():
            fail("backup.error.worker_missing")
            return
        atomic_json(status_path, {
            **request, "state": "launching", "updated_at": int(time.time()),
        })
        unit = f"mdd-sim-gateway-data-{operation_id}"
        run(["systemctl", "reset-failed", f"{unit}.service"])
        result = run([
            "systemd-run", "--unit", unit, "--collect", "--property=Type=exec",
            "--description", "MDD Sim Gateway backup or restore",
            "/usr/bin/python3", str(worker),
            "--action", action,
            "--operation-id", operation_id,
            "--backup-name", backup_name,
            "--state-dir", str(self.state),
            "--backup-dir", str(self.backup),
        ])
        if result.returncode:
            fail("backup.error.launch")

    def settle_service_restart(self):
        """Close out a restart that could not report its own completion.

        ``services`` restarts this process and ``host`` takes the machine down, so neither can
        publish a result — this process running again *is* the result. Without this the
        document stays "running" forever.
        """
        status_path = self.root / "service-restart-status.json"
        status = read_json(status_path)
        scope = str(status.get("scope") or "")
        if status.get("state") == "running" and scope in SERVICE_RESTART_SETTLE_SECONDS:
            now = int(time.time())
            try:
                age = max(0, now - int(status.get("updated_at") or 0))
            except (TypeError, ValueError):
                age = SERVICE_RESTART_SETTLE_SECONDS[scope] + 1
            https = run(["curl", "-ksS", "--max-time", "3", "-o", "/dev/null",
                         "-w", "%{http_code}",
                         "https://127.0.0.1:8443/api/auth/status"])
            healthy = (self.service_active("mdd-sim-gateway-control.service")
                       and https.returncode == 0 and str(https.stdout or "").strip() == "200")
            # A detached full-service/host restart is launched while this old process and
            # HTTPS are still healthy. Only the replacement orchestrator may certify it;
            # control-only restart deliberately keeps this process.
            replacement_process = (scope == "control"
                                   or int(status.get("orchestrator_pid") or 0) != os.getpid())
            if (age <= SERVICE_RESTART_SETTLE_SECONDS[scope]
                    and healthy and replacement_process):
                atomic_json(status_path, {**status, "state": "success",
                                          "updated_at": now})
            elif age > SERVICE_RESTART_SETTLE_SECONDS[scope]:
                # An unrelated later restart must not turn a long-dead detached job into a
                # false success. The API also applies a shorter timeout while Control remains
                # alive; this covers the case where nobody had the page open to observe it.
                atomic_json(status_path, {**status, "state": "failed",
                                          "error_code": "restart.error.failed",
                                          "updated_at": now})

    def publish_device_status(self, desired_devices: dict, assignments: dict,
                              *, transitioning=False, error="", disruption=None,
                              affected_devices=None):
        mm_active = self.service_active("ModemManager.service")
        devices = {}
        for device_id in sorted(set(desired_devices) | set(assignments)):
            assignment = assignments.get(device_id) or {}
            wanted = desired_devices.get(device_id) or DEFAULT_DEVICE_CAPABILITIES
            bridge = self.bridges.get(device_id)
            bridge_failure = self._bridge_failures.get(device_id)
            bridge_terminal = self._bridge_terminal.get(device_id)
            bridge_alive = bool(bridge and bridge.poll() is None)
            sim_access_error = (self.sim_access_recovery.error(device_id)
                                if not bridge_alive else "")
            # A process that was just respawned over a recorded failure has not proven
            # anything yet: reporting it as a running bridge is what made a crash loop
            # read as healthy. It counts once it has outlived the settle window.
            vowifi_actual = bridge_alive and (
                not bridge_failure or
                time.time() - self._bridge_started.get(device_id, 0.0)
                >= BRIDGE_SETTLE_SECONDS)
            present = device_id in assignments
            backend_active = mm_active
            cellular_state = self.cellular_states.get(device_id) or {}
            radio_enabled = self.radio_states.get(device_id)
            target_data_active = bool(wanted.get("cellular_enabled")) and not bool(
                wanted.get("flight_mode"))
            observed_data_active = bool(cellular_state.get("data_active"))
            sim_missing = (cellular_state.get("sim_present") is False
                           and cellular_state.get("failed_reason") == "sim-missing")
            cell_state = str(cellular_state.get("state") or "").lower()
            data_transitioning = (
                (target_data_active and not observed_data_active and cell_state in {"enabling", "connecting"})
                or (not target_data_active and (observed_data_active or cell_state == "disconnecting"))
            )
            # The bridge is no longer a VoWiFi actual: it runs for every present modem so
            # the card stays reachable. Comparing it against the VoWiFi switch would park
            # every switched-off modem in "stopping" forever.
            #
            # A modem bridged over the serial port is a settled outcome too, not work in
            # progress. Leaving it marked transitioning is what made a modem ModemManager
            # refused read as an indefinite spinner with no explanation; the reason belongs
            # in the error field instead.
            degraded = self._degraded.get(device_id, "")
            cellular_recovery = self._current_cellular_recovery(device_id, assignment)
            recovery_active = cellular_recovery.get("state") not in {
                None, "", "ready", "failed", "cancelled", "waiting_flight_mode"}
            recovery_failed = cellular_recovery.get("state") == "failed"
            device_transitioning = bool(not recovery_failed and (
                transitioning or (not degraded and device_id not in self._modem_failed and
                present and (data_transitioning or
                             (not sim_missing and backend_active
                              and radio_enabled is not None and
                              bool(wanted.get("flight_mode")) == radio_enabled) or
                             (not self._serial_mode
                              and not bool(wanted.get("flight_mode"))
                              and not backend_active) or recovery_active))))
            devices[device_id] = {
                "id": device_id,
                "name": assignment.get("name") or "USB modem",
                "tty": assignment.get("tty") or "",
                "mm_object": self.modemmanager_modem_for_tty(assignment.get("tty") or "")
                    if mm_active and assignment.get("tty") else "",
                "desired": wanted,
                "usb_generation": str(assignment.get("usb_generation") or ""),
                "uim_reset_supported": bool(self._qmi_port_for_assignment(assignment)),
                # Registration and bearer state come from this device's ModemManager object.
                "actual": {"cellular_backend_active": backend_active,
                           "cellular_radio_enabled": radio_enabled,
                           "flight_mode_active": radio_enabled is False,
                           "vowifi_bridge_active": vowifi_actual,
                           # Which path is carrying SIM traffic, so a modem serving VoWiFi
                           # without any cellular capability is not read as half-broken.
                           "vowifi_backend": ("direct-serial"
                                              if degraded or self._serial_mode or
                                              (vowifi_actual and not mm_active) else
                                              "modemmanager" if vowifi_actual else ""),
                           # False only in configured serial mode: cellular is then a
                           # capability this host does not have, and the control plane
                           # must present it as unsupported rather than forever starting.
                           "cellular_supported": not self._serial_mode},
                "cellular": cellular_state,
                "cellular_recovery": cellular_recovery,
                "bridge_recovery": self._recovery_public(bridge_terminal),
                "present": present,
                "transitioning": device_transitioning,
                "error": (error or ("device is not connected" if not present else "")
                          or " ".join(part for part in (
                              degraded,
                              sim_access_error,
                              ("SIM bridge channel cleanup did not finish; re-detect this device before retrying."
                               if (bridge_terminal or {}).get("error_code")
                               == "sim_access_cleanup_incomplete" else
                               ("SIM access recovery reached a terminal failure through both "
                                "ModemManager and direct serial.")
                               if (bridge_terminal or {}).get("error_code")
                               == "sim_access_failed_both_paths" else
                               "Direct-serial SIM access recovery reached a terminal failure."
                               if bridge_terminal else ""),
                              ("Cellular SIM initialization failed after the eSIM switch "
                               f"({cellular_recovery.get('error_code') or 'unknown'})."
                               if recovery_failed else ""),
                              # The exit record is the only place the actual exception
                              # lands; without it a failing takeover reads as success.
                              (f"The SIM bridge keeps exiting "
                               f"({bridge_failure['count']} attempt(s), last after "
                               f"{bridge_failure['uptime']}s"
                               + (f": {bridge_failure['reason']}"
                                  if bridge_failure.get("reason") else "") + ")")
                              if bridge_failure and not vowifi_actual else "",
                          ) if part)),
            }
        self._update_capability_poll(devices)
        atomic_json(self.device_status_path, {
            "version": 2, "updated_at": int(time.time()), "devices": devices,
            "shared": {
                "cellular_backend": ("disabled-by-configuration" if self._serial_mode else
                                     "modemmanager-per-device" if mm_active else
                                     "unavailable"),
                "modem_backend": "serial" if self._serial_mode else "auto",
                "modemmanager_active": mm_active,
                "transitioning": bool(transitioning), "error": error,
                "disruption": disruption or "",
                "affected_devices": sorted(affected_devices or []),
                "isolation": "ModemManager is shared; radio, registration and NetworkManager data profiles are scoped per modem",
            },
        })

    def _update_capability_poll(self, devices: dict) -> None:
        """Keep ordinary RF/MM discovery/data convergence out of the idle backoff.

        The loop fingerprint intentionally ignores volatile modem snapshots. Track only
        unfinished radio/data intent here, bounded per USB generation and desired state.
        This changes observation cadence, never the radio, SIM or network safety gates.
        """
        pending = {}
        now = time.time()
        for device_id, device in devices.items():
            actual = device.get("actual") or {}
            cellular = device.get("cellular") or {}
            recovery = device.get("cellular_recovery") or {}
            if (not device.get("present") or self._serial_mode or device.get("error")
                    or cellular.get("failed_reason")
                    or cellular.get("network_reject")
                    or recovery.get("state") in {"failed", "cancelled"}):
                continue
            wanted = device.get("desired") or {}
            radio = not bool(wanted.get("flight_mode"))
            data = radio and bool(wanted.get("cellular_enabled"))
            radio_ready = (actual.get("cellular_radio_enabled") == radio
                           and (not radio or (actual.get("cellular_backend_active")
                                              and cellular.get("available"))))
            if (radio_ready
                    and bool(cellular.get("data_active")) == data):
                continue
            key = (str(device.get("usb_generation") or ""), radio, data)
            previous = self._capability_poll.get(device_id)
            deadline = (previous[1] if previous and previous[0] == key
                        else now + CAPABILITY_POLL_BUDGET_SECONDS)
            # Retain expired windows until the intent changes or converges; otherwise
            # each new status sample would start another fast-poll budget forever.
            pending[device_id] = (key, deadline)
        self._capability_poll = pending

    def stop_bridges(self):
        """Release the exclusive AT port before ModemManager starts."""
        for hwid in list(self.bridges):
            self.stop_bridge(hwid)

    @staticmethod
    def _stop_bridge_process(proc):
        """Let one bridge release its proven channel list before force-killing it."""
        if not proc or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(BRIDGE_STOP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def stop_bridge(self, device_id: str):
        """Release one modem AT bridge without disrupting any other device."""
        proc = self.bridges.get(device_id)
        self._stop_bridge_process(proc)
        if proc and getattr(proc, "returncode", None) == SIM_ACCESS_CLEANUP_EXIT:
            self._record_bridge_exit(device_id, proc, self._bridge_started.get(device_id, 0.0))
        self.bridges.pop(device_id, None)
        self.bridge_ports.pop(device_id, None)

    @staticmethod
    def settle_modems_after_cellular():
        """Let ModemManager and qmi-proxy release descriptors without resetting hardware.

        A USB VID/PID does not prove an EC25 command contract.  In particular a generic
        ``AT+CFUN=1,1`` can reboot compatible-looking QDC firmware and invalidate the USB
        generation while a scoped recovery is in progress.  The direct bridge has bounded
        retries and reports a terminal SIM-access failure instead of issuing a blind reset.
        """
        time.sleep(2)

    def recover_failed_modem(self, modem: dict, reason: str, wanted: bool = True) -> None:
        """Report a settled MM failure without guessing a hardware reset contract.

        A USB id alone does not prove firmware/model reset support. Existing scoped SIM
        recovery owns its USB/SIM generation and lock; this observer must not bypass it.
        """
        device_id = modem["id"]
        generation = str(modem.get("usb_generation") or "")
        previous = self._modem_failed.get(device_id) or {}
        if previous.get("generation") != generation or previous.get("reason") != reason:
            self._modem_failed[device_id] = {
                "reason": reason, "generation": generation, "since": time.monotonic(),
                "resets": 0, "rebooted": 0,
            }

    def forget_absent_modem_failures(self, live_ids: set) -> None:
        self._modem_failed = {key: value for key, value in self._modem_failed.items()
                              if key in live_ids}

    def modem_failure(self, device_id: str) -> dict:
        record = self._modem_failed.get(device_id)
        if not record:
            return {}
        return {"reason": record["reason"], "resettable": False, "resets": 0,
                "rebooted": 0, "exhausted": False, "recovery": "manual_model_verification"}

    def _bridge_stderr_path(self, hwid: str):
        # Since 1.3.10 this carries the bridge's stdout too: its activity lines used to go
        # only to the journal, which the support bundle cannot read.
        return self.root / f"bridge-{hwid}.log"

    def _bridge_stderr_tail(self, hwid: str) -> str:
        """The last lines a dead bridge wrote — normally the exception that killed it."""
        try:
            text = self._bridge_stderr_path(hwid).read_text(errors="replace")
        except OSError:
            return ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return " | ".join(lines[-2:])[-300:]

    def _bridge_log_tail(self, hwid: str, lines: int = 25) -> list[str]:
        """Recent bridge output for the support bundle; [] when there is none."""
        try:
            text = self._bridge_stderr_path(hwid).read_text(errors="replace")
        except OSError:
            return []
        return [line for line in text.splitlines() if line.strip()][-lines:]

    @staticmethod
    def _listening_tcp_ports() -> set[int]:
        """LISTEN ports from /proc/net/tcp{,6}. A read, never a connection: probing a VPCD
        port with a real connect could hijack the reader slot from its bridge."""
        ports: set[int] = set()
        for name in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                for line in Path(name).read_text().splitlines()[1:]:
                    parts = line.split()
                    if len(parts) > 3 and parts[3] == "0A":
                        ports.add(int(parts[1].rsplit(":", 1)[1], 16))
            except (OSError, ValueError, IndexError):
                continue
        return ports

    def vpcd_port_status(self, assignments: dict) -> dict:
        """Per assigned VPCD port: is pcscd actually listening on it right now."""
        listening = self._listening_tcp_ports()
        status = {}
        for hwid, assignment in (assignments or {}).items():
            try:
                base = int(assignment.get("base_port") or 0)
            except (TypeError, ValueError):
                continue
            status[hwid] = {str(base + slot): (base + slot) in listening
                            for slot in range(VPCD_CHANNEL_CAPACITY)}
        return status

    def reader_definitions_listing(self) -> list[str]:
        """File names in the pcscd reader definition directory (content stays out: the
        stanzas are already carried verbatim elsewhere and paths are enough here)."""
        try:
            return sorted(entry.name for entry in
                          self.reader_config_path.parent.iterdir())
        except OSError:
            return []

    def _record_bridge_exit(self, hwid: str, proc, started: float) -> None:
        """Keep an exited bridge visible instead of silently respawning over it."""
        now = time.time()
        uptime = now - started if started else 0.0
        metadata = read_json(self.data / "modems" / f"{hwid}.json")
        pid = getattr(proc, "pid", None)
        identity_retired = (
            proc.returncode == 0
            and isinstance(pid, int) and pid > 0
            and metadata.get("hardware_id") == hwid
            and metadata.get("bridge_pid") == pid
            and metadata.get("channel_error") == "card_identity_changed"
            and metadata.get("iccid_verified") is True
            and bool(str(metadata.get("iccid") or "").strip())
        )
        if (identity_retired and now - self._bridge_identity_retired_at.get(hwid, 0.0)
                >= BRIDGE_IDENTITY_RETIRE_COOLDOWN_SECONDS):
            self._bridge_identity_retired_at[hwid] = now
            self._bridge_failures.pop(hwid, None)
            self.sim_access_recovery.record_exit(hwid, 0, uptime)
            self.log(f"SIM bridge for {hwid} retired after card identity change; rebuilding")
            return
        previous = self._bridge_failures.get(hwid)
        command = self._bridge_commands.get(hwid) or []
        backend = "modemmanager" if "--modemmanager" in command else "direct-serial"
        # A crash after a long healthy run is a fresh incident, not an escalation.
        count = (previous["count"] + 1 if previous and previous.get("backend") == backend
                 and uptime < BRIDGE_STABLE_SECONDS else 1)
        reason = self._bridge_stderr_tail(hwid)
        self._bridge_failures[hwid] = {"count": count, "at": time.time(), "reason": reason,
                                       "returncode": proc.returncode,
                                       "uptime": round(uptime, 1), "backend": backend}
        if proc.returncode == SIM_ACCESS_CLEANUP_EXIT:
            assignment = (read_json(self.hw_state_path).get("assignments") or {}).get(hwid) or {}
            self._bridge_terminal[hwid] = {
                "state": "failed", "error_code": "sim_access_cleanup_incomplete",
                "backend": backend, "attempts": count, "updated_at": time.time(),
                "usb_generation": str(assignment.get("usb_generation") or ""),
            }
            self._persist_bridge_terminal()
            self.log("SIM bridge cleanup incomplete; automatic rebuild blocked")
            return
        self.sim_access_recovery.record_exit(hwid, proc.returncode, uptime)
        lowered = reason.casefold()
        sim_access_failed = ("logical channel allocation failed" in lowered and
                             ("phonefailure" in lowered or "phone failure" in lowered))
        if count >= BRIDGE_TERMINAL_FAILURE_ATTEMPTS and sim_access_failed and \
                backend == "modemmanager":
            self._degraded[hwid] = (
                "ModemManager owns the modem but its AT command path cannot access the SIM; "
                "trying bounded direct-serial recovery while cellular data stays disabled.")
            self.log(f"ModemManager SIM access failed repeatedly for {hwid}; "
                     "falling back to direct serial")
        elif count >= BRIDGE_TERMINAL_FAILURE_ATTEMPTS and sim_access_failed and \
                backend == "direct-serial":
            assignment = (read_json(self.hw_state_path).get("assignments") or {}).get(hwid) or {}
            mm_failed_first = str(self._degraded.get(hwid) or "").startswith(
                "ModemManager owns the modem but its AT command path cannot access the SIM")
            error_code = ("sim_access_failed_both_paths" if mm_failed_first
                          else "sim_access_failed_direct")
            self._bridge_terminal[hwid] = {
                "state": "failed", "error_code": error_code,
                "backend": backend, "attempts": count, "updated_at": time.time(),
                "attempted_paths": (["modemmanager", "direct-serial"]
                                    if mm_failed_first else ["direct-serial"]),
                "usb_generation": str(assignment.get("usb_generation") or ""),
            }
            self._persist_bridge_terminal()
            self._degraded[hwid] = ((
                "SIM access failed through both ModemManager and direct serial; "
                "bounded recovery ended. Re-detect this device after checking the SIM session."
            ) if mm_failed_first else (
                "Direct-serial SIM access failed; bounded recovery ended. "
                "Re-detect this device after checking the SIM session."
            ))
        self.log(f"SIM bridge for {hwid} exited after {uptime:.0f}s "
                 f"(rc={proc.returncode}, attempt {count})"
                 + (f": {reason}" if reason else ""))

    def _bridge_retry_due(self, hwid: str) -> bool:
        if time.time() < self.sim_access_recovery.retry_at(hwid):
            return False
        if hwid in self._bridge_terminal:
            return False
        failure = self._bridge_failures.get(hwid)
        if not failure:
            return True
        delay = min(BRIDGE_RETRY_BASE_SECONDS * (2 ** min(failure["count"] - 1, 6)),
                    BRIDGE_RETRY_CEILING_SECONDS)
        return time.time() - failure["at"] >= delay

    def mm_refusal_logged(self, modem: dict) -> bool:
        """ModemManager has already said it will not create a modem for this hardware.

        Its refusal only ever appears in its own journal, which the previous cycle's claim
        evidence captured. Acting on it immediately spares the affected host the full grace
        period on every boot — three minutes of dead air per start, forever, on a machine
        whose ModemManager can never claim the modem.
        """
        usb_path = str(modem.get("usb_path") or "")
        if not usb_path:
            return False
        for line in self._claim_evidence.get("modemmanager_journal") or []:
            if "couldn't create modem" in line and usb_path in line:
                return True
        return False

    def claim_wait(self, tty: str) -> float:
        """Seconds this tty has been continuously unclaimed by ModemManager.

        The clock starts on the first cycle that finds it unclaimed, so a modem still being
        probed is never mistaken for one ModemManager has refused. It is reset the moment a
        claim succeeds, and a replug retires the entry with the rest of the device state.
        """
        first_seen = self._unclaimed_since.setdefault(tty, time.time())
        return time.time() - first_seen

    def driver_slots(self) -> int:
        """Slots the installed libifdvpcd was compiled for.

        The installer records this beside the driver when it builds one; without that marker
        the packaged build is in place, which upstream compiles for two. Guessing higher
        would recreate the very symptom this exists to avoid, so the fallback is the
        conservative one.
        """
        for parent in (Path(item) for item in VPCD_DRIVER_DIRS):
            for marker in parent.glob("**/.mdd-vpcd-slots-*"):
                try:
                    return max(1, int(marker.name.rsplit("-", 1)[1]))
                except (IndexError, ValueError):
                    continue
        return VPCD_PACKAGED_SLOTS

    def cellular_backend_needed(self, plan: dict, present_ids, hardware: dict) -> bool:
        """Whether ModemManager should be running this cycle.

        Without a modem object ModemManager provides nothing — data, flight mode and
        cellular SMS all need one — but its probes still open the same AT ports the direct
        bridges hold, and the interleaved traffic corrupts SIM channel allocation. Field
        log: a bridge read the response to ModemManager's own +QGPS probe where its +CSIM
        answer should have been, and only allocated channels in the gap between probes.
        So once ModemManager has refused every present modem and no device asks for
        cellular, it is stood down. The moment an operator enables cellular anywhere it is
        brought back, refusals notwithstanding: that request must fail visibly, not be
        silently pre-empted here.
        """
        # An explicit VoWiFi-only configuration outranks everything, including a cellular
        # wish: with the backend disabled by the operator the UI presents cellular as
        # unsupported, so a stale desired flag must not resurrect ModemManager.
        if str(hardware.get("modem_backend") or "auto") == "serial":
            return False
        if plan["cellular_devices"]:
            return True
        # With RF deliberately disabled, ModemManager has no remaining job: data is off and
        # direct serial can continue serving the UICC/VoWiFi path. It is brought back before
        # RF is enabled again, so the transition remains explicit and reversible.
        if present_ids and set(present_ids) <= set(plan.get("flight_mode_devices") or []):
            return False
        if not plan["cellular_backend_required"]:
            return False
        if present_ids and set(present_ids) <= set(self._degraded):
            return False
        return True

    def virtualization(self) -> str:
        """Cached hypervisor/container label; deployments differ mostly in this one word."""
        if self._virtualization is None:
            result = run(["systemd-detect-virt"])
            self._virtualization = (result.stdout or "").strip() or "none"
        return self._virtualization

    def claim_evidence(self, ttys: list[str]) -> dict:
        """Record why ModemManager owns no object for these ttys.

        A bridge that never starts leaves no trace beyond one repeating log line, so the
        support bundle has to carry what an operator would otherwise be asked to run by
        hand. Port lines are kept because they are exactly what the claim check matches
        against; everything else mmcli prints is identity material the bundle must not
        grow.
        """
        listing = run(["mmcli", "-L"])
        objects = re.findall(r"(/org/freedesktop/ModemManager1/Modem/\d+)",
                             listing.stdout or "")
        ports = {}
        for obj in objects:
            detail = run(["mmcli", "-m", obj, "--output-keyvalue"])
            ports[obj] = [line.strip() for line in (detail.stdout or "").splitlines()
                          if re.search(r"\.(?:ports|state)\b", line)]
        evidence = {"observed_at": int(time.time()), "unclaimed_ttys": sorted(ttys),
                    "mmcli_list_returncode": listing.returncode,
                    "modem_objects": objects, "modem_ports": ports}
        if ttys:
            # ModemManager only ever explains a refusal in its own journal — which the
            # control-plane container cannot read, and which the next cycle also uses to
            # skip the remaining grace period once a refusal for this hardware is on
            # record. Captured whenever a tty is unclaimed, because ModemManager may hold
            # objects for other modems while refusing this one.
            journal = run(["journalctl", "-u", "ModemManager.service", "-n", "40",
                           "--no-pager", "-p", "warning"])
            evidence["modemmanager_journal"] = [
                line for line in (journal.stdout or "").splitlines() if line.strip()]
        return evidence

    def publish_host_diagnostics(self, discovered: list[dict], assignments: dict,
                                 mm_active: bool, cellular_required: bool,
                                 vowifi_required: bool) -> None:
        """Publish the host-side view the control plane cannot observe for itself.

        Keep host probing in this privileged service instead of the Web process. Fields are
        drawn from state this cycle already computed; nothing is collected merely to fill
        the file.
        """
        now = int(time.time())

        def bridge_identity_health(hwid: str) -> dict:
            metadata = read_json(self.data / "modems" / f"{hwid}.json")
            imei = re.sub(r"\D", "", str(metadata.get("imei") or ""))
            iccid = re.sub(r"\D", "", str(metadata.get("iccid") or ""))
            def nonnegative_int(value) -> int:
                try:
                    return max(0, int(value or 0))
                except (TypeError, ValueError, OverflowError):
                    return 0

            updated_at = nonnegative_int(metadata.get("updated_at"))
            requested = nonnegative_int(metadata.get("channel_requested"))
            allocated = nonnegative_int(metadata.get("channel_allocated"))
            return {
                "metadata_age_seconds": max(0, now - updated_at) if updated_at else None,
                "imei_valid": len(imei) == 15,
                "iccid_valid": iccid.startswith("89") and 19 <= len(iccid) <= 22,
                # Every requested slot is served, on its own channel or a shared one.
                "channels_ready": (metadata.get("channel_status") == "ready" and requested > 0
                                   and allocated > 0 and nonnegative_int(
                                       metadata.get("slots_served", allocated)) == requested),
            }

        atomic_json(self.host_diagnostics_path, {
            "version": 1,
            "updated_at": now,
            "virtualization": self.virtualization(),
            "modem_backend": "serial" if self._serial_mode else "auto",
            "modemmanager": {
                # The claim check depends on this unit being reported active; a mismatch
                # against mmcli working by hand is itself the diagnosis.
                "unit_active": mm_active,
                "required": cellular_required,
                "applied": self.applied_cellular_backend,
                "unclaimed": self._claim_evidence,
                "claim_grace_seconds": MM_CLAIM_GRACE_SECONDS,
                # Modems whose bridge gave up on ModemManager and drives the tty itself.
                "degraded_to_direct_serial": dict(self._degraded),
                "bridge_failures": dict(self._bridge_failures),
                "sim_access_recovery": self.sim_access_recovery.snapshot(),
            },
            "discovered_modems": discovered,
            "assignments": assignments,
            "bridges": {hwid: {"pid": proc.pid, "running": proc.poll() is None,
                               "command": self._bridge_commands.get(hwid) or [],
                               "log_tail": self._bridge_log_tail(hwid),
                               **bridge_identity_health(hwid)}
                        for hwid, proc in self.bridges.items()},
            # Which of the assigned VPCD ports pcscd is actually listening on, read from
            # /proc/net/tcp — a probe connection could hijack a reader slot, a file cannot.
            "vpcd_ports_listening": self.vpcd_port_status(assignments),
            "reader_definitions": self.reader_definitions_listing(),
            "country_egress_required": vowifi_required,
            "reader_config": {"path": str(self.reader_config_path),
                              "stanzas": self.last_reader_config.count("FRIENDLYNAME")},
            "recent_log": list(self._log_ring),
        })

    @staticmethod
    def modemmanager_modem_for_tty(tty: str, *, timeout=None) -> str:
        """Return the modem owning this exact tty within one bounded query window."""
        if not tty:
            return ""
        deadline = time.monotonic() + (
            MODEMMANAGER_QUERY_TIMEOUT_SECONDS if timeout is None else timeout)

        def query(args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            return run(args, timeout=remaining)

        try:
            listing = query(["mmcli", "-L"])
            if listing.returncode:
                return ""
            objects = re.findall(r"(/org/freedesktop/ModemManager1/Modem/\d+)", listing.stdout)
            basename = Path(tty).name
            for obj in objects:
                detail = query(["mmcli", "-m", obj, "--output-keyvalue"])
                if detail.returncode == 0 and re.search(
                        rf"(?<![A-Za-z0-9_.-]){re.escape(basename)}(?![A-Za-z0-9_.-])",
                        detail.stdout):
                    return obj
        except (OSError, subprocess.SubprocessError):
            if timeout is not None:
                raise
            # Discovery/status is observational: one stalled MM query must not tear down
            # the supervisor and every other modem bridge. Recovery asks for strict errors.
        return ""

    @staticmethod
    def _kv(text: str, key: str) -> str:
        match = re.search(rf"^{re.escape(key)}\s*:\s*(.*?)\s*$", text or "", re.MULTILINE)
        return match.group(1).strip() if match else ""

    @staticmethod
    def normalize_iccid(value: str) -> str:
        """Return a usable SIM ICCID from a ModemManager property, or "".

        mmcli renders a property it could not read as the literal placeholder "--"
        (observed when a module rejects the EF_ICCID read). That is "unknown", not an
        identity: passed through, it reaches the control plane as a truthy ICCID that
        matches no line, so the SIM never falls through to the PC/SC bridge that can
        still read it. Validated like the bridge's own decoder: 18-20 digits from 89.
        """
        text = str(value or "").strip()
        if not text or text.casefold() in {"--", "unknown", "none", "n/a"}:
            return ""
        digits = re.sub(r"\D", "", text)
        return digits if digits.startswith("89") and 18 <= len(digits) <= 20 else ""

    @staticmethod
    def normalize_msisdn(value: str, home_mcc: str = "", number_type: int | None = None) -> str:
        """Return a conservative E.164-like number from ModemManager OwnNumbers.

        Modems commonly add spaces, dashes or parentheses.  Reject placeholders and
        anything containing other characters so a driver status string can never be
        persisted as a line number.
        """
        text = str(value or "").strip()
        if not text or text in {"--", "unknown", "none"}:
            return ""
        if not re.fullmatch(r"\+?[0-9 ()-]+", text):
            return ""
        number = ("+" if text.startswith("+") else "") + re.sub(r"\D", "", text)
        digits = number.lstrip("+")
        if not 5 <= len(digits) <= 20:
            return ""
        if number_type == 145 and re.fullmatch(r"[1-9][0-9]{4,14}", digits):
            return "+" + digits
        prefix = MCC_CALLING_PREFIXES.get(str(home_mcc or "").strip())
        if (not number.startswith("+") and prefix and digits.startswith(prefix)
                and 10 <= len(digits) <= 15):
            number = "+" + digits
        return number

    def modem_number(self, obj: str, iccid: str, raw: str, home_mcc: str) -> str:
        number = self.normalize_msisdn(raw, home_mcc)
        if not number or number.startswith("+") or not iccid:
            return number
        # Read CNUM only for an ambiguous bare number, once per SIM/MM generation.
        # Type 145 proves international format even if number region differs from MCC.
        cache = getattr(self, "_modem_number_cache", None)
        if cache is None:
            self._modem_number_cache = cache = {}
        key = (obj, iccid, number)
        cached = cache.get(key)
        if cached and time.monotonic() < cached[0]:
            return self.normalize_msisdn(raw, home_mcc, cached[1])
        result = run(["timeout", "8s", "mmcli", "--timeout=5", "-m", obj, "--command=AT+CNUM"])
        types = set()
        if result.returncode == 0:
            for reported, kind in re.findall(
                    r'\+CNUM:\s*(?:"[^"\r\n]*")?\s*,\s*"([+0-9 ()-]+)"\s*,\s*([0-9]+)',
                    result.stdout or ""):
                if re.sub(r"\D", "", reported) == re.sub(r"\D", "", number):
                    types.add(int(kind))
        number_type = next(iter(types)) if len(types) == 1 else None
        if len(cache) >= 64:
            cache.clear()
        cache[key] = (time.monotonic() + (3600 if number_type is not None else 60), number_type)
        return self.normalize_msisdn(raw, home_mcc, number_type)

    @staticmethod
    def cellular_profile_name(device_id: str) -> str:
        digest = hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:12]
        return f"mdd-cell-{digest}"

    def _scan_network_reject_journal(self) -> None:
        """Consume only ModemManager's closed network-reject fields for this invocation."""
        if self.dry_run:
            return
        now = time.time()
        if now - self._network_reject_scan_at < .75:
            return
        self._network_reject_scan_at = now
        invocation_result = run([
            "systemctl", "show", "ModemManager.service", "-p", "InvocationID", "--value"])
        invocation = ((invocation_result.stdout or "").strip().lower()
                      if not invocation_result.returncode else "")
        if not re.fullmatch(r"[0-9a-f]{32}", invocation):
            return
        if invocation != self._network_reject_invocation:
            self._network_reject_invocation = invocation
            self._network_reject_cursor_us = max(0, int((now - 30) * 1_000_000))
            self._network_reject_events.clear()
            self._network_rejections.clear()
        since = max(0, self._network_reject_cursor_us - 1_000_000) / 1_000_000
        result = run([
            "journalctl", "-u", "ModemManager.service", "--no-pager", "-o", "json",
            f"--since=@{since:.6f}", "-n", "400",
            f"_SYSTEMD_INVOCATION_ID={invocation}",
        ])
        if result.returncode:
            return
        pending: dict[str, dict] = {}
        changed = False
        for raw in (result.stdout or "").splitlines():
            try:
                record = json.loads(raw)
                timestamp_us = int(record.get("__REALTIME_TIMESTAMP") or 0)
                message = str(record.get("MESSAGE") or "")
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            self._network_reject_cursor_us = max(self._network_reject_cursor_us, timestamp_us)
            match = re.search(r"\[modem([0-9]+)\]\s+(.*)$", message)
            if not match:
                continue
            modem_index, body = match.group(1), match.group(2).strip().lower()
            if body == "network reject indication received":
                pending[modem_index] = {
                    "observed_at": timestamp_us / 1_000_000,
                    "invocation_id": invocation,
                }
                self._network_reject_events[modem_index] = pending[modem_index]
                changed = True
                continue
            event = pending.get(modem_index) or self._network_reject_events.get(modem_index)
            if not event:
                continue
            for prefix, key in (("service domain:", "service_domain"),
                                ("radio interface:", "rat"),
                                ("reject cause:", "cause"),
                                ("mcc:", "mcc"), ("mnc:", "mnc")):
                if body.startswith(prefix):
                    value = body[len(prefix):].strip()
                    if key in {"mcc", "mnc"}:
                        value = value if value.isdigit() and len(value) <= 3 else ""
                    else:
                        value = value if re.fullmatch(r"[a-z0-9_-]{1,64}", value) else ""
                    if value:
                        event[key] = value
                        changed = True
                    break
        if changed:
            self._persist_network_rejections()

    def _network_rejection_for(
        self, modem: dict, obj: str, sim_iccid: str, registration: str,
    ) -> dict:
        now = time.time()
        self._scan_network_reject_journal()
        device_id = str(modem.get("id") or "")
        generation = str(modem.get("usb_generation") or "")
        if registration in {"home", "roaming", "registered"}:
            if self._network_rejections.pop(device_id, None) is not None:
                self._persist_network_rejections()
            return {}
        match = re.search(r"/Modem/([0-9]+)$", obj)
        event = self._network_reject_events.get(match.group(1)) if match else None
        current = self._network_rejections.get(device_id) or {}
        if (event and sim_iccid
                and 0 <= now - float(event.get("observed_at") or 0)
                <= NETWORK_REJECT_BIND_SECONDS
                and float(event.get("observed_at") or 0) > float(
                    current.get("observed_at") or 0)):
            cause = str(event.get("cause") or "unknown")
            code = {"ps-services-not-allowed": 7}.get(cause)
            mcc, mnc = str(event.get("mcc") or ""), str(event.get("mnc") or "")
            current = {
                "observed_at": float(event.get("observed_at") or 0),
                "invocation_id": self._network_reject_invocation,
                "usb_generation": generation,
                "sim_iccid_sha256": hashlib.sha256(sim_iccid.encode()).hexdigest(),
                "service_domain": str(event.get("service_domain") or "unknown"),
                "rat": str(event.get("rat") or "unknown"),
                "cause": cause,
                "cause_code": code,
                "operator_id": (mcc + mnc) if mcc and mnc else "",
            }
            self._network_rejections[device_id] = current
            self._persist_network_rejections()
        valid = bool(
            current and sim_iccid
            and current.get("invocation_id") == self._network_reject_invocation
            and current.get("usb_generation") == generation
            and current.get("sim_iccid_sha256")
            == hashlib.sha256(sim_iccid.encode()).hexdigest()
            and now - float(current.get("observed_at") or 0)
            <= NETWORK_REJECT_MAX_AGE_SECONDS
        )
        if not valid:
            if self._network_rejections.pop(device_id, None) is not None:
                self._persist_network_rejections()
            return {}
        return {key: current[key] for key in (
            "observed_at", "service_domain", "rat", "cause", "cause_code", "operator_id")
            if key in current}

    def modem_snapshot(self, modem: dict) -> dict:
        try:
            return self._modem_snapshot(modem)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"available": False, "registration": "unknown", "data_active": False,
                    "sim_present": False, "sim_iccid": "", "msisdn": "",
                    "observed_at": time.time(),
                    "query_error_code": ("modemmanager_timeout"
                        if isinstance(exc, subprocess.TimeoutExpired)
                        else "modemmanager_unavailable")}

    def _modem_snapshot(self, modem: dict) -> dict:
        obj = self.modemmanager_modem_for_tty(
            modem.get("tty") or "", timeout=MODEMMANAGER_QUERY_TIMEOUT_SECONDS)
        if not obj:
            return {"available": False, "registration": "unknown", "data_active": False,
                    "sim_present": False, "sim_iccid": "", "msisdn": "",
                    "observed_at": time.time()}
        detail = run(["mmcli", "-m", obj, "--output-keyvalue"], timeout=MODEMMANAGER_QUERY_TIMEOUT_SECONDS)
        if detail.returncode:
            return {"available": False, "registration": "unknown", "data_active": False,
                    "sim_present": False, "sim_iccid": "", "msisdn": "",
                    "observed_at": time.time()}
        text = detail.stdout or ""
        power = self._kv(text, "modem.generic.power-state").lower()
        state = self._kv(text, "modem.generic.state").lower()
        failed_reason = (self._kv(text, "modem.generic.state-failed-reason").lower()
                         if state == "failed" else "")
        if failed_reason in {"--", "none"}:
            failed_reason = "unknown"
        primary = self._kv(text, "modem.generic.primary-port")
        ports = re.findall(r"modem\.generic\.ports\.value\[\d+\]\s*:\s*([^ ]+) \(([^)]+)\)", text)
        network_port = next((name for name, kind in ports if kind == "net"), "")
        registration = self._kv(text, "modem.3gpp.registration-state").lower() or "unknown"
        if registration in {"--", "none", "n/a"}:
            registration = "unknown"
        signal = self._kv(text, "modem.generic.signal-quality.value")
        own_numbers = re.findall(
            r"^modem\.generic\.own-numbers\.value\[\d+\]\s*:\s*(.*?)\s*$",
            text, re.MULTILINE)
        sim_iccid = ""
        sim_mcc = ""
        sim_imsi = ""
        sim_object = self._kv(text, "modem.generic.sim")
        sim_present = bool(sim_object and sim_object not in {"--", "/"})
        if failed_reason == "sim-missing":
            sim_present = False
        if sim_present:
            sim_detail = run(["mmcli", "-i", sim_object, "--output-keyvalue"], timeout=MODEMMANAGER_QUERY_TIMEOUT_SECONDS)
            if sim_detail.returncode == 0:
                sim_iccid = self.normalize_iccid(
                    self._kv(sim_detail.stdout or "", "sim.properties.iccid"))
                sim_imsi = re.sub(
                    r"\D", "", self._kv(sim_detail.stdout or "", "sim.properties.imsi"))
                sim_mcc = sim_imsi[:3] if len(sim_imsi) >= 5 else ""
        if not sim_present:
            registration = "unknown"
        msisdn = (next((number for raw in own_numbers
                        if (number := self.modem_number(obj, sim_iccid, raw, sim_mcc))), "")
                  if sim_present else "")
        # Many USB modems keep their hardware power-state at "on" after
        # ModemManager --disable.  The generic state is the authoritative RF state.
        radio_enabled = power == "on" and state not in {
            "disabled", "disabling", "failed", "unknown"}
        operator = self._kv(text, "modem.3gpp.operator-name")
        if operator.casefold() in {"--", "unknown", "none", "n/a"}:
            operator = ""
        operator_code = re.sub(
            r"\D", "", self._kv(text, "modem.3gpp.operator-code"))
        if len(operator_code) not in {5, 6}:
            operator_code = ""
        if not sim_present:
            operator = ""
            operator_code = ""
        access_technologies = re.findall(
            r"^modem\.generic\.access-technologies\.value\[\d+\]\s*:\s*(.*?)\s*$",
            text, re.MULTILINE)
        access_technology = "/".join(
            value.strip().lower() for value in access_technologies
            if value.strip().lower() not in {"", "--", "unknown", "none", "n/a"})
        packet_service = self._kv(text, "modem.3gpp.packet-service-state").lower()
        if packet_service in {"--", "unknown", "none", "n/a"}:
            packet_service = ""
        if not sim_present:
            access_technology = ""
            packet_service = ""
        snapshot = {
            "available": True, "mm_object": obj, "powered": power == "on",
            "radio_enabled": radio_enabled,
            "state": state, "failed_reason": failed_reason,
            "registration": registration, "operator": operator,
            "operator_code": operator_code,
            "access_technology": access_technology,
            "packet_service": packet_service,
            "signal": int(signal) if signal.isdigit() else None,
            "primary_port": primary, "network_interface": network_port,
            "data_active": state == "connected", "apn": "", "ip": "",
            "rx_bytes": 0, "tx_bytes": 0,
            "profile": self.cellular_profile_name(modem["id"]),
            # These fields are sensitive and are redacted from support bundles by key.
            # The control plane uses the ICCID pair as a fail-closed match before it
            # copies OwnNumbers into a line configuration.
            "msisdn": msisdn, "sim_iccid": sim_iccid,
            "sim_present": sim_present,
            "subscription_available": 5 <= len(sim_imsi) <= 15,
        }
        bearer_paths = re.findall(r"modem\.generic\.bearers\.value\[\d+\]\s*:\s*(\S+)", text)
        for bearer in bearer_paths:
            info = run(["mmcli", "-b", bearer, "--output-keyvalue"], timeout=MODEMMANAGER_QUERY_TIMEOUT_SECONDS)
            if info.returncode:
                continue
            body = info.stdout or ""
            # ModemManager keeps the last carrier APN on disconnected bearers.  Preserve it so
            # a freshly-created NetworkManager profile can reconnect without carrier-specific
            # hard-coding (auto-config is not implemented by every modem/operator combination).
            bearer_apn = self._kv(body, "bearer.properties.apn")
            if bearer_apn and not snapshot["apn"]:
                snapshot["apn"] = bearer_apn
            if self._kv(body, "bearer.status.connected").lower() == "yes":
                snapshot["data_active"] = True
                snapshot["apn"] = bearer_apn
                snapshot["ip"] = (self._kv(body, "bearer.ipv4-config.address") or
                                  self._kv(body, "bearer.ipv6-config.address"))
                rx = self._kv(body, "bearer.stats.rx-bytes")
                tx = self._kv(body, "bearer.stats.tx-bytes")
                snapshot["rx_bytes"] = int(rx) if rx.isdigit() else 0
                snapshot["tx_bytes"] = int(tx) if tx.isdigit() else 0
                break
        rejection = self._network_rejection_for(
            modem, obj, sim_iccid, registration) if sim_present else {}
        if rejection:
            snapshot["network_reject"] = rejection
        # This belongs to the actual ModemManager sample, not a later publication that may
        # simply repeat cached state during a backend transition.
        snapshot["observed_at"] = time.time()
        return snapshot

    @staticmethod
    def _active_gsm_profiles() -> list[tuple[str, str]]:
        result = run(["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"])
        profiles = []
        if result.returncode == 0:
            for line in (result.stdout or "").splitlines():
                parts = line.rsplit(":", 2)
                if len(parts) == 3 and parts[1] == "gsm":
                    profiles.append((parts[0].replace(r"\:", ":"), parts[2]))
        return profiles

    @staticmethod
    def modem_profile_policy() -> list[str]:
        """nmcli properties that keep a modem's data profile from becoming the host uplink.

        Two separate things went wrong without them. The profile was created with autoconnect
        on, so NetworkManager dialled it after a reboot however the operator had set this
        modem's cellular-data switch -- the switch was silently not durable. And nothing
        stopped the resulting connection from carrying the default route, which would send the
        VoWiFi tunnel that authenticates this very SIM out through that SIM's own carrier.

        Autoconnect stays off unconditionally: the orchestrator owns the desired state and
        brings the profile up itself, so NetworkManager acting on its own can only contradict
        the operator. The default-route guard is what MDD_MODEM_ALLOW_DEFAULT_ROUTE releases,
        for a deployment whose only uplink really is the modem.
        """
        policy = ["connection.autoconnect", "no"]
        if not MODEM_MAY_PROVIDE_DEFAULT_ROUTE:
            # never-default is preventive where deleting the route afterwards is corrective:
            # the route is never installed, so there is no window in which it is live and no
            # repeated deletion of something already gone. It also reverses with one nmcli
            # call, which matters on a box reached over the network it is about to reconfigure.
            policy += ["ipv4.never-default", "yes", "ipv6.never-default", "yes"]
        return policy

    def _police_modem_profile(self, profile: str) -> bool:
        """Apply the managed profile policy once, retrying any failed write later."""
        profile = str(profile or "")
        if not profile:
            return False
        if profile in self.modem_profile_policed:
            return True
        present = run(["nmcli", "connection", "show", profile])
        if present.returncode:
            return False
        outcome = run(["nmcli", "connection", "modify", profile,
                       *self.modem_profile_policy()])
        if outcome.returncode:
            self.log(f"could not secure cellular profile {profile}: "
                     f"{(outcome.stderr or outcome.stdout).strip()}")
            return False
        self.modem_profile_policed.add(profile)
        return True

    def ensure_modem_data(self, modem: dict, snapshot: dict) -> None:
        """Give each modem its own NetworkManager GSM profile and bearer."""
        if not snapshot.get("powered"):
            return
        device_id = modem["id"]
        profile = self.cellular_profile_name(device_id)
        if snapshot.get("data_active"):
            # An already-connected legacy profile is the urgent case: without correcting it
            # here, its default route remains live indefinitely because no redial path runs.
            self._police_modem_profile(profile)
            return
        registration = snapshot.get("registration")
        if registration not in {"home", "roaming", "registered"}:
            return
        device_id = modem["id"]
        # `None` means "never attempted"; a 0 default would compare against a monotonic clock
        # that starts near zero at boot and hold back the first dial for 45 seconds of uptime.
        last_attempt = self.data_attempt_at.get(device_id)
        if last_attempt is not None and time.monotonic() - last_attempt < 45:
            return
        self.data_attempt_at[device_id] = time.monotonic()
        primary = snapshot.get("primary_port") or snapshot.get("network_interface")
        if not primary:
            return
        active = self._active_gsm_profiles()
        if any(device == primary for _name, device in active):
            return
        apn = str(snapshot.get("apn") or "").strip()
        exists = run(["nmcli", "connection", "show", profile]).returncode == 0
        if not exists:
            command = ["nmcli", "connection", "add", "type", "gsm", "ifname", primary,
                       "con-name", profile, "connection.autoconnect-retries", "0",
                       *self.modem_profile_policy()]
            if apn:
                command.extend(["gsm.apn", apn, "gsm.auto-config", "no"])
            else:
                command.extend(["gsm.auto-config", "yes"])
            result = run(command)
            if result.returncode:
                self.log(f"could not create cellular profile for {device_id}: "
                         f"{(result.stderr or result.stdout).strip()}")
                return
            self.modem_profile_policed.add(profile)
        else:
            # Re-stamped on every pass, not only at creation: profiles written by an older
            # version carry autoconnect=yes and no default-route guard, and they outlive the
            # upgrade. This is the only place that corrects them while data is wanted.
            command = ["nmcli", "connection", "modify", profile, *self.modem_profile_policy()]
            if apn:
                # A profile may have been created before the retained bearer APN became visible.
                command.extend(["gsm.apn", apn, "gsm.auto-config", "no"])
            result = run(command)
            if result.returncode:
                self.log(f"could not update cellular profile for {device_id}: "
                         f"{(result.stderr or result.stdout).strip()}")
                return
            self.modem_profile_policed.add(profile)
        result = run(["nmcli", "connection", "up", profile])
        if result.returncode:
            self.log(f"could not activate cellular profile for {device_id}: "
                     f"{(result.stderr or result.stdout).strip()}")

    def disconnect_modem_data(self, modem_or_snapshot: dict,
                              snapshot: dict | None = None) -> None:
        """Take this modem's data profile down and keep it down.

        The profile is addressed by name rather than only by the port it is attached to. A
        modem in a failed or SIM-less ModemManager state reports no primary port, so matching
        on the port alone found nothing to do in exactly the state where an autoconnecting
        profile is most likely to be dialling on its own.
        """
        modem = modem_or_snapshot if snapshot is not None else {}
        snapshot = snapshot if snapshot is not None else modem_or_snapshot
        profile = str(snapshot.get("profile") or "")
        if not profile and modem.get("id"):
            # Compatibility for an in-flight snapshot made before the profile field was
            # published. Addressing by managed name remains safe even when no port exists.
            profile = self.cellular_profile_name(modem["id"])
        if profile and profile not in self.modem_profile_policed:
            # Cellular data is off for this modem, so the profile must not come back by
            # itself -- neither now nor after the next reboot. Once is enough: nothing else
            # rewrites these properties behind us.
            self._police_modem_profile(profile)
        active = self._active_gsm_profiles()
        primary = snapshot.get("primary_port") or snapshot.get("network_interface")
        for name, device in active:
            if name == profile or (primary and device == primary):
                run(["nmcli", "connection", "down", name])

    def police_orphaned_modem_profiles(self) -> None:
        """Apply the profile policy to modem profiles nothing else is watching.

        Every ensure/disconnect call sits behind ``through_modemmanager``, which is false
        whenever no device wants cellular data. So the state an operator reaches by simply
        turning cellular data off -- ModemManager stood down, the GSM profile left behind --
        is the one state in which nothing corrects that profile, and a profile written by an
        earlier version says "autoconnect: forever" in it. That is the most dangerous place
        to leave it: the operator has said no, nothing is supervising, and NetworkManager
        still dials on its own the moment the modem enumerates.

        Swept once per stand-down rather than per cycle; profiles are only ever created by
        ensure_modem_data, which polices them as it goes.
        """
        if self.modem_profiles_swept:
            return
        self.modem_profiles_swept = True
        result = run(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"])
        if result.returncode:
            self.modem_profiles_swept = False
            return
        for line in (result.stdout or "").splitlines():
            name, _, kind = line.rpartition(":")
            name = name.replace(r"\:", ":")
            if kind != "gsm" or not name.startswith("mdd-cell-"):
                continue
            if name in self.modem_profile_policed:
                continue
            outcome = run(["nmcli", "connection", "modify", name,
                           *self.modem_profile_policy()])
            if outcome.returncode:
                self.log(f"could not secure leftover cellular profile {name}: "
                         f"{(outcome.stderr or outcome.stdout).strip()}")
                continue
            self.modem_profile_policed.add(name)
            self.log(f"secured leftover cellular profile {name} "
                     "(no autoconnect, never the default route)")

    def apply_cellular_backend(self, enabled: bool, *, reset_modems: bool = True):
        """Apply the shared cellular backend required by one or more physical modems.

        ModemManager cannot be toggled per modem. Starting/stopping it is therefore deliberately
        based on the aggregate request, while bridge creation remains per-device.

        ``reset_modems=False`` is for standing ModemManager down after it refused every
        modem: it never held their QMI/UIM ownership, so there is nothing to reset — and
        resetting would re-enumerate USB and retire the refusal verdicts that justified
        the stand-down, restarting the cycle.
        """
        if self.dry_run:
            self.applied_cellular_backend = enabled
            return
        self.retire_obsolete_services()
        if enabled:
            self.stop_bridges()
            # ModemManager may have been installed after this already-enumerated USB modem.
            # Re-run its udev candidate rules or every EC25 port is ignored until the next
            # physical replug/reboot.
            run(["udevadm", "control", "--reload-rules"])
            for subsystem in ("tty", "usbmisc", "net"):
                run(["udevadm", "trigger", "--action=add",
                     f"--subsystem-match={subsystem}"])
            run(["udevadm", "settle"])
            # Re-enable in case a spell of serial mode disabled the unit; otherwise the
            # backend would not survive the next boot.
            run(["systemctl", "enable", "ModemManager.service"])
            result = run(["systemctl", "start", "ModemManager.service"])
            if result.returncode:
                raise RuntimeError("could not start ModemManager: " +
                                   (result.stderr or result.stdout).strip())
            # Ask ModemManager to enumerate immediately; the recovery unit remains an explicit
            # fallback because it intentionally waits 60 seconds and is unsuitable inline.
            run(["mmcli", "--scan-modems"])
            self.applied_cellular_backend = True
            return

        # Stop an MM-backed bridge before taking ModemManager down; it cannot be reused as a
        # direct-serial bridge after the modem reset.
        modemmanager_was_active = self.service_active("ModemManager.service")
        if modemmanager_was_active:
            self.stop_bridges()
        run(["systemctl", "stop", "ModemManager.service"])
        if not reset_modems:
            pass  # refusal stand-down: leave the unit enabled; a replug retries ModemManager
        else:
            # Configured serial mode: keep ModemManager from starting at boot, or every boot
            # would start it, stop it and reset the modems before the bridges could run.
            run(["systemctl", "disable", "ModemManager.service"])
        run(["pkill", "-x", "qmi-proxy"])
        time.sleep(1)
        if modemmanager_was_active and reset_modems:
            self.settle_modems_after_cellular()

        self.applied_cellular_backend = False

    def retire_obsolete_services(self):
        """Keep removed stack units out of modem ownership; no code path starts them."""
        if self.obsolete_services_retired or self.dry_run:
            return
        for unit in ("singbox-node-sync.timer", "singbox-node-sync.service",
                     "vohive.service", "vohive-webhook-adapter.service",
                     "singbox-vowifi.service"):
            # Missing units and already-disabled units are harmless. --now prevents a formerly
            # enabled unit from racing for the modem during any later host reboot.
            run(["systemctl", "disable", "--now", unit])
        self.obsolete_services_retired = True

    @staticmethod
    def normalize_capabilities(value: dict | None, *, flight_mode_default=False) -> dict:
        value = value or {}
        return {"cellular_enabled": bool(value.get("cellular_enabled", False)),
                "vowifi_enabled": bool(value.get("vowifi_enabled", True)),
                "flight_mode": bool(value.get("flight_mode", flight_mode_default))}

    @staticmethod
    def device_capability_plan(value: dict | None) -> dict:
        """Resolve one modem's three desired switches into effective hardware actions."""
        wanted = Orchestrator.normalize_capabilities(value)
        flight_mode = wanted["flight_mode"]
        return {
            "flight_mode": flight_mode,
            "radio_enabled": not flight_mode,
            "cellular_data_requested": wanted["cellular_enabled"],
            # Flight mode always wins over a still-saved 4G preference.  Keeping the
            # preference lets data reconnect when flight mode is later disabled.
            "cellular_data_enabled": wanted["cellular_enabled"] and not flight_mode,
            # The VoWiFi switch governs the line engine only. The card bridge follows the
            # hardware, because provisioning a line requires reading the card first.
            "vowifi_line_enabled": wanted["vowifi_enabled"],
        }

    @staticmethod
    def capability_plan(desired_devices: dict) -> dict:
        """Pure aggregate plan built from each modem's effective hardware actions."""
        cellular = sorted(device_id for device_id, state in desired_devices.items()
                          if state.get("cellular_enabled"))
        vowifi = sorted(device_id for device_id, state in desired_devices.items()
                        if state.get("vowifi_enabled"))
        effective = {device_id: Orchestrator.device_capability_plan(state)
                     for device_id, state in desired_devices.items()}
        return {"cellular_devices": cellular, "vowifi_devices": vowifi,
                "effective_cellular_devices": sorted(
                    device_id for device_id, plan in effective.items()
                    if plan["cellular_data_enabled"]),
                "flight_mode_devices": sorted(
                    device_id for device_id, plan in effective.items()
                    if plan["flight_mode"]),
                "radio_enabled_devices": sorted(
                    device_id for device_id, plan in effective.items()
                    if plan["radio_enabled"]),
                # Keep ModemManager active while a physical modem is present.  The 4G switch
                # controls only its data bearer; flight mode separately controls RF power.
                "cellular_backend_required": bool(desired_devices),
                "country_egress_required": bool(vowifi),
                "vowifi_through_modemmanager": bool(desired_devices)}

    @staticmethod
    def country_egress_required(desired: dict, modem_plan: dict) -> bool:
        """Keep egress active for native-reader lines even with no USB modem present."""
        if modem_plan.get("country_egress_required"):
            return True
        return any(bool(line.get("enabled", True))
                   for line in (desired.get("lines") or []) if isinstance(line, dict))

    def active_exit_tests(self, now: float | None = None) -> set[str]:
        """Return valid, unexpired country-scoped test requests.

        These files are written by the control plane only when an operator presses Test UDP.
        They are bounded by both their declared expiry and a hard maximum age, so a crashed
        request can never turn an otherwise idle proxy into a permanent background service.
        """
        now = time.time() if now is None else float(now)
        active = set()
        for path in self.exit_test_request_dir.glob("*.json"):
            country = path.stem.lower()
            request = read_json(path)
            try:
                requested_at = float(request.get("requested_at") or 0)
                expires_at = float(request.get("expires_at") or 0)
            except (TypeError, ValueError):
                requested_at = expires_at = 0
            valid = (bool(re.fullmatch(r"[a-z]{2}", country))
                     and str(request.get("country") or "").lower() == country
                     and bool(request.get("token"))
                     and requested_at <= now + 5
                     and now < expires_at
                     and now - requested_at <= EXIT_TEST_MAX_AGE_SECONDS)
            if valid:
                active.add(country)
            elif not self.dry_run:
                try:
                    path.unlink()
                except OSError:
                    pass
        return active

    @staticmethod
    def proxy_reconcile_desired(desired: dict, line_required: bool,
                                test_countries: set[str]) -> dict:
        """Scope an idle-host test to its requested countries, or disable proxy runtime."""
        if line_required:
            return desired
        scoped = dict(desired)
        proxy = dict(desired.get("proxy") or {})
        if test_countries:
            exits = proxy.get("exits") or {}
            proxy["exits"] = {country: value for country, value in exits.items()
                              if str(country).lower() in test_countries}
        else:
            proxy = {"enabled": False}
        scoped["proxy"] = proxy
        return scoped

    def desired_devices(self, discovered: list[dict]) -> tuple[dict, bool]:
        """Load per-device state and snapshot defaults on first discovery."""
        document = read_json(self.device_desired_path)
        changed = False
        if not document:
            document = {"version": DEVICE_STATE_VERSION,
                        "defaults": dict(DEFAULT_DEVICE_CAPABILITIES), "devices": {}}
            changed = True
        try:
            legacy = int(document.get("version") or 0) < DEVICE_STATE_VERSION
        except (TypeError, ValueError):
            legacy = True
        raw_defaults = dict(document.get("defaults") or {})
        if legacy:
            # v2 always wrote flight_mode=false before this policy was exposed. Promote
            # only the global default; normalized saved device choices remain untouched.
            raw_defaults["flight_mode"] = True
            changed = True
        defaults = self.normalize_capabilities(raw_defaults, flight_mode_default=True)
        configured = document.get("devices") or {}
        devices = {str(device_id): self.normalize_capabilities(state)
                   for device_id, state in configured.items() if str(device_id)}
        for modem in discovered:
            if modem["id"] not in devices:
                devices[modem["id"]] = defaults.copy()
                changed = True
        if changed:
            # Persist the first-seen decision. Later edits to the global defaults must not
            # rewrite hardware that the gateway already knows.
            atomic_json(self.device_desired_path, {
                "version": DEVICE_STATE_VERSION, "defaults": defaults, "devices": devices,
                "updated_at": int(time.time()),
            })
        return devices, changed

    @staticmethod
    def _serial_at(port: str, command: str, timeout: float = 3.0) -> str:
        """Run one bounded AT exchange without tcdrain/flush on mixed USB tty firmware."""
        if serial is None:
            raise RuntimeError("pyserial is required for direct modem radio control")
        modem = serial.Serial(port, 115200, timeout=.2, write_timeout=2, exclusive=True)
        try:
            modem.reset_input_buffer()
            modem.write((command + "\r").encode("ascii"))
            data = bytearray()
            deadline = time.monotonic() + max(.5, float(timeout))
            while time.monotonic() < deadline:
                chunk = modem.read(1024)
                if chunk:
                    data.extend(chunk)
                    lines = bytes(data).replace(b"\r", b"\n").splitlines()
                    if any(line.strip() == b"OK" for line in lines):
                        return bytes(data).decode("ascii", "replace")
                    if any(line.strip() == b"ERROR"
                           or line.strip().startswith(b"+CME ERROR:") for line in lines):
                        raise RuntimeError("modem rejected the radio command")
            raise TimeoutError("modem radio command timed out")
        finally:
            modem.close()

    @classmethod
    def _set_direct_radio(cls, modem: dict, enabled: bool) -> bool:
        usb_path = str(modem.get("usb_path") or "")
        expected_generation = str(modem.get("usb_generation") or "")

        def generation_matches() -> bool:
            if not usb_path or not expected_generation:
                return True
            node = Path("/sys/bus/usb/devices") / usb_path
            return node.exists() and cls._usb_generation(node) == expected_generation

        if not generation_matches():
            raise RuntimeError("USB modem generation changed before radio control")
        wanted = 1 if enabled else 4
        cls._serial_at(str(modem["tty"]), f"AT+CFUN={wanted}")
        reply = cls._serial_at(str(modem["tty"]), "AT+CFUN?")
        match = re.search(r"\+CFUN:\s*([0-9]+)", reply)
        if not match or int(match.group(1)) != wanted:
            raise RuntimeError("modem radio state was not confirmed")
        if not generation_matches():
            raise RuntimeError("USB modem generation changed during radio control")
        return True

    def apply_device_radios(self, discovered: list[dict], desired_devices: dict,
                            through_modemmanager: bool,
                            blocked_devices: set[str] | None = None):
        """Apply independent RF (flight mode) and cellular-data intent per modem."""
        # Configured serial mode is VoWiFi-only: the UI publishes both cellular data and
        # flight mode as unsupported, and the direct SIM bridge must be the sole owner of
        # the AT port.  Opening the port here just to send AT+CFUN=1 is therefore both
        # contradictory and harmful.  In particular, QEMU USB passthrough may reject the
        # pyserial DTR/RTS control transfer with EPROTO; the subsequent bridge then inherits
        # an unresponsive port and times out on ATE0.  The bridge has its own virtualisation-
        # tolerant serial implementation, so leave the modem entirely to it in this mode.
        if self._serial_mode:
            return
        blocked_devices = blocked_devices or set()
        for modem in discovered:
            device_id = modem["id"]
            wanted = desired_devices.get(device_id) or {}
            plan = self.device_capability_plan(wanted)
            data_enabled = plan["cellular_data_enabled"]
            radio_enabled = plan["radio_enabled"]
            if device_id in blocked_devices and radio_enabled:
                # A deferred eSIM switch must reinitialise and identify the baseband card
                # before RF is restored. Radio-off intent remains valid and needs no block.
                continue
            if not through_modemmanager and self.radio_states.get(device_id) == radio_enabled:
                continue
            if self.dry_run:
                self.radio_states[device_id] = radio_enabled
                continue
            if through_modemmanager:
                obj = self.modemmanager_modem_for_tty(modem["tty"])
                if not obj:
                    self.cellular_states[device_id] = {
                        "available": False, "registration": "unknown",
                        "data_active": False, "sim_present": False,
                        "sim_iccid": "", "msisdn": "",
                        "observed_at": time.time(),
                    }
                    continue
                snapshot = self.modem_snapshot(modem)
                # Publish the current ModemManager generation before trying to change it.
                # A SIM hot-removal recreates the object; if --enable then fails with
                # sim-missing, retaining the old registered snapshot invents a card that is
                # no longer present and keeps the UI bound to a dead object path.
                self.cellular_states[device_id] = snapshot
                if snapshot.get("query_error_code"):
                    continue
                observed = snapshot.get("radio_enabled") if snapshot.get("available") else None
                if observed is not None:
                    self.radio_states[device_id] = bool(observed)
                if snapshot.get("state") == "failed":
                    # Enabling a failed modem only ever answers "Wrong state". Report it
                    # and recover instead; VoWiFi does not depend on it.
                    self.recover_failed_modem(modem, snapshot.get("failed_reason") or "unknown",
                                              wanted=radio_enabled)
                    snapshot["failure"] = self.modem_failure(device_id)
                    self.cellular_states[device_id] = snapshot
                    continue
                self._modem_failed.pop(device_id, None)
                observed = snapshot.get("radio_enabled") if snapshot.get("available") else None
                if observed is not None:
                    self.radio_states[device_id] = bool(observed)
                if snapshot.get("failed_reason") == "sim-missing":
                    # There is no radio action that can repair an absent card. Retrying
                    # --enable every reconcile only floods the journal and, before the
                    # snapshot assignment above, was what kept the removed card looking live.
                    continue
                if observed == radio_enabled:
                    self.radio_states[device_id] = radio_enabled
                    if radio_enabled and data_enabled:
                        self.ensure_modem_data(modem, snapshot)
                    else:
                        self.disconnect_modem_data(modem, snapshot)
                    self.cellular_states[device_id] = self.modem_snapshot(modem)
                    continue
                if not radio_enabled:
                    self.disconnect_modem_data(modem, snapshot)
                result = run(["mmcli", "-m", obj,
                              "--enable" if radio_enabled else "--disable"])
                # ModemManager may report 'already enabled/disabled' as an error; verify by
                # accepting that wording, while preserving unknown failures for retry.
                output = (result.stdout or "") + (result.stderr or "")
                if result.returncode and "already" not in output.lower():
                    self.log(f"could not set cellular radio for {device_id}: {output.strip()}")
                    continue
                confirmed = self.modem_snapshot(modem)
                if (not confirmed.get("available")
                        or bool(confirmed.get("radio_enabled")) != radio_enabled):
                    self.cellular_states[device_id] = confirmed
                    self.log(f"cellular radio state was not confirmed for {device_id}")
                    continue
            else:
                try:
                    self._set_direct_radio(modem, radio_enabled)
                except Exception as exc:
                    self.log(f"could not set cellular radio for {device_id}: {exc}")
                    continue
            self.radio_states[device_id] = radio_enabled
            if through_modemmanager:
                fresh = confirmed
                if radio_enabled and data_enabled:
                    self.ensure_modem_data(modem, fresh)
                else:
                    self.disconnect_modem_data(modem, fresh)
                self.cellular_states[device_id] = self.modem_snapshot(modem)

    def log(self, message):
        line = f"{time.strftime('%F %T')} {message}"
        # Retained as well as printed: journalctl is out of reach from the control-plane
        # container, so the support bundle would otherwise show no reason for a stall.
        self._log_ring.append(line)
        print(line, flush=True)

    def reconcile_timezone(self):
        """Apply the validated WebUI timezone to the host without changing its hostname."""
        try:
            document = load_yaml_text((self.data / "config.yaml").read_text())
            timezone = str((document.get("settings") or {}).get("timezone") or "").strip()
        except Exception:
            return
        if not timezone or timezone == self.applied_timezone:
            return
        zone = Path("/usr/share/zoneinfo") / timezone
        try:
            if not zone.resolve().is_relative_to(Path("/usr/share/zoneinfo").resolve()) or not zone.is_file():
                raise ValueError("invalid timezone")
        except (OSError, ValueError):
            self.log(f"ignored invalid timezone {timezone!r}")
            return
        if not self.dry_run:
            result = run(["timedatectl", "set-timezone", timezone])
            if result.returncode:
                self.log(f"could not apply timezone: {(result.stderr or result.stdout).strip()}")
                return
        self.applied_timezone = timezone

    def subscription(self, url: str, refresh_minutes: int, profile_id: str = "legacy") -> dict:
        safe_id = slug(profile_id)[:64]
        cache = self.root / "subscriptions" / f"{safe_id}.yaml"
        # Preserve the pre-profile cache for a seamless first restart after upgrade.
        if profile_id == "legacy" and self.cache.exists() and not cache.exists():
            cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(self.cache, cache)
        stale = not cache.exists() or time.time() - cache.stat().st_mtime > max(1, refresh_minutes) * 60
        if stale:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "mdd-sim-gateway/1"})
                with urllib.request.urlopen(req, timeout=20) as response:
                    body = response.read(8 * 1024 * 1024)
                cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                cache.write_bytes(body)
                os.chmod(cache, 0o600)
            except Exception:
                # A refresh outage must not discard the last known-good subscription. The
                # urltest pool keeps probing its members while we retry the feed next cycle.
                if not cache.exists():
                    raise
        if yaml is None:
            raise RuntimeError("PyYAML is required for subscription mode")
        # The cache only changes on a refresh (every refresh_minutes), but this runs on every
        # reconcile pass. Keep the parsed document until the file changes; hand out a copy so
        # the proxy builders can never edit the cached one.
        stat = cache.stat()
        key = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        parsed = getattr(self, "_subscription_docs", None)
        if parsed is None:
            parsed = self._subscription_docs = {}
        entry = parsed.get(str(cache))
        if entry is None or entry[0] != key:
            entry = parsed[str(cache)] = (key, load_yaml_text(cache.read_text(encoding="utf-8")))
        return deepcopy(entry[1])

    def resolve_proxy_server(self, server: str, *, cache_key: str = "",
                             revision: str = "") -> str:
        """Return a stable IPv4 dial address while leaving TLS/REALITY naming untouched."""
        server = str(server or "").strip()
        if not server:
            raise ValueError("Xray node server is empty")
        try:
            return str(ipaddress.ip_address(server))
        except ValueError:
            pass
        if self.dry_run:
            return server
        key = cache_key or server.lower()
        identity = f"{server.lower()}:{revision}"
        now = time.time()
        cached = self.proxy_server_dns.get(key)
        # A replaced link may keep its name/hostname while the VPS address and keys change.
        # Only an unchanged node may reuse its pin, including the DNS-outage fallback.
        if cached and cached[2] != identity:
            cached = None
        if cached and cached[0] > now:
            return cached[1]
        try:
            addresses, ttl = resolve_ipv4_direct_dns_tcp(server)
        except RuntimeError as exc:
            if cached:
                return cached[1]
            raise RuntimeError(
                "proxy node DNS lookup failed before country TUN activation") from exc
        address = cached[1] if cached and cached[1] in addresses else addresses[0]
        self.proxy_server_dns[key] = (
            now + max(PROXY_SERVER_DNS_CACHE_TTL, float(ttl)), address, identity)
        return address

    def xray_bridge_outbound(self, node: dict, sing_tag: str, runtime_id: str) -> dict:
        """Register one loopback-only Xray endpoint and return its sing-box detour."""
        if runtime_id not in self._xray_ports:
            original_server = str(node.get("server") or "").strip()
            dial_node = dict(node)
            # xray_outbound falls back to `server` for serverName. Preserve that original
            # name before replacing only the network dial address with its pinned IPv4.
            dial_node["servername"] = str(node.get("servername") or original_server)
            revision = hashlib.sha256(json.dumps(
                {key: value for key, value in node.items() if key != "name"},
                sort_keys=True).encode()).hexdigest()
            dial_node["server"] = self.resolve_proxy_server(
                original_server, cache_key=runtime_id, revision=revision)
            inbound_tag, outbound_tag = f"in-{slug(runtime_id)}", f"out-{slug(runtime_id)}"
            outbound = xray_outbound(dial_node, outbound_tag)
            # Publish the bridge only after DNS and conversion succeed. Otherwise a second
            # country sharing this profile could reuse an inbound with no valid outbound.
            # Stable allocation with collision probing. Ports never leave loopback.
            port = 24000 + int(hashlib.sha256(runtime_id.encode()).hexdigest()[:6], 16) % 1000
            used = set(self._xray_ports.values())
            while port in used:
                port = 24000 + ((port - 23999) % 1000)
            self._xray_ports[runtime_id] = port
            self._xray_inbounds.append({"listen": "127.0.0.1", "port": port,
                                        "protocol": "socks", "tag": inbound_tag,
                                        "settings": {"auth": "noauth", "udp": True,
                                                     "ip": "127.0.0.1"}})
            self._xray_outbounds.append(outbound)
            self._xray_rules.append({"type": "field", "inboundTag": [inbound_tag],
                                     "outboundTag": outbound_tag})
        return {"type": "socks", "tag": sing_tag, "version": "5",
                "server": "127.0.0.1", "server_port": self._xray_ports[runtime_id]}

    def node_outbound(self, node: dict, tag: str, runtime_id: str) -> dict:
        if node_needs_xray(node):
            return self.xray_bridge_outbound(node, tag, runtime_id)
        return clash_outbound(node, tag)

    def build_proxy_config(self, proxy: dict) -> tuple[dict, dict]:
        inbounds, outbounds, rules, state = [], [], [], {}
        self._xray_inbounds, self._xray_outbounds, self._xray_rules, self._xray_ports = [], [], [], {}
        # Which countries are carried by Xray, so that Xray failing takes only those down.
        self._xray_countries = set()
        tun_index = 0
        existing_path = str(proxy.get("existing_singbox_config") or "").strip()
        existing = read_json(Path(existing_path)) if existing_path else {}
        existing_by_tag = {x.get("tag"): x for x in existing.get("outbounds", []) if x.get("tag")}
        subscriptions: dict[str, dict] = {}
        profiles = proxy.get("profiles") or {}
        for country, exit_cfg in sorted((proxy.get("exits") or {}).items()):
            country = str(country).lower()
            if not re.fullmatch(r"[a-z]{2}", country) or not exit_cfg.get("enabled"):
                continue
            connection_revision = country_connection_revision(proxy, country)
            if self.exit_connection_revisions.get(country) != connection_revision:
                suffix = f":{COUNTRY_PROXY_LISTEN}:{country_proxy_port(country)}"
                self.epdg_proxy_dns = {key: value for key, value in self.epdg_proxy_dns.items()
                                       if not key.endswith(suffix)}
                self.exit_connection_revisions[country] = connection_revision
            mode = str(exit_cfg.get("mode") or "subscription").lower()
            profile_id = str(exit_cfg.get("profile_id") or "").strip()
            profile = profiles.get(profile_id) if profile_id else None
            if isinstance(profile, dict):
                profile_type = str(profile.get("type") or "").lower()
                mode = "subscription" if profile_type == "subscription" else "existing" \
                    if profile_type == "existing" else "manual"
            tag = f"exit-{country}"
            if mode == "direct":
                state[country] = {"ready": True, "mode": mode, "interface": ""}
                continue
            try:
                if mode == "manual":
                    value = (profile or {}).get("value") if profile else None
                    if profile and profile.get("type") == "socks5" and not value:
                        host = str(profile.get("server") or "").strip()
                        port = int(profile.get("port") or 1080)
                        outbound = {"type": "socks", "tag": tag, "version": "5",
                                    "server": host, "server_port": port}
                        if profile.get("username"):
                            outbound["username"] = str(profile["username"])
                        if profile.get("password"):
                            outbound["password"] = str(profile["password"])
                        if not host:
                            raise ValueError("SOCKS5 server is empty")
                    else:
                        value = value or exit_cfg.get("outbound_json") or exit_cfg.get("proxy_url") or ""
                        text = str(value or "").strip()
                        if text.lower().startswith("vless://"):
                            node = parse_share_link(text)
                            if node_needs_xray(node):
                                self._xray_countries.add(country)
                            outbound = self.node_outbound(node, tag, profile_id or f"country-{country}")
                        else:
                            outbound = parse_manual_outbound(value, tag)
                elif mode == "existing":
                    source_tag = str((profile or {}).get("outbound_tag")
                                     or exit_cfg.get("outbound_tag") or "").strip()
                    if source_tag not in existing_by_tag:
                        raise ValueError(f"outbound tag {source_tag!r} not found in existing config")
                    outbound = dict(existing_by_tag[source_tag]); outbound["tag"] = tag
                    if not outbound_supports_udp(outbound):
                        raise ValueError(f"outbound {source_tag!r} is not UDP-capable")
                elif mode == "subscription":
                    subscription_id = profile_id or "legacy"
                    if subscription_id not in subscriptions:
                        url = str((profile or {}).get("url") or proxy.get("subscription_url") or "").strip()
                        if not url:
                            raise ValueError("subscription URL is empty")
                        refresh = int((profile or {}).get("refresh_minutes")
                                      or proxy.get("refresh_minutes") or 30)
                        subscriptions[subscription_id] = self.subscription(url, refresh, subscription_id)
                    words = [str(x).lower() for x in (exit_cfg.get("keywords") or []) if str(x).strip()]
                    nodes = subscriptions[subscription_id].get("proxies") or []
                    named = [n for n in nodes if not words or any(
                        node_keyword_matches(n.get("name", ""), w) for w in words)]
                    matches = [n for n in named if clash_node_supports_udp(n)]
                    if not matches:
                        if named:
                            raise ValueError("matching nodes exist, but none are UDP-capable for VoWiFi IKE")
                        raise ValueError("no subscription node matched country keywords")
                    matches.sort(key=lambda n: str(n.get("name", "")))
                    member_tags = []
                    member_names = {}
                    for index, node in enumerate(matches[:32]):
                        member_tag = f"{tag}-{index}"
                        if node_needs_xray(node):
                            self._xray_countries.add(country)
                        outbounds.append(self.node_outbound(
                            node, member_tag, f"{subscription_id}-{hashlib.sha256(str(node).encode()).hexdigest()[:12]}"))
                        member_tags.append(member_tag)
                        member_names[member_tag] = str(node.get("name") or member_tag)
                    # An operator can pin one node by its subscription name. Pinning matches on
                    # the name because member tags are positional and shift whenever the feed
                    # adds or drops a node.
                    pinned_name = str(exit_cfg.get("pinned_node") or "").strip()
                    pinned_tag = next((member for member, name in member_names.items()
                                       if name == pinned_name), "") if pinned_name else ""
                    # "lock" keeps the exit on this node whatever happens, which is what an
                    # operator running a controlled comparison needs. "prefer" gives up that
                    # guarantee in exchange for failover.
                    pin_mode = str(exit_cfg.get("pin_mode") or "lock").lower()
                    # Always a selector: it never switches on its own. A urltest re-ranks the
                    # pool on a timer and switches whenever another node measures faster, which
                    # changes the outer source address underneath an established IKE SA. For a
                    # VoWiFi tunnel that trade is pure loss — latency does not matter once the
                    # tunnel is up, and the switch costs a re-registration. Node changes are
                    # driven instead by reselect requests, i.e. by a line actually failing.
                    # A restart resets the selector to whatever this config names as its
                    # default. Naming the node that is already carrying tunnels makes the
                    # restart land back where it was, instead of ranking by latency and moving
                    # a healthy line — which is how a config rewrite flipped a country between
                    # two nodes four times in an hour without a single line ever failing.
                    running = self.last_exit_node.get(country) or ""
                    resumed = next((member for member, name in member_names.items()
                                    if name == running), "") if running else ""
                    # A lock is a standing instruction and therefore still wins on every
                    # restart.  A preference is different: it is consulted when an exit has
                    # to be selected, but must not undo a failure-driven fallback merely
                    # because an unrelated config change restarts sing-box.
                    if pinned_tag and pin_mode == "lock":
                        default_tag = pinned_tag
                    else:
                        default_tag = resumed or pinned_tag or member_tags[0]
                    self.exit_resume[country] = (
                        default_tag if running and member_names.get(default_tag) == running
                        else "")
                    outbound = {"type": "selector", "tag": tag, "outbounds": member_tags,
                                "default": default_tag}
                else:
                    raise ValueError(f"unknown exit mode {mode!r}")
                iface = tun_name(country)
                proxy_port = country_proxy_port(country)
                inbounds.append({"type": "tun", "tag": f"tun-{country}", "interface_name": iface,
                                 "address": [f"172.29.{20 + tun_index}.1/30"], "auto_route": False,
                                 "strict_route": True})
                tun_index += 1
                # TCP/UDP SOCKS entry for the native Control process. Loopback keeps this
                # diagnostic relay private and avoids carrying a Docker-Control-era address.
                inbounds.append({"type": "socks", "tag": f"proxy-{country}",
                                 "listen": COUNTRY_PROXY_LISTEN, "listen_port": proxy_port})
                outbounds.append(outbound)
                rules.append({"inbound": [f"tun-{country}", f"proxy-{country}"], "outbound": tag})
                state[country] = {"ready": True, "mode": mode, "interface": iface,
                                  "proxy_host": COUNTRY_PROXY_LISTEN,
                                  "proxy_port": proxy_port,
                                  "node": str((profile or {}).get("name")
                                              or outbound.get("server") or outbound.get("type"))}
                if mode == "subscription":
                    # Kept only in memory until the Clash API reports which urltest member is
                    # active. proxy-status.json publishes the original subscription node name,
                    # never the internal exit-gb-1 tag or the generic word "urltest".
                    state[country]["node"] = ""
                    state[country]["_member_names"] = member_names
                    state[country]["candidate_count"] = len(member_names)
                    state[country]["udp_rejected_count"] = len(named) - len(matches)
                    state[country]["udp_required"] = True
                    # The WebUI builds its node picker from this list, so it must carry the
                    # UDP-capable candidates only — offering a node the pool rejected would
                    # produce a pin that silently falls back to automatic.
                    state[country]["candidates"] = [member_names[member] for member in member_tags]
                    state[country]["pinned_node"] = pinned_name
                    state[country]["pin_mode"] = pin_mode if pinned_tag else ""
                    state[country]["selection"] = (
                        ("preferred" if pin_mode == "prefer" else "manual")
                        if pinned_tag else "managed")
                    # A pinned node disappears whenever the feed renames or drops it. Automatic
                    # selection still respects this country's keywords, so falling back cannot
                    # leak into another geography; surface it instead of failing the exit.
                    state[country]["pinned_missing"] = bool(pinned_name and not pinned_tag)
            except Exception as exc:
                state[country] = {"ready": False, "mode": mode, "error": str(exc), "terminal": True}
        for country, exit_state in state.items():
            exit_state["config_revision"] = country_exit_revision(proxy, country)
        config = {"log": {"level": "info"}, "inbounds": inbounds,
                  "outbounds": outbounds, "route": {"rules": rules, "auto_detect_interface": True}}
        self.next_xray_config = ({"log": {"loglevel": "warning"},
                                  "inbounds": self._xray_inbounds,
                                  "outbounds": self._xray_outbounds,
                                  "routing": {"domainStrategy": "AsIs", "rules": self._xray_rules}}
                                 if self._xray_inbounds else None)
        if any(value.get("mode") != "direct" and value.get("ready")
               for value in state.values()):
            # Loopback-only: node selection and scoped cleanup of dead UDP sessions. Manual
            # nodes need cleanup too, especially after replacing a VPS link in the library.
            config["experimental"] = {"clash_api": {"external_controller": CLASH_API}}
        return config, state

    def update_selected_nodes(self, exits_state: dict):
        """Replace each subscription urltest placeholder with its selected node's real name."""
        now = time.time()
        for country, state in exits_state.items():
            # Why the exit is where it is. Without this the UI can only say the running node
            # disagrees with the pinned one, which reads as an unexplained override.
            change = self.exit_last_change.get(country)
            if change:
                state["last_change"] = change
            pinned = str(state.get("pinned_node") or "")
            cooling = (self.exit_cooldown.get(country) or {}).get(pinned) if pinned else None
            if cooling and cooling > now:
                state["pinned_cooldown_seconds"] = int(cooling - now)
            members = state.pop("_member_names", None)
            if not members or not state.get("ready"):
                continue
            tag = f"exit-{country}"
            try:
                url = f"http://{CLASH_API}/proxies/{urllib.parse.quote(tag, safe='')}"
                with urllib.request.urlopen(url, timeout=1.5) as response:
                    selected = str((json.load(response) or {}).get("now") or "")
                if selected:
                    state["node_tag"] = selected
                    state["node"] = members.get(selected, selected)
                    self.record_exit_node(country, state)
            except Exception:
                # Immediately after a restart the first health check may not have selected a
                # member yet. The next 3-second reconcile updates it; never show "urltest".
                pass

    def measure_member(self, tag: str) -> int | None:
        """Latency of one pool member, measured on demand. None when it cannot be reached.

        Measuring only at selection time replaces the timer that used to probe every member
        every three minutes. The probe still runs over TCP while the exit carries UDP, so it
        is a liveness signal for ranking candidates, never a reason to move a working line.
        """
        query = urllib.parse.urlencode({"url": EXIT_PROBE_URL, "timeout": EXIT_PROBE_TIMEOUT_MS})
        url = f"http://{CLASH_API}/proxies/{urllib.parse.quote(tag, safe='')}/delay?{query}"
        try:
            with urllib.request.urlopen(url, timeout=EXIT_PROBE_TIMEOUT_MS / 1000 + 2) as response:
                return int((json.load(response) or {}).get("delay"))
        except Exception:
            # 503 for an unusable member, or the API is briefly unavailable. Either way this
            # candidate is not a safe choice right now.
            return None

    def select_member(self, country: str, tag: str) -> bool:
        """Point a country's selector at ``tag`` through the Clash API."""
        url = f"http://{CLASH_API}/proxies/{urllib.parse.quote(f'exit-{country}', safe='')}"
        request = urllib.request.Request(
            url, data=json.dumps({"name": tag}).encode(), method="PUT",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=3):
                return True
        except Exception as exc:
            print(f"exit reselect: cannot select {tag} for {country}: {exc}", flush=True)
            return False

    def drop_exit_connections(self, country: str) -> int | None:
        """Close one country's connections; None means the API could not be queried.

        sing-box keys a UDP session on its 5-tuple and retires it on an IDLE timeout. A line
        rebuilding its tunnel retransmits IKE every few seconds, and every retransmit refreshes
        that timer — so a session whose outbound died (a dial that lost the race with the
        network coming back up, say) is held open by the very retries meant to recover it.
        Each later packet is handed to the same dead connection, no NEW session is ever
        created, and the failure becomes permanent while sing-box logs nothing at all.

        Closing the session is the whole remedy: the next packet has to route and dial afresh.
        This changes no node and touches no selector — the exit the operator chose stays
        exactly where it is.
        """
        try:
            with urllib.request.urlopen(f"http://{CLASH_API}/connections", timeout=3) as response:
                payload = json.load(response) or {}
        except Exception as exc:
            print(f"exit cleanup: cannot list {country.upper()} connections: {exc}", flush=True)
            return None
        prefix = f"exit-{country}"
        dropped = 0
        failed = False
        for conn in (payload.get("connections") or []):
            # Match the country's selector and its members ("exit-gb", "exit-gb-0"), never
            # another country whose tag merely starts the same way.
            chains = [str(item) for item in (conn.get("chains") or [])]
            if not any(tag == prefix or tag.startswith(prefix + "-") for tag in chains):
                continue
            identifier = str(conn.get("id") or "")
            if not identifier:
                continue
            request = urllib.request.Request(
                f"http://{CLASH_API}/connections/{urllib.parse.quote(identifier, safe='')}",
                method="DELETE")
            try:
                with urllib.request.urlopen(request, timeout=3):
                    dropped += 1
            except Exception:
                # Already gone, or the API blinked: the next report retries.
                failed = True
        return None if failed else dropped

    def process_stalled_reports(self, exits_state: dict):
        """Clear a country exit's sessions once the control plane proves they carry nothing.

        The control plane reports this only after attributing a line's failure to the exit AND
        finding no sibling line registered over it, so nothing that works is torn down. It is
        deliberately the weaker sibling of a reselect: a reselect says "this node is bad, move";
        this says "the node may be fine, but the sessions on it are dead".
        """
        report = read_json(self.stalled_path) or {}
        countries = report.get("countries") or {}
        handled_changed = False
        for country, entry in countries.items():
            country = str(country)
            requested_at = float((entry or {}).get("ts") or 0)
            if requested_at <= self.handled_stalled.get(country, 0):
                continue
            # Stale evidence is no evidence: a report only describes the moment it was made.
            if time.time() - requested_at > EXIT_RESELECT_MAX_AGE:
                self.handled_stalled[country] = requested_at
                handled_changed = True
                continue
            state = exits_state.get(country) or {}
            if not state.get("ready") or state.get("mode") not in {"subscription", "manual", "existing"}:
                continue
            # A report about the old VPS must not close sessions belonging to a replacement
            # link with the same display name. Legacy unversioned reports are not evidence.
            revision = str(entry.get("config_revision") or "")
            if not revision or revision != state.get("config_revision"):
                self.handled_stalled[country] = requested_at
                handled_changed = True
                continue
            if self.country_has_connected_line(country):
                self.handled_stalled[country] = requested_at
                handled_changed = True
                continue
            dropped = self.drop_exit_connections(country)
            if dropped is None:
                continue
            self.handled_stalled[country] = requested_at
            handled_changed = True
            if dropped:
                print(f"exit cleanup: closed {dropped} stalled {country.upper()} connection(s) "
                      f"on {state.get('node') or 'the current node'} "
                      f"(line {entry.get('line') or '?'}: {entry.get('reason') or 'exit blamed'})",
                      flush=True)
        if handled_changed:
            atomic_json(self.stalled_handled_path,
                        {"version": 1, "countries": self.handled_stalled})

    def country_has_connected_line(self, country: str) -> bool:
        """Recheck the peer shield when consuming a possibly delayed cleanup request."""
        for line in read_json(self.desired_path).get("lines") or []:
            iid = str(line.get("id") or "")
            if (line.get("country") != country or not line.get("enabled", True)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", iid)):
                continue
            observed = read_json(self.data / "instances" / iid / "run" / "swu_status.json")
            if observed.get("state") != "CONNECTED":
                continue
            result = run(["env", "-u", "DOCKER_HOST", "-u", "DOCKER_CONTEXT",
                          "-u", "DOCKER_TLS", "-u", "DOCKER_TLS_VERIFY", "-u", "DOCKER_CERT_PATH",
                          "docker", "--host", "unix:///var/run/docker.sock", "ps", "-q",
                          "--filter", f"name=^/mdd-sim-gateway-engine-{iid}$",
                          "--filter", "label=io.mdd-sim-gateway.managed=true",
                          "--filter", "label=io.mdd-sim-gateway.component=engine"])
            # Missing runtime evidence cannot justify interrupting a connected peer.
            if result.returncode or result.stdout.strip():
                return True
        return False

    def rank_and_select(self, country: str, state: dict, avoid: str = "", prefer: str = "") -> str:
        """Measure the candidates and move the selector to the best usable one.

        ``avoid`` is the node that just failed a line; it enters a cooldown so the next
        attempt tries something else. When every candidate is cooling down the cooldown is
        cleared rather than leaving the country with no exit at all.

        ``prefer`` wins over latency whenever it is usable and not cooling down. It is applied
        only here, at a moment the exit is being changed anyway — returning to a preferred node
        while a line is established would tear down a working tunnel, which is the disruption
        this whole design exists to avoid.
        """
        members = state.get("_member_names") or {}
        if not members:
            return ""
        now = time.time()
        cooldown = self.exit_cooldown.setdefault(country, {})
        if avoid:
            cooldown[avoid] = now + EXIT_RESELECT_COOLDOWN
        for name, until in list(cooldown.items()):
            if until <= now:
                cooldown.pop(name, None)
        allowed = [tag for tag, name in members.items() if name not in cooldown]
        if not allowed:
            print(f"exit reselect: every {country.upper()} candidate is cooling down; "
                  "clearing the cooldown and retrying the whole pool", flush=True)
            cooldown.clear()
            allowed = list(members)
        preferred_tag = next((tag for tag in allowed if members.get(tag) == prefer), "") if prefer else ""
        if preferred_tag:
            # A pin is an explicit operator choice, so it gets more evidence than one probe
            # before being passed over. A single sample on a path with occasional latency
            # spikes would otherwise make the preference silently ineffective.
            delay = None
            for _ in range(EXIT_PREFERRED_PROBE_ATTEMPTS):
                delay = self.measure_member(preferred_tag)
                if delay is not None:
                    break
            if delay is not None and self.select_member(country, preferred_tag):
                print(f"exit reselect: {country.upper()} -> {prefer} ({delay}ms, preferred)",
                      flush=True)
                return preferred_tag
            print(f"exit reselect: preferred {country.upper()} node {prefer} is unusable; "
                  "falling back to the rest of the pool", flush=True)
        measured = [(delay, tag) for tag, delay in
                    ((tag, self.measure_member(tag)) for tag in allowed) if delay is not None]
        if not measured:
            print(f"exit reselect: no {country.upper()} candidate answered its probe", flush=True)
            return ""
        delay, best = min(measured)
        if not self.select_member(country, best):
            return ""
        print(f"exit reselect: {country.upper()} -> {members.get(best, best)} "
              f"({delay}ms, {len(measured)}/{len(allowed)} candidates usable)", flush=True)
        return best

    def process_reselect_requests(self, exits_state: dict):
        """Move a country's exit after the control plane gave up on one of its lines.

        This is the only automatic node change. A line that cannot register is evidence the
        current exit is unusable for VoWiFi in a way no latency probe detects — the tunnel
        can be established while SIP inside it goes unanswered.

        Nothing is measured until sing-box has settled. Requests are left pending rather than
        served with cold-start numbers, so a restart cannot quietly demote a pinned node.
        """
        if time.time() - self.singbox_started_at < EXIT_RANK_WARMUP_SECONDS:
            return
        requests = (read_json(self.reselect_path) or {}).get("countries") or {}
        handled_changed = False
        for country, state in exits_state.items():
            if not state.get("ready") or state.get("mode") != "subscription":
                continue
            if state.get("selection") == "manual":
                # Locked: an operator wants this exact node, including while it is failing.
                continue
            # Preferred: the pin still steers the choice, but a failing line may move away
            # from it and come back on a later reselect once its cooldown has expired.
            prefer = (str(state.get("pinned_node") or "")
                      if state.get("selection") == "preferred" else "")
            request = requests.get(country) or {}
            requested_at = float(request.get("ts") or 0)
            pending = requested_at > self.handled_reselect.get(country, 0)
            if not pending and country not in self.exit_unranked:
                continue
            if pending and time.time() - requested_at > EXIT_RESELECT_MAX_AGE:
                # A line failure is evidence only while it is current. Replaying a days-old
                # request after a service restart would move a healthy live tunnel based on an
                # obsolete event (and on today's latency ranking). Persist the rejection so the
                # retained diagnostic document stays harmless across every later restart.
                self.handled_reselect[country] = requested_at
                self.reselect_retries.pop(country, None)
                handled_changed = True
                continue
            if pending and ("expected_node" in request or "config_revision" in request):
                expected_node = request.get("expected_node")
                revision = request.get("config_revision")
                if (not isinstance(expected_node, str) or not expected_node
                        or not isinstance(revision, str) or not revision
                        or revision != state.get("config_revision")):
                    self.handled_reselect[country] = requested_at
                    self.reselect_retries.pop(country, None)
                    handled_changed = True
                    continue
                # build_proxy_config leaves node blank until selected nodes are sampled.
                # Read the live selector here; a saved last-node value is not fresh proof.
                try:
                    url = f"http://{CLASH_API}/proxies/{urllib.parse.quote(f'exit-{country}', safe='')}"
                    with urllib.request.urlopen(url, timeout=1.5) as response:
                        selected = str((json.load(response) or {}).get("now") or "")
                except (OSError, ValueError, TypeError):
                    continue
                if not selected:
                    continue
                members = state.get("_member_names") or {}
                if selected not in members:
                    continue
                current_node = members[selected]
                if current_node != expected_node:
                    self.handled_reselect[country] = requested_at
                    self.reselect_retries.pop(country, None)
                    handled_changed = True
                    continue
            # Both entry points rank synchronously and every unreachable member costs seconds,
            # so a failed ranking must never be retried on the very next reconcile cycle. The
            # zero key stands for initial selection: it has no request to abandon, so it keeps
            # retrying until the pool answers — just at the same slow cadence.
            attempt_key = requested_at if pending else 0.0
            retry = self.reselect_retries.get(country) or {}
            if not retry or float(retry.get("requested_at") or 0) != attempt_key:
                retry = {"requested_at": attempt_key, "attempts": 0, "next_at": 0.0}
                self.reselect_retries[country] = retry
            if time.monotonic() < float(retry.get("next_at") or 0):
                continue
            chosen = self.rank_and_select(country, state, prefer=prefer,
                                          # The first attempt establishes the failed node's full
                                          # cooldown. Retrying must not extend that cooldown.
                                          avoid=(str(request.get("node") or "")
                                                 if pending and not retry.get("attempts") else ""))
            if chosen:
                self.reselect_retries.pop(country, None)
                if pending:
                    # A failed measurement/selection remains pending until its short TTL expires;
                    # only a successfully applied selector change consumes the request.
                    self.handled_reselect[country] = requested_at
                    handled_changed = True
                self.exit_unranked.discard(country)
                members = state.get("_member_names") or {}
                state["node_tag"] = chosen
                state["node"] = members.get(chosen, chosen)
                self.record_exit_node(country, state,
                                      reason=str(request.get("reason") or "") if pending
                                      else "initial-selection")
            else:
                retry["attempts"] = int(retry.get("attempts") or 0) + 1
                if pending and retry["attempts"] >= max(1, EXIT_RESELECT_MAX_ATTEMPTS):
                    print(f"exit reselect: abandoning {country.upper()} request after "
                          f"{retry['attempts']} failed rankings", flush=True)
                    self.handled_reselect[country] = requested_at
                    self.reselect_retries.pop(country, None)
                    handled_changed = True
                else:
                    retry["next_at"] = time.monotonic() + EXIT_RESELECT_RETRY_SECONDS
        if handled_changed:
            atomic_json(self.reselect_handled_path,
                        {"version": 1, "countries": self.handled_reselect})

    def record_exit_node(self, country: str, state: dict, reason: str = "observed"):
        """Log every exit-node change so a line's failure window can be correlated with it.

        Changing the exit changes the outer source address, which invalidates the ePDG's IKE SA
        and forces the line to rebuild its tunnel. Without this history a reconnect storm and a
        node change are indistinguishable after the fact.
        """
        node = str(state.get("node") or "")
        previous = self.last_exit_node.get(country)
        if not node or node == previous:
            return
        self.last_exit_node[country] = node
        if previous is None:
            # First observation after an orchestrator start is not a switch.
            return
        record = {"ts": int(time.time()), "country": country, "from": previous, "to": node,
                  "selection": state.get("selection") or "managed", "reason": reason}
        # One extra request, only on an actual change: the delay that made urltest switch is
        # the whole reason the record is useful.
        try:
            member = urllib.parse.quote(str(state.get("node_tag") or ""), safe="")
            with urllib.request.urlopen(f"http://{CLASH_API}/proxies/{member}", timeout=1.5) as response:
                history = (json.load(response) or {}).get("history") or []
            if history:
                record["delay_ms"] = history[-1].get("delay")
        except Exception:
            pass
        self.exit_last_change[country] = record
        append_jsonl(self.exit_node_history, record)

    def isolate_country_tun_dns(self, config: dict):
        """Country exits carry explicit ePDG routes, never the host's default DNS.

        sing-tun can register ~. even with auto_route=false. Reconcile after every
        start and on unchanged generations, since that registration is asynchronous.
        Only consider TUNs proven to belong to this applied configuration; retain
        any more-specific DNS domains and do not touch another VPN's interfaces.
        """
        if self.dry_run or not shutil.which("resolvectl"):
            return
        for inbound in config.get("inbounds") or []:
            iface = str(inbound.get("interface_name") or "")
            if (inbound.get("type") != "tun" or inbound.get("auto_route") is not False
                    or not re.fullmatch(r"mdd-[a-z]{2}", iface)
                    or inbound.get("tag") != "tun-" + iface[4:]):
                continue
            try:
                result = subprocess.run(
                    ["resolvectl", "domain", iface], capture_output=True, text=True,
                    timeout=3, env={**os.environ, "LC_ALL": "C"})
                if result.returncode:
                    # A new interface may not have reached resolved yet. Retry next cycle.
                    continue
                match = re.fullmatch(r"Link \d+ \(" + re.escape(iface) + r"\):\s*(.*?)\s*",
                                     result.stdout.strip())
                if not match:
                    raise ValueError("unexpected resolved domain response")
                domains = match[1].split()
                route = subprocess.run(
                    ["resolvectl", "default-route", iface], capture_output=True, text=True,
                    timeout=3, env={**os.environ, "LC_ALL": "C"})
                route_match = re.fullmatch(
                    r"Link \d+ \(" + re.escape(iface) + r"\):\s*(yes|no|true|false)",
                    route.stdout.strip())
                if route.returncode or not route_match:
                    raise ValueError("unexpected resolved default-route response")
                default_route = route_match[1] in ("yes", "true")
                if "~." not in domains and not default_route:
                    continue
                changes = []
                if "~." in domains:
                    changes.append(["domain", iface, *([d for d in domains if d != "~."] or [""])])
                # Check this independently: a delayed native registration may restore
                # DefaultRoute after ~. was removed in an earlier reconcile.
                if default_route:
                    changes.append(["default-route", iface, "no"])
                for args in changes:
                    subprocess.run(["resolvectl", *args], capture_output=True, text=True,
                                   timeout=3, check=True)
                self.log(f"host DNS isolated from country TUN {iface}")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                # DNS maintenance must not rebuild or move an established voice line.
                self.log(f"country TUN DNS isolation will retry for {iface}: {type(exc).__name__}")

    def apply_singbox(self, config: dict):
        fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
        if fingerprint == self.last_proxy_fingerprint and self.singbox and self.singbox.poll() is None:
            self.isolate_country_tun_dns(config)
            return
        if self.last_proxy_config is not None and self.singbox and self.singbox.poll() is None:
            resumed_config = deepcopy(self.last_proxy_config)
            selectors = {outbound.get("tag"): outbound
                         for outbound in config.get("outbounds") or []
                         if outbound.get("type") == "selector"}
            for outbound in resumed_config.get("outbounds") or []:
                tag = str(outbound.get("tag") or "")
                current = selectors.get(tag)
                if (outbound.get("type") == "selector" and tag.startswith("exit-")
                        and current and current.get("default")
                        and self.exit_resume.get(tag[len("exit-"):]) == current["default"]):
                    outbound["default"] = current["default"]
            if resumed_config == config:
                atomic_json(self.generated, config)
                self.last_proxy_fingerprint = fingerprint
                self.last_proxy_config = deepcopy(config)
                self.isolate_country_tun_dns(config)
                return
        if self.singbox and self.singbox.poll() is None:
            # Also maintain the restored generation when a new candidate is rejected.
            self.isolate_country_tun_dns(read_json(self.generated))
        # Restarting resets every selector to its configured default. Where that default is
        # the node already carrying this country's tunnels the restart is a no-op for the
        # exit, so the memory of it is kept and nothing is ranked: re-ranking there would
        # move a working line on latency grounds, which is the one input this design refuses
        # to act on. Only a country whose node did not survive the rewrite starts over.
        for tag in [str(x.get("tag") or "") for x in config.get("outbounds") or []
                    if x.get("type") == "selector"]:
            if tag.startswith("exit-"):
                country = tag[len("exit-"):]
                if self.exit_resume.get(country):
                    continue
                self.exit_unranked.add(country)
                self.last_exit_node.pop(country, None)
        self.singbox_started_at = time.time()
        if self.dry_run:
            atomic_json(self.generated, config)
            self.last_proxy_fingerprint = fingerprint
            self.last_proxy_config = deepcopy(config)
            return
        binary = shutil.which(os.environ.get("MDD_SINGBOX_BIN", "sing-box"))
        if not binary:
            raise RuntimeError("sing-box executable not found")
        candidate = self.generated.with_name("sing-box.candidate.json")
        atomic_json(candidate, config)
        check = run([binary, "check", "-c", str(candidate)])
        if check.returncode:
            raise RuntimeError("sing-box config invalid: " + (check.stderr or check.stdout).strip())
        old = self.singbox
        old_config = self.generated.read_bytes() if self.generated.exists() else None
        if old and old.poll() is None:
            old.terminate()
            try: old.wait(5)
            except subprocess.TimeoutExpired: old.kill(); old.wait()
        os.replace(candidate, self.generated)
        self.singbox = subprocess.Popen([binary, "run", "-c", str(self.generated)])
        # The restore path below relaunches the previous config, whose tuns register the same
        # way; the union covers whichever of the two ends up running.
        time.sleep(0.8)
        if self.singbox.poll() is not None:
            # Restore and restart the last checked/running config. Routes are kept only after
            # apply_singbox succeeds, so a broken update cannot silently fall through direct.
            if old_config is not None:
                self.generated.write_bytes(old_config)
                self.singbox = subprocess.Popen([binary, "run", "-c", str(self.generated)])
            else:
                self.singbox = None
            raise RuntimeError("sing-box exited during startup")
        self.last_proxy_fingerprint = fingerprint
        self.last_proxy_config = deepcopy(config)

        self.isolate_country_tun_dns(config)

    def apply_xray(self, config: dict | None):
        if not config:
            if self.xray and self.xray.poll() is None:
                self.xray.terminate()
                try: self.xray.wait(5)
                except subprocess.TimeoutExpired: self.xray.kill(); self.xray.wait()
            self.xray = None
            self.last_xray_fingerprint = ""
            return
        fingerprint = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
        if fingerprint == self.last_xray_fingerprint and self.xray and self.xray.poll() is None:
            return
        if self.dry_run:
            atomic_json(self.xray_generated, config)
            self.last_xray_fingerprint = fingerprint
            return
        binary = shutil.which(os.environ.get("MDD_XRAY_BIN", "xray"))
        if not binary:
            raise RuntimeError(
                "Xray-core executable not found; REALITY and XHTTP nodes are carried by it "
                "(install it with: sudo ./install.sh reload)")
        candidate = self.xray_generated.with_name("xray.candidate.json")
        atomic_json(candidate, config)
        check = run([binary, "run", "-test", "-config", str(candidate)])
        if check.returncode:
            raise RuntimeError("Xray config invalid: " + (check.stderr or check.stdout).strip())
        old, old_config = self.xray, self.xray_generated.read_bytes() if self.xray_generated.exists() else None
        if old and old.poll() is None:
            old.terminate()
            try: old.wait(5)
            except subprocess.TimeoutExpired: old.kill(); old.wait()
        os.replace(candidate, self.xray_generated)
        self.xray = subprocess.Popen([binary, "run", "-config", str(self.xray_generated)])
        time.sleep(0.6)
        if self.xray.poll() is not None:
            if old_config is not None:
                self.xray_generated.write_bytes(old_config)
                self.xray = subprocess.Popen([binary, "run", "-config", str(self.xray_generated)])
            else:
                self.xray = None
            raise RuntimeError("Xray exited during startup")
        self.last_xray_fingerprint = fingerprint

    def resolve(self, host: str, proxy_host: str = "", proxy_port: int = 0) -> list[str]:
        key = f"{host}:{proxy_host}:{int(proxy_port)}"
        now = time.time()
        cached = self.epdg_proxy_dns.get(key)
        if cached:
            # This name already needed the exit resolver. Do not block every reconciliation
            # on the same failing host DNS again, even before checking the valid cache.
            if cached[0] > now:
                return list(cached[1])
            addresses, ttl = resolve_ipv4_via_socks_doh(
                host, proxy_host, int(proxy_port), EPDG_DOH_TIMEOUT)
            if not addresses:
                raise RuntimeError("proxy DoH resolver returned no public IPv4 ePDG address")
            self.epdg_proxy_dns[key] = (now + max(15.0, ttl), list(addresses))
            return list(addresses)
        result = set()
        system_error = None
        try:
            for family, _, _, _, address in socket.getaddrinfo(host, 0,
                                                               type=socket.SOCK_DGRAM):
                ip = address[0]
                if family == socket.AF_INET:
                    result.add(ip)
        except socket.gaierror as exc:
            system_error = exc
        fake = {value for value in result if any(
            ipaddress.IPv4Address(value) in network for network in EPDG_FAKE_IP_NETWORKS)}
        if result and not fake and (host in result or any(not unusable_epdg_address(ip) for ip in result)):
            return sorted(result)
        if not proxy_host or not int(proxy_port or 0):
            if fake:
                raise RuntimeError("ePDG DNS returned a Fake-IP without a country exit resolver")
            if system_error:
                raise RuntimeError(f"ePDG DNS lookup failed: {system_error}") from system_error
            return sorted(result)

        key = f"{host}:{proxy_host}:{int(proxy_port)}"
        now = time.time()
        cached = self.epdg_proxy_dns.get(key)
        if cached and cached[0] > now:
            return list(cached[1])
        try:
            addresses, ttl = resolve_ipv4_via_socks_doh(
                host, proxy_host, int(proxy_port), EPDG_DOH_TIMEOUT)
        except EpdgPlaceholderError:
            raise
        except RuntimeError as exc:
            prefix = "ePDG DNS returned a Fake-IP" if fake else "ePDG DNS lookup failed"
            raise RuntimeError(f"{prefix}; proxy resolution failed: {exc}") from exc
        self.epdg_proxy_dns[key] = (now + max(15.0, ttl), list(addresses))
        if fake and key not in self.epdg_fake_dns_reported:
            self.log(f"ePDG DNS for {host} returned a Fake-IP; using real addresses resolved "
                     "inside the selected country exit")
            self.epdg_fake_dns_reported.add(key)
        return list(addresses)

    def retained_epdg_addresses(self, key: str, resolved: list[str]) -> list[str]:
        """Every ePDG address that must stay routed, not just the one DNS just returned.

        A carrier rotates this record every few seconds while an IKE SA lives for hours, so the
        set of addresses in use is always wider than the current answer. Entries age out on a
        timer and are capped, which keeps the route table bounded without ever revoking the
        address an established tunnel is still using.
        """
        now = time.time()
        seen = self.epdg_seen.setdefault(key, {})
        for address in resolved:
            seen[address] = now + EPDG_ADDRESS_TTL
        for address, expiry in list(seen.items()):
            if expiry <= now:
                del seen[address]
        if len(seen) > EPDG_ADDRESS_MAX:
            for address, _ in sorted(seen.items(), key=lambda item: item[1])[:len(seen) - EPDG_ADDRESS_MAX]:
                del seen[address]
        return sorted(seen)

    def current_managed_routes(self) -> set[tuple[str, str]]:
        result = run(["ip", "-4", "route", "show", "proto", MANAGED_ROUTE_PROTO])
        found = set()
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                parts = line.split()
                if parts and "dev" in parts:
                    found.add((parts[0].split("/")[0], parts[parts.index("dev") + 1]))
        return found

    def apply_routes(self, wanted: set[tuple[str, str]]):
        if self.dry_run:
            return
        current = self.current_managed_routes()
        for ip, iface in current - wanted:
            run(["ip", "-4", "route", "del", f"{ip}/32", "dev", iface, "proto", MANAGED_ROUTE_PROTO])
        for ip, iface in wanted:
            run(["ip", "-4", "route", "replace", f"{ip}/32", "dev", iface, "proto", MANAGED_ROUTE_PROTO])

    def reconcile_proxy(self, desired: dict):
        proxy = desired.get("proxy") or {}
        fingerprint = hashlib.sha256(json.dumps(
            proxy, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
        lines_status, wanted, owners, owner_keys, fresh_owners = {}, set(), {}, {}, set()
        exits_state = {}
        try:
            if not proxy.get("enabled"):
                self.apply_routes(set())
                if self.singbox and self.singbox.poll() is None: self.singbox.terminate()
                self.singbox = None; self.last_proxy_fingerprint = ""
                self.apply_xray(None)
                for line in desired.get("lines") or []:
                    lines_status[str(line.get("id"))] = {"ready": True, "mode": "direct"}
                atomic_json(self.status_path, {"updated_at": int(time.time()), "enabled": False,
                                               "config_fingerprint": fingerprint,
                                               "exits": {}, "lines": lines_status})
                return
            config, exits_state = self.build_proxy_config(proxy)
            configured = [x for x in exits_state.values() if x.get("mode") != "direct" and x.get("ready")]
            if configured:
                # REALITY made Xray load-bearing for ordinary exits, where it used to matter
                # only to the rare XHTTP node. Letting its failure escape here took every
                # country down with it — including exits that never touch Xray. Only the
                # countries it actually carries are failed; the rest still get their routes.
                try:
                    self.apply_xray(self.next_xray_config)
                except Exception as exc:
                    for country in self._xray_countries:
                        if country in exits_state:
                            exits_state[country] = {**exits_state[country], "ready": False,
                                                    "error": f"Xray is unavailable: {exc}"}
                    self.log(f"Xray failed; {len(self._xray_countries)} exit(s) affected: {exc}")
                try:
                    self.apply_singbox(config)
                finally:
                    self.isolate_country_tun_dns(read_json(self.generated))
            else:
                if self.singbox and self.singbox.poll() is None:
                    self.singbox.terminate()
                    try: self.singbox.wait(5)
                    except subprocess.TimeoutExpired: self.singbox.kill(); self.singbox.wait()
                self.singbox = None
                self.last_proxy_fingerprint = ""
                self.apply_xray(None)
            # Ranking must come first: update_selected_nodes then reports the node this cycle
            # actually settled on, so proxy-status.json never shows the pre-selection default.
            self.process_reselect_requests(exits_state)
            # After the reselect pass: a country that just moved node has fresh sessions, and
            # nothing stale left worth closing.
            self.process_stalled_reports(exits_state)
            self.update_selected_nodes(exits_state)
            for line in desired.get("lines") or []:
                iid, country, host = str(line.get("id")), str(line.get("country") or "").lower(), str(line.get("epdg") or "")
                exit_state = exits_state.get(country) or {"ready": False, "terminal": True,
                                                           "error": f"no enabled {country.upper()} exit"}
                state = dict(exit_state)
                if not line.get("enabled", True):
                    state = {"ready": True, "mode": "disabled"}
                elif exit_state.get("ready") and exit_state.get("mode") != "direct":
                    try:
                        state["epdg"] = host
                        epdg_key = f"{country}:{host}"
                        resolved: list[str] = []
                        refresh_error = ""
                        try:
                            answers = self.resolve(host, str(exit_state.get("proxy_host") or ""),
                                                   int(exit_state.get("proxy_port") or 0))
                            if not answers:
                                raise RuntimeError("ePDG DNS returned no IPv4 address")
                            resolved = [ip for ip in answers if not unusable_epdg_address(ip)]
                            if not resolved:
                                raise EpdgPlaceholderError(
                                    "ePDG DNS returned only placeholder addresses: "
                                    + ", ".join(answers))
                        except EpdgPlaceholderError:
                            raise
                        except Exception as exc:
                            refresh_error = str(exc)

                        if resolved:
                            addresses = self.retained_epdg_addresses(epdg_key, resolved)
                            if epdg_key in self.epdg_refresh_degraded:
                                self.epdg_refresh_degraded.discard(epdg_key)
                                self.log(f"ePDG DNS refresh recovered for {host} ({country.upper()})")
                        else:
                            # Never pull host routes out from under a live tunnel on a transient
                            # DNS refresh miss (such as a short-TTL CNAME NODATA blip): doing so
                            # dumps ESP/IKE traffic onto the unproxied host default route. Keep
                            # any non-expired retained addresses routed until DNS recovers or
                            # they naturally age out of EPDG_ADDRESS_TTL.
                            addresses = self.retained_epdg_addresses(epdg_key, [])
                            if not addresses:
                                raise RuntimeError(refresh_error)

                        iface = exit_state["interface"]
                        resolved_set = set(resolved)
                        kept: list[str] = []
                        for ip in addresses:
                            is_fresh = ip in resolved_set
                            if ip in owners and owners[ip] != iface:
                                if not is_fresh:
                                    # A retained address the carrier has since handed to another
                                    # country. The fresh answer wins; stop routing the old one.
                                    self.epdg_seen.get(epdg_key, {}).pop(ip, None)
                                    continue
                                if ip not in fresh_owners:
                                    prev_iface = owners[ip]
                                    prev_key = owner_keys.get(ip)
                                    wanted.discard((ip, prev_iface))
                                    if prev_key:
                                        self.epdg_seen.get(prev_key, {}).pop(ip, None)
                                else:
                                    raise RuntimeError(
                                        f"ePDG {ip} is already assigned to another country exit")
                            owners[ip] = iface
                            owner_keys[ip] = epdg_key
                            if is_fresh:
                                fresh_owners.add(ip)
                            wanted.add((ip, iface))
                            kept.append(ip)
                        if not kept:
                            raise RuntimeError(refresh_error or "ePDG DNS returned no routable IPv4 address")
                        # What DNS says right now (or retained addresses during a transient miss)
                        # vs everything kept routed for live tunnels.
                        state["addresses"] = resolved if resolved else kept
                        state["routed_addresses"] = kept
                        if refresh_error:
                            state["dns_refresh_error"] = refresh_error
                            if epdg_key not in self.epdg_refresh_degraded:
                                self.epdg_refresh_degraded.add(epdg_key)
                                self.log(f"ePDG DNS refresh failed for {host} ({country.upper()}); "
                                         f"keeping {len(kept)} retained route(s): {refresh_error}")
                    except EpdgPlaceholderError as exc:
                        self.epdg_seen.pop(f"{country}:{host}", None)
                        self.epdg_refresh_degraded.discard(f"{country}:{host}")
                        state = {**state, "ready": False, "terminal": True,
                                 "error_code": "epdg_placeholder", "error": str(exc)}
                    except Exception as exc:
                        state = {**state, "ready": False, "error": str(exc)}
                lines_status[iid] = state
            self.apply_routes(wanted)
        except Exception as exc:
            for line in desired.get("lines") or []:
                lines_status[str(line.get("id"))] = {"ready": False, "error": str(exc)}
            # build_proxy_config marks an exit ready once its config renders; a sing-box that
            # then refused to start leaves no listener behind it. Publishing those exits as
            # ready sent the UDP test at a socket nobody was serving and blamed the node.
            for country, state in exits_state.items():
                if state.get("mode") != "direct" and state.get("ready"):
                    exits_state[country] = {**state, "ready": False, "error": str(exc)}
        atomic_json(self.status_path, {"updated_at": int(time.time()), "enabled": True,
                                       "config_fingerprint": fingerprint,
                                       "exits": exits_state, "lines": lines_status})

    def usb_modems(self, hardware: dict) -> list[dict]:
        profiles = {(str(p.get("vid", "")).lower(), str(p.get("pid", "")).lower()): p
                    for p in hardware.get("modem_profiles") or []}
        result = []
        for node in Path("/sys/bus/usb/devices").glob("*"):
            try:
                key = (node.joinpath("idVendor").read_text().strip().lower(),
                       node.joinpath("idProduct").read_text().strip().lower())
            except OSError:
                continue
            profile = profiles.get(key)
            if not profile: continue
            interface = int(profile.get("at_interface", 2))
            usb_root = Path("/sys/bus/usb/devices")
            ports = sorted(usb_root.glob(f"{node.name}:1.{interface}/ttyUSB*"))
            ports += sorted(usb_root.glob(f"{node.name}:1.{interface}/ttyACM*"))
            if not ports: continue
            tty = Path("/dev") / ports[0].name
            serial = ""
            try: serial = node.joinpath("serial").read_text().strip()
            except OSError: pass
            hwid = slug(f"{key[0]}-{key[1]}-{serial or node.name}")
            result.append({"id": hwid, "name": profile.get("name") or "USB modem", "tty": str(tty),
                           "usb_path": node.name,
                           "usb_generation": self._usb_generation(node),
                           "vid": key[0], "pid": key[1]})
        return sorted(result, key=lambda x: x["id"])

    def migrate_device_ids(self, discovered: list[dict]):
        """Fold a stale device id into its re-enumerated successor.

        A modem that exposes no USB serial falls back to its USB path for identity
        (``vid-pid-1-1.2``), so replugging it into another port mints a fresh id while the
        old one lingers forever as an absent ghost device in the UI. When exactly one new
        id appears and exactly one configured id of the same vid-pid family is absent,
        treat them as the same hardware: move the desired capabilities and the VPCD port
        assignment, and drop the ghost from the status document. A matching USB model is
        not sufficient evidence by itself: both the old and new bridge metadata must report
        the same hardware IMEI. Until the new bridge has published its identity, migration
        waits for a later reconciliation pass. Ambiguous or mismatched devices are untouched.
        """
        current = {modem["id"] for modem in discovered}

        def imei(device_id: str) -> str:
            value = str(read_json(self.data / "modems" / f"{device_id}.json").get("imei") or "")
            digits = re.sub(r"\D", "", value)
            return digits if len(digits) == 15 else ""

        def family(device_id: str) -> str:
            parts = str(device_id).split("-")
            return "-".join(parts[:2])

        document = read_json(self.device_desired_path)
        configured = document.get("devices")
        if not isinstance(configured, dict):
            return
        for modem in discovered:
            new_id = modem["id"]
            fam = f"{modem['vid']}-{modem['pid']}"
            stale = [device_id for device_id in configured
                     if device_id not in current and family(device_id) == fam]
            if len(stale) != 1:
                continue
            old_id = stale[0]
            old_imei, new_imei = imei(old_id), imei(new_id)
            if not old_imei or not new_imei or old_imei != new_imei:
                continue
            device_metadata_path = self.root / "devices-hardware.json"
            device_metadata = read_json(device_metadata_path)
            metadata_records = device_metadata.get("devices") or {}
            if not isinstance(metadata_records, dict):
                metadata_records = {}
            old_display_name = str(
                (metadata_records.get(old_id) or {}).get("display_name") or "")
            new_display_name = str(
                (metadata_records.get(new_id) or {}).get("display_name") or "")
            if old_display_name and new_display_name and old_display_name != new_display_name:
                # Conflicting labels are operator input. Do not silently choose one while
                # collapsing hardware records, even when the modem identity itself matches.
                continue
            if new_id in configured:
                # Discovery can persist the new USB-path id before its bridge has published
                # the IMEI needed to prove migration.  Once both identity files prove this is
                # the same modem, collapse duplicate records only when their requested policy
                # is identical. Conflicting operator choices remain untouched for review.
                if configured[new_id] != configured[old_id]:
                    continue
                configured.pop(old_id)
            else:
                configured[new_id] = configured.pop(old_id)
            document["devices"] = configured
            document["updated_at"] = int(time.time())
            atomic_json(self.device_desired_path, document)
            hardware_doc = read_json(self.hw_state_path)
            assignments = hardware_doc.get("assignments") or {}
            if old_id in assignments:
                moved = assignments.pop(old_id)
                if new_id not in assignments:
                    moved.update({key: modem[key] for key in (
                        "id", "tty", "usb_path", "usb_generation")
                                  if key in modem})
                    assignments[new_id] = moved
                hardware_doc["assignments"] = assignments
                atomic_json(self.hw_state_path, hardware_doc)
            if old_id in metadata_records:
                old_record = dict(metadata_records.pop(old_id))
                current_record = dict(metadata_records.get(new_id) or {})
                merged_record = {**old_record, **current_record,
                                 "device_type": "modem",
                                 "stable_path": str(modem.get("usb_path") or ""),
                                 "updated_at": int(time.time())}
                if not current_record.get("display_name") and old_record.get("display_name"):
                    merged_record["display_name"] = old_record["display_name"]
                metadata_records[new_id] = merged_record
                device_metadata.update(version=1, updated_at=int(time.time()),
                                       devices=metadata_records)
                atomic_json(device_metadata_path, device_metadata)
            status_doc = read_json(self.device_status_path)
            status_devices = status_doc.get("devices")
            if isinstance(status_devices, dict) and old_id in status_devices:
                status_devices.pop(old_id)
                atomic_json(self.device_status_path, status_doc)
            # The identity document is what proved these are the same hardware, and the
            # control plane builds its device list from every file in that directory. Leaving
            # the old one behind resurrects the id this migration just retired, as a nameless
            # offline device the operator cannot get rid of.
            self.retire_identity_document(old_id, new_id)
            print(f"device id migrated: {old_id} -> {new_id} "
                  f"(same {fam} model and hardware IMEI on a new USB path)", flush=True)

    def retire_identity_document(self, old_id: str, new_id: str) -> None:
        """Drop the retired identity file, keeping whichever document describes the live path."""
        old_path = self.data / "modems" / f"{old_id}.json"
        new_path = self.data / "modems" / f"{new_id}.json"
        try:
            if not new_path.exists() and old_path.exists():
                # The bridge has not published under the new id yet; carry the record over so
                # the IMEI that justified this migration is not lost.
                record = read_json(old_path)
                record["hardware_id"] = new_id
                atomic_json(new_path, record)
            old_path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"could not retire identity document for {old_id}: {exc}", flush=True)

    def vpcd_library(self) -> Path:
        """Return the installed upstream VPCD IFD handler.

        ``MDD_VPCD_LIBRARY`` is primarily a relocatable-install/test hook.  Instance copies
        are deliberately excluded from discovery by looking for the exact upstream basename.
        """
        configured = os.environ.get("MDD_VPCD_LIBRARY", "").strip()
        if configured:
            return Path(configured)
        candidates = list(Path("/usr/local/lib").glob("**/libifdvpcd.so"))
        candidates += list(Path("/usr/lib").glob("**/libifdvpcd.so"))
        return candidates[0] if candidates else Path("/usr/local/lib/libifdvpcd.so")

    def isolated_vpcd_library(self, base: int, config_path: Path) -> Path:
        """Give each modem its own loaded copy of libifdvpcd.

        Upstream libifdvpcd stores its connections in a process-global ``ctx[slot]`` array
        and indexes it with only the low (slot) half of the PC/SC LUN.  If two configured
        readers load the same shared object, their slot 0/1/2 contexts alias: the later
        modem can overwrite the earlier modem even though pcscd still lists both readers and
        every bridge TCP socket remains established.  A distinct shared-object file per base
        port gives the dynamic loader a separate data segment and therefore a separate slot
        array for every modem.
        """
        source = self.vpcd_library()
        directory = Path(os.environ.get(
            "MDD_VPCD_DRIVER_INSTANCE_DIR",
            str(config_path.parent / ".mdd-vpcd-drivers"),
        ))
        target = directory / f"libifdvpcd-mdd-{int(base):04x}.so"
        if self.dry_run:
            return target
        if not source.is_file():
            # The installer already reports a missing driver. Avoid repeating the same
            # warning on every reconciliation cycle while retaining its expected path in
            # the generated definition for when the package is repaired.
            return source
        try:
            source_bytes = source.read_bytes()
            if target.is_file() and target.read_bytes() == source_bytes:
                return target
            directory.mkdir(mode=0o755, parents=True, exist_ok=True)
            os.chmod(directory, 0o755)
            temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
            temporary.write_bytes(source_bytes)
            os.chmod(temporary, 0o755)
            os.replace(temporary, target)
            return target
        except OSError as exc:
            # A single-modem deployment still works with the original library.  Keep the
            # gateway available and make the isolation failure explicit in the journal.
            print(f"could not isolate VPCD driver for port {base}: {exc}; using {source}",
                  flush=True)
            return source

    def reader_stanza(self, modem: dict, base: int, config_path: Path | None = None) -> str:
        config_path = config_path or self.reader_config_path
        library = self.isolated_vpcd_library(base, config_path)
        return (f"FRIENDLYNAME \"VoWiFi Modem {modem['id']}\"\n"
                f"DEVICENAME /dev/null:0x{base:04X}\nLIBPATH {library}\n"
                f"CHANNELID 0x{base:04X}\n")

    def disable_distro_vpcd_reader(self, config_path: Path) -> bool:
        """Move the vsmartcard-vpcd package's own reader definition out of pcscd's way.

        That package ships /etc/reader.conf.d/vpcd: a two-slot "Virtual PCD" reader on
        vpcd's default port, present whether or not any modem is. pcscd cannot register
        it and a modem reader on the same port, and readdir order — not policy — decides
        which one binds, so on some hosts every modem reader silently failed to appear
        while two phantom devices did. Reinstalling the package restores the file, hence
        the check on every pass. It is renamed rather than deleted (pcsc-lite skips dot
        files) so an operator who wants a virtual card back can rename it again.

        Returns True when this pass changed something, so the caller restarts pcscd.
        """
        packaged = config_path.with_name(DISTRO_VPCD_READER)
        if not packaged.is_file() or packaged == config_path:
            return False
        if self.dry_run:
            return True
        disabled = config_path.with_name(DISTRO_VPCD_READER_DISABLED)
        try:
            os.replace(packaged, disabled)
        except OSError as exc:
            self.log(f"could not disable the packaged vpcd reader definition: {exc}")
            return False
        self.log(f"disabled the packaged vpcd reader definition ({packaged} -> {disabled}); "
                 "it collides with this gateway's per-modem virtual readers")
        return True

    @staticmethod
    def reader_config_unreadable(config_path: Path) -> bool:
        """Whether an unprivileged pcscd would be unable to read the reader definitions.

        This service runs with UMask=0077, so a freshly created definition file is 0600
        root. pcscd running as root never noticed; distributions whose pcscd.service drops
        to its own user (Ubuntu 26.04) silently skip the file and no modem reader appears.
        Files written by earlier releases keep that mode, and their content already matches,
        so the mode has to be checked on its own for an upgrade to repair them.
        """
        try:
            return (config_path.stat().st_mode & 0o044) != 0o044
        except OSError:
            return False

    def reconcile_hardware(self, desired: dict, desired_devices: dict,
                           through_modemmanager=False) -> dict:
        hardware = (desired.get("hardware") or {})
        if not hardware.get("auto_detect", True):
            # Nothing is managed, so any retained claim failure describes a past cycle.
            self._claim_evidence, self._degraded, self._unclaimed_since = {}, {}, {}
            self._bridge_failures, self._bridge_started = {}, {}
            return {}
        modems = self.usb_modems(hardware)
        # A replug retires both the grace clock and the degraded verdict, so re-seating a
        # modem is the operator's way to ask for ModemManager to be tried again.
        live_ttys = {modem["tty"] for modem in modems}
        live_ids = {modem["id"] for modem in modems}
        generations = {modem["id"]: str(modem.get("usb_generation") or "")
                       for modem in modems}
        self._unclaimed_since = {tty: seen for tty, seen in self._unclaimed_since.items()
                                 if tty in live_ttys}
        self._degraded = {device_id: reason for device_id, reason in self._degraded.items()
                          if device_id in live_ids}
        self._bridge_failures = {device_id: value for device_id, value
                                 in self._bridge_failures.items() if device_id in live_ids}
        retained_terminal = {
            device_id: value for device_id, value in self._bridge_terminal.items()
            if device_id in live_ids and str(value.get("usb_generation") or "")
            == generations.get(device_id, "")
        }
        if retained_terminal != self._bridge_terminal:
            self._bridge_terminal = retained_terminal
            self._persist_bridge_terminal()
        self.forget_absent_modem_failures(live_ids)
        old = read_json(self.hw_state_path).get("assignments") or {}
        ports = [BASE_VPCD_PORT + i * VPCD_PORT_STRIDE for i in range(VPCD_PORT_SLOTS)]
        # A port saved by a release that started at vpcd's own default is migrated here:
        # keeping it would leave that modem fighting the packaged "Virtual PCD" reader.
        used = {int(v.get("base_port")) for k, v in old.items()
                if k in {m["id"] for m in modems} and int(v.get("base_port") or 0) in ports}
        assignments = {}
        for modem in modems:
            saved = old.get(modem["id"]) or {}
            base = int(saved.get("base_port") or 0)
            if base not in ports:
                base = next(port for port in ports if port not in used)
            used.add(base); assignments[modem["id"]] = {**modem, "base_port": base}
        # Never ask for more slots than the installed driver was compiled with: the count is a
        # build-time constant, and a slot with no socket behind it leaves a bridge thread
        # dialling a port pcscd will never listen on for the life of the process.
        slots = max(1, min(VPCD_CHANNEL_CAPACITY, self.driver_slots(),
                           int(hardware.get("vpcd_slots") or VPCD_CHANNEL_CAPACITY)))
        # Resolved per cycle, not cached: the path is an environment override and tests (and
        # a relocated install) expect a change to take effect without a restart.
        config_path = Path(os.environ.get(
            "MDD_VPCD_READER_CONFIG", "/etc/reader.conf.d/mdd-sim-gateway-modems"))
        self.reader_config_path = config_path
        # Keep reader definitions stable for every detected modem. A capability toggle only
        # starts/stops that modem's bridge; it must not restart pcscd and disturb other lines.
        # Each definition points at its own copy of libifdvpcd because the upstream driver has
        # process-global per-slot state and cannot isolate two modems in one shared object.
        reader_config = "\n".join(
            self.reader_stanza(m, assignments[m["id"]]["base_port"], config_path)
            for m in modems
        )
        legacy_config = config_path.with_name("vowifi-modems")
        legacy_present = legacy_config.exists() and legacy_config != config_path
        distro_disabled = self.disable_distro_vpcd_reader(config_path)
        unreadable = self.reader_config_unreadable(config_path)
        if reader_config != self.last_reader_config or distro_disabled or unreadable:
            if not self.dry_run:
                config_path.parent.mkdir(parents=True, exist_ok=True)
                config_path.write_text(reader_config, encoding="utf-8")
                os.chmod(config_path, 0o644)
                if legacy_present:
                    legacy_config.unlink(missing_ok=True)
                (self.root / "pcsc-maintenance").write_text(str(int(time.time())), encoding="ascii")
                run(["systemctl", "restart", "pcscd.service"])
            self.last_reader_config = reader_config
        elif legacy_present and not self.dry_run:
            # Releases before the orchestrator used a different filename. Remove it
            # even when the new file already matches, otherwise ghost VPCD readers
            # remain after the physical modem is unplugged.
            legacy_config.unlink(missing_ok=True)
            (self.root / "pcsc-maintenance").write_text(str(int(time.time())), encoding="ascii")
            run(["systemctl", "restart", "pcscd.service"])
        # Card access is not a capability. The virtual reader has to hold a card before a
        # line can exist at all — detecting the SIM, verifying its PIN and managing eSIM
        # profiles all go through it — while the VoWiFi switch stays disabled until such a
        # line exists. Tying the bridge to that switch therefore deadlocked every fresh
        # modem, and turning VoWiFi off to run an eSIM operation emptied the reader under
        # it. Bridges follow the hardware instead: every present modem gets one.
        renumbered_stopped: set[str] = set()
        for hwid in list(self.bridges):
            proc = self.bridges[hwid]
            exited = proc.poll() is not None
            # A bridge that has run stably has lived its failure history down.
            if not exited and self._bridge_failures.get(hwid) and \
                    time.time() - self._bridge_started.get(hwid, 0.0) >= BRIDGE_STABLE_SECONDS:
                self._bridge_failures.pop(hwid, None)
            # A bridge that was started on a now-migrated port would keep dialling a socket
            # pcscd no longer listens on, so a port change has to respawn it.
            moved = (hwid in live_ids
                     and self.bridge_ports.get(hwid) != assignments[hwid]["base_port"])
            if not moved and not exited and through_modemmanager and generations.get(hwid):
                cmd = self._bridge_commands.get(hwid) or []
                args = dict(zip(cmd, cmd[1:]))
                old_mm = args.get("--modemmanager")
                if old_mm and args.get("--usb-generation") == generations[hwid]:
                    try:
                        current = self.modemmanager_modem_for_tty(
                            assignments[hwid]["tty"], timeout=MODEMMANAGER_QUERY_TIMEOUT_SECONDS)
                    except (OSError, subprocess.SubprocessError):
                        continue
                    if current and current != old_mm:
                        self.stop_bridge(hwid)
                        renumbered_stopped.add(hwid)
                        self._bridge_started.pop(hwid, None)
                        continue
            if hwid not in live_ids or moved or exited:
                self.bridges.pop(hwid)
                self.bridge_ports.pop(hwid, None)
                started = self._bridge_started.pop(hwid, 0.0)
                if exited and hwid in live_ids and not moved:
                    self._record_bridge_exit(hwid, proc, started)
                if proc.poll() is None: proc.terminate()
        unclaimed = []
        for modem in modems:
            if modem["id"] in self.bridges: continue
            if not self._restore_bridge_exit_evidence(modem):
                continue
            if not self._bridge_retry_due(modem["id"]):
                continue
            if modem["id"] in renumbered_stopped:
                live = next((m for m in self.usb_modems(hardware) if m["id"] == modem["id"]), None)
                if (not live or live.get("usb_generation") != modem["usb_generation"]
                        or live["tty"] != modem["tty"]):
                    self.log(f"SIM bridge deferred: USB device changed during stop for {modem['id']}")
                    continue
            bridge = self.repo / "host" / "vpcd_modem_bridge.py"
            metadata = self.data / "modems" / f"{modem['id']}.json"
            command = [sys.executable, str(bridge), "--modem", modem["tty"], "--slots", str(slots),
                       "--base-port", str(assignments[modem["id"]]["base_port"]),
                       "--metadata-file", str(metadata), "--hardware-id", modem["id"],
                       "--usb-generation", str(modem.get("usb_generation") or "")]
            if through_modemmanager:
                try:
                    mm_modem = self.modemmanager_modem_for_tty(
                        modem["tty"], timeout=MODEMMANAGER_QUERY_TIMEOUT_SECONDS)
                except (OSError, subprocess.SubprocessError) as exc:
                    # A timed-out observation does not prove MM released this AT port.
                    # Keep healthy peers running and never turn uncertainty into a direct
                    # serial takeover or spend a watchdog replacement attempt.
                    self.log(f"SIM bridge deferred: modem ownership query {type(exc).__name__}")
                    continue
                refused = modem["id"] not in renumbered_stopped and self.mm_refusal_logged(modem)
                if mm_modem:
                    self._unclaimed_since.pop(modem["tty"], None)
                    self._degraded.pop(modem["id"], None)
                    command += ["--modemmanager", mm_modem, "--identity-refresh", "60"]
                elif not refused and self.claim_wait(modem["tty"]) < MM_CLAIM_GRACE_SECONDS:
                    self.log(f"waiting for ModemManager to claim {modem['tty']}")
                    unclaimed.append(modem["tty"])
                    continue
                else:
                    unclaimed.append(modem["tty"])
                    if modem["id"] not in self._degraded:
                        why = ("ModemManager logged that it cannot create a modem for it"
                               if refused else
                               f"ModemManager has not claimed it in {int(MM_CLAIM_GRACE_SECONDS)}s")
                        self.log(f"bridging {modem['tty']} over the serial port directly "
                                 f"({why}). VoWiFi works; cellular data and flight mode do "
                                 f"not, because they need a ModemManager modem.")
                    self._degraded[modem["id"]] = (
                        "ModemManager did not create a modem for this hardware, so VoWiFi is "
                        "bridged over the serial port directly. Cellular data and flight mode "
                        "are unavailable until ModemManager claims it.")
            if not self.dry_run:
                if not self.sim_access_recovery.reserve_attempt(modem["id"]):
                    continue
                # Output goes to a file, not the journal: stderr is what names the
                # exception when a bridge dies, stdout is the activity trail the support
                # bundle carries, and a pipe nobody drains would block a healthy bridge.
                with open(self._bridge_stderr_path(modem["id"]), "wb") as sink:
                    self.bridges[modem["id"]] = subprocess.Popen(
                        command, stdout=sink, stderr=subprocess.STDOUT)
                self._bridge_commands[modem["id"]] = list(command)
                self._bridge_started[modem["id"]] = time.time()
                self.bridge_ports[modem["id"]] = assignments[modem["id"]]["base_port"]
        # One capture per cycle rather than one per modem: this is the state an operator has to
        # be asked for by hand today, and asking costs a support round trip. Once a bridge has
        # degraded it holds the port exclusively and nothing further can change, so the capture
        # taken at that moment is retained rather than re-derived on every idle cycle.
        if unclaimed:
            self._claim_evidence = self.claim_evidence(unclaimed)
        elif not self._degraded:
            self._claim_evidence = {}
        atomic_json(self.hw_state_path, {"updated_at": int(time.time()), "assignments": assignments})
        return assignments

    def loop(self):
        self.root.mkdir(parents=True, exist_ok=True)
        # Runs once, before the first pass: a restart that took this process with it can only
        # be completed by the process that comes back.
        self.settle_service_restart()
        while not self.stop:
            # Capture before consuming requests. A request arriving during reconciliation
            # must wake the next pass, not become the baseline for a new idle sleep.
            cycle_inputs = self._input_mtimes()
            self.process_backup_operation_request()
            self.process_service_restart_request()
            # ``control`` does not restart this process, while a full restart can return
            # before HTTPS is ready. Re-check the same operation until the health proof or
            # its bounded deadline, rather than settling only once at process startup.
            self.settle_service_restart()
            self.process_bridge_restart_requests()
            self.retire_obsolete_services()
            self.reconcile_timezone()
            desired = read_json(self.desired_path)
            desired["hardware"] = desired.get("hardware") or read_json(
                self.data / "config.json").get("hardware", {})
            # hardware lives beside proxy in settings; desired v1 publishers may omit it.
            if not desired.get("hardware"):
                try:
                    conf = load_yaml_text((self.data / "config.yaml").read_text())
                    desired["hardware"] = (conf.get("settings") or {}).get("hardware") or {}
                except Exception:
                    pass
            hardware_config = desired.get("hardware") or {}
            self._serial_mode = str(hardware_config.get("modem_backend")
                                    or "auto") == "serial"
            device_rescan = self.process_device_rescan_request()
            discovered = self.usb_modems(desired.get("hardware") or {})
            self.reconcile_usb_candidates(desired.get("hardware") or {})
            self.migrate_device_ids(discovered)
            desired_devices, _migrated = self.desired_devices(discovered)
            present_ids = {modem["id"] for modem in discovered}
            active_desired = {device_id: state for device_id, state in desired_devices.items()
                              if device_id in present_ids}
            plan = self.capability_plan(active_desired)
            cellular_required = self.cellular_backend_needed(plan, present_ids,
                                                             hardware_config)
            # A scoped SIM refresh may temporarily remove the only USB modem. Do not
            # turn that expected gap into a global MM/bridge backend transition.
            cellular_required = cellular_required or any(
                request.get("modem_reset") and request.get("state") not in {"channels_ready", "failed"}
                for request in self._bridge_restarts.values())
            # Standing ModemManager down after a refusal must not reset the modems: it never
            # owned them (no objects), and the reset would re-enumerate USB, retire the very
            # refusal verdicts that justified the stand-down, and restart the whole cycle.
            # The configured serial mode is different: ModemManager may have genuinely held
            # QMI/UIM ownership until this moment, and a modem coming out of that needs the
            # reset before a direct-serial bridge can use it. The unit is also disabled so
            # the next boot does not start-then-stop-then-reset the modems all over again.
            mm_stood_down = (not self._serial_mode
                             and plan["cellular_backend_required"] and not cellular_required)
            line_egress_required = self.country_egress_required(desired, plan)
            test_countries = self.active_exit_tests()
            vowifi_required = line_egress_required or bool(test_countries)
            mm_active = self.service_active("ModemManager.service")
            previous = mm_active
            if self.applied_cellular_backend is None:
                self.applied_cellular_backend = mm_active
            # Reconcile partial service failures as well as user-requested changes, including
            # after a reboot where no in-memory applied state exists.
            switching = mm_active != cellular_required
            assignments = read_json(self.hw_state_path).get("assignments") or {}
            affected = list(active_desired) if switching else []
            disruption = ("shared cellular backend transition recreates every active VoWiFi bridge"
                          if switching else "")
            if switching:
                self.publish_device_status(desired_devices, assignments, transitioning=True,
                                           disruption=disruption, affected_devices=affected)
                try:
                    self.apply_cellular_backend(cellular_required,
                                                reset_modems=not mm_stood_down)
                except Exception as exc:
                    error = str(exc)
                    try:
                        self.apply_cellular_backend(previous)
                    except Exception as rollback_exc:
                        error += f"; rollback failed: {rollback_exc}"
                    self.publish_device_status(desired_devices, assignments, error=error,
                                               disruption=disruption,
                                               affected_devices=affected)
                    self.finish_device_rescan(
                        device_rescan, discovered, assignments, error=error)
                    time.sleep(self.interval)
                    continue

            recovery_blocked = self.process_cellular_recoveries(
                discovered, active_desired, cellular_required)
            self.apply_device_radios(
                discovered, active_desired,
                through_modemmanager=cellular_required,
                blocked_devices=recovery_blocked)
            if cellular_required:
                self.modem_profiles_swept = False
            else:
                # Nothing above ran: every data path is gated on the backend being up.
                self.police_orphaned_modem_profiles()
            # Country egress only exists to carry VoWiFi IKE/ePDG traffic.
            proxy_desired = self.proxy_reconcile_desired(
                desired, line_egress_required, test_countries)
            self.reconcile_proxy(proxy_desired)
            # If any modem needs cellular, ModemManager owns every modem tty. Consequently every
            # enabled VoWiFi bridge (including VoWiFi-only devices) must use its serialized AT
            # command path. Devices with VoWiFi disabled retain an empty PC/SC reader definition
            # for stable enumeration, but never receive a bridge process or usable SIM channel.
            assignments = self.reconcile_hardware(
                desired, active_desired, through_modemmanager=cellular_required)
            if device_rescan:
                self._wait_rescan_bridges_settled(device_rescan, discovered)
            self.finish_bridge_restart_requests(present_ids)
            self.publish_device_status(desired_devices, assignments)
            self.publish_host_diagnostics(discovered, assignments, mm_active,
                                          cellular_required, vowifi_required)
            self.finish_device_rescan(device_rescan, discovered, assignments)
            # Compare what this cycle concluded, not what it observed: timestamps and counters
            # differ every time and would defeat the comparison.
            fingerprint = json.dumps([sorted(present_ids), active_desired, cellular_required,
                                      vowifi_required, mm_active, assignments], sort_keys=True)
            idle = fingerprint == self._last_conclusion
            self._last_conclusion = fingerprint
            self._sleep_for_work(IDLE_INTERVAL_SECONDS if idle else self.interval,
                                 observed_inputs=cycle_inputs)

    def reconcile_usb_candidates(self, hardware: dict):
        """Publish unrecognised modem-like USB devices and run any test the operator asked for.

        Tests run here, before bridges are reconciled, and only on request: sending AT to a
        serial port nobody identified is never done on the gateway's own initiative.
        """
        if self.dry_run:
            return
        known = {(str(p.get("vid", "")).lower(), str(p.get("pid", "")).lower())
                 for p in hardware.get("modem_profiles") or [] if isinstance(p, dict)}
        try:
            candidates = self.usb_candidates.scan(known, run)
            self.modem_probes.process(candidates, log=self.log)
        except Exception as exc:  # never let discovery of extras stop the known modems
            self.log(f"USB candidate scan failed: {exc}")

    def _input_mtimes(self) -> tuple:
        """Cheap change detector for the documents an operator action writes."""
        stamps = []
        for path in (self.desired_path, self.device_desired_path,
                     self.data / "config.yaml", self.reselect_path,
                     self.bridge_restart_request_dir, self.exit_test_request_dir,
                     self.backup_operation_request_path,
                     self.device_rescan_request_path,
                     self.root / "service-restart-request.json", self.modem_probes.request_dir):
            try:
                stamps.append(path.stat().st_mtime)
            except OSError:
                stamps.append(0.0)
        return tuple(stamps) + self._usb_fingerprint()

    @staticmethod
    def _usb_fingerprint() -> tuple:
        """Cheap change detector for the USB tree.

        Plugging a modem in is not a document change, and waiting out the backoff to notice it
        would make the hardware feel unresponsive. The directory mtime moves when a device
        appears or leaves; the entry count catches a same-second replug.
        """
        try:
            usb = Path("/sys/bus/usb/devices")
            return (usb.stat().st_mtime, len(os.listdir(usb)))
        except OSError:
            return (0.0, 0)

    def _sleep_for_work(self, seconds: float, *, observed_inputs: tuple | None = None) -> None:
        """Wait, but wake immediately when an input document changes.

        Backing off must not make the gateway feel unresponsive: a settings save or a line
        start writes one of these files, and noticing that costs a stat rather than the
        fifteen subprocesses a full reconcile spends.
        """
        watched = self._input_mtimes() if observed_inputs is None else observed_inputs
        if any(request.get("state") not in {"channels_ready", "failed"}
               for request in self._bridge_restarts.values()):
            # Neither MM finishing SIM discovery nor a child publishing ready metadata
            # changes our input documents. Poll these in-flight transitions promptly;
            # completed/failed requests return to the normal idle cadence.
            seconds = min(seconds, BRIDGE_RECOVERY_POLL_SECONDS)
        if any(value.get("state") not in {"ready", "failed", "cancelled",
                                          "waiting_flight_mode"}
               for value in self._cellular_recoveries.values()):
            seconds = min(seconds, BRIDGE_RECOVERY_POLL_SECONDS)
        if read_json(self.root / "service-restart-status.json").get("state") == "running":
            seconds = min(seconds, BRIDGE_RECOVERY_POLL_SECONDS)
        if any(deadline > time.time() for _key, deadline in self._capability_poll.values()):
            seconds = min(seconds, BRIDGE_RECOVERY_POLL_SECONDS)
        deadline = time.time() + seconds
        poll_interval = min(self.interval, INPUT_WAKE_POLL_SECONDS)
        while not self.stop:
            if self._input_mtimes() != watched:
                return
            if any(proc.poll() is not None for proc in self.bridges.values()):
                return
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            if self._stop_event.wait(min(poll_interval, max(0.1, remaining))):
                return

    def request_stop(self):
        """Publish the PC/SC maintenance window before bridge teardown can begin.

        The signal handler must do this immediately.  Waiting for ``loop()`` to leave its
        reconciliation/sleep cycle creates a race where the control plane sees all virtual
        readers disappear first and removes an otherwise healthy VoWiFi engine container.
        """
        self.stop = True
        self._stop_event.set()
        if self.bridges:
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / "pcsc-maintenance").write_text(str(int(time.time())), encoding="ascii")

    def close(self):
        # A service restart tears down/recreates bridge children. Tell the card monitor this is
        # planned enumeration churn so it does not interpret the brief disappearance as a user
        # unplug and stop otherwise healthy line containers. request_stop() is idempotent and is
        # repeated here for non-signal exits.
        self.request_stop()
        if self.singbox and self.singbox.poll() is None: self.singbox.terminate()
        if self.xray and self.xray.poll() is None: self.xray.terminate()
        self.stop_bridges()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--state", type=Path,
                        default=Path(os.environ.get("MDD_STATE_DIR", "/etc/mdd-sim-gateway")))
    parser.add_argument("--backup", type=Path,
                        default=Path(os.environ.get(
                            "MDD_BACKUP_DIR", "/var/backups/mdd-sim-gateway")))
    parser.add_argument("--interval", type=float, default=3)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    app = Orchestrator(args.data.resolve(), args.repo.resolve(), args.interval, args.dry_run,
                       state=args.state.resolve(), backup=args.backup.resolve())
    signal.signal(signal.SIGTERM, lambda *_: app.request_stop())
    signal.signal(signal.SIGINT, lambda *_: app.request_stop())
    try: app.loop()
    finally: app.close()


if __name__ == "__main__":
    main()
