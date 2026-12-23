"""Safe diagnostics and bounded maintenance helpers for the unified WebUI."""
from __future__ import annotations

import io
import json
import os
from collections import deque
from pathlib import Path
import re
import secrets
import stat
import threading
import time
import zipfile

import docker
import yaml

from . import config as cfg
from . import store, vowifi_trace


_SECRET_KEYS = re.compile(
    r"pin|puk|password|secret|token|credential|api_key|imsi|iccid|imei|msisdn|eid|"
    r"carrier_identity|gid1|gid2|\bspn\b|subscription|proxy_url|webhook_url|headers?|"
    r"activation|matching_id|confirmation|smdp|ims_home_domain",
    re.I,
)
_SAFE_DIAGNOSTIC_KEYS = {"imei_valid", "iccid_valid", "imei_source_matches"}
_LONG_DIGITS = re.compile(r"(?<!\d)\+?\d{10,40}(?!\d)")
_URL = re.compile(r"\b(?:https?|socks5h?)://[^\s\"'<>]+", re.I)
_ACTIVATION_CODE = re.compile(r"\bLPA:1\$[^\s\"'<>]+", re.I)
_HEX_BLOB = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{24,}(?![0-9A-Fa-f])")
_KEY_MATERIAL = re.compile(
    r"(?:\b(?:CK|IK|MK|XKEY|KENCR|KAUT|MSK|EMSK|SKEYSEED|SK_[A-Z_]+|"
    r"NONCE|RAND|AUTN|AUTS|RES)\b\s*(?::|=|\s)\s*(?:0x)?[0-9A-Fa-f]{8,}\b|"
    r"\bDIFFIE[- ]HELLMAN KEY\b)",
    re.I,
)
_MULTILINE_SECRET = re.compile(
    r"(?:IKEv2 DECRYPTION TABLE|ESP SA INFO|received decoded message|DECRYPTED DATA)", re.I
)


def _path_secret(path: tuple[str, ...]) -> bool:
    """Fields whose generic names become private only in a specific document context."""
    if not path:
        return False
    key = path[-1]
    if _SECRET_KEYS.search(key) or key in {"profile_id", "proxy_profile_id"}:
        return True
    if "egress" in path and key in {"node", "pinned_node", "candidates"}:
        return True
    if "network" in path and "addresses" in path and key == "address":
        return True
    if len(path) >= 3 and path[0:2] == ("proxy", "profiles") \
            and key in {"name", "value", "server", "username", "outbound_tag"}:
        return True
    if "feishu" in path and "channels" in path and key in {"name", "url", "secret"}:
        return True
    return False


def redact(value, key: str = "", path: tuple[str, ...] = ()):
    current = path + ((key,) if key else ())
    # These closed-schema booleans describe whether evidence exists without carrying the
    # identity itself. A malformed/non-boolean value remains secret by key name.
    if current and current[-1] in _SAFE_DIAGNOSTIC_KEYS and isinstance(value, bool):
        return value
    if _path_secret(current):
        return "<redacted>" if value not in (None, "", [], {}) else value
    if isinstance(value, dict):
        # Profile ids are operator-controlled labels and can themselves name a provider or
        # account. Keep the number and shape of entries without exporting those labels.
        if current == ("proxy", "profiles"):
            return {f"profile-{index}": redact(v, path=current + ("[]",))
                    for index, v in enumerate(value.values(), 1)}
        return {str(k): redact(v, str(k), current) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, path=current + ("[]",)) for v in value]
    if isinstance(value, str):
        value = _ACTIVATION_CODE.sub("<redacted-activation-code>", value)
        value = _URL.sub("<redacted-url>", value)
        value = _LONG_DIGITS.sub("<redacted-number>", value)
        return _HEX_BLOB.sub("<redacted-secret>", value)
    return value


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-.") or "gateway"


def redact_log(text: str) -> str:
    """Redact a plain log file line by line.

    Blanking the whole line is right here: an unlabelled key row carries nothing else, and a
    log line that mentions key material is not worth reconstructing. ``redact_jsonl`` exists
    because that trade is wrong for a structured record.
    """
    lines = []
    redact_following = 0
    decoded = False
    for line in text.splitlines():
        if decoded and re.search(r"\[swu_ike\] received EAP: code=\d+", line):
            redact_following = 0
        decoded = False
        if redact_following:
            lines.append("<redacted cryptographic material>")
            redact_following -= 1
        elif _MULTILINE_SECRET.search(line):
            lines.append("<redacted cryptographic material>")
            # Wireshark IKE/ESP tables emit two unlabelled key rows after the heading.
            redact_following = 2
            decoded = "received decoded message" in line.lower()
        elif _KEY_MATERIAL.search(line):
            lines.append("<redacted cryptographic material>")
        else:
            lines.append(str(redact(line)))
    return "\n".join(lines)


