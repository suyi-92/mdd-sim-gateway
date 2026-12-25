"""
engine.py - Per-SIM engine container lifecycle via the Docker SDK.

Each instance runs one `mdd-sim-gateway/engine` container that owns its ePDG tunnel + Asterisk.
The manager renders instance.json, starts/stops/recreates the container with the right
mounts/caps/ports, and reads the engine's runtime status files (bind-mounted run dir):
the swu_ike daemon publishes swu_status.json {state: CONNECTED} for tunnel state.

PC/SC: Engine containers are pcscd clients — they mount the host pcscd socket (/run/pcscd)
and the host distribution's matching client library. pcsc-lite rejects incompatible IPC
protocol revisions with SCARD_E_SERVICE_STOPPED, so a separately pinned container client is
not sufficient even though the public WinSCard ABI remains stable.
"""
from __future__ import annotations

from datetime import datetime
import ipaddress
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
import time

import docker

from . import config as cfg, egress, engine_retirement, sysinfo
from .egress_contract import ENGINE_LABEL

log = logging.getLogger("mdd.engine")

# A saved SIM owns neither an Engine slot nor host ports. Admission is serialized
# across worker threads, while slow egress/PCSC/Docker work remains per-line so an
# unrelated stop is never queued behind every pending start.
_resource_lock = threading.RLock()
_line_locks: dict[str, threading.RLock] = {}
_starting: dict[str, dict | None] = {}


def _line_lock(iid: str):
    with _resource_lock:
        return _line_locks.setdefault(str(iid), threading.RLock())


def _runtime_resources(client, exclude_iid: str = "") -> tuple[set[str], set[int]]:
    """Docker is authoritative after Control restarts; failed inspection fails closed.

    Include Created/restarting/paused containers and in-flight starts. An exited
    container holds no published ports. Saved blocks of inactive SIMs are ignored.
    Only inspect containers; never remove one to manufacture capacity.
    """
    active = set(_starting)
    reserved: set[int] = set()
    saved = {str(x["id"]): x for x in cfg.list_instances()}
    prefix = container_name("")
    for container in client.containers.list(all=True, filters={"name": prefix}):
        if not container.name.startswith(prefix) or not _owned(container):
            continue
        if container.status in {"exited", "dead"}:
            continue
        iid = container.name[len(prefix):]
        active.add(iid)
        if iid == exclude_iid:
            continue
        block = (saved.get(iid) or {}).get("ports")
        if block:
            reserved.update(cfg._block_ports(block))
        # Saved settings can change before a restart retires the old generation.
        # Always include its actual published ports as well as the saved block.
        bindings = (container.attrs.get("HostConfig") or {}).get("PortBindings") or {}
        for values in bindings.values():
            for binding in values or []:
                value = str(binding.get("HostPort") or "")
                if value:
                    reserved.add(int(value))
    for iid, block in _starting.items():
        if iid != exclude_iid and block:
            reserved.update(cfg._block_ports(block))
    return active, reserved


def suggest_ports() -> dict:
    with _resource_lock:
        _, reserved = _runtime_resources(_client())
        return cfg.alloc_ports_auto({"instances": {}}, reserved_ports=reserved)


def _allocate_start_ports(inst: dict, client) -> dict:
    iid = str(inst["id"])
    with _resource_lock:
        _, reserved = _runtime_resources(client, exclude_iid=iid)
        try:
            if inst.get("port_mode") == "manual":
                block = cfg.ports_from_sip_base(
                    {"instances": {}}, int(inst.get("sip_port") or 0), reserved_ports=reserved)
            else:
                block = inst.get("ports")
                if (not block or max(cfg._block_ports(block)) > cfg.MAX_USER_PORT
                        or not cfg._block_free(block, reserved)):
                    block = cfg.alloc_ports_auto({"instances": {}}, reserved_ports=reserved)
        except (ValueError, TypeError, KeyError) as exc:
            raise cfg.PortAllocationError("No free port block is available for this line") from exc
        # Reserve before releasing the admission lock. Docker has not bound them yet.
        _starting[iid] = block
        cfg.update_instance_ports(iid, block)
        return {**inst, "ports": block}

# Bounded so a line that rebuilds every two minutes cannot fill a Pi's SD card. Only the
# recent tail is diagnostically useful.
DIAGNOSTIC_RECORDS = 200
LIFECYCLE_RECORDS = 500
LIFECYCLE_EVENTS = {
    "recovery_scheduled", "recovery_blocked", "recovery_started", "recovery_failed",
    "recovery_succeeded", "recovery_cancelled", "vowifi_disabled",
    # Docker's restart policy restarted the engine without the manager asking it to, i.e. the
    # engine process died on its own. reason_code carries how it left (engine_exit /
    # engine_signal / unknown) as reported by the entrypoint supervisor.
    "engine_restarted",
    # A start/reprovision refused by the PIN/identity preflight before the engine ran.
    # reason_code carries the closed code (no_card / pin_required / pin_invalid /
    # card_mismatch / card_unreadable); the ICCID itself never enters this public record.
    "preflight_blocked",
}
_LIFECYCLE_REASON = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LIFECYCLE_INSTANCE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_diagnostic_jsonl_lock = threading.Lock()
_lifecycle_jsonl_lock = threading.Lock()
# Asterisk writes colour escapes even when captured to a file; strip them so the stored
# record stays greppable.
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Lines worth keeping from a container that is about to be destroyed: the IMS registration
# exchange and the reasons Asterisk gives for not completing it. Matching on words such as
# "registration" or the endpoint name pulls in DEBUG chatter instead — nearly every debug
# line names res_pjsip_outbound_registration.c — which then crowds the real evidence out of
# the bounded tail. Match protocol lines and operator-visible failures only.
_SIP_EVIDENCE = re.compile(
    r"SIP/2\.0 \d{3}"                       # response status line
    r"|^(?:REGISTER|INVITE|MESSAGE|SUBSCRIBE) sip:"   # request line
    r"|No response received"                # the registration timed out with no answer
    r"|(?:[Ff]atal|[Tt]emporal) response '\d+'"
    r"|'\d+' [Ff]atal response"
    r"|\b\d{3} Forbidden fatal response"    # Asterisk forbidden_retry_interval rejection line
    r"|VoLTE re-registration rejected with '\d+'"  # VoLTE re-REGISTER 5xx fallback notice
    r"|VoLTE re-registration challenged with '\d+'"  # VoLTE re-REGISTER 401 rekey fallback notice
    r"|VoLTE transport shut down(?: or unmonitored)? during '\d+'"  # dead-transport fallback notice
    r"|VoLTE registration send failed"      # local VoLTE send/reset failure backoff warning
    r"|Failed to schedule registration"     # local timer-scheduling failure warning
    r"|Failed to create authenticated REGISTER request"
    r"|transport '[^']+' failed"            # the tunnel died under an established transport
    r"|Status: \w+"                         # Asterisk's own registration verdict
    r"|Security-Client:"
    r"|Failed to authenticate"
    r"|[Uu]nable to register")
# A DEBUG line only earns its place when it carries an actual SIP status line.
_DEBUG_LINE = re.compile(r"\bDEBUG\b")
_DISPLAY_TIMESTAMP = re.compile(
    r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{4}\] ")
_DOCKER_TIMESTAMP = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2}) (.*)$")
_ASTERISK_TIMESTAMP = re.compile(r"^\[[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\]\s*")
# Enough to cover a full REGISTER exchange plus the failures around it.
SIP_EVIDENCE_LINES = 40

# Engine processes share one physical USIM through host pcscd.  Replacing a running container
# with ``remove(force=True)`` kills PIN keeping / IKE / IMS-AKA in the middle of an APDU and then
# lets the replacement reopen the reader immediately.  SCR Prime can report "card absent or
# mute" in that window and VMware users then have to detach and reattach the whole USB device.
# Give the old generation a normal TERM window and, once all of its PC/SC sockets are gone, a
# short reader quiet period before the next generation starts.
PCSC_RELEASE_SETTLE_SECONDS = 2.0

DATA_DIR = cfg.DATA_DIR
IMAGE = os.environ.get("MDD_ENGINE_IMAGE", "mdd-sim-gateway/engine")
PCSCD_SOCK = os.environ.get("MDD_PCSCD_DIR", "/run/pcscd")
MANAGED_LABEL = "io.mdd-sim-gateway.managed"
CONTAINER_PCSCLITE_LIBRARY = "/usr/lib64/libpcsclite.so.1"


def _host_pcsclite_library() -> str:
    """Return the trusted distro client that matches the host pcscd IPC protocol.

    Only a root-owned, non-writable x86_64 ELF file listed by Debian's ``libpcsclite1``
    package is accepted. The real file is mounted read-only; symlink resolution happens on
    the host before Docker sees the source path, so a later link swap cannot redirect a
    running container mount.
    """
    try:
        result = subprocess.run(
            ["dpkg-query", "-L", "libpcsclite1"],
            check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("cannot enumerate the host libpcsclite1 package") from exc

    candidates = []
    for listed in result.stdout.splitlines():
        if not re.fullmatch(r"/(?:usr/)?lib/[^\n]*/libpcsclite\.so\.1(?:\.\d+)*", listed):
            continue
        resolved = os.path.realpath(listed)
        try:
            metadata = os.stat(resolved)
            with open(resolved, "rb") as stream:
                header = stream.read(20)
        except OSError:
            continue
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or
                metadata.st_mode & 0o022):
            continue
        # ELF64, little-endian, EM_X86_64. All supported guests are x86_64.
        if (header[:6] != b"\x7fELF\x02\x01" or len(header) < 20 or
                int.from_bytes(header[18:20], "little") != 62):
            continue
        candidates.append(resolved)
    candidates = sorted(set(candidates))
    if len(candidates) != 1:
        raise RuntimeError("host libpcsclite1 does not expose one trusted x86_64 client library")
    return candidates[0]