def _redact_record(value, key: str = "", path: tuple[str, ...] = ()):
    """Redact inside a diagnostic record, blanking only the strings that carry key material.

    Same rules as ``redact_log``, applied per string rather than per line. A captured log tail
    is a list of log lines, so each element gets exactly the treatment it would have got in
    its own file, and the registration/SIP/host evidence beside it survives.
    """
    current = path + ((key,) if key else ())
    if current and current[-1] in _SAFE_DIAGNOSTIC_KEYS and isinstance(value, bool):
        return value
    if _path_secret(current):
        return "<redacted>" if value not in (None, "", [], {}) else value
    if isinstance(value, dict):
        return {str(k): _redact_record(v, str(k), current) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_record(item, path=current + ("[]",)) for item in value]
    if isinstance(value, str):
        if _MULTILINE_SECRET.search(value) or _KEY_MATERIAL.search(value):
            return "<redacted cryptographic material>"
        return redact(value, path=current)
    return value


def redact_jsonl(text: str) -> str:
    """Redact a JSON-lines diagnostic file record by record.

    One record is one line, so ``redact_log``'s line rules blank an entire record — and, via
    the two-line lookahead, the two records after it — as soon as any captured log tail inside
    it mentions key material. The engine's own tunnel log says ``received decoded message`` on
    every fragmented exchange, so in practice that wiped every record of the one file written
    specifically to outlive a rebuild loop (see ``engine.capture_diagnostics``). Redact the
    parsed structure instead; a record that will not parse still falls back to the line rules.
    """
    lines = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            lines.append(redact_log(line))
            continue
        lines.append(json.dumps(_redact_record(record), ensure_ascii=False, sort_keys=True))
    return "\n".join(lines)


CALL_EVENTS = ("call_out", "call_result", "ussd")
# The dialplan's closed vocabulary for which side ended a call ([hangup-by]).
HANGUP_BY = ("carrier", "local", "gateway")
# Asterisk's own log lines at WARNING/ERROR, e.g. "[Sep 21 22:06:43] WARNING[2987][C-00000009]".
_ASTERISK_PROBLEM = re.compile(r"\b(?:WARNING|ERROR)\[\d+\]")
_SIP_USERINFO = re.compile(r"\b(sips?|tel):[^\s@;<>\"',]+@", re.I)
_TEL_URI = re.compile(r"\btel:[^\s;<>\"',]+", re.I)
CALL_EVENT_SCAN_LINES = 20_000
SUPPORT_BUNDLE_MAX_BYTES = 10 * 1024 * 1024
# Leave space for ZIP metadata, the manifest and compression overhead. The final archive is
# still measured and pruned below; this budget keeps that fallback exceptional.
SUPPORT_BUNDLE_CONTENT_BYTES = 8 * 1024 * 1024

_MDD_IMAGE_PREFIXES = ("mdd-sim-gateway/engine:",)
_CURRENT_IMAGE_TAGS = {
    "mdd-sim-gateway/engine:latest",
}


def _managed_image(image) -> bool:
    tags = [str(tag) for tag in (getattr(image, "tags", None) or [])]
    attrs = getattr(image, "attrs", None) or {}
    labels = ((attrs.get("Config") or {}).get("Labels") or {})
    return labels.get("io.mdd-sim-gateway.managed") == "true" or any(
        tag.startswith(_MDD_IMAGE_PREFIXES) for tag in tags)


def _image_layer_bytes(report: dict) -> int:
    usage = report.get("ImageUsage") or {}
    return max(0, int(usage.get("TotalSize") or report.get("LayersSize") or 0))


def prune_old_mdd_images() -> dict:
    """Delete unused MDD history while preserving current/base and every live container.

    This is deliberately separate from automatic one-generation rollback retention: an
    administrator invokes it when free space matters more than one-click rollback. Removing by
    image ID with ``force=True`` drops historical aliases together, but only after the ID has
    been excluded from every container and every stable current/base tag.
    """
    client = docker.from_env(environment={"DOCKER_HOST": "unix:///var/run/docker.sock"}, timeout=30)
    try:
        before = _image_layer_bytes(client.df())
        protected_ids = {
            str(container.image.id) for container in client.containers.list(all=True)
            if getattr(container, "image", None) is not None
        }
        images = client.images.list(all=True)
        for image in images:
            if any(tag in _CURRENT_IMAGE_TAGS for tag in (image.tags or [])):
                protected_ids.add(str(image.id))
        candidates = [image for image in images
                      if _managed_image(image) and str(image.id) not in protected_ids]
        removed = 0
        for image in candidates:
            client.images.remove(str(image.id), force=True, noprune=False)
            removed += 1
        after = _image_layer_bytes(client.df())
    except docker.errors.DockerException as exc:
        raise RuntimeError(f"could not remove old MDD images: {exc}") from exc
    finally:
        try:
            client.close()
        except docker.errors.DockerException:
            pass
    return {"ok": True, "removed_images": removed,
            "space_reclaimed_bytes": max(0, before - after)}