def _owned(container) -> bool:
    labels = (container.attrs.get("Config") or {}).get("Labels") or {}
    image = str((container.attrs.get("Config") or {}).get("Image") or "")
    return labels.get(MANAGED_LABEL) == "true" or image.startswith("mdd-sim-gateway/")


_docker_client = None
_docker_client_lock = threading.Lock()


def _client():
    """Reuse the Docker HTTP connection pool instead of rebuilding it on every status sample."""
    global _docker_client
    if _docker_client is None:
        with _docker_client_lock:
            if _docker_client is None:
                _docker_client = docker.from_env(environment={"DOCKER_HOST": "unix:///var/run/docker.sock"}, timeout=30)
    return _docker_client


def close_client():
    """Release the shared Docker client during control-plane shutdown."""
    global _docker_client
    with _docker_client_lock:
        client, _docker_client = _docker_client, None
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


def container_name(iid: str) -> str:
    return f"mdd-sim-gateway-engine-{iid}"














def _instance_paths(iid: str):
    base = os.path.join(DATA_DIR, "instances", str(iid))
    os.makedirs(os.path.join(base, "run"), exist_ok=True)
    os.makedirs(os.path.join(base, "logs"), exist_ok=True)
    # VMware Control is a native systemd process, so its data path is already the host path
    # Docker must bind; no container-to-host path translation is needed.
    return base, base


def _clear_runtime_state(base: str):
    """Remove observations owned by the previous engine process.

    Runtime files are bind-mounted outside the container and therefore survive a container
    recreation.  Keeping an old CONNECTED marker makes the new process look online before it
    has completed IKE and IMS registration.
    """
    run_dir = os.path.join(base, "run")
    for name in ("swu_status.json", "pcscf", "pcscf.applied", "pin_status.json",
                 "usim_status.json", "engine.env", "swu.ctl", "media.json", "media.nft",
                 "media.iptables"):
        try:
            os.unlink(os.path.join(run_dir, name))
        except FileNotFoundError:
            pass


def _tail_lines(path: str, limit: int) -> list[str]:
    try:
        with open(path, errors="replace") as handle:
            return handle.read().splitlines()[-limit:]
    except OSError:
        return []


_IKE_RETRY = re.compile(r"\b(?:retransmit|retransmission)\s+\d+/\d+\b", re.IGNORECASE)


def ike_retry_count(log_text: str) -> int:
    """Count numbered transmissions, excluding configuration and failure summaries."""
    return len(_IKE_RETRY.findall(log_text))


def _charon_evidence(base: str) -> dict:
    """Summarise IKE health from the tunnel log.

    Retransmits and outright IKE timeouts are the signature of a lossy country exit, which
    looks identical to a carrier problem from the status machine's point of view.
    """
    lines = _tail_lines(os.path.join(base, "run", "charon.log"), 400)
    last_state = ""
    for line in reversed(lines):
        bare = _DISPLAY_TIMESTAMP.sub("", line, count=1)
        if bare.startswith("STATE ") or "tunnel CONNECTED" in bare:
            last_state = line.strip()
            break
    return {"available": bool(lines),
            "retransmits": ike_retry_count("\n".join(lines)),
            "timeouts": sum(1 for line in lines if "TIMEOUT" in line),
            "last_state": last_state, "tail": lines[-40:]}


def ike_evidence(iid: str) -> dict:
    """Retransmit/timeout counts for one line, without building a whole diagnostic snapshot.

    The failover policy needs to know whether the tunnel's own signalling was answered; it
    runs on the freeze path, where reading the container's logs would be far too heavy.
    """
    base, _host_base = _instance_paths(str(iid))
    return _charon_evidence(base)


def registration_failure_evidence(log_tail: str) -> dict:
    """Classify the newest concrete REGISTER failure and retain its SIP response code.

    Asterisk reports both as "Rejected", but they are different events: a "Fatal response
    '403'" is the IMS refusing this line, while "No response received" is the IMS no longer
    hearing it — on this gateway almost always an ESP session the carrier aged out while
    the IKE side still answered keepalives. The newest marker in the log decides.
    """
    for line in reversed(log_tail.splitlines()):
        low = line.lower()
        # The real Asterisk message says "on registration attempt", not "on REGISTER
        # attempt".  ``registration`` does not contain the substring ``register``, so the
        # old extra guard made this production path unreachable.  This exact marker is emitted
        # by outbound registration's timeout path and is already the evidence retained by
        # _SIP_EVIDENCE.  A Docker log read failure is returned as "error: ...", which
        # deliberately does not match and therefore remains on the conservative slow path.
        if "no response received" in low:
            return {"kind": "unanswered"}
        match = (
            re.search(r"(?:fatal|temporal) response '(\d+)'", low)
            or re.search(r"'(\d+)' fatal response", low)
            or re.search(r"\b(\d{3})\s+forbidden fatal response", low)
            or re.search(r"volte re-registration challenged with '(\d+)'", low)
            or re.search(r"volte re-registration rejected with '(\d+)'", low)
        )
        if match:
            return {"kind": "rejected", "sip_status": int(match.group(1))}
        if ("volte registration send failed" in low
                or "volte transport shut down" in low
                or "failed to schedule registration" in low
                or "failed to create authenticated register request" in low):
            return {"kind": "local_failure"}
    return {"kind": "unknown"}