def prune_dangling_build_cache() -> dict:
    """Remove only dangling Docker builder records and report the reclaimed bytes.

    Legacy builder records have no MDD ownership labels. This deliberately mirrors
    ``docker builder prune`` without ``--all``: images, containers, volumes, and reusable
    cache records remain untouched.
    """
    client = docker.from_env(environment={"DOCKER_HOST": "unix:///var/run/docker.sock"}, timeout=30)
    try:
        # ``all=False`` is Docker's dangling-only builder prune. Unlike image prune, the
        # build/prune API does not accept a ``dangling`` filter (Docker 28 returns HTTP 400).
        result = client.api.prune_builds(all=False) or {}
    except docker.errors.DockerException as exc:
        raise RuntimeError(f"could not prune Docker build cache: {exc}") from exc
    finally:
        try:
            client.close()
        except docker.errors.DockerException:
            pass
    return {"ok": True, "space_reclaimed_bytes": max(
        0, int(result.get("SpaceReclaimed") or 0))}


def call_event_evidence(text: str) -> str:
    """Extract just enough of the engine's call events to check a service-code verdict.

    The UI's verdict for a dialled service code ("the carrier does not support this code",
    "the carrier refused it") is derived from the Q.850 cause on call_result, and that cause
    is recorded ONLY here. Without it a user's report cannot be checked against what the
    carrier actually said — the bundle showed the conclusion but never the evidence.

    The whole file cannot be shipped: it also carries dialled subscriber numbers and message
    bodies, and the key-name redaction rules do not reach them because they sit inside an
    `args` array. So keep the diagnosis and drop the identity — a service code is a carrier's
    own public number and is precisely what has to be diagnosable, whereas a number a user
    dialled is not, and neither is the text of a reply.
    """
    out = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        event = str(record.get("event") or "")
        if event not in CALL_EVENTS:
            continue
        args = [str(a) for a in (record.get("args") or [])]
        # call_result is "<direction> <peer> <dialstatus> <cause>"; the others lead with peer.
        peer_at = 1 if (event == "call_result" and args and args[0] in ("in", "out")) else 0
        if peer_at < len(args) and not any(ch in args[peer_at] for ch in "*#"):
            args[peer_at] = "<number>"
        if event == "call_result" and peer_at == 1 and len(args) > 4 \
                and args[4] not in HANGUP_BY:
            args[4] = "<unknown>"
        if event == "ussd" and len(args) > 1:
            # That a reply arrived, and how big it was, answers the question. Its text can
            # carry account details and answers nothing.
            args[1] = f"<{len(args[1])} bytes>"
        safe = {"instance": record.get("instance"), "event": event, "args": args}
        if isinstance(record.get("ts"), (int, float)):
            safe["ts"] = int(record["ts"])
        out.append(json.dumps(safe, ensure_ascii=False, sort_keys=True))
    return "\n".join(out)


def asterisk_problem_lines(text: str) -> str:
    """Asterisk's WARNING/ERROR lines, with every SIP/tel identity taken out.

    The whole `messages` log cannot ship: its NOTICE lines name the subscriber's IMS public
    identity on every registration. But an answered call that drops at once leaves its only
    explanation here — a rejected SDP answer, a failed bridge, a media error — and without it
    a report reading ANSWER/16 cannot be told apart from the carrier simply hanging up. So keep
    the problem lines and drop the identity: the user part of any SIP/tel URI is replaced
    before the generic redactor (long digit runs, hex blobs, key material) runs over the rest.
    """
    out = []
    for line in text.splitlines():
        if not _ASTERISK_PROBLEM.search(line):
            continue
        line = _SIP_USERINFO.sub(lambda m: f"{m.group(1)}:<user>@", line)
        out.append(_TEL_URI.sub("tel:<number>", line))
    return redact_log("\n".join(out)) if out else ""


SERVICE_RESTART_SCOPES = ("control", "services", "host")
# The orchestrator polls a few times a minute; a request still sitting here after this long
# means nothing is consuming it, not that it is slow.
_RESTART_PICKUP_SECONDS = 60
# A full service restart normally tears the API down within seconds. If the detached systemd
# job never does so, keep the browser from waiting forever on a stale ``running`` document.
_RESTART_RUNNING_SECONDS = {"control": 120, "services": 300, "host": 1800}
_SERVICE_RESTART_LOCK = threading.Lock()
_DEVICE_RESCAN_PICKUP_SECONDS = 60
_DEVICE_RESCAN_RUNNING_SECONDS = 120
_DEVICE_ID = re.compile(r"[A-Za-z0-9_.-]{1,160}\Z")


def _service_restart_paths() -> tuple[Path, Path]:
    root = Path(cfg.DATA_DIR) / "orchestrator"
    return root / "service-restart-request.json", root / "service-restart-status.json"


def _device_rescan_paths() -> tuple[Path, Path]:
    root = Path(cfg.DATA_DIR) / "orchestrator"
    return root / "device-rescan-request.json", root / "device-rescan-status.json"