def _sip_evidence(raw: str) -> list[str]:
    """Keep the SIP protocol lines and registration failures from a container log."""
    kept = []
    for line in raw.splitlines():
        line = _ANSI.sub("", line).rstrip()
        bare = _DISPLAY_TIMESTAMP.sub("", line, count=1)
        if not _SIP_EVIDENCE.search(bare):
            continue
        if _DEBUG_LINE.search(bare) and "SIP/2.0" not in bare:
            continue
        kept.append(line)
    return kept[-SIP_EVIDENCE_LINES:]


def _egress_evidence(inst: dict) -> dict:
    """Which exit node this line was using when it failed."""
    try:
        country = egress.line_country(inst)
        current = (egress.status().get("exits") or {}).get(country) or {}
        return {"country": country, "node": current.get("node", ""),
                "selection": current.get("selection", ""),
                "candidate_count": current.get("candidate_count"),
                "ready": current.get("ready")}
    except Exception:
        return {}


def _host_evidence() -> dict:
    """The host conditions that can take every line down at once, plus what they mean."""
    try:
        snapshot = sysinfo.collect(DATA_DIR)
        return {"alerts": [item["code"] for item in sysinfo.alerts(snapshot)],
                "throttling": snapshot.get("throttling") or {},
                "undervoltage": snapshot.get("undervoltage") or {},
                "temperature_c": snapshot.get("temperature_c"),
                "load": (snapshot.get("load") or {}).get("per_core"),
                "memory": snapshot.get("memory") or {},
                "network": snapshot.get("network") or {}}
    except Exception:
        return {}


def _append_bounded_jsonl(path: str, record: dict, limit: int,
                          lock: threading.Lock, *, create_parent: bool = True) -> None:
    """Atomically append one record while retaining only a bounded tail."""
    if create_parent:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with lock:
        keep = max(0, int(limit) - 1)
        lines = _tail_lines(path, keep) if keep else []
        lines.append(json.dumps(record, ensure_ascii=False, sort_keys=True))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
        os.replace(tmp, path)


def _append_diagnostic(base: str, record: dict):
    _append_bounded_jsonl(
        os.path.join(base, "logs", "diagnostics.jsonl"), record, DIAGNOSTIC_RECORDS,
        _diagnostic_jsonl_lock)


def valid_lifecycle_reason(value: object) -> bool:
    """One shared validator for producers and the persistence boundary."""
    return bool(_LIFECYCLE_REASON.fullmatch(str(value or "")))


def record_lifecycle(iid: str, event: str, *, reason_code: str = "", **facts) -> None:
    """Persist one recovery decision without exporting identifiers or exception text.

    This is intentionally a closed schema.  Free-form exception strings, paths, hardware ids
    and subscriber identifiers must never enter a file intended for public support bundles.
    """
    event = str(event or "")
    reason_code = str(reason_code or "")
    iid = str(iid or "")
    if event not in LIFECYCLE_EVENTS:
        raise ValueError("invalid lifecycle event")
    if not _LIFECYCLE_INSTANCE.fullmatch(iid):
        raise ValueError("invalid lifecycle instance")
    if reason_code and not valid_lifecycle_reason(reason_code):
        raise ValueError("invalid lifecycle reason code")
    record = {"ts": int(time.time()), "instance": iid, "event": event}
    if reason_code:
        record["reason_code"] = reason_code
    for key in ("retry_count", "delay_seconds"):
        if key in facts and facts[key] is not None:
            record[key] = max(0, int(facts[key]))
    # The SIP response code behind a reg_rejected freeze (e.g. 403). A bare code is
    # support-safe and is exactly what distinguishes a carrier refusal from a dead tunnel.
    if facts.get("sip_status") is not None:
        record["sip_status"] = max(0, min(999, int(facts["sip_status"])))
    for key in ("card_present", "imei_valid", "imei_source_matches", "iccid_matches"):
        if key in facts and facts[key] is not None:
            record[key] = bool(facts[key])
    base = os.path.join(DATA_DIR, "instances", iid)
    # A lifecycle record may only extend an existing line directory.  Creating it here would
    # resurrect deleted/unknown ids and violate the API's "delete history" guarantee.
    if not os.path.isdir(base):
        return
    _append_bounded_jsonl(
        os.path.join(base, "logs", "lifecycle.jsonl"), record, LIFECYCLE_RECORDS,
        _lifecycle_jsonl_lock, create_parent=False)
    from . import stability
    stability.event(iid, event, reason_code=reason_code, **facts)


def capture_diagnostics(iid: str, inst: dict, base: str, reason: str):
    """Persist the evidence that recreating the container is about to destroy.

    Container logs and Asterisk's live registration view disappear with ``remove()``. A line
    stuck in the health policy's rebuild loop destroys its own evidence every couple of
    minutes, which is precisely when that evidence is needed. Never raises: a failed capture
    must not block the rebuild it is documenting.
    """
    try:
        record = {"ts": int(time.time()), "instance": str(iid), "reason": reason,
                  "registration": registration_state(iid),
                  "pcscf": read_pcscf(iid) or "",
                  "charon": _charon_evidence(base),
                  "egress": _egress_evidence(inst),
                  # A brown-out takes out the USB-attached NIC, the modem and the reader at
                  # once, and reaches the status machine as a tunnel that simply stopped
                  # passing traffic. Recorded here so that cause is visible beside the effect
                  # instead of being reconstructed from a shell session days later.
                  "host": _host_evidence()}
        for name in ("swu_status.json", "usim_status.json", "pin_status.json"):
            record[name[:-5]] = read_run_json(iid, name) or {}
        tail = logs(iid, 600)
        record["sip"] = _sip_evidence(tail)
        # The bare "Rejected" registration string cannot say WHY (issue #33 shipped a bundle
        # whose SIP response code was already rotated away); keep the classified verdict and
        # its numeric status code beside it. Digits-only, so redaction passes it through.
        record["registration_evidence"] = registration_failure_evidence(tail)
        _append_diagnostic(base, record)
    except Exception as exc:  # noqa
        log.warning("diagnostic capture failed for instance %s: %s", iid, exc)


def _retire_container(container, *, settle_pcsc: bool = False) -> bool:
    engine_retirement.retire(container)
    if settle_pcsc:
        time.sleep(PCSC_RELEASE_SETTLE_SECONDS)
    return True


def start(inst: dict, settings: dict, dev_mounts: bool = False, reason: str = "rebuild"):
    with engine_retirement.line_lock(DATA_DIR, inst["id"]):
        return start_locked(inst, settings, dev_mounts, reason)


def start_locked(inst, settings, dev_mounts, reason, expected_container_id=None):
    """(Re)create and start the engine container for an instance."""
    iid = str(inst["id"])
    with _line_lock(iid):
        with _resource_lock:
            active, _ = _runtime_resources(_client())
            # Read the current setting after waiting for admission, not a stale
            # settings object captured by a queued caller.
            if not cfg.line_allowed(iid, active):
                raise cfg.LineLimitError("The simultaneous running line limit has been reached")
            _starting[iid] = None
        try:
            return _start_reserved(inst, settings, dev_mounts, reason, expected_container_id)
        finally:
            with _resource_lock:
                _starting.pop(iid, None)