def _write_private_json(path: Path, value: dict):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def request_service_restart(scope: str) -> dict:
    """Publish a service-restart request for the active deployment executor to carry out.

    The request file keeps the API contract identical between the Pi host orchestrator and the
    container executor. Both detach the operation that eventually stops this process.
    """
    if scope not in SERVICE_RESTART_SCOPES:
        return {"ok": False, "error_code": "restart.error.invalid_scope"}
    # A container may restart the project containers through the already-mounted Docker
    # socket, but rebooting the NAS remains a host administration action. Do not emulate it
    # with a privileged helper container or a host namespace escape.
    request_path, status_path = _service_restart_paths()
    with _SERVICE_RESTART_LOCK:
        current = service_restart_status()
        if current.get("state") in {"requested", "running"}:
            if current.get("scope") == scope:
                return {"ok": True, **current}
            return {"ok": False, "error_code": "restart.error.busy",
                    "operation_id": current.get("operation_id", "")}
        now = int(time.time())
        operation_id = secrets.token_hex(8)
        request = {"operation_id": operation_id, "scope": scope, "requested_at": now}
        # Reset the visible status first so the previous restart's outcome cannot be read as
        # this one's while the orchestrator is still picking the request up.
        _write_private_json(status_path, {
            **request, "state": "requested", "updated_at": now})
        _write_private_json(request_path, request)
        return {"ok": True, **request, "state": "requested", "updated_at": now}


def perform_container_service_restart(scope: str, client=None) -> dict:
    """Consume a restart request and restart only named, ownership-checked MDD containers."""
    request_path, status_path = _service_restart_paths()
    request = _read_json(request_path)
    if str(request.get("scope") or "") != scope or scope not in {"control", "services"}:
        result = {"state": "failed", "scope": scope,
                  "error_code": "restart.error.invalid_scope", "updated_at": int(time.time())}
        _write_private_json(status_path, result)
        return result
    try:
        request_path.unlink()
    except OSError:
        pass
    running = {"state": "running", "scope": scope, "executor": "container",
               "updated_at": int(time.time())}
    _write_private_json(status_path, running)
    own_client = client is None
    docker_client = client
    names = {
        "control": os.environ.get("MDD_CONTROL_CONTAINER", "mdd-sim-gateway-control"),
        "hardware": os.environ.get("MDD_HARDWARE_CONTAINER", "mdd-sim-gateway-hardware"),
        "egress": os.environ.get("MDD_EGRESS_CONTAINER", "mdd-sim-gateway-egress"),
    }
    order = ["control"] if scope == "control" else ["egress", "hardware", "control"]
    try:
        if docker_client is None:
            docker_client = docker.from_env()
        containers = []
        for component in order:
            container = docker_client.containers.get(names[component])
            labels = (container.attrs.get("Config") or {}).get("Labels") or {}
            if (labels.get("io.mdd-sim-gateway.managed") != "true"
                    or labels.get("io.mdd-sim-gateway.component") != component):
                raise RuntimeError(f"refusing to restart unowned {component} container")
            containers.append((component, container))
        control_container = next(container for component, container in containers
                                 if component == "control")
        for component, container in containers:
            if component == "control":
                continue
            if component == "hardware":
                marker = Path(cfg.DATA_DIR) / "orchestrator" / "pcsc-maintenance"
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(str(int(time.time())), encoding="ascii")
            container.restart(timeout=30)
        # Docker cancels a synchronous restart when its caller lives in the target container:
        # the daemon stops Control (and therefore the HTTP client driving the request) before
        # it reaches the start half. A short-lived sibling performs the final restart instead.
        target_name = json.dumps(names["control"])
        helper = (
            "import time,docker\n"
            "time.sleep(1)\n"
            "client=docker.from_env()\n"
            f"target=client.containers.get({target_name})\n"
            "labels=(target.attrs.get('Config') or {}).get('Labels') or {}\n"
            "assert labels.get('io.mdd-sim-gateway.managed') == 'true'\n"
            "assert labels.get('io.mdd-sim-gateway.component') == 'control'\n"
            "target.restart(timeout=30)\n")
        docker_client.containers.run(
            # docker-py shell-splits a string command before sending it to the daemon.
            # Keep the complete Python program as the one argument consumed by ``-c``.
            control_container.image.id, command=[helper], entrypoint=["python", "-c"],
            detach=True, auto_remove=True, network_mode="none",
            healthcheck={"test": ["NONE"]},
            volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"}},
            labels={"io.mdd-sim-gateway.managed": "true",
                    "io.mdd-sim-gateway.component": "restart-helper"},
            name=f"mdd-sim-gateway-restart-{time.time_ns()}")
        return running
    except Exception as exc:  # noqa: Docker exposes several backend-specific exception types
        result = {**running, "state": "failed", "error_code": "restart.error.failed",
                  "error": str(exc)[:400], "updated_at": int(time.time())}
        _write_private_json(status_path, result)
        return result
    finally:
        if own_client and docker_client is not None:
            try:
                docker_client.close()
            except Exception:  # noqa
                pass


def settle_container_service_restart() -> dict:
    """This Control process coming back proves its container restart completed."""
    _request_path, status_path = _service_restart_paths()
    status = _read_json(status_path)
    if (status.get("state") == "running" and status.get("executor") == "container"
            and status.get("scope") in {"control", "services"}):
        status = {**status, "state": "success", "updated_at": int(time.time())}
        _write_private_json(status_path, status)
    return status


def service_restart_status() -> dict:
    """Progress of the requested restart, as published by the host orchestrator."""
    request_path, status_path = _service_restart_paths()
    status = _read_json(status_path)
    status.setdefault("state", "idle")
    requested_at = int(_read_json(request_path).get("requested_at") or 0) \
        if request_path.exists() else 0
    if requested_at:
        status["requested"] = True
        # An unconsumed request means the orchestrator is not picking work up (stopped, or
        # never installed) — say so instead of leaving the page waiting for a restart that is
        # never going to happen.
        if time.time() - requested_at > _RESTART_PICKUP_SECONDS:
            status["state"] = "stalled"
            status["error_code"] = "restart.error.not_picked_up"
    elif (status.get("state") == "running"
          and isinstance(status.get("updated_at"), (int, float))
          and time.time() - float(status["updated_at"]) >
          _RESTART_RUNNING_SECONDS.get(str(status.get("scope") or ""), 120)):
        # The request was consumed, but a detached restart job that exits before touching the
        # services cannot be completed by settle_service_restart(). Persist the failure so a
        # later unrelated orchestrator restart cannot misreport this attempt as successful.
        status.update(state="failed", error_code="restart.error.failed",
                      updated_at=int(time.time()))
        _write_private_json(status_path, status)
    status.pop("orchestrator_pid", None)
    return status


def request_device_rescan(device_id: str = "", device_type: str = "") -> dict:
    """Ask the root orchestrator to rebuild every hardware discovery backend."""
    device_id = str(device_id or "")
    device_type = str(device_type or "")
    if bool(device_id) != bool(device_type):
        raise ValueError("device id and type must be provided together")
    if device_id and (not _DEVICE_ID.fullmatch(device_id)
                      or device_type not in {"modem", "reader"}):
        raise ValueError("invalid device rediscovery target")
    scope = "device" if device_id else "all"
    request_path, status_path = _device_rescan_paths()
    current = device_rescan_status()
    if current.get("state") in {"requested", "running"}:
        if (current.get("scope") == scope
                and str(current.get("device_id") or "") == device_id):
            return {"ok": True, **current}
        raise RuntimeError("another hardware rediscovery is already running")
    now = int(time.time())
    operation_id = secrets.token_hex(8)
    request = {"operation_id": operation_id, "requested_at": now,
               "scope": scope, "device_id": device_id, "device_type": device_type}
    _write_private_json(status_path, {**request, "state": "requested", "updated_at": now})
    _write_private_json(request_path, request)
    return {"ok": True, **request, "state": "requested", "updated_at": now}


def device_rescan_status() -> dict:
    """Return bounded progress for the all-device rediscovery operation."""
    request_path, status_path = _device_rescan_paths()
    status = _read_json(status_path)
    status.setdefault("state", "idle")
    request = _read_json(request_path)
    try:
        requested_at = int(request.get("requested_at") or 0)
    except (TypeError, ValueError):
        requested_at = 0
    now = time.time()
    if requested_at:
        status.update(requested=True,
                      operation_id=str(request.get("operation_id") or
                                       status.get("operation_id") or ""))
        if now - requested_at > _DEVICE_RESCAN_PICKUP_SECONDS:
            status.update(state="failed", error_code="rescan.error.not_picked_up",
                          updated_at=int(now))
            _write_private_json(status_path, status)
    elif (status.get("state") == "running"
          and isinstance(status.get("updated_at"), (int, float))
          and now - float(status["updated_at"]) > _DEVICE_RESCAN_RUNNING_SECONDS):
        status.update(state="failed", error_code="rescan.error.failed",
                      updated_at=int(now))
        _write_private_json(status_path, status)
    # Never expose arbitrary fields written into the shared runtime directory.
    return {key: status[key] for key in (
        "state", "operation_id", "requested_at", "updated_at", "requested",
        "error_code", "scope", "device_id", "device_type", "modems_detected",
        "pcsc_active", "modemmanager_active")
            if key in status}


_BACKUP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}\.tar\.gz\Z")
_BACKUP_OPERATION_ID = re.compile(r"[0-9a-f]{16}\Z")
_BACKUP_ACTIVE_STATES = {"requested", "launching", "running"}
_BACKUP_REQUEST_LOCK = threading.Lock()