def _start_reserved(inst: dict, settings: dict, dev_mounts: bool, reason: str,
                    expected_container_id=None):
    iid = str(inst["id"])
    # Fail closed before creating the container when country routing is enabled. The host-side
    # orchestrator confirms that this carrier's outer ePDG address is routed through the selected
    # country TUN; inner IMS/SIP/RTP then stays inside the resulting IPsec tunnel.
    line_egress = egress.ensure_line(inst, settings) or {}
    extra_hosts = {"host.docker.internal": "host-gateway"}
    proxy_enabled = bool((settings.get("proxy") or {}).get("enabled"))
    if proxy_enabled and line_egress.get("mode") not in {"direct", "legacy"}:
        epdg_host = egress.epdg_for(inst)
        addresses = []
        for value in line_egress.get("addresses") or []:
            try:
                address = ipaddress.IPv4Address(str(value))
            except ipaddress.AddressValueError:
                continue
            if address.is_global:
                addresses.append(str(address))
        if not epdg_host or not addresses:
            raise egress.EgressError(
                "country exit did not publish a public ePDG address for the Engine")
        # The Engine inherits Docker's DNS, which may reach the same resolver that produced a
        # Clash Fake-IP on the host. Pin this one container to
        # the real address the orchestrator just routed through the selected country exit.
        extra_hosts[epdg_host] = sorted(set(addresses))[0]
    base, host_base = _instance_paths(iid)
    client = _client()
    # Retire any existing generation before reusing its host PC/SC reader.  Do not force-delete
    # the normal replacement path: a second config save can arrive while the first generation is
    # still authenticating and an abrupt kill leaves some USB readers mute.
    try:
        old = client.containers.get(container_name(iid))
    except docker.errors.NotFound:
        old = None
    if old is not None:
        if not _owned(old):
            raise engine_retirement.RetirementError(f"refusing to replace foreign container {old.name}")
        if expected_container_id is not None and old.id != expected_container_id:
            raise engine_retirement.RetirementError("Recovery belongs to an older engine.")
        # Only a replacement destroys evidence; a first start has none to keep.
        capture_diagnostics(iid, inst, base, reason)
        _retire_container(old, settle_pcsc=True)
    inst = _allocate_start_ports(inst, client)
    ports = inst["ports"]
    cfg.write_instance_json(inst, settings)
    _clear_runtime_state(base)

    volumes = {
        os.path.join(host_base, "instance.json"): {"bind": "/config/instance.json", "mode": "ro"},
        os.path.join(host_base, "logs"): {"bind": "/logs", "mode": "rw"},
        os.path.join(host_base, "run"): {"bind": "/run/mdd-sim-gateway", "mode": "rw"},
        PCSCD_SOCK: {"bind": "/run/pcscd", "mode": "rw"},
    }
    host_pcsclite = _host_pcsclite_library()
    volumes[host_pcsclite] = {"bind": CONTAINER_PCSCLITE_LIBRARY, "mode": "ro"}
    # The image has no timezone, so every engine log (IKE, Asterisk) was stamped in UTC while
    # the timeline, the WebUI and the operator's shell read local time. Correlating a rekey or
    # a teardown with an outage meant doing the offset in your head. Give the container the
    # host's zone; nothing parses these timestamps, so this is display only.
    # VMware editions support only systemd Linux guests, where /etc/localtime is part of the
    # base system. Bind it unconditionally so Engine timestamps match Control and the operator.
    volumes["/etc/localtime"] = {"bind": "/etc/localtime", "mode": "ro"}
    # TLS cert for the local SIP-TLS / WebRTC (WSS 8089) transport. An explicit cert in
    # settings.tls wins; otherwise fall back to the control plane's own self-signed cert
    # (generated by run.py under $MDD_DATA/certs) so the engine's WSS listener always has
    # a cert — without it Asterisk fails to bind 8089 and the browser softphone can't connect.
    # Control runs natively on the host, so DATA_DIR is also the Engine bind-mount source.
    tls = settings.get("tls", {})
    configured_cert = str(tls.get("cert_path") or "")
    configured_key = str(tls.get("key_path") or "")
    cert_host = key_host = None
    if configured_cert and os.path.exists(configured_cert) and \
            configured_key and os.path.exists(configured_key):
        cert_host = os.path.abspath(configured_cert)
        key_host = os.path.abspath(configured_key)
    else:
        # self-signed pair written by run.py: $MDD_DATA/certs/self-signed.{crt,key}
        ss_crt = os.path.join(DATA_DIR, "certs", "self-signed.crt")
        ss_key = os.path.join(DATA_DIR, "certs", "self-signed.key")
        if os.path.exists(ss_crt) and os.path.exists(ss_key):
            cert_host = os.path.join(DATA_DIR, "certs", "self-signed.crt")
            key_host = os.path.join(DATA_DIR, "certs", "self-signed.key")
        else:
            log.warning("no TLS cert available for engine %s WSS/8089 — browser softphone will "
                        "not connect until a cert exists (control plane cert at %s missing)", iid, ss_crt)
    if cert_host and key_host:
        volumes[cert_host] = {"bind": "/etc/asterisk/certificate.crt", "mode": "ro"}
        volumes[key_host] = {"bind": "/etc/asterisk/certificate.key", "mode": "ro"}

    if dev_mounts:
        eng = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "engine")
        for f in ["pin_keeper.py", "ami_usim.py", "render.py", "notify.py", "swu_ike.py",
                  "log_capture.py", "vowifi_trace.py", "supervise.py"]:
            volumes[os.path.join(eng, f)] = {"bind": f"/usr/local/bin/{f}", "mode": "ro"}
        volumes[os.path.join(eng, "entrypoint.sh")] = {"bind": "/entrypoint.sh", "mode": "ro"}
        volumes[os.path.join(eng, "templates")] = {"bind": "/opt/mdd-sim-gateway/templates", "mode": "ro"}

    # SIP signalling uses the authenticated same-origin WebSocket proxy.
    # No SIP or WebSocket listener is published to the host.
    port_bindings = {}
    # AMI grants system/command/originate. The manager dials the container bridge directly, so a
    # host mapping is unnecessary in normal operation and costs another docker-proxy. Keep the
    # loopback-only mapping as an explicit diagnostic option.
    if (settings.get("debug") or {}).get("ami", False):
        port_bindings[f"{5038}/tcp"] = ("127.0.0.1", ports.get("ami", 5038))
    # RTP range
    rtp_start = ports.get("rtp_start", 10000)
    for p in range(rtp_start, rtp_start + cfg.rtp_span(ports)):
        port_bindings[f"{p}/udp"] = p

    # Split create/start so a Docker start failure (most commonly a late host-port collision)
    # leaves us holding the exact container generation that failed. containers.run() raises
    # before returning it, which previously stranded a same-name container in Created state and
    # made every retry fail with a name conflict.
    c = client.containers.create(
        IMAGE,
        name=container_name(iid),
        cap_add=["NET_ADMIN"],
        devices=["/dev/net/tun:/dev/net/tun:rwm"],
        volumes=volumes,
        ports=port_bindings,
        restart_policy={"Name": "unless-stopped"},
        labels={MANAGED_LABEL: "true", "io.mdd-sim-gateway.component": "engine"},
        environment={
            "MDD_ID": iid,
            "SWU_LIVENESS_PERIOD": str(inst.get("liveness_period", 0)),
            "SWU_TUN_MTU": str(cfg.vowifi_mtu(settings)),
        },
        sysctls={
            "net.ipv6.conf.all.accept_ra": "0",
            "net.ipv6.conf.default.accept_ra": "0",
            "net.ipv6.conf.all.autoconf": "0",
            "net.ipv6.conf.default.autoconf": "0",
            "net.ipv6.conf.all.use_tempaddr": "0",
            "net.ipv6.conf.default.use_tempaddr": "0",
        },
        extra_hosts=extra_hosts,
    )
    try:
        c.start()
    except Exception:
        try:
            c.reload()
            state = (c.attrs.get("State") or {})
            if not state.get("Running") and state.get("Status") == "created":
                c.remove()
                log.warning("removed failed Created engine container %s", c.name)
        except Exception as cleanup_exc:  # noqa
            log.warning("could not clean failed engine container %s: %s", c.name, cleanup_exc)
        raise
    log.info("started engine container %s", c.name)
    return c.id


def stop(iid: str, expected_container_id: str | None = None):
    with engine_retirement.line_lock(DATA_DIR, iid):
        return _stop_locked(iid, expected_container_id)


def _stop_locked(iid, expected_container_id=None):
    with engine_retirement.docker_shutdown_errors():
        try:
            c = _client().containers.get(container_name(iid))
        except docker.errors.NotFound:
            return False
    if not _owned(c):
        raise engine_retirement.RetirementError(f"refusing to remove foreign container {c.name}")
    if expected_container_id and str(c.id) != str(expected_container_id):
        log.info("not stopping replacement engine %s (expected generation %s, found %s)",
                 iid, expected_container_id, c.id)
        return False
    engine_retirement.retire(c)
    return True


def capture_and_stop(iid: str, inst: dict, reason: str,
                     expected_container_id: str | None = None) -> bool:
    """Snapshot a failing line, then remove its container.

    The health policy gives up by stopping the container and only rebuilds it after a
    cooldown, so by the time ``start()`` runs there is nothing left to read. This is the
    path that destroys the evidence in practice, and it is also the exact moment worth
    recording: the policy has just concluded the line cannot register.

    Blocking (Docker exec + log read); callers on the event loop must use a worker thread.
    """
    with engine_retirement.line_lock(DATA_DIR, iid):
        if expected_container_id is not None:
            try:
                current = _client().containers.get(container_name(iid))
                if not _owned(current):
                    raise engine_retirement.RetirementError(f"refusing to inspect foreign container {current.name}")
                if str(current.id) != str(expected_container_id):
                    return False
            except docker.errors.NotFound:
                return False
        base, _ = _instance_paths(iid)
        capture_diagnostics(iid, inst, base, reason)
        return _stop_locked(iid, expected_container_id)


def delete_instance_data(iid: str) -> bool:
    """Remove one deleted line's rendered config, runtime markers and bounded logs."""
    root = os.path.realpath(os.path.join(DATA_DIR, "instances"))
    target = os.path.realpath(os.path.join(root, str(iid)))
    if os.path.dirname(target) != root:
        raise ValueError("invalid instance id")
    if not os.path.isdir(target):
        return False
    shutil.rmtree(target)
    return True


def is_running(iid: str) -> bool:
    return container_runtime(iid)["running"]


def container_runtime(iid: str) -> dict:
    """Return running state and bridge address from one Docker inspect operation."""
    try:
        c = _client().containers.get(container_name(iid))
        running = c.status == "running"
        ip = None
        if running:
            for network in c.attrs.get("NetworkSettings", {}).get("Networks", {}).values():
                if network.get("IPAddress"):
                    ip = network["IPAddress"]
                    break
        return {"running": running, "ip": ip, "container_id": getattr(c, "id", None),
                "restart_count": int(c.attrs.get("RestartCount") or 0),
                "started_at": (c.attrs.get("State") or {}).get("StartedAt", "")}
    except docker.errors.NotFound:
        return {"running": False, "ip": None, "container_id": None}





def last_engine_exit(iid: str) -> dict:
    """Read the native supervisor evidence; retain the historical upstream fallback."""
    base, _ = _instance_paths(iid)
    for relative in ("stability-asterisk.jsonl", "asterisk/supervisor.jsonl"):
        path = os.path.join(base, "logs", relative)
        try:
            for line in reversed(_tail_lines(path, 40)):
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("event") != "asterisk_exited":
                    continue
                if "signal_code" in record:
                    record = {**record, "disposition": "signal" if record["signal_code"] else "exit",
                              "signal": record["signal_code"], "rc": record.get("exit_code", 0)}
                return record
        except OSError:
            continue
    return {}