def _managed_directory(environment: str, default: str) -> Path:
    """Resolve one installer-owned directory without accepting aliases or symlinks."""
    raw = os.environ.get(environment, default)
    if not raw or not os.path.isabs(raw) or raw == "/" or any(ch.isspace() for ch in raw):
        raise RuntimeError(f"invalid managed directory: {environment}")
    path = Path(raw)
    try:
        canonical = path.resolve(strict=True)
    except OSError as exc:
        raise RuntimeError(f"managed directory is unavailable: {environment}") from exc
    metadata = path.stat(follow_symlinks=False)
    if (path != canonical or path.is_symlink() or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077):
        raise RuntimeError(f"managed directory is unsafe: {environment}")
    return path


def _backup_operation_paths() -> tuple[Path, Path]:
    request = Path(cfg.DATA_DIR) / "orchestrator" / "backup-operation-request.json"
    state = _managed_directory("MDD_STATE_DIR", "/etc/mdd-sim-gateway")
    return request, state / "backup-operation-status.json"


def _backup_pair(name: str) -> tuple[Path, os.stat_result]:
    """Return one private regular archive from the configured backup directory."""
    if not _BACKUP_NAME.fullmatch(str(name or "")):
        raise ValueError("invalid backup name")
    root = _managed_directory("MDD_BACKUP_DIR", "/var/backups/mdd-sim-gateway")
    archive = root / name
    checksum = root / f"{name}.sha256"
    archive_metadata = None
    for path in (archive, checksum):
        try:
            metadata = path.stat(follow_symlinks=False)
        except OSError as exc:
            raise ValueError("backup archive and checksum are both required") from exc
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077):
            raise ValueError("backup archive permissions are unsafe")
        if path == archive:
            archive_metadata = metadata
    assert archive_metadata is not None
    return archive, archive_metadata


def list_local_backups() -> list[dict]:
    """List only complete, private backup pairs; never expose an arbitrary host path."""
    root = _managed_directory("MDD_BACKUP_DIR", "/var/backups/mdd-sim-gateway")
    result = []
    for entry in os.scandir(root):
        if not _BACKUP_NAME.fullmatch(entry.name):
            continue
        try:
            _path, metadata = _backup_pair(entry.name)
        except (OSError, RuntimeError, ValueError):
            continue
        result.append({
            "name": entry.name,
            "size_bytes": int(metadata.st_size),
            "created_at": int(metadata.st_mtime),
            "kind": "pre-update" if entry.name.startswith("pre-update-") else "manual",
        })
    return sorted(result, key=lambda item: (item["created_at"], item["name"]), reverse=True)


def backup_operation_status() -> dict:
    """Return a closed, non-sensitive view of the detached backup/restore worker."""
    request_path, status_path = _backup_operation_paths()
    value = _read_json(status_path)
    state = str(value.get("state") or "idle")
    operation_id = str(value.get("operation_id") or "")
    action = str(value.get("action") or "")
    backup_name = str(value.get("backup_name") or "")
    if (state not in {"idle", "requested", "launching", "running", "success", "failed"}
            or (operation_id and not _BACKUP_OPERATION_ID.fullmatch(operation_id))
            or (action and action not in {"create", "restore"})
            or (backup_name and not _BACKUP_NAME.fullmatch(backup_name))):
        return {"state": "failed", "error_code": "backup.error.invalid_status"}
    result = {key: value[key] for key in ("updated_at",) if isinstance(value.get(key), int)}
    result.update({"state": state})
    if operation_id:
        result["operation_id"] = operation_id
    if action:
        result["action"] = action
    if backup_name:
        result["backup_name"] = backup_name
    error_code = str(value.get("error_code") or "")
    if re.fullmatch(r"backup\.error\.[a-z_]+", error_code):
        result["error_code"] = error_code
    requested_at = int(value.get("updated_at") or 0)
    if state == "requested" and request_path.exists() and time.time() - requested_at > 60:
        result.update(state="failed", error_code="backup.error.not_picked_up")
    elif state in {"launching", "running"} and time.time() - requested_at > 4 * 3600:
        result.update(state="failed", error_code="backup.error.stalled")
    return result


def request_backup_operation(action: str, backup_name: str = "") -> dict:
    """Publish one fixed local backup or restore request for the host orchestrator."""
    if action not in {"create", "restore"}:
        raise ValueError("unknown backup operation")
    with _BACKUP_REQUEST_LOCK:
        request_path, status_path = _backup_operation_paths()
        current = backup_operation_status()
        if current.get("state") in _BACKUP_ACTIVE_STATES or request_path.exists():
            raise RuntimeError("another backup or restore operation is already running")
        operation_id = secrets.token_hex(8)
        now = int(time.time())
        if action == "create":
            backup_name = time.strftime("mdd-data-%Y%m%dT%H%M%SZ", time.gmtime(now)) \
                + f"-{operation_id}.tar.gz"
            root = _managed_directory("MDD_BACKUP_DIR", "/var/backups/mdd-sim-gateway")
            for path in (root / backup_name, root / f"{backup_name}.sha256"):
                if path.exists() or path.is_symlink():
                    raise RuntimeError("the generated backup name already exists")
        else:
            _backup_pair(backup_name)
        request = {
            "operation_id": operation_id,
            "action": action,
            "backup_name": backup_name,
            "requested_at": now,
        }
        status = {**request, "state": "requested", "updated_at": now}
        _write_private_json(status_path, status)
        try:
            _write_private_json(request_path, request)
        except OSError:
            _write_private_json(status_path, {
                **status, "state": "failed", "error_code": "backup.error.request_failed",
            })
            raise
        return {"ok": True, **status}


def host_diagnostics() -> dict:
    """Read the host orchestrator's published view, or say why it is absent.

    An empty section would read as "nothing wrong on the host"; a stopped or outdated
    orchestrator is itself a finding, so the absence is reported rather than omitted.
    """
    path = Path(cfg.DATA_DIR) / "orchestrator" / "host-diagnostics.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"available": False,
                "note": "the host orchestrator has not published diagnostics; it may be "
                        "stopped, or older than the release that introduced this file"}
    if not isinstance(document, dict):
        return {"available": False, "note": "host diagnostics document is malformed"}
    return {"available": True, **document}


def support_bundle(status_documents: dict, log_lines: int = 500) -> bytes:
    log_lines = max(50, min(2000, int(log_lines)))
    settings = yaml.safe_dump(redact(cfg.get_settings()), allow_unicode=True)
    status = json.dumps(redact(status_documents), ensure_ascii=False, indent=2)
    # The host orchestrator owns systemd, the USB tree and the bridge children; this process
    # can observe none of them. Every value still passes through the same redactor.
    host = json.dumps(redact(host_diagnostics()), ensure_ascii=False, indent=2)
    fixed = {
        "settings-redacted.yaml": settings,
        "status-redacted.json": status,
        "host-diagnostics-redacted.json": host,
    }
    base = Path(cfg.DATA_DIR) / "instances"
    candidates: list[dict] = []

    def jsonl_times(lines: list[str]) -> tuple[int | None, int | None]:
        values = []
        for line in lines:
            try:
                value = int((json.loads(line) or {}).get("ts") or 0)
            except (ValueError, TypeError, AttributeError):
                continue
            if value:
                values.append(value)
        return (min(values), max(values)) if values else (None, None)

    def add_candidate(path: Path, name: str, source: list[str], eligible: list[str],
                      selected: list[str], text: str, priority: int,
                      raw_line_count: int | None = None) -> None:
        archived = text.splitlines()
        first_ts, last_ts = jsonl_times(archived) if path.suffix == ".jsonl" else (None, None)
        stat = path.stat()
        raw_lines = len(source) if raw_line_count is None else raw_line_count
        coverage = {
            "raw_lines": raw_lines,
            "scanned_lines": len(source),
            "unscanned_lines": max(0, raw_lines - len(source)),
            "eligible_lines": len(eligible),
            "filtered_lines": max(0, len(source) - len(eligible)),
            "included_lines": len(archived),
            "truncated": raw_lines > len(source) or len(selected) < len(eligible),
            "mtime": int(stat.st_mtime),
        }
        if first_ts is not None:
            coverage.update({"first_ts": first_ts, "last_ts": last_ts})
        candidates.append({"name": name, "text": text, "priority": priority,
                           "coverage": coverage})

    # Metadata-only, explicitly enabled VoWiFi recordings. Never include their private
    # request/salt, runtime marker, raw packet captures or Asterisk full/messages files.
    trace_sessions = {}
    for path in sorted(base.glob("*/logs/vowifi-trace/*.jsonl*")):
        if path.name not in {name + suffix for name in ("sip", "snapshots", "packets", "marks")
                             for suffix in (".jsonl", ".jsonl.1")} or path.is_symlink():
            continue
        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                continue
            if path.parent not in trace_sessions:
                session = vowifi_trace.read_json(path.parent / "request.json").get("session")
                trace_sessions[path.parent] = (
                    session if isinstance(session, str) and vowifi_trace.SESSION.fullmatch(session) else None)
            current_session = trace_sessions[path.parent]
            if current_session is None:
                continue
            source = path.read_text(errors="replace").splitlines()
            eligible = [safe for line in source
                        if (safe := vowifi_trace.export_line(line, expected_session=current_session))]
            selected = eligible[-log_lines:]
            if selected:
                iid = path.parents[2].name
                add_candidate(path, f"logs/{iid}-vowifi-trace-{path.name}", source, eligible,
                              selected, "\n".join(selected), 60)
        except OSError:
            continue

    # Events are filtered rather than generically exported: subscriber calls and message
    # bodies never enter the candidate set at all.
    for path in sorted(base.glob("*/logs/events.jsonl")):
        try:
            tail: deque[str] = deque(maxlen=CALL_EVENT_SCAN_LINES)
            raw_line_count = 0
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    raw_line_count += 1
                    tail.append(line.rstrip("\r\n"))
            source = list(tail)
            eligible = call_event_evidence("\n".join(source)).splitlines()
            selected = eligible[-log_lines:]
            if selected:
                evidence = "\n".join(selected)
                add_candidate(path, f"logs/{path.parent.parent.name}-call-events.jsonl",
                              source, eligible, selected, evidence, 20, raw_line_count)
        except OSError:
            continue

    # Asterisk's `messages` is filtered the way events are, never exported whole (see
    # asterisk_problem_lines); `full` stays out entirely.
    for path in sorted(base.glob("*/logs/asterisk/messages")):
        try:
            tail = deque(maxlen=CALL_EVENT_SCAN_LINES)
            raw_line_count = 0
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    raw_line_count += 1
                    tail.append(line.rstrip("\r\n"))
            source = list(tail)
            eligible = asterisk_problem_lines("\n".join(source)).splitlines()
            selected = eligible[-log_lines:]
            if selected:
                add_candidate(path, f"logs/{path.parents[2].name}-asterisk-problems.log",
                              source, eligible, selected, "\n".join(selected), 30,
                              raw_line_count)
        except OSError:
            continue

    # Explicit allow-list: voicemail recordings and every unknown future file stay excluded.
    stability_names = [f"stability-{component}{suffix}.jsonl"
                       for component in ("ike", "control", "asterisk")
                       for suffix in ("", *(f".{n}" for n in range(1, 7)))]
    stability_paths = [path for name in stability_names for path in base.glob(f"*/logs/{name}")]
    stability_paths.extend(path for name in stability_names if "-control" in name
                           for path in (Path(cfg.DATA_DIR) / "logs").glob(name))
    paths = [*base.glob("*/run/*.log"), *base.glob("*/logs/diagnostics.jsonl"),
             *base.glob("*/logs/lifecycle.jsonl"), *stability_paths,
             *base.glob("*/logs/ike/charon-*.log")]
    for path in sorted(paths):
        try:
            source = path.read_text(errors="replace").splitlines()
            if path.parent.name == "ike" and len(source) > log_lines:
                head = max(1, log_lines // 5)
                selected = source[:head] + source[-(log_lines - head):]
            else:
                selected = source[-log_lines:]
            joined = "\n".join(selected)
            text = redact_jsonl(joined) if path.suffix == ".jsonl" else redact_log(joined)
            iid = path.parents[2].name if path.parent.name == "ike" else path.parent.parent.name
            if path.parent == Path(cfg.DATA_DIR) / "logs":
                iid = "webui"
            priority = 50 if path.name == "lifecycle.jsonl" else 40 \
                if path.name == "diagnostics.jsonl" or path.name.startswith("stability-") else 10
            add_candidate(path, f"logs/{iid}-{path.name}", source, source, selected,
                          text, priority)
        except OSError:
            continue

    def mark_omitted(coverage: dict) -> None:
        coverage.update({"included_lines": 0, "included_bytes": 0, "omitted": True})

    files = {}
    included = dict(fixed)
    used = sum(len(value.encode("utf-8")) for value in fixed.values())
    for candidate in sorted(candidates, key=lambda item: (-item["priority"], item["name"])):
        encoded = candidate["text"].encode("utf-8")
        coverage = {**candidate["coverage"], "included_bytes": len(encoded)}
        if used + len(encoded) <= SUPPORT_BUNDLE_CONTENT_BYTES:
            included[candidate["name"]] = candidate["text"]
            used += len(encoded)
            coverage["omitted"] = False
        else:
            mark_omitted(coverage)
        files[candidate["name"]] = coverage

    def build() -> bytes:
        manifest = {
            "created_at": int(time.time()), "redacted": True,
            "contains_credentials": False, "review_before_sharing": True,
            "log_lines_per_file": log_lines,
            "max_archive_bytes": SUPPORT_BUNDLE_MAX_BYTES,
            "files": files,
        }
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, text in included.items():
                archive.writestr(name, text)
            archive.writestr("manifest.json", json.dumps(manifest, indent=2))
        return output.getvalue()

    content = build()
    # Compression normally makes the 8 MiB raw budget much smaller. If an unusually
    # incompressible bundle exceeds the public upload contract, inspect the already-built ZIP
    # once, choose enough low-priority entries to cover the exact compressed deficit, then
    # rebuild a single time. Recompressing the whole archive after every removed file was
    # quadratic on a Raspberry Pi.
    removable = sorted(
        (item for item in candidates if item["name"] in included),
        key=lambda item: (item["priority"], item["name"]))
    if len(content) > SUPPORT_BUNDLE_MAX_BYTES and removable:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            compressed = {info.filename: info.compress_size + 76 + 2 * len(info.filename)
                          for info in archive.infolist()}
        deficit = len(content) - SUPPORT_BUNDLE_MAX_BYTES + 1024
        reclaimed = 0
        for item in removable:
            included.pop(item["name"], None)
            mark_omitted(files[item["name"]])
            reclaimed += compressed.get(item["name"], 0)
            if reclaimed >= deficit:
                break
        content = build()
    if len(content) > SUPPORT_BUNDLE_MAX_BYTES:
        raise RuntimeError("redacted support bundle exceeds its 10 MiB safety budget")
    return content