def container_ip(iid: str) -> str | None:
    return container_runtime(iid)["ip"]


def read_run_json(iid: str, name: str) -> dict | None:
    path = os.path.join(DATA_DIR, "instances", str(iid), "run", name)
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def request_ims_restart(iid: str, expected_container_id: str) -> str:
    """Ask only the observed generation's supervisor; never recreate a SIM container."""
    try:
        container = _client().containers.get(container_name(iid))
        if container.id != expected_container_id or container.status != "running":
            return ""
        rc, output = container.exec_run(["python3", "/usr/local/bin/asterisk_supervisor.py",
                                         "--request", "reg_unanswered"])
        ticket = output.decode(errors="replace").strip()
        return ticket if rc == 0 and re.fullmatch(r"[0-9a-f]{32}", ticket) else ""
    except Exception:
        return ""


def read_pcscf(iid: str) -> str | None:
    path = os.path.join(DATA_DIR, "instances", str(iid), "run", "pcscf")
    try:
        with open(path) as f:
            v = f.read().strip()
            return v or None
    except Exception:
        return None


def tunnel_installed(iid: str) -> bool:
    """True if the ims tunnel is up: the swu_ike daemon writes run/swu_status.json
    {state: CONNECTED} once the SWu (ePDG) IPsec tunnel is established."""
    st = read_run_json(iid, "swu_status.json")
    return st is not None and st.get("state") == "CONNECTED"


def exec_cli(iid: str, command: str) -> str:
    try:
        c = _client().containers.get(container_name(iid))
        rc, out = c.exec_run(["asterisk", "-rx", command])
        return out.decode(errors="replace") if isinstance(out, bytes) else str(out)
    except Exception as e:  # noqa
        return f"error: {e}"


def registration_state(iid: str) -> str:
    """Read IMS registration through the local Asterisk CLI.

    Some IMS-patched Asterisk builds accept AMI's PJSIPShowRegistrationsDetailed action but
    never complete it. Treating that management timeout as a carrier failure eventually stops
    an otherwise healthy line. The CLI is the authoritative local view and has proven reliable
    on those same builds.
    """
    client = None
    try:
        # Use a short-lived client with an HTTP read timeout. Asterisk's remote CLI can block
        # behind an IMS TCP connect; the normal shared helper intentionally has no global Docker
        # timeout, so using it here would leave one worker thread behind on every status poll.
        client = docker.from_env(environment={"DOCKER_HOST": "unix:///var/run/docker.sock"}, timeout=5)
        container = client.containers.get(container_name(iid))
        rc, raw = container.exec_run(["asterisk", "-rx", "pjsip show registrations"])
        output = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
    except Exception:
        return "unknown"
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
    if re.search(r"\bRejected\b", output, re.I):
        return "Rejected"
    if re.search(r"\bUnregistered\b", output, re.I):
        return "Unregistered"
    if re.search(r"\bRegistered\b", output):
        return "Registered"
    return "unknown"


def _format_docker_logs(raw: str, local_tz=None) -> str:
    """Render Docker's per-record UTC time in the same local format as the IKE log."""
    rendered = []
    for line in raw.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        ending = line[len(content):]
        match = _DOCKER_TIMESTAMP.match(content)
        if not match:
            rendered.append(line)
            continue
        zone = "+00:00" if match.group(2) == "Z" else match.group(2)
        event_time = datetime.fromisoformat(match.group(1) + zone)
        event_time = event_time.astimezone(local_tz) if local_tz else event_time.astimezone()
        message = _ASTERISK_TIMESTAMP.sub("", match.group(3), count=1)
        rendered.append("[%s] %s%s" % (
            event_time.strftime("%Y-%m-%d %H:%M:%S%z"), message, ending))
    return "".join(rendered)


def logs(iid: str, tail: int = 200, since=None) -> str:
    try:
        c = _client().containers.get(container_name(iid))
        # Docker records the emission time for every physical stdout/stderr line. Request that
        # source timestamp rather than stamping at page-refresh time, then normalize it to the
        # same local display format as charon.log.
        kwargs = {"tail": tail, "timestamps": True}
        if since is not None:
            # docker SDK accepts an int (unix ts) or datetime; used by the SMS delivery
            # watcher to read only the lines emitted after a send.
            kwargs["since"] = since
        raw = c.logs(**kwargs).decode(errors="replace")
        return _format_docker_logs(raw)
    except Exception as e:  # noqa
        return f"error: {e}"


def charon_log(iid: str, tail: int = 200) -> str:
    """Recent SWu tunnel (IKE) log lines from the instance run dir. The file is named
    charon.log for control-plane/WebUI compatibility (the log-view key is 'charon')."""
    path = os.path.join(DATA_DIR, "instances", str(iid), "run", "charon.log")
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-tail:])
    except Exception:
        return ""


def usim_status(iid: str) -> dict:
    return read_run_json(iid, "usim_status.json") or {}
