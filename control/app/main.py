"""
main.py - MDD Sim Gateway control surface (FastAPI).

Serves the management REST API + WebSocket live feed + the built WebUI, and (for the
browser softphone) proxies provisioning. Runs natively or in a container; talks to
engine containers via the Docker SDK (engine.py) and Asterisk AMI (ami.py). HTTPS with
an auto-generated self-signed cert by default.
"""
from __future__ import annotations

import subprocess
import asyncio
import base64
import glob
import hashlib
import ipaddress
import json
import logging
import os
import random
import re
import tempfile
import time
import threading
from functools import wraps
from . import phone_identity
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from contextlib import asynccontextmanager

import docker
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.responses import JSONResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette import formparsers as starlette_formparsers

from . import carrier_profiles, engine_retirement, proxy_health, vowifi_trace
from . import config as cfg
from . import (store, engine, status as status_mod, sim, card, notify_push, lpa, auth,
               estkme, usbreader, egress, device_state, operations, cellular_sms,
               sysinfo, failover, carrier_id, allowance, cellular_call, sms_pdu, ussd,
               live_translation, cellular_network, cellular_operations, mms, mms_media,
               mms_staging, mms_transport, softphone_ws, modem_ims, modem_voice,
               vowifi_support, gate, line_offline, contacts, clients, authz)
from . import capability_operations, esim_recovery, esim_operations
from .version import VERSION
from . import stability
from . import ims_recovery
from .backup_transfer import router as backup_transfer_router
from .ami import AmiClient
from .runtime import RuntimeRegistry

STATUS_OK_GRACE_SECONDS = 20
STATUS_POLL_FAST_SECONDS = 4.0
STATUS_POLL_HEALTHY_SECONDS = 15.0
# Cover bridge stop (75s), three bounded QMI calls + readiness (83s) and rebuild (45s).
ESIM_BRIDGE_RESTART_TIMEOUT = float(
    os.environ.get("MDD_ESIM_BRIDGE_RESTART_TIMEOUT", "220"))
ESIM_CARD_REFRESH_ATTEMPTS = int(
    os.environ.get("MDD_ESIM_CARD_REFRESH_ATTEMPTS", "12"))
ESIM_CARD_REFRESH_INTERVAL = float(
    os.environ.get("MDD_ESIM_CARD_REFRESH_INTERVAL", "0.75"))
ESIM_ENABLE_BRIDGE_RECHECK_TIMEOUT = float(
    os.environ.get("MDD_ESIM_ENABLE_BRIDGE_RECHECK_TIMEOUT", "60"))
DEVICE_RESCAN_VPCD_CONNECT_GRACE_SECONDS = float(
    os.environ.get("MDD_DEVICE_RESCAN_VPCD_CONNECT_GRACE", "6"))
ESIM_CARD_CONFIRM_WAIT_SECONDS = float(
    os.environ.get("MDD_ESIM_CARD_CONFIRM_WAIT", "45"))
ESIM_LINE_RECOVERY_ATTEMPTS = int(
    os.environ.get("MDD_ESIM_LINE_RECOVERY_ATTEMPTS", "3"))
ESIM_LINE_RECOVERY_RETRY_DELAY = float(
    os.environ.get("MDD_ESIM_LINE_RECOVERY_RETRY_DELAY", "4"))
# Once Asterisk has completed its own bounded REGISTER transaction and explicitly reports no
# response, another two minutes of same-session retries cannot repair the stale carrier-side
# P-CSCF/ESP state.  Rebuild promptly, but leave enough time for the diagnostic worker to capture
# and remove the expected container generation before auto-start runs.  Per-line rate limiting
# prevents a broken carrier from turning this fast path into a rebuild loop.
REG_UNANSWERED_RECOVERY_DELAY_SECONDS = float(
    os.environ.get("MDD_REG_UNANSWERED_RECOVERY_DELAY", "10"))
REG_UNANSWERED_MIN_INTERVAL_SECONDS = float(
    os.environ.get("MDD_REG_UNANSWERED_MIN_INTERVAL", "300"))
# Number portability is a rare administrative event. Verification re-reads the public identity
# from the registrations the line makes anyway, so it costs one log read; a six-hour cadence
# detects a change promptly without re-reading every healthy line's log every ten minutes.
MSISDN_VERIFY_INTERVAL_SECONDS = float(os.environ.get("MDD_MSISDN_VERIFY", "21600"))
MSISDN_VERIFY_FAILURE_RETRY_SECONDS = float(
    os.environ.get("MDD_MSISDN_VERIFY_FAILURE_RETRY", "600"))
# Spacing between the capped attempts to read a not-yet-learned number out of the engine log.
# The identity is logged when the line registers, so the first attempt normally succeeds; the
# retries only cover a log tail that has not caught up with a registration that just completed.
MSISDN_LEARN_RETRY_SECONDS = float(os.environ.get("MDD_MSISDN_LEARN_RETRY", "30"))
# How far back to look for the identity. It is re-announced on every registration refresh, so
# the tail only has to outlast one refresh interval — generous here because the alternative,
# not finding it, silently stops the ported-number check on a line whose engine talks a lot.
MSISDN_LOG_TAIL_LINES = int(os.environ.get("MDD_MSISDN_LOG_TAIL", "4000"))
# Conditions that are genuinely measured but routinely spike for one sample. Starting a
# container on a memory-tight box pages a batch back in; that is the cost of the operation,
# not a problem anyone can act on. Only a rate that holds across consecutive polls is one.
SUSTAINED_ALERT_CODES = {"swap_pressure"}
SUSTAINED_ALERT_SAMPLES = int(os.environ.get("MDD_SUSTAINED_ALERT_SAMPLES", "3"))
# Explicit history ranges reach 30 days. Legacy automatic views (also used by keepalive)
# still follow recorded history up to two days instead of changing their statistics window.
LINE_HISTORY_MAX_SECONDS = 30 * 24 * 3600
LINE_HISTORY_AUTO_MAX_SECONDS = 2 * 24 * 3600
LINE_HISTORY_MIN_SECONDS = 3600
LINE_HISTORY_PRUNE_INTERVAL_SECONDS = 3600
# Comfortably below store.LINE_STATE_CONTINUITY_SECONDS, so throttled writes still read back
# as one uninterrupted observation.
LINE_STATE_WRITE_INTERVAL_SECONDS = 30
_line_state_written: dict[str, tuple[str, float]] = {}
_line_registered_written: dict[str, float] = {}   # per-line throttle for the durable
                                                 # "last registered" stamp
_background_tasks: set[asyncio.Task] = set()
LINE_REGISTERED_WRITE_INTERVAL_SECONDS = 3600

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("vowifi.main")

WEBUI_DIR = os.environ.get("MDD_WEBUI", os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "webui", "dist"))


def _carrier_identity(value) -> dict:
    """Extract locally-held SIM matching attributes without inventing missing values."""
    nested = (value.get("carrier_identity") if isinstance(value, dict)
              else getattr(value, "carrier_identity", None)) or {}
    result = {key: nested[key] for key in ("spn", "gid1", "gid2") if key in nested}
    for key in ("spn", "gid1", "gid2"):
        raw = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
        if raw is not None:
            result[key] = str(raw)
    return result


def _carrier_identity_update(value) -> dict:
    identity = _carrier_identity(value)
    result = {"carrier_identity": identity} if identity else {}
    mnc_len = value.get("mnc_len") if isinstance(value, dict) else getattr(value, "mnc_len", None)
    if mnc_len in (2, 3):
        result["mnc_len"] = int(mnc_len)
    return result


def _verified_subscription_update(inst: dict, value) -> dict:
    """Apply a complete direct-card subscription, preserving operator configuration."""
    get = value.get if isinstance(value, dict) else lambda k, d=None: getattr(value, k, d)
    if (not get("iccid") or str(get("iccid")) != str(inst.get("iccid"))
            or not get("imsi") or not get("mcc") or not get("mnc")
            or get("transport_error", False)):
        return {}
    result = {key: get(key) or "" for key in ("imsi", "mcc", "mnc", "smsc")}
    result.update(carrier_identity=_carrier_identity(value), mnc_len=get("mnc_len"))
    if inst.get("imsi") and inst.get("imsi") != get("imsi"):
        result["ims_home_domain"] = ""
        if inst.get("msisdn_source") in {"ims", "modemmanager", "sim"}:
            result.update(msisdn="", msisdn_source="")
    return result


def _identity_pending(info: dict, reason: str) -> None:
    attempts = int(info.get("identity_attempts") or 0) + 1
    delay = min(60, 2 ** min(attempts, 6))
    info.update(identity_state="failed" if reason == "read_timeout" else "pending", identity_reason=reason,
                identity_attempts=attempts, identity_retry_at=time.monotonic() + delay)
    log.info("card identity pending generation=%s reason=%s retry_seconds=%s",
             info.get("generation", 0), reason, delay)


def _identity_reading(info: dict) -> None:
    """Publish a soft deadline without converting an owned read into a failure."""
    info.update(identity_state="reading", identity_reason="slow_read",
                identity_soft_timeout_at=time.time(), identity_retry_at=None)
    log.info("card identity read still running generation=%s", info.get("generation", 0))


def _identity_failed(info: dict, reason: str) -> None:
    attempts = int(info.get("identity_attempts") or 0) + 1
    info.update(identity_state="failed", identity_reason=reason,
                identity_attempts=attempts, identity_retry_at=None)
    log.info("card identity read ended generation=%s reason=%s",
             info.get("generation", 0), reason)


def _identity_retry_due(info: dict) -> bool:
    """Retry only an unresolved read; confirmed cards are edge-driven, never polled."""
    if info.get("identity_state") == "reading":
        owner = hub.card_probes.get(info.get("name"))
        if owner and not owner.done():
            return False
        _identity_pending(info, "read_interrupted")
    return (info.get("identity_state") in {"pending", "failed"}
            and time.monotonic() >= float(info.get("identity_retry_at") or 0))


def _carrier_description(inst: dict | None, card_info: dict | None,
                         cellular: dict | None = None) -> dict:
    """Resolve a safe display value; never return IMSI, ICCID, SPN or GID."""
    inst, card_info = inst or {}, card_info or {}
    identity = {**inst, **{key: value for key, value in card_info.items()
                           if value not in (None, "")}}
    identity["carrier_identity"] = _carrier_identity(card_info) or _carrier_identity(inst)
    resolved = carrier_id.lookup(identity) or {
        "name": "", "home_network": "",
        "plmn": "-".join(filter(None, (str(identity.get("mcc") or ""),
                                          str(identity.get("mnc") or "")))),
        "match_source": "mccmnc", "database": "none",
    }
    current = str((cellular or {}).get("operator") or "").strip()
    if current.casefold() in {"--", "unknown", "none", "n/a"}:
        current = ""
    cached = _esim_cache_for_iccid(str(identity.get("iccid") or "")) or {}
    providers = {str(profile.get("serviceProviderName") or "").strip()
                 for se in cached.get("ses") or [] for profile in se.get("profiles") or []
                 if profile.get("iccid") == identity.get("iccid")}
    providers = {name for name in providers if name and len(name) <= 80
                 and any(c.isalpha() for c in name) and not any(ord(c) < 32 for c in name)}
    if len(providers) == 1:
        resolved = {**resolved, "name": providers.pop(), "brand_source": "esim_profile"}
    return {**resolved, "current_network": current}


def _client_card_info(value: dict) -> dict:
    """Card monitor view for authenticated clients, without carrier matching material."""
    return {key: item for key, item in value.items()
            if key not in {"carrier_identity", "spn", "gid1", "gid2",
                           "esim_verified_bridge", "esim_verified_maintenance"}}


def _client_cards(values: list[dict] | None = None) -> list[dict]:
    return [_client_card_info(value) for value in (values if values is not None
                                                    else hub.cards_list())]


def _modem_identity_for_reader(reader_name: str | None) -> dict | None:
    """Identify a modem only from its generated VPCD reader name, never from SIM ICCID."""
    reader_name = str(reader_name or "")
    hardware_id = device_state.vpcd_modem_hardware_id(reader_name)
    if not hardware_id:
        return None
    for path in glob.glob(os.path.join(cfg.DATA_DIR, "modems", "*.json")):
        try:
            with open(path, encoding="utf-8") as handle:
                identity = json.load(handle)
            if str(identity.get("hardware_id") or "") == hardware_id:
                # A modem that never reports a 15-digit AT IMEI is a supported state -- the
                # bridge publishes the identity with an empty IMEI on purpose. Discarding the
                # whole record over it dropped the bridge's ICCID (so the card never matched a
                # line and the reader binding never migrated) and collapsed the modem to the
                # one-slot fallback below, putting PIN/SWu/IMS on a single VPCD reader.
                imei = cfg.normalize_imei(identity.get("imei", ""))
                return {**identity, "imei": imei if len(imei) == 15 else ""}
        except (OSError, ValueError, TypeError):
            continue
    # The generated reader can outlive bridge metadata across an unplug/restart.
    # Its name still contains the stable physical id, which is sufficient to keep
    # the empty virtual slots grouped under the original offline modem.
    return {"hardware_id": hardware_id, "slots": 1}


def _modem_reader_binding(reader_name: str | None) -> dict:
    """Resolve the current PIN/SWu/IMS reader names for a modem VPCD group.

    Reader names embed the host orchestrator's hardware id.  That id can change when a
    serial-less modem is moved to another USB port, while a saved SIM line still carries the
    names generated for its previous id.  Resolve all sibling names from the live PC/SC reader
    list so an ICCID match can migrate the complete three-reader binding atomically.
    """
    identity = _modem_identity_for_reader(reader_name)
    hardware_id = str((identity or {}).get("hardware_id") or "")
    if not hardware_id:
        return {}
    try:
        count = max(1, int((identity or {}).get("slots") or 1))
        names = sim.list_readers()
    except Exception:  # noqa - transient PC/SC enumeration failure; retry on the next scan
        return {}
    siblings = [
        {"index": index, "name": name}
        for index, name in enumerate(names)
        if device_state.vpcd_modem_hardware_id(name) == hardware_id
    ]
    if not siblings:
        return {}
    virtual = siblings[:count]

    def slot(position: int) -> dict:
        return virtual[min(position, len(virtual) - 1)]

    return {
        "pin_reader": slot(0)["name"],
        "swu_reader": slot(1)["name"],
        "ami_reader": slot(2)["name"],
        "reader_index": int(slot(1)["index"]),
        "reader_port": "",
        "imei_source_device_id": hardware_id,
    }


def _live_modem_binding_for_instance(inst: dict) -> dict:
    """Return the live VPCD reader group whose bridge metadata matches this line's ICCID.

    Metadata files for old USB paths may remain after a replug, so a match is accepted only
    when that hardware id still has readers in the current PC/SC enumeration. This makes the
    bridge-published ICCID authoritative over stale saved reader names without probing APDUs
    that may race the running engine.
    """
    wanted = str(inst.get("iccid") or "").strip()
    if not wanted:
        return {}
    bindings = {}
    for path in sorted(glob.glob(os.path.join(cfg.DATA_DIR, "modems", "*.json"))):
        try:
            with open(path, encoding="utf-8") as handle:
                identity = json.load(handle)
        except (OSError, ValueError, TypeError):
            continue
        if not _bridge_card_evidence(identity):
            continue
        if str(identity.get("iccid") or "").strip() != wanted:
            continue
        hardware_id = str(identity.get("hardware_id") or "").strip()
        if not hardware_id:
            continue
        binding = _modem_reader_binding(f"VoWiFi Modem {hardware_id} 00 00")
        if binding:
            observed = [card for card in hub.cards.values()
                        if device_state.vpcd_modem_hardware_id(card.get("name")) == hardware_id]
            if observed and not any(card.get("present") for card in observed):
                continue
            bindings[hardware_id] = binding
    if len(bindings) > 1:
        _raise_ambiguous_reader_binding()
    return next(iter(bindings.values()), {})


def _raise_ambiguous_reader_binding() -> None:
    raise HTTPException(409, {
        "code": "card_mismatch",
        "message": "More than one connected device reports this SIM; its reader binding is ambiguous.",
    })


def _live_native_binding_for_instance(inst: dict) -> dict:
    """Use a positive card identity and current reader enumeration, never an old index."""
    wanted = str(inst.get("iccid") or "")
    candidates = {str(card.get("name")): card for card in hub.cards.values()
                  if wanted and card.get("present") and card.get("identity_state") not in {"pending", "failed"}
                  and card.get("iccid") == wanted
                  and card.get("name") and not str(card["name"]).startswith("Virtual PCD")
                  and not device_state.vpcd_modem_hardware_id(card["name"])}
    if not candidates:
        return {}
    try:
        names = sim.list_readers()
    except Exception:
        return {}
    candidates = {name: card for name, card in candidates.items() if name in names}
    if len(candidates) > 1:
        _raise_ambiguous_reader_binding()
    if not candidates:
        return {}
    name, card = next(iter(candidates.items()))
    return {"reader_index": names.index(name), "reader_port": str(card.get("reader_port") or "")}


def _has_modem_reader_overrides(inst: dict) -> bool:
    return any(device_state.vpcd_modem_hardware_id(inst.get(key))
               for key in ("pin_reader", "swu_reader", "ami_reader"))


def _refresh_instance_reader_binding(inst: dict, *, persist: bool = True) -> dict:
    """Resolve ownership before PIN/identity guards and before every Engine start."""
    native = _live_native_binding_for_instance(inst)
    modem = _live_modem_binding_for_instance(inst)
    if native and modem:
        _raise_ambiguous_reader_binding()
    binding = native or modem
    clear = bool(native and _has_modem_reader_overrides(inst))
    if not binding or (not clear and all(inst.get(key) == value for key, value in binding.items())):
        return inst
    if not persist:
        resolved = {**inst, **binding}
        if clear:
            for key in ("pin_reader", "swu_reader", "ami_reader"):
                resolved.pop(key, None)
        return resolved
    update = {"id": str(inst["id"]), **binding}
    if clear:
        return cfg.upsert_instance(update, clear_modem_readers=True)
    return cfg.upsert_instance(update)


def _bootstrap_saved_modem_cards() -> list[str]:
    """Seed historical lines from fresh bridge ICCID evidence, pending a subscription read.

    The metadata proves the profile ICCID and reader group, not its IMSI/MCC. Automatic
    startup must wait for the monitor to verify that subscription, including same-ICCID
    multi-IMSI changes, before it can render Engine input.
    """
    try:
        states = card.reader_states()
    except Exception:  # noqa - startup remains available and the normal monitor retries
        return []
    if not states:
        return []
    recovered: set[str] = set()
    for state in states:
        if not state.get("present"):
            continue
        name = str(state.get("name") or "")
        identity = _modem_identity_for_reader(name)
        iccid = str((identity or {}).get("iccid") or "")
        inst = _match_instance_by_iccid(iccid)
        if not identity or not _bridge_card_evidence(identity) or not iccid or inst is None:
            continue
        binding = _modem_reader_binding(name)
        update = {"id": str(inst["id"]), **binding}
        if binding and any(inst.get(key) != value
                           for key, value in binding.items()):
            inst = cfg.upsert_instance(update)
        hub.cards[name] = {
            **state,
            "identity_state": "pending", "identity_reason": "subscription_unverified",
            "identity_retry_at": 0, "generation": 0,
            "iccid": iccid,
            "imsi": inst.get("imsi"),
            "matched": inst["id"],
            "smsc": inst.get("smsc"),
            "mcc": inst.get("mcc"),
            "mnc": inst.get("mnc"),
            "mnc_len": inst.get("mnc_len"),
            "carrier_identity": inst.get("carrier_identity") or {},
            "pin_enabled": None,
            "pin_tries": None,
            "reader_port": None,
        }
        recovered.add(str(inst["id"]))
    return sorted(recovered)


def _modem_card_representative(siblings: list[dict]) -> dict:
    """Pick the slot that carries the best current SIM identity for a modem group."""
    return (next((item for item in siblings
                  if item.get("present") and item.get("iccid")
                  and item.get("identity_state") not in {"pending", "pin_required", "failed"}), None)
            or next((item for item in siblings if item.get("present")), None)
            or siblings[0])


DEVICE_DISPLAY_NAME_MAX = 80


def _default_reader_display_name(raw_name: str) -> str:
    """Return one stable product-facing name without PC/SC serial/slot suffixes."""
    if re.search(r"SCR[\s_-]*Prime", str(raw_name or ""), re.I):
        return "3T Electronics SCR Prime reader"
    return "Smart-card reader"


def _normalize_device_display_name(value) -> str:
    """Validate an optional operator label; an empty value restores the default."""
    if not isinstance(value, str):
        raise ValueError("device name must be text")
    name = value.strip()
    if len(name) > DEVICE_DISPLAY_NAME_MAX:
        raise ValueError(f"device name must be at most {DEVICE_DISPLAY_NAME_MAX} characters")
    if any(not char.isprintable() for char in name):
        raise ValueError("device name must not contain control characters")
    return name


def _with_detected_imei(cards: list[dict]) -> list[dict]:
    """Annotate native readers and collapse a modem's internal VPCD slots into one device."""
    enriched = []
    consumed = set()
    modem_identities = []
    assignment_names = {}
    hardware_records = device_state.hardware()
    try:
        with open(os.path.join(cfg.DATA_DIR, "orchestrator", "hardware-state.json"),
                  encoding="utf-8") as handle:
            hardware_state = json.load(handle)
        assignment_names = {
            str(device_id): str(value.get("name") or "")
            for device_id, value in (hardware_state.get("assignments") or {}).items()
        }
    except (OSError, ValueError, TypeError):
        pass
    for path in glob.glob(os.path.join(cfg.DATA_DIR, "modems", "*.json")):
        try:
            identity = json.load(open(path, encoding="utf-8"))
            if identity.get("hardware_id"):
                modem_identities.append(identity)
        except (OSError, ValueError, TypeError):
            pass
    for original in cards:
        if original.get("name") in consumed:
            continue
        card_info = dict(original)
        # Generated VPCD reader names carry the stable hardware id. SIM ICCID is deliberately
        # not considered: the same SIM may move to a native reader while an offline modem's
        # metadata still contains that card's last identity.
        hardware_id = device_state.vpcd_modem_hardware_id(card_info.get("name"))
        identity = next((x for x in modem_identities
                         if str(x.get("hardware_id")) == hardware_id), None)
        if hardware_id and not identity:
            identity = {"hardware_id": hardware_id, "slots": 1}
        if identity:
            count = max(1, int(identity.get("slots") or 1))
            hwid = str(identity.get("hardware_id") or "")
            siblings = [dict(c) for c in cards if
                        device_state.vpcd_modem_hardware_id(c.get("name")) == hwid]
            siblings.sort(key=lambda c: (c.get("index") is None, c.get("index") or 0))
            if len(siblings) > 1:
                consumed.update(c.get("name") for c in siblings[1:])
                # Slot 0 is reserved for pin_keeper and may be idle/empty until an engine
                # starts, while the SWu/IMS slots already expose the SIM identity.  Treating
                # the first slot as the whole modem made a known card disappear from the
                # aggregated view and prevented the guarded hotplug auto-start from finding it.
                card_info = dict(_modem_card_representative(siblings))
            imei = cfg.normalize_imei(identity.get("imei", ""))
            if len(imei) == 15:
                card_info["imei"] = imei
                card_info["imei_source"] = "modem"
            card_info["hardware_kind"] = "modem"
            card_info["hardware_id"] = identity.get("hardware_id") or identity.get("modem")
            record = hardware_records.get(hwid) or {}
            card_info["display_name"] = str(record.get("display_name") or "")
            card_info["default_name"] = (assignment_names.get(hwid)
                                         or "Cellular modem")
            card_info["virtual_slots"] = [
                {"index": c.get("index"), "name": c.get("name")} for c in siblings[:count]]
        else:
            card_info["hardware_kind"] = "reader"
            reader_devices = device_state.native_reader_devices([card_info])
            reader_id = next(iter(reader_devices), "")
            record = hardware_records.get(reader_id) or {}
            card_info["hardware_id"] = reader_id
            card_info["display_name"] = str(record.get("display_name") or "")
            card_info["default_name"] = _default_reader_display_name(card_info.get("name"))
        card_info["country"] = egress.country_for_mcc(card_info.get("mcc"))
        enriched.append(card_info)
    return enriched


def _next_instance_id() -> str:
    """Return the lowest unused numeric line id without assuming ids are contiguous."""
    used = {str(item.get("id")) for item in cfg.list_instances()}
    candidate = 1
    while str(candidate) in used:
        candidate += 1
    return str(candidate)


def _first_non_empty(*values) -> str:
    return next((str(value) for value in values if value is not None and value != ""), "")


def _ensure_card_draft(info: dict) -> dict | None:
    """Persist a safe, stopped line draft as soon as a new SIM identity is readable.

    A draft makes hotplug the normal creation path while deliberately avoiding engine startup
    until the current SIM subscription and required modem identity are available.
    """
    iccid = str(info.get("iccid") or "").strip()
    if not iccid:
        return None
    existing = _match_instance_by_iccid(iccid)
    if existing:
        return existing
    identity = _modem_identity_for_reader(info.get("name")) or {}
    mcc, mnc = str(info.get("mcc") or ""), _first_non_empty(info.get("mnc"))
    inst = cfg.upsert_instance({
        "name": cfg.default_instance_name(mcc, mnc, iccid),
        "provisioning_state": "draft",
        "iccid": iccid,
        "imsi": str(info.get("imsi") or ""),
        "mcc": mcc,
        "mnc": mnc,
        **_carrier_identity_update(info),
        "imei": identity.get("imei") or "",
        "reader": f"imsi:{info['imsi']}" if info.get("imsi") else "",
        "reader_index": int(info.get("index") or 0),
        "reader_port": str(info.get("reader_port") or ""),
        "smsc": str(info.get("smsc") or ""),
        "proxy_country": "",
        "enabled": False,
        "apn": "ims",
        "cp_mode": "auto",
        "sip": {"listen_addr": "0.0.0.0", "transport": "udp", "external": [],
                "webrtc": {"enable": True}},
        "debug": {"asterisk": False, "charon": False},
    }, unique_name=True)
    info.pop("provisioning_error", None)
    info["identity_attempts"] = 0
    egress.publish()
    return inst


def _exit_ledger_path() -> str:
    return os.path.join(cfg.DATA_DIR, "exit-failover.json")


def _load_exit_ledgers() -> dict:
    try:
        with open(_exit_ledger_path(), encoding="utf-8") as handle:
            loaded = json.load(handle)
        return {str(k): v for k, v in loaded.items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


class Hub:
    """Holds AMI clients per instance and broadcasts events to WebSocket clients."""
    def __init__(self):
        self.ami: dict[str, AmiClient] = {}
        self.ami_generation: dict[str, str | None] = {}
        self._ami_locks: dict[str, asyncio.Lock] = {}  # per-instance ami_for serialisation
        self.runtime = RuntimeRegistry()
        self.status_wakeup = asyncio.Event()
        self.clients: set[WebSocket] = set()
        self.cards: dict[str, dict] = {}     # reader NAME -> detected card/reader info
        self.scanned = False                 # card_monitor completed its first scan
        self._learning: set[str] = set()     # instances currently learning MSISDN
        # Last observed Docker RestartCount per instance, to tell a restart-policy bounce from
        # a rebuild the manager performed itself.
        self._restart_counts: dict[str, int] = {}
        self._msisdn_tries: dict[str, int] = {}
        self._msisdn_checked: dict[str, float] = {}   # last passive re-check
        # Serialise route selection and submission per line. In particular, two concurrent
        # ``auto`` requests must not both decide that the preferred route is unavailable and
        # submit the same user action through different transports.
        self.sms_send_locks: dict[str, asyncio.Lock] = {}
        # The background importer and an explicit retained-SMS re-import must not race while
        # replacing durable fingerprints. SQLite remains the final atomic dedupe boundary.
        self.cellular_sms_lock = asyncio.Lock()
        # Inbound MMS a user asked to download although the line does not auto-download.
        self.mms_forced: set[int] = set()
        self.mms_wakeup = asyncio.Event()
        # Per-line exit failover ledger. Persisted: a control-plane restart must not
        # re-announce a give-up it already reported, nor re-walk an exhausted pool.
        self.exit_ledgers: dict[str, dict] = _load_exit_ledgers()
        self.egress_updates: dict[str, dict] = {}
        self.egress_rebuilding: set[str] = set()
        self.event_loop: asyncio.AbstractEventLoop | None = None
        self.health: dict[str, dict] = {}    # per-instance retry/health tracking
        # Kept outside health: a successful registration resets health, but must not erase the
        # anti-churn interval for the next stale-session failure on the replacement container.
        self.reg_unanswered_recovery_at: dict[str, float] = {}
        self.status_cache: dict[str, dict] = {}  # background sampled; HTTP never probes devices
        self.status_sampled_at: dict[str, float] = {}  # last authoritative status observation
        self.proxy_health = proxy_health.Monitor()
        self._pushed_calls: set[int] = set() # call-record ids already push-notified (dedupe)
        # Separate from _pushed_calls: one call legitimately raises BOTH an incoming_call (on
        # the first INVITE) and a missed_call (when it ends unanswered), so they cannot share
        # a dedupe set. Keyed by call-record id because call_result retries and can re-enter.
        self._pushed_missed: set[int] = set()
        # Lines with a number-keeping run in flight. The claim ledger stops a *restart* from
        # repeating a run; this stops two pollers in one process from overlapping on one.
        self._keepalive_running: set[str] = set()
        # Per-reader serialization for PC/SC APDU access (sim.read_card / PIN / lpac).
        # lpac opens SCARD_SHARE_EXCLUSIVE; concurrent connect/APDU on the same reader
        # fails with sharing violations or corrupts eUICC sessions.
        self.reader_locks: dict[str, asyncio.Lock] = {}
        self.esim_switch_locks: dict[str, asyncio.Lock] = {}
        self.lpa_busy: dict[str, bool] = {}  # readers currently owned by an LPA op
        self.lpa_downloads: dict[str, dict] = {}  # reader_name -> active download handle
        self.instance_locks: dict[str, asyncio.Lock] = {}
        self.card_probes: dict[str, asyncio.Task] = {}
        # A hardware rediscovery is not complete until its own post-backend card read ends.
        # Keep the request generation separate from the task so an older slow probe cannot
        # satisfy a newer rescan after pcscd/USB was rebuilt underneath it.
        self.card_probe_operations: dict[str, str] = {}
        self.card_probe_results: dict[str, str] = {}
        self.manual_stops: set[str] = set()
        self.hotplug_epochs: dict[str, int] = {}
        self.hotplug_pending: dict[str, dict] = {}
        self.card_rereads: set[str] = set()  # readers with a draft-completing re-read queued
        self.hotplug_starts: set[str] = set()  # debounce duplicate modem VPCD slots
        self.reader_binding_retry_at: dict[str, float] = {}
        self.esim_line_recoveries: set[str] = set()  # one post-switch starter per line
        self.device_rescan_applied = ""  # newest completed host rediscovery reconciled here
        # When each line last became healthy, so a failure can be attributed. A line that
        # carried IMS for a long time and then broke is not evidence against its exit node.
        self.ok_since: dict[str, float] = {}
        # Country -> the exit (node, config) a line was last seen registered over, and when.
        # Outlives the line's own healthy stretch on purpose: a restart that fails right after
        # a registration must not let an unanswered public DNS/STUN probe condemn a node that
        # blocks public probes while carrying IKE and SIP (issue #275).
        self.exit_carried_ims: dict[str, dict] = {}
        # Set of _EXIT_IDENTITY tuples that have answered a public DNS/STUN UDP probe.
        # Kept per node identity (not one per country) so rotating A -> B -> A retains
        # A's pass history; superseded config fingerprints for the country are pruned.
        self.exit_probe_passed: set[tuple] = set()
        # Latest host snapshot, sampled by host_health_poller so HTTP never shells out.
        self.host_snapshot: dict = {}
        self.host_alerts: list[dict] = []
        # Shared with the acknowledgement endpoint. The poller owns condition lifecycle;
        # the API only marks currently visible items handled.
        self.host_alert_state: dict | None = None
        # Per-line outage clock for the offline notification; loaded on the first pass.
        self.line_offline_state: dict[str, dict] | None = None

    def cards_list(self) -> list[dict]:
        """Reader/card entries sorted by current PC/SC index (the UI display order)."""
        cards = sorted(self.cards.values(),
                       key=lambda c: (c.get("index") is None, c.get("index") or 0,
                                      c.get("name") or ""))
        return _with_detected_imei(cards)

    def reader_lock(self, name: str) -> asyncio.Lock:
        # VPCD slots are separate PC/SC handles to one physical UICC.
        key = device_state.vpcd_modem_hardware_id(name) or name
        if key not in self.reader_locks:
            self.reader_locks[key] = asyncio.Lock()
        return self.reader_locks[key]

    def esim_switch_lock(self, key: str) -> asyncio.Lock:
        if key not in self.esim_switch_locks:
            self.esim_switch_locks[key] = asyncio.Lock()
        return self.esim_switch_locks[key]

    def health_for(self, iid: str) -> dict:
        return self.health.setdefault(str(iid), {
            "fail_start": None, "retry_count": 0, "frozen_code": None,
            "frozen_reason": None, "last_state": None, "next_retry_at": None,
            "auto_retrying": False, "last_blocked_reason": None,
        })

    def reset_health(self, iid: str, cancel_reason: str | None = "state_reset"):
        iid = str(iid)
        previous = self.health.get(iid) or {}
        if cancel_reason and (previous.get("frozen_code") or previous.get("next_retry_at")
                              or previous.get("auto_retrying")):
            _record_lifecycle(
                iid, "recovery_cancelled", cancel_reason,
                retry_count=previous.get("retry_count"),
                card_present=False if cancel_reason == "no_card" else None)
        self.health[iid] = {"fail_start": None, "retry_count": 0, "frozen_code": None,
                                 "frozen_reason": None, "last_state": None,
                                 "next_retry_at": None, "auto_retrying": False,
                                 "last_blocked_reason": None}
        self.status_cache.pop(iid, None)
        self.status_sampled_at.pop(iid, None)

    async def drop_ami(self, iid: str):
        """Tear down and forget the AMI client for an instance. MUST be called whenever the
        engine container is stopped or recreated (stop/start/reprovision): the client's
        panoramisk Manager auto-reconnects forever, so a client left pointing at a removed or
        recreated container keeps dialing it — and if the new container has a different AMI
        secret (or the docker IP was reused by another line) it floods that Asterisk with
        'failed to authenticate' every few seconds. close() sets the client's closed flag which
        neutralises the pending reconnect."""
        c = self.ami.pop(str(iid), None)
        self.ami_generation.pop(str(iid), None)
        if c:
            await c.close()

    async def runtime_changed(self, iid: str, runtime: dict, _action: str) -> None:
        """Retire stale AMI immediately and wake the adaptive status sampler."""
        generation = runtime.get("container_id")
        if (not runtime.get("running")
                or self.ami_generation.get(str(iid)) not in (None, generation)):
            await self.drop_ami(iid)
        if runtime.get("running"):
            await self._note_unrequested_restart(str(iid), runtime)
        self.status_wakeup.set()

    def seed_restart_baseline(self, iid: str, runtime: dict) -> None:
        """Record the first RestartCount seen for a running line.

        The baseline used to be set only from Docker start events, so after the manager itself
        restarted, the first bounce of each line looked like a first sighting and was dropped —
        exactly what happened to line 5's 09-17 crash. The status poll sees every line within
        seconds of startup, so seed from there; only a missing baseline is filled in.
        """
        if runtime.get("running") and iid not in self._restart_counts:
            self._restart_counts[iid] = int(runtime.get("restart_count") or 0)

    async def _note_unrequested_restart(self, iid: str, runtime: dict) -> None:
        """Record engine bounces that Docker's restart policy performed on its own.

        A rebuild the manager asks for creates a fresh container, so its RestartCount is 0. A
        restart-policy bounce increments the counter on the same container. Only the latter is
        invisible today: it completes well inside the health policy's threshold, so no recovery
        is scheduled and nothing reaches the timeline even though the line just spent ~40s
        unable to take a call.
        """
        count = int(runtime.get("restart_count") or 0)
        previous = self._restart_counts.get(iid)
        self._restart_counts[iid] = count
        if previous is None or count <= previous:
            return
        exit_record = await asyncio.to_thread(engine.last_engine_exit, iid)
        disposition = str(exit_record.get("disposition") or "")
        reason = {"signal": "engine_signal", "exit": "engine_exit"}.get(disposition, "unknown")
        try:
            await asyncio.to_thread(
                engine.record_lifecycle, iid, "engine_restarted", reason_code=reason)
        except Exception as exc:  # noqa
            log.debug("could not record engine restart instance=%s: %r", iid, exc)
        log.warning("engine %s was restarted by Docker's restart policy "
                    "(restart_count %s -> %s, last exit: %s)", iid, previous, count,
                    exit_record or "unrecorded")

    async def broadcast(self, msg: dict):
        dead = []
        for ws in list(self.clients):
            view = authz.event_for(gate.current(ws), msg)
            if view is None:
                continue
            try:
                await ws.send_json(view)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def ami_for(self, iid: str, runtime: dict | None = None) -> AmiClient | None:
        iid = str(iid)
        # Serialise per-instance so concurrent callers (the 4s status_poller + API handlers) can't
        # each build a client and orphan the other's: an orphaned AmiClient is never close()d, so
        # its panoramisk Manager reconnects forever (flooding the engine's Asterisk with AMI auth
        # failures once a container reuses its docker IP).
        lock = self._ami_locks.setdefault(iid, asyncio.Lock())
        async with lock:
            inst = cfg.get_instance(iid)
            # Docker's API can pause for seconds when the daemon is busy. AMI discovery runs
            # in the background, but synchronous Docker calls here still froze every HTTP
            # request sharing this event loop.
            if runtime is None:
                runtime = await self.runtime.get(iid)
            running = bool(inst) and bool(runtime.get("running"))
            ip = runtime.get("ip") if running else None
            generation = runtime.get("container_id")
            client = self.ami.get(iid)
            # Reuse only a healthy client still pointed at the current container.
            if (client and running and ip and client.connected and client.host == ip
                    and self.ami_generation.get(iid) == generation):
                return client
            # Any other cached client is stale/unusable — drop it (close stops its reconnect loop)
            # so it can't linger and reconnect. This is the leak the old early-returns caused: they
            # returned None when the container was gone/IP-less WITHOUT closing the cached client.
            if client:
                await self.drop_ami(iid)
            if not running or not ip:
                return None
            client = AmiClient(iid, ip, 5038, inst.get("ami_user", "vowifi"),
                               inst["ami_secret"], realm=cfg.ims_realm(inst["mcc"], inst["mnc"]),
                               msisdn=inst.get("msisdn", ""), smsc=inst.get("smsc", ""))
            await client.connect()
            self.ami[iid] = client
            self.ami_generation[iid] = generation
            return client


hub = Hub()
capability_lock = asyncio.Lock()
capability_operation_store = capability_operations.CapabilityOperations(
    os.path.join(cfg.DATA_DIR, "device-capability-operations.json"))
capability_tasks: set[asyncio.Task] = set()
network_operations = cellular_operations.NetworkOperations()
esim_recoveries = esim_recovery.RecoveryStore(
    os.path.join(cfg.DATA_DIR, "esim-cellular-recoveries.json"))
esim_download_operations = esim_operations.DownloadOperations(
    os.path.join(cfg.DATA_DIR, "esim-download-operations.json"))
esim_download_tasks: set[asyncio.Task] = set()
PCSC_MAINTENANCE_WINDOW_SECONDS = 45
CARD_PROBE_TIMEOUT_SECONDS = 8
CARD_PROBE_HARD_TIMEOUT_SECONDS = float(
    os.environ.get("MDD_CARD_PROBE_HARD_TIMEOUT", "45"))
CARD_ICCID_HARD_TIMEOUT_SECONDS = float(
    os.environ.get("MDD_CARD_ICCID_HARD_TIMEOUT", "20"))
DEVICE_RESCAN_CONTROL_TIMEOUT_SECONDS = max(180.0, CARD_PROBE_HARD_TIMEOUT_SECONDS * 3)
START_WAIT_REASONS = {
    "line_limit": "Waiting for a free running line slot; saved SIM records are not limited.",
    "ports_unavailable": "Waiting for free host ports before starting this line.",
    "egress_unavailable": "Waiting for the selected country exit before retrying.",
}


def _start_engine_checked(inst: dict, settings: dict, dev_mounts: bool = False,
                          reason: str = "manual", recovery_health=None):
    """Translate fail-closed egress errors into an actionable API response."""
    iid = str(inst["id"])
    with engine_retirement.line_lock(engine.DATA_DIR, iid):
        expected = None
        if recovery_health is not None:
            if hub.health.get(iid) is not recovery_health:
                raise engine_retirement.RetirementError("Recovery was superseded.")
            expected = recovery_health.get("frozen_container_id") or ""
        return _start_bound_engine_locked(inst, settings, dev_mounts, reason, expected)


def _start_bound_engine_locked(inst, settings, dev_mounts, reason, expected):
    try:
        # A modem-backed line must be rebound from the bridge's current ICCID metadata on
        # EVERY start, including health-policy rebuilds. Merely finding the old generated
        # reader name is not proof that it still carries this line's SIM: after two identical
        # serial-less modems are moved/re-enumerated, that live name may now belong to the
        # other card. Reusing it sends the carrier's AKA challenge to the wrong USIM
        # (typically SW=9862) and creates an endless reg_rejected rebuild loop.
        inst = _refresh_instance_reader_binding(inst)
        # A line follows its SIM; its device identity follows the physical modem/reader
        # currently holding that SIM. Refresh the rendered snapshot on every start.
        inst = _apply_current_hardware_imei(inst)
        # A restart begins a new healthy stretch; the old one says nothing about the exit
        # this container will end up using.
        hub.ok_since.pop(str(inst.get("id") or ""), None)
        result = engine.start_locked(inst, settings, dev_mounts=dev_mounts, reason=reason,
                                     expected_container_id=expected)
        hub.hotplug_pending.pop(str(inst["id"]), None)
        return result
    except (cfg.LineLimitError, cfg.PortAllocationError) as exc:
        code = "line_limit" if isinstance(exc, cfg.LineLimitError) else "ports_unavailable"
        iid = str(inst["id"])
        message = START_WAIT_REASONS[code]
        hub.hotplug_pending[iid] = {
            "epoch": hub.hotplug_epochs.get(iid, 0), "iccid": inst.get("iccid"),
            "retry_at": time.monotonic() + 60, "reason_code": code,
        }
        hub.status_cache[iid] = {
            "state": "STOPPED", "label": status_mod.LABELS["STOPPED"],
            "reason_code": code, "reason": message, "detail": {},
        }
        raise HTTPException(409, {"code": code, "message": message}) from exc
    except egress.EpdgPlaceholderError as exc:
        # Carrier-side and permanent: not egress_unavailable, so recovery never probes or
        # fails over the exit for it (see _auto_recover_instance). No container was created,
        # so without a frozen health entry the line would read as merely "Stopped"; freeze it
        # with the reason until a person restarts or edits the line (reset_health clears it).
        h = hub.health_for(str(inst.get("id") or ""))
        h["frozen_code"] = egress.EPDG_PLACEHOLDER
        h["frozen_reason"] = str(exc)
        h["next_retry_at"] = None
        log.warning("instance %s: not starting VoWiFi: %s", inst.get("id"), exc)
        raise HTTPException(422, {"code": egress.EPDG_PLACEHOLDER, "message": str(exc)})
    except egress.EgressError as exc:
        raise HTTPException(503, {"code": "egress_unavailable", "message": str(exc)})


def _match_instance_by_iccid(iccid):
    if not iccid:
        return None
    for i in cfg.list_instances():
        if i.get("iccid") == iccid:
            return i
    return None


def _random_svn() -> str:
    """Random 2-digit Software Version Number for an auto-derived IMEISV."""
    return f"{random.randint(0, 99):02d}"


def _find_running_by_reader(
    name: str,
    reader_port: str | None = None,
    *,
    require_port_match: bool = False,
):
    """The running instance whose pin_keeper reports using this reader NAME
    (pin_status.json "reader") — per-reader correct with multiple SIMs.

    A native reader name is only a transient pcscd enumeration identity. During insertion
    attribution callers that know the live USB port must also verify it against the line's
    saved port; otherwise two identical serial-less readers can exchange names after reboot
    and make a running engine lend the wrong ICCID to the newly observed card."""
    if not name:
        return None
    for i in cfg.list_instances():
        if not engine.is_running(str(i["id"])):
            continue
        ps = engine.read_run_json(str(i["id"]), "pin_status.json") or {}
        if ps.get("reader") == name:
            saved_port = str(i.get("reader_port") or "")
            live_port = str(reader_port or "")
            if require_port_match and saved_port and saved_port != live_port:
                log.warning(
                    "ignoring stale running-reader claim for instance %s: "
                    "reader=%s saved_port=%s live_port=%s",
                    i.get("id"), name, saved_port, live_port or "unresolved")
                continue
            return i
    return None


async def _on_card_insert(name, idx, *, verify=False, operation_id: str = ""):
    """Bound UI latency while retaining reader ownership until a bounded worker exits."""
    if operation_id and hub.card_probe_results.get(name) == operation_id:
        return True
    active = hub.card_probes.get(name)
    if active and not active.done():
        return False

    async def probe():
        lock = hub.reader_lock(name)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=0.05)
        except asyncio.TimeoutError:
            info = hub.cards.setdefault(name, {"name": name, "index": idx, "present": True})
            _identity_pending(info, "reader_busy")
            await hub.broadcast({"type": "cards", "cards": _client_cards()})
            return False
        retire = []
        try:
            await _on_card_insert_locked(
                name, idx, verify=verify, retire=retire,
                terminal_failures=bool(operation_id))
        finally:
            lock.release()
        # Engine starts acquire their instance lock before their reader lock. Retire an
        # old card's line only after releasing reader ownership, in that same lock order.
        for iid in retire:
            await _stop_instance(iid, "card_identity_changed")
        info = hub.cards.get(name) or {}
        terminal = info.get("identity_state") in {"confirmed", "pin_required", "failed"}
        state = str(info.get("identity_state") or "unknown")
        log.info("card identity result state=%s identity_available=%s subscription_available=%s "
                 "line_matched=%s pin_required=%s",
                 state if state in {"confirmed", "pin_required", "failed", "pending", "reading"}
                 else "unknown", bool(info.get("iccid")), bool(info.get("imsi")),
                 bool(info.get("matched")), info.get("pin_enabled") is True)
        if operation_id and terminal:
            hub.card_probe_results[name] = operation_id
        # The soft waiter may already have returned to card_monitor. Publish the eventual
        # result here so a successful slow read reliably reaches devices and open pages.
        await hub.broadcast({"type": "cards", "cards": _client_cards()})
        return terminal

    task = asyncio.create_task(probe())
    hub.card_probes[name] = task
    hub.card_probe_operations[name] = operation_id

    def finished(done):
        if hub.card_probes.get(name) is done:
            hub.card_probes.pop(name, None)
            hub.card_probe_operations.pop(name, None)
            info = hub.cards.get(name)
            if info and info.get("identity_state") == "reading":
                _identity_pending(info, "read_interrupted")
        if not done.cancelled() and done.exception():
            log.warning("card identity coordinator failed error_type=%s", type(done.exception()).__name__)

    task.add_done_callback(finished)
    try:
        return bool(await asyncio.wait_for(
            asyncio.shield(task), timeout=CARD_PROBE_TIMEOUT_SECONDS))
    except asyncio.TimeoutError:
        info = hub.cards.get(name)
        if (info and not task.done()
                and info.get("identity_state") not in {"confirmed", "pin_required", "failed"}):
            _identity_reading(info)
            await hub.broadcast({"type": "cards", "cards": _client_cards()})
        # The worker has its own hard deadline. Keep the asyncio task and reader lock until
        # that process either returns or is terminated, so no APDU can overlap it.
        return False


async def _on_card_insert_locked(
    name, idx, *, verify=False, retire=None, terminal_failures=False,
):
    info = {"index": idx, "name": name, "present": True, "iccid": None,
            "pin_enabled": None, "pin_tries": None, "matched": None, "imsi": None,
            "mcc": None, "mnc": None, "mnc_len": None, "smsc": None,
            "carrier_identity": {}, "reader_port": None}
    # Resolve the STABLE physical USB port for this reader index (DIRECT connect, no APDU —
    # safe even if a running engine holds the card). This is the binding a line pins to, so it
    # survives pcscd re-enumerating two identical readers into a different order.
    try:
        info["reader_port"] = await asyncio.to_thread(usbreader.port_for_index, idx)
    except Exception as e:  # noqa
        log.debug("reader_port resolve failed for idx %s: %r", idx, e)
    previous = hub.cards.get(name) or {}
    info.update(generation=int(previous.get("generation") or 1),
                identity_attempts=previous.get("identity_attempts", 0),
                identity_state="pending")
    if verify:
        info.update({key: previous.get(key) for key in
                     ("iccid", "imsi", "matched", "mcc", "mnc", "mnc_len", "smsc",
                      "carrier_identity", "pin_enabled", "pin_tries")})
    hub.cards[name] = info
    if hub.lpa_busy.get(name):
        info.update({key: previous.get(key) for key in
                     ("iccid", "imsi", "matched", "mcc", "mnc", "smsc")})
        _identity_pending(info, "lpa_busy")
        return
    # A running engine may already hold this card (manager restart, or pcscd flapped
    # while the engine kept running) — probing it would race the Engine's multi-APDU
    # transactions. Always map the reader to the running instance whose pin_keeper reports
    # using THIS reader name first, including maintenance verification and failed-read retries.
    # pin_keeper already publishes the ICCID it read while opening its held connection; use
    # that non-invasive evidence to detect a replacement card. If it differs, retire the old
    # Engine after releasing this reader lock and let the ordinary pending retry perform the
    # complete subscription read only after the reader is idle.
    # Also skip probing while an LPA (lpac) operation holds the reader exclusively —
    # profile enable/disable triggers eUICC REFRESH that looks like remove+insert.
    inst = await asyncio.to_thread(
        _find_running_by_reader, name, info.get("reader_port"), require_port_match=True)
    if inst is not None:
        pin_status = await asyncio.to_thread(
            engine.read_run_json, str(inst["id"]), "pin_status.json") or {}
        expected_iccid = str(inst.get("iccid") or "").strip()
        running_iccid = str(pin_status.get("iccid") or "").strip()
        if running_iccid and expected_iccid and running_iccid != expected_iccid:
            _identity_pending(info, "running_identity_changed")
            if retire is not None:
                retire.append(str(inst["id"]))
            return
        if (not pin_status or str(pin_status.get("state") or "")
                in {"NO_CARD", "NO_READER", "ERROR", "WRONG_CARD"}):
            (_identity_failed if terminal_failures else _identity_pending)(
                info, "running_card_unavailable")
            return
        info.update(identity_state="confirmed", identity_source="running_session",
                    verified_at=time.time(), iccid=inst.get("iccid"), imsi=inst.get("imsi"), matched=inst["id"],
                    smsc=inst.get("smsc"), mcc=inst.get("mcc"), mnc=inst.get("mnc"),
                    mnc_len=inst.get("mnc_len"),
                    carrier_identity=inst.get("carrier_identity") or {})
    else:
        try:
            c = (await asyncio.to_thread(
                    sim.read_card_bounded, idx, None, CARD_PROBE_HARD_TIMEOUT_SECONDS)
                 if (verify or previous.get("identity_attempts"))
                 else await _probe_inserted_card(name, idx, info.get("reader_port")))
            if hub.cards.get(name) is not info:
                return
            if c.reader != name or hub.lpa_busy.get(name):
                _identity_pending(info, "reader_changed")
                return
            if not c.iccid or getattr(c, "transport_error", False):
                (_identity_failed if terminal_failures else _identity_pending)(
                    info, "card_unreadable")
                return
            if previous and any(previous.get(key) != getattr(c, key, None)
                                for key in ("iccid", "imsi")):
                info["generation"] = int(previous.get("generation") or 0) + 1
            bridge = _modem_identity_for_reader(name) or {}
            if _bridge_card_evidence(bridge) and bridge.get("iccid") == c.iccid:
                info["bridge_generation"] = bridge.get("bridge_generation")
            claimed = inst
            if claimed and str(claimed.get("iccid") or "") != str(c.iccid):
                if retire is not None:
                    retire.append(str(claimed["id"]))
            info.update(identity_state="confirmed", identity_source="card",
                        identity_retry_at=None, identity_reason="", verified_at=time.time())
            idx = getattr(c, "reader_index", idx)
            info["index"] = idx
            info.update(iccid=c.iccid, matched=None, pin_enabled=c.pin_enabled, pin_tries=c.pin_tries,
                        imsi=c.imsi, mcc=c.mcc, mnc=c.mnc,
                        mnc_len=getattr(c, "mnc_len", None), smsc=c.smsc,
                        carrier_identity=_carrier_identity(c))
            if not c.imsi:
                # Keep APDU status evidence without logging the card or raw transport detail.
                error = str(getattr(c, "error", "") or "")
                status = re.fullmatch(r"IMSI read failed sw=([0-9a-fA-F]{4})", error)
                log.info("card subscription unavailable pin_required=%s status_word=%s error_present=%s",
                         c.pin_enabled is True, status.group(1).lower() if status else "none",
                         bool(error))
                locked_inst = _match_instance_by_iccid(c.iccid)
                info["matched"] = locked_inst["id"] if locked_inst else None
                if c.pin_enabled:
                    info.update(identity_state="pin_required", identity_reason="pin_required")
                else:
                    _identity_pending(info, "subscription_unreadable")
                return
        except sim.CardProbeTimeout:
            _identity_failed(info, "read_timeout")
            return
        except Exception as e:  # noqa
            (_identity_failed if terminal_failures else _identity_pending)(
                info, "read_failed")
            return
        inst = _match_instance_by_iccid(info["iccid"])
        if inst:
            info["matched"] = inst["id"]

            # A SIM line follows the card, not the reader it occupied previously. Refresh
            # the live binding immediately on hotplug so a swap cannot leave a native USB
            # port pinned on a line that has moved into a modem (or vice versa).
            modem_identity = _modem_identity_for_reader(name)
            subscription_changed = bool(inst.get("imsi") and info.get("imsi")
                                        and inst["imsi"] != info["imsi"])
            update = {"id": str(inst["id"]), **_verified_subscription_update(inst, info)}
            if modem_identity:
                # Refresh every field, not only reader_index.  A replugged serial-less modem
                # receives a new hardware id, so all three generated reader names change.  The
                # old names otherwise survive forever and the engine cannot open its PIN/SWu/IMS
                # channels even though this ICCID was positively matched on the new group.
                update.update(_modem_reader_binding(name))
            else:
                update.update(reader_index=idx,
                              reader_port=str(info.get("reader_port") or ""))
            clear = not modem_identity and _has_modem_reader_overrides(inst)
            if clear or any(inst.get(key) != value for key, value in update.items() if key != "id"):
                if clear:
                    inst = await asyncio.to_thread(cfg.upsert_instance, update, clear_modem_readers=True)
                else:
                    inst = await asyncio.to_thread(cfg.upsert_instance, update)
            if subscription_changed and inst.get("enabled", True):
                settings = cfg.get_settings().get("proxy") or {}
                hub.egress_updates[str(inst["id"])] = {
                    "revision": egress.country_exit_revision(settings, egress.line_country(inst)),
                    "running": False, "retry_at": 0.0,
                }
                hub._msisdn_checked.pop(str(inst["id"]), None)
                hub._msisdn_tries.pop(str(inst["id"]), None)
        elif info.get("iccid") and cfg.card_auto_create_suppressed(info["iccid"]):
            # The user explicitly deleted this SIM line while the card was still inserted.
            # Keep it visibly unconfigured, but do not immediately recreate the record behind
            # their back. Physical removal clears the suppression; a later insertion is new
            # intent and follows the normal automatic provisioning flow again.
            log.info("deleted SIM remains inserted; automatic line creation is paused")
        elif info.get("iccid"):
            # A newly inserted SIM becomes a stopped line draft automatically. The UI only asks
            # for fields that cannot be learned from this hardware (for example a native reader
            # has no IMEI) and then promotes this same id through /api/provision.
            inst = await asyncio.to_thread(_ensure_card_draft, info)
            if inst:
                info["matched"] = inst["id"]
    if hub.cards.get(name) is not info:
        return
    if info.get("matched"):
        iid = str(info["matched"])
        if (iid in hub.hotplug_epochs
                and (not previous.get("present") or str(previous.get("matched")) != iid)
                and not any(c is not info and c.get("present") and str(c.get("matched") or "") == iid
                            for c in hub.cards.values())):
            hub.hotplug_epochs[iid] += 1
        info.pop("provisioning_error", None)
        info["identity_attempts"] = 0
    hub.cards[name] = info
    if _draft_needs_card_read(name):
        asyncio.create_task(_complete_draft_from_card(name))
    log.info("card inserted reader=%s (%s) identity=%s matched=%s", idx, name,
             "available" if info["iccid"] else "unknown", info["matched"])
    if info.get("matched"):
        asyncio.create_task(_auto_start_hotplugged_line(str(info["matched"])))


def _bridge_card_evidence(identity: dict) -> bool:
    """A recent direct-card read from the still-live bridge, never AT cache."""
    try:
        if (identity.get("iccid_verified") is not True
                or identity.get("iccid_source") != "card"
                or identity.get("channel_status") != "ready"
                or not identity.get("iccid")
                or not 0 <= time.time() - float(identity.get("updated_at", 0)) <= 180):
            return False
        pid = int(identity.get("bridge_pid") or 0)
        if pid <= 0:
            return False
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            start = handle.read().rsplit(")", 1)[1].split()[19]
        return str(identity.get("bridge_start") or "") == start
    except (OSError, ValueError, TypeError, IndexError):
        return False


def _pcsc_maintenance_epoch() -> float:
    try:
        return os.path.getmtime(os.path.join(cfg.DATA_DIR, "orchestrator", "pcsc-maintenance"))
    except OSError:
        return 0.0


def _esim_verified_reader_current(name: str, info: dict, maintenance_epoch: float) -> bool:
    """Reuse only this switch's verified read on the same live bridge and maintenance event."""
    proof = info.get("esim_verified_bridge")
    if (not proof or not info.get("present") or not info.get("iccid")
            or info.get("esim_verified_maintenance") != maintenance_epoch):
        return False
    identity = _modem_identity_for_reader(name) or {}
    return bool(_bridge_card_evidence(identity)
                and identity.get("iccid") == info.get("iccid")
                and proof == identity.get("bridge_generation")
                and info.get("verified_at", 0) >= maintenance_epoch)


def _live_vpcd_iccid(name: str) -> str:
    """Return the current bridge-published ICCID for a connected VPCD reader.

    VPCD reader names can survive a modem/card rebuild unchanged.  The bridge metadata is
    updated from the card itself before those readers become ready, so it is more current than
    the card monitor's in-memory row after a PC/SC maintenance window hid the remove/add edge.
    """
    hardware_id = device_state.vpcd_modem_hardware_id(name)
    if not hardware_id or hub.lpa_busy.get(name):
        return ""
    identity = _modem_identity_for_reader(name) or {}
    if str(identity.get("hardware_id") or hardware_id) != hardware_id:
        return ""
    if not _bridge_card_evidence(identity):
        return ""
    return str(identity.get("iccid") or "")


def _current_reader_iccid(name: str) -> str:
    """Use only verified live metadata for VPCD; native readers use their monitor row."""
    if device_state.vpcd_modem_hardware_id(name):
        # Returning no identity is safer than lending this reader the previous card's cache
        # while a replacement bridge is still allocating channels.
        return _live_vpcd_iccid(name)
    info = hub.cards.get(name) or {}
    if info.get("identity_state") not in (None, "confirmed") or hub.lpa_busy.get(name):
        return ""
    return str(info.get("iccid") or "")


async def _reconcile_vpcd_card_identity(name: str, idx: int) -> bool:
    """Refresh a same-name VPCD reader when its bridge now exposes another SIM.

    Planned pcscd churn is ignored for a short maintenance window so healthy lines are not
    stopped.  A complete unplug/replug or card swap can happen inside that window, leaving the
    reader name and ``present`` bit unchanged.  Compare the bridge's current card identity after
    the window and run the ordinary insertion path when it changed.
    """
    if hub.lpa_busy.get(name) or hub.reader_lock(name).locked():
        return False
    row = hub.cards.get(name) or {}
    if (row.get("identity_state") in {"pending", "failed"}
            and time.monotonic() < float(row.get("identity_retry_at") or 0)):
        return False
    current_iccid = _live_vpcd_iccid(name)
    if not current_iccid:
        return False
    previous = hub.cards.get(name) or {}
    identity = _modem_identity_for_reader(name) or {}
    bridge_generation = identity.get("bridge_generation")
    if (str(previous.get("iccid") or "") == current_iccid
            and previous.get("bridge_generation") == bridge_generation):
        return False

    # Stop only a line that proves it is still using this exact reader.  The stale card row's
    # ``matched`` value is not sufficient: that SIM may already be running correctly in another
    # SCR reader after a swap.
    claimed = await asyncio.to_thread(_find_running_by_reader, name)
    if claimed and str(claimed.get("iccid") or "") != current_iccid:
        await _stop_instance(str(claimed["id"]), "vpcd_identity_changed")

    log.info("VPCD card identity changed after reader re-enumeration; refreshing binding "
             "reader=%s", name)
    await _on_card_insert(name, idx, verify=True)
    refreshed = hub.cards.get(name) or {}
    if refreshed.get("identity_state") == "confirmed" and refreshed.get("iccid") == current_iccid:
        refreshed["bridge_generation"] = bridge_generation
    return True


async def _probe_inserted_card(name: str, idx: int, port: str | None):
    """One bounded SCR Prime recovery after a failed cold-insert transport, never a PIN retry."""
    result = await asyncio.to_thread(
        sim.read_card_bounded, idx, None, CARD_PROBE_HARD_TIMEOUT_SECONDS)
    if not getattr(result, "transport_error", False) or not port:
        return result
    if device_state.vpcd_modem_hardware_id(name):
        return result
    if await asyncio.to_thread(_find_running_by_reader, name, port, require_port_match=True):
        return result
    if not await asyncio.to_thread(usbreader.recover_scr_prime, name, port):
        return result
    names = await asyncio.to_thread(sim.list_readers)
    if name not in names:
        return result
    retried = await asyncio.to_thread(
        sim.read_card_bounded, names.index(name), None, CARD_PROBE_HARD_TIMEOUT_SECONDS)
    if retried.reader != name:
        raise RuntimeError("reader enumeration changed during recovery")
    log.info("native reader cold-insert recovery completed readable=%s",
             bool(retried.present and retried.iccid and not retried.transport_error))
    return retried


def _native_wrong_card_binding(inst: dict) -> dict:
    """Prove a misplaced Engine can move to this SIM's confirmed, idle native reader."""
    iid = str(inst["id"])
    pin = engine.read_run_json(iid, "pin_status.json") or {}
    if (pin.get("state") != "WRONG_CARD" or not pin.get("reader")
            or not pin.get("iccid") or pin["iccid"] == inst.get("iccid")):
        return {}
    binding = _live_native_binding_for_instance(inst)
    if not binding or _live_modem_binding_for_instance(inst):
        return {}
    names = sim.list_readers()
    index = binding["reader_index"]
    port = binding["reader_port"]
    if not port or usbreader.index_for_port(port) != index or index >= len(names):
        return {}
    name = names[index]
    card_info = hub.cards.get(name) or {}
    if (card_info.get("identity_state") != "confirmed"
            or card_info.get("iccid") != inst.get("iccid")
            or name == pin["reader"] or hub.lpa_busy.get(name)
            or hub.lpa_busy.get(pin["reader"])
            or (hub.reader_locks.get(name) and hub.reader_locks[name].locked())
            or _find_running_by_reader(name)):
        return {}
    return {**binding, "name": name, "generation": card_info.get("generation")}


async def _auto_start_hotplugged_line(iid: str) -> None:
    """Start one enabled matched line after reader enumeration settles.

    A modem exposes the same SIM through several VPCD slots, so insert events arrive more
    than once. The per-line guard collapses them into one attempt; the normal health policy
    remains responsible for bounded registration retries after the container has started.
    """
    if iid in hub.hotplug_starts:
        return
    hub.hotplug_starts.add(iid)
    epoch = hub.hotplug_epochs.get(iid, 0)
    try:
        for attempt in range(6):
            await asyncio.sleep(6 if attempt == 0 else 5)
            if (hub.hotplug_epochs.get(iid, 0) != epoch
                    or hub.health_for(iid).get("frozen_code") == "shutdown_pending"):
                return
            inst = cfg.get_instance(iid)
            if not inst:
                return
            repair_container = None
            if await asyncio.to_thread(engine.is_running, iid):
                if (time.monotonic() < hub.reader_binding_retry_at.get(iid, 0)
                        or not await asyncio.to_thread(_native_wrong_card_binding, inst)):
                    return
                runtime = await hub.runtime.get(iid, force=True)
                repair_container = runtime.get("container_id")
                if not runtime.get("running") or not repair_container:
                    return
            cards = hub.cards_list()
            card_info = next((item for item in cards if item.get("present")
                              and str(item.get("iccid") or "") == str(inst.get("iccid") or "")), None)
            if not card_info:
                return

            # Completing a newly discovered line describes the SIM and its hardware; it does not
            # start VoWiFi. Do this before consulting the device switch so a deliberately disabled
            # modem still gets a usable line record whose switch can be enabled later in the UI.
            if inst.get("provisioning_state") == "draft":
                inst = await asyncio.to_thread(_auto_promote_card_draft, inst, card_info, cards)
                if inst.get("provisioning_state") == "draft":
                    log.info("hotplug draft %s awaiting: %s", iid,
                             ", ".join(inst.get("auto_provision_missing") or []))
                    return

            allowed, _ = _line_auto_start_allowed(inst)
            if not allowed:
                hub.hotplug_pending.pop(iid, None)
                return
            if hub.health_for(iid).get("frozen_code") in {
                    "pin_wrong", "pin_invalid", "pin_blocked", "pin_required"}:
                return
            try:
                options = {}
                if repair_container:
                    hub.reader_binding_retry_at[iid] = time.monotonic() + 60
                    options["wrong_card_container_id"] = repair_container
                await _start_instance(iid, health_reason="hotplug_start",
                                      engine_reason="hotplug", automatic_epoch=epoch, **options)
            except HTTPException as exc:
                if (isinstance(exc.detail, dict) and exc.detail.get("code") == "egress_unavailable"
                        ):
                    _record_lifecycle(iid, "recovery_scheduled", "egress_unavailable",
                                      retry_count=attempt + 1, delay_seconds=5, card_present=True)
                    if attempt < 5:
                        continue
                    hub.hotplug_pending[iid] = {
                        "epoch": epoch, "iccid": inst.get("iccid"),
                        "retry_at": time.monotonic() + 60,
                    }
                    _record_lifecycle(iid, "recovery_scheduled", "egress_unavailable",
                                      retry_count=6, delay_seconds=60, card_present=True)
                    return
                raise
            hub.hotplug_pending.pop(iid, None)
            hub.reset_health(iid, "hotplug_start")
            await hub.broadcast({"type": "engine", "instance": iid, "event": "hotplug_started",
                                 "args": []})
            return
    except Exception as exc:  # noqa
        log.warning("hotplug auto-start failed for %s code=%s", iid, _recovery_failure_code(exc))
    finally:
        hub.hotplug_starts.discard(iid)


def _line_auto_start_allowed(inst: dict) -> tuple[bool, str]:
    """Whether background maintenance may create this line's engine right now.

    A saved line is not proof that its SIM is inserted: offline lines deliberately remain in
    config so their history and settings survive.  Every non-interactive start/recovery must
    therefore re-check the live card monitor and the physical device's VoWiFi desired state.
    Explicit user starts keep their existing PIN/card preflight and actionable API errors.
    """
    if not inst.get("enabled", True) or str(inst.get("id")) in hub.manual_stops:
        return False, "line_disabled"
    iid = str(inst.get("id") or "")
    iccid = str(inst.get("iccid") or "")
    cards = hub.cards_list()
    card_info = next((item for item in cards if item.get("present") and (
        (iccid and str(item.get("iccid") or "") == iccid)
        or (not iccid and str(item.get("matched") or "") == iid))), None)
    if card_info is None:
        return False, "no_card"
    if (card_info.get("identity_state") not in (None, "confirmed")
            or hub.lpa_busy.get(card_info.get("name"))):
        return False, "identity_pending"
    device_id, device_type = _device_for_card(card_info, cards)
    # A native reader has no entry in device-desired.json: its VoWiFi switch is the line's
    # ``enabled`` flag checked above. Falling through to the global device default here made
    # "VoWiFi off for newly detected devices" cancel recovery for every already-enabled
    # reader line, even though the device page correctly still showed those lines as enabled.
    if device_type == "reader":
        return True, ""
    desired = device_state.desired()
    wanted = ((desired.get("devices") or {}).get(device_id)
              or desired.get("defaults") or {})
    if not wanted.get("vowifi_enabled", True):
        return False, "vowifi_disabled"
    return True, ""


_DRAFT_FIELD_KEYS = {"IMSI": "imsi", "MCC/MNC": "mcc_mnc", "IMEI": "imei", "SMSC": "smsc",
                     "SIM PIN": "pin"}


def _draft_missing(inst: dict, card_info: dict, cards: list[dict]) -> list[str]:
    """What an auto-created draft still lacks before it can become a line.

    The device page shows this list, so the operator is told what is actually missing. It
    used to say only that an IMEI was needed. Once the IMEI was saved, a SIM whose SMSC the
    reader could not read stayed a draft, and the only hint left was a generic "waiting".
    """
    imsi = str(card_info.get("imsi") or inst.get("imsi") or "").strip()
    mcc = str(card_info.get("mcc") or inst.get("mcc") or (imsi[:3] if len(imsi) >= 3 else ""))
    mnc = _first_non_empty(card_info.get("mnc"), inst.get("mnc"))
    smsc = str(card_info.get("smsc") or inst.get("smsc") or "").strip()
    imei, hardware_id, device_type = _hardware_imei_for_card(card_info, cards)
    missing = []
    if not imsi:
        missing.append("IMSI")
    if not mcc or not mnc:
        missing.append("MCC/MNC")
    # A cellular modem has a real hardware IMEI and must never start without it.  A native
    # PC/SC reader has no mobile-equipment identity of its own: leaving DEVICE_IDENTITY absent
    # matches native-reader implementations and lets the ePDG decide whether it is mandatory.
    if device_type != "reader" and len(imei) != 15:
        missing.append("IMEI")
    if card_info.get("pin_enabled") is True and not inst.get("pin"):
        missing.append("SIM PIN")
    return missing


# Draft fields that only a card read can supply; the rest come from the operator.
_CARD_READ_FIELDS = {"IMSI", "MCC/MNC", "SMSC"}
# Seen on an Alcor AK9563: the read at insertion returned no SMSC for a SIM whose EF_SMSP a
# later read returned without trouble. Retry on a widening schedule, then leave it to the
# operator, who is shown the missing field and a re-read button.
_CARD_REREAD_DELAYS = (10, 30, 60, 120, 300)


def _merge_card_read(entry: dict, card) -> bool:
    """Fill what an earlier read of the same card left empty. Returns whether anything did.

    Identity is only ever added, never replaced: a read that fails half way must not erase
    what a better one found. PIN retry counters are live state and are always refreshed.
    """
    if not card.iccid or str(card.iccid) != str(entry.get("iccid") or ""):
        return False
    filled = False
    for key, value in (("imsi", card.imsi), ("mcc", card.mcc), ("mnc", card.mnc),
                       ("mnc_len", getattr(card, "mnc_len", None)), ("smsc", card.smsc)):
        if value not in (None, "") and not entry.get(key):
            entry[key] = value
            filled = True
    if filled:
        entry["carrier_identity"] = entry.get("carrier_identity") or _carrier_identity(card)
    for key in ("pin_enabled", "pin_tries"):
        if getattr(card, key, None) is not None:
            entry[key] = getattr(card, key)
    return filled


async def _reread_card(name: str) -> bool:
    """Read the card in reader `name` again and merge what the first read missed."""
    entry = hub.cards.get(name)
    if not entry or not entry.get("present") or hub.lpa_busy.get(name):
        return False
    lock = hub.reader_lock(name)
    try:
        await asyncio.wait_for(lock.acquire(), timeout=0.5)
    except asyncio.TimeoutError:
        return False
    try:
        card = await asyncio.to_thread(sim.read_card, entry["index"])
    except Exception as exc:  # noqa: a failed read leaves the cache as it was
        log.debug("card re-read failed for %s: %r", name, exc)
        return False
    finally:
        lock.release()
    return _merge_card_read(entry, card)


def _draft_needs_card_read(name: str) -> str:
    """The draft id behind reader `name` if a card read could still complete it, else ''."""
    entry = hub.cards.get(name) or {}
    iid = str(entry.get("matched") or "")
    inst = cfg.get_instance(iid) if iid and entry.get("present") else None
    if not inst or inst.get("provisioning_state") != "draft":
        return ""
    missing = _draft_missing(inst, entry, hub.cards_list())
    return iid if set(missing) & _CARD_READ_FIELDS else ""


async def _complete_draft_from_card(name: str):
    """Re-read a draft's card on a widening schedule while it lacks card-only fields."""
    if name in hub.card_rereads:
        return
    hub.card_rereads.add(name)
    try:
        for delay in _CARD_REREAD_DELAYS:
            await asyncio.sleep(delay)
            iid = _draft_needs_card_read(name)
            if not iid:
                return
            if await _reread_card(name) and not _draft_needs_card_read(name):
                log.info("draft %s: a later card read supplied what the first one missed", iid)
                asyncio.create_task(_auto_start_hotplugged_line(iid))
                return
        if _draft_needs_card_read(name):
            log.info("draft behind %s still lacks card data after %d re-reads",
                     name, len(_CARD_REREAD_DELAYS))
    finally:
        hub.card_rereads.discard(name)


def _auto_promote_card_draft(inst: dict, card_info: dict, cards: list[dict]) -> dict:
    """Promote a complete auto-created draft, or return it with missing-field hints.

    Hardware identity follows the physical reader/modem; SIM identity follows the ICCID.
    Keeping this as a synchronous helper makes the promotion rules independently testable.
    """
    if inst.get("provisioning_state") != "draft":
        return inst

    missing = _draft_missing(inst, card_info, cards)
    if missing:
        return {**inst, "auto_provision_missing": missing}
    imsi = str(card_info.get("imsi") or inst.get("imsi") or "").strip()
    mcc = str(card_info.get("mcc") or inst.get("mcc") or (imsi[:3] if len(imsi) >= 3 else ""))
    mnc = _first_non_empty(card_info.get("mnc"), inst.get("mnc"))
    smsc = str(card_info.get("smsc") or inst.get("smsc") or "").strip()
    imei, hardware_id, _device_type = _hardware_imei_for_card(card_info, cards)

    previous_imeisv = str(inst.get("imeisv") or "")
    svn = (previous_imeisv[-2:] if len(previous_imeisv) == 16
           and previous_imeisv[-2:].isdigit() else _random_svn())
    # Preserve only explicit per-line SIP fields; carrier profile defaults are merged
    # dynamically at display and render time so profile updates reach auto lines.
    sip = dict(inst.get("sip") or {})
    # A draft normally arrives already named; only a name generated here needs deduplicating.
    resolved_iccid = str(card_info.get("iccid") or inst.get("iccid") or "")
    generated_name = not str(inst.get("name") or "").strip()
    update = {
        "id": str(inst["id"]),
        "name": (inst.get("name")
                 or cfg.default_instance_name(mcc, mnc, resolved_iccid)),
        "provisioning_state": "ready",
        "enabled": True,
        "imsi": imsi,
        "mcc": mcc,
        "mnc": mnc,
        **_carrier_identity_update(card_info),
        "iccid": str(card_info.get("iccid") or inst.get("iccid") or ""),
        "smsc": smsc,
        "imei": imei,
        "imei_source_device_id": hardware_id,
        "imeisv": cfg.imeisv_from_imei(imei, svn=svn),
        "reader": f"imsi:{imsi}",
        "sip": sip,
        # Production logs must not expose IMS-AKA material through Asterisk debug output.
        "debug": {**(inst.get("debug") or {}), "asterisk": False},
    }
    virtual = card_info.get("virtual_slots") or []
    if virtual:
        def slot(pos: int) -> dict:
            return virtual[min(pos, len(virtual) - 1)]

        update.update({
            "pin_reader": slot(0).get("name") or str(slot(0).get("index", 0)),
            "swu_reader": slot(1).get("name") or str(slot(1).get("index", 0)),
            "ami_reader": slot(2).get("name") or str(slot(2).get("index", 0)),
            "reader_index": int(slot(1).get("index") or card_info.get("index") or 0),
            "reader_port": "",
        })
    else:
        update.update({
            "reader_index": int(card_info.get("index") or inst.get("reader_index") or 0),
            "reader_port": str(card_info.get("reader_port") or inst.get("reader_port") or ""),
        })
    # A phone hides the Wi-Fi Calling switch for a carrier that does not offer it. Doing the
    # same here keeps cellular working without a line that can only fail; the device page
    # says why and the switch still lets the user try.
    support = vowifi_support.for_instance({"mcc": mcc, "mnc": mnc, "epdg": inst.get("epdg")},
                                          probe_now=True)
    if support["status"] == vowifi_support.UNSUPPORTED:
        update["enabled"] = False
    promoted = cfg.upsert_instance(update, unique_name=generated_name)
    egress.publish()
    log.info("hotplug draft %s auto-provisioned for MCC %s%s", inst["id"], mcc,
             f" (VoWiFi left off: {support['source']})"
             if support["status"] == vowifi_support.UNSUPPORTED else "")
    return promoted


def _draft_provisioning_missing(inst: dict, card_info: dict,
                                hardware_imei: str,
                                hardware_type: str = "") -> list[str]:
    """Stable, non-sensitive field keys explaining why a draft cannot start."""
    imsi = str(card_info.get("imsi") or inst.get("imsi") or "")
    mcc = str(card_info.get("mcc") or inst.get("mcc")
              or (imsi[:3] if len(imsi) >= 3 else ""))
    mnc = _first_non_empty(card_info.get("mnc"), inst.get("mnc"))
    missing = []
    if not imsi:
        missing.append("imsi")
    if not mcc or not mnc:
        missing.append("mcc_mnc")
    if hardware_type != "reader" and len(str(hardware_imei or "")) != 15:
        missing.append("imei")
    if card_info.get("pin_enabled") is True and not inst.get("pin"):
        missing.append("pin")
    return missing


def _provisioning_warnings(inst: dict, card_info: dict,
                           hardware_imei: str, hardware_type: str) -> list[str]:
    """Non-blocking feature warnings for an otherwise startable VoWiFi line."""
    warnings = []
    if not str(card_info.get("smsc") or inst.get("smsc") or ""):
        warnings.append("outbound_sms_disabled")
    if hardware_type == "reader" and len(str(hardware_imei or "")) != 15:
        warnings.append("device_identity_omitted")
    return warnings


def _mark_shutdown_pending(iid: str) -> None:
    hub.health_for(iid).update(frozen_code="shutdown_pending", next_retry_at=None,
                               frozen_reason="Engine shutdown is incomplete.", auto_retrying=False)
    hub.status_cache.pop(iid, None)


async def _on_card_remove(entry: dict, reader_unplugged: bool = False) -> bool:
    """Return whether a line stop was completed or queued for this removal."""
    name, idx = entry.get("name", ""), entry.get("index")
    matched, iccid = entry.get("matched"), entry.get("iccid")
    if reader_unplugged:
        hub.cards.pop(name, None)
    else:
        hub.cards[name] = {"index": idx, "name": name, "present": False, "iccid": None,
                           "matched": None, "imsi": None, "pin_enabled": None,
                           "pin_tries": None}
    log.info("%s reader=%s (%s) (identity=%s matched=%s)",
             "reader unplugged" if reader_unplugged else "card removed",
             idx, name, "available" if iccid else "unknown", matched)
    target = cfg.get_instance(matched) if matched else None
    if target is None and iccid:
        target = _match_instance_by_iccid(iccid)
    if target is None:
        # An unidentified card may only stop the engine bound to this exact reader.
        target = await asyncio.to_thread(_find_running_by_reader, name)
    if target or matched:
        iid = str(target["id"] if target else matched)
        hub.manual_stops.discard(iid)
        hub.hotplug_pending.pop(iid, None)
        removal_epoch = hub.hotplug_epochs[iid] = hub.hotplug_epochs.get(iid, 0) + 1
        hub.reset_health(iid, "no_card")
    if iccid:
        await asyncio.to_thread(cfg.unsuppress_card, iccid)
    if not target:
        return False

    lock = hub.instance_locks.setdefault(iid, asyncio.Lock())

    async def stop_if_current(*, queued=False):
        if hub.hotplug_epochs.get(iid, 0) != removal_epoch:
            return False
        if not queued:
            if not await asyncio.to_thread(engine.is_running, iid):
                return False
            if hub.hotplug_epochs.get(iid, 0) != removal_epoch:
                return False
        # A queued retirement also covers a container in Docker's restarting state.
        await asyncio.to_thread(engine.stop, iid)
        await hub.drop_ami(iid)
        if hub.hotplug_epochs.get(iid, 0) != removal_epoch:
            return True
        await hub.broadcast({"type": "engine", "instance": iid,
                             "event": "reader_lost" if reader_unplugged else "card_removed",
                             "args": [name]})
        stopped_status = {"state": "NO_CARD",
                          "label": "Reader unplugged" if reader_unplugged
                                   else "No SIM card (removed)",
                          "reason_code": "no_card", "reason": "SIM card is not available.",
                          "detail": {}}
        stopped_status = _with_status_activity(iid, stopped_status)
        hub.status_cache[iid] = stopped_status
        hub.status_sampled_at[iid] = time.monotonic()
        await hub.broadcast({"type": "status", "instance": iid, **stopped_status})
        return True

    async def finish_after_start():
        try:
            # Bound the lock wait, never cancel an in-flight Docker retirement.
            await asyncio.wait_for(lock.acquire(), timeout=2 * engine_retirement.DOCKER_TIMEOUT)
            try:
                await stop_if_current(queued=True)
            finally:
                lock.release()
        except (asyncio.TimeoutError, engine_retirement.RetirementError, docker.errors.DockerException, OSError):
            if hub.hotplug_epochs.get(iid, 0) == removal_epoch:
                _mark_shutdown_pending(iid)

    if not lock.locked():
        try:
            async with lock:
                return await stop_if_current()
        except (engine_retirement.RetirementError, docker.errors.DockerException, OSError):
            pass
    _line_operation_task(finish_after_start())
    return True


def _rescan_waiting_for_vpcd_presence(
    rescan_status: dict,
    current: dict,
    rescan_target,
) -> bool:
    """Keep a completed modem rescan open briefly while a ready bridge dials pcscd."""
    updated_at = rescan_status.get("updated_at")
    if not updated_at:
        return False
    try:
        age = time.time() - float(updated_at)
    except (TypeError, ValueError):
        return False
    if age < 0 or age >= DEVICE_RESCAN_VPCD_CONNECT_GRACE_SECONDS:
        return False
    readers_by_modem: dict[str, list[dict]] = {}
    for name, state in current.items():
        if not rescan_target(name, state):
            continue
        hardware_id = device_state.vpcd_modem_hardware_id(name)
        if hardware_id:
            readers_by_modem.setdefault(hardware_id, []).append(state)
    if not readers_by_modem:
        return False
    identities = _device_identities()
    for hardware_id, states in readers_by_modem.items():
        if any(state.get("present") for state in states):
            continue
        identity = identities.get(hardware_id) or {}
        if (identity.get("channel_status") == "ready"
                and int(identity.get("channel_allocated") or 0) >= 1):
            return True
    return False


def _device_rescan_in_progress() -> bool:
    """True while a hardware rescan is running or waiting for Control PC/SC reconciliation."""
    status = operations.device_rescan_status()
    state = str(status.get("state") or "")
    if state in {"requested", "running"}:
        return True
    operation_id = str(status.get("operation_id") or "")
    if state == "success" and operation_id and hub.device_rescan_applied != operation_id:
        try:
            age = (max(0.0, time.time() - float(status["updated_at"]))
                   if status.get("updated_at") else 0.0)
        except (TypeError, ValueError):
            age = 0.0
        return age <= DEVICE_RESCAN_CONTROL_TIMEOUT_SECONDS
    return False


async def card_monitor():
    """Real-time monitor for BOTH reader hotplug (plug/unplug) and card insert/remove.
    State is keyed by reader NAME: PC/SC indices shift when a reader is unplugged, so
    names are the stable identity; each entry's `index` field is refreshed every scan for
    the API calls that take reader_index. Between scans it blocks in
    card.wait_for_change (PnP-aware SCardGetStatusChange), so hotplug is reflected
    near-instantly without hammering pcscd."""
    first = True
    maintenance_readers = set()
    while True:
        try:
            rescan_status = operations.device_rescan_status()
            rescan_id = str(rescan_status.get("operation_id") or "")
            rescan_scope = str(rescan_status.get("scope") or "all")
            rescan_device_id = str(rescan_status.get("device_id") or "")
            rescan_device_type = str(rescan_status.get("device_type") or "")
            force_rescan = bool(rescan_id
                                and rescan_status.get("state") == "success"
                                and rescan_id != hub.device_rescan_applied)

            def rescan_target(name: str, state: dict | None = None) -> bool:
                if not force_rescan or rescan_scope == "all":
                    return force_rescan
                if rescan_device_type == "modem":
                    return device_state.vpcd_modem_hardware_id(name) == rescan_device_id
                candidate = {**(hub.cards.get(name) or {}), **(state or {}), "name": name}
                return rescan_device_id in device_state.native_reader_devices([candidate])

            if force_rescan:
                hub.scanned = False
                maintenance_readers.clear()
            states = await asyncio.to_thread(card.reader_states)
            if states is None:
                # Transient PC/SC error (pcscd restarting?) — NOT "all readers gone".
                # Skip this cycle; keep known state and engines untouched.
                log.debug("card monitor: PC/SC unavailable, skipping scan")
                await asyncio.sleep(1.2)
                continue
            current = {st["name"]: st for st in states}
            changed = False

            # The host orchestrator briefly restarts pcscd after changing generated VPCD reader
            # stanzas.  Treat that explicit maintenance window as enumeration churn, not as a
            # physical unplug, so healthy engine containers are not stopped.
            maintenance = False
            maintenance_epoch = _pcsc_maintenance_epoch()
            maintenance = bool(maintenance_epoch and time.time() - maintenance_epoch
                               < PCSC_MAINTENANCE_WINDOW_SECONDS)
            if maintenance and not force_rescan:
                maintenance_readers.update(hub.cards)
                for name, entry in hub.cards.items():
                    if (not hub.lpa_busy.get(name)
                            and not (current.get(name) or {}).get("present")):
                        entry.pop("esim_verified_bridge", None)
                # A same-name VPCD reader can already be back with a new bridge-published SIM
                # while the broader remove/add stream is intentionally suppressed.  Ready
                # metadata is safe to reconcile now and prevents the UI from borrowing the old
                # card's cached profile list during the rest of the maintenance window.
                reconciled = False
                for name, st in current.items():
                    if (name in hub.cards and st["present"]
                            and await _reconcile_vpcd_card_identity(name, st["index"])):
                        reconciled = True
                if reconciled:
                    await hub.broadcast({"type": "cards", "cards": _client_cards()})
                await asyncio.sleep(0.5)
                continue

            # reader unplugged -> drop its row + stop any engine bound to it
            for name in [n for n in hub.cards if n not in current
                         and (not force_rescan or rescan_scope == "all"
                              or rescan_target(n))]:
                entry = hub.cards.pop(name)
                stopped = await _on_card_remove(entry, reader_unplugged=True)
                if not stopped:
                    # _on_card_remove already broadcast the (more informative)
                    # "reader_lost — line stopped" event; only emit the generic one
                    # when no line was affected, so the UI shows a single toast.
                    await hub.broadcast({"type": "engine", "instance": "",
                                         "event": "reader_removed", "args": [name]})
                changed = True

            for name, st in current.items():
                entry = hub.cards.get(name)
                targeted = rescan_target(name, st)
                if force_rescan and rescan_scope == "device" and not targeted:
                    # A scoped operation must not probe, stop or relabel another reader.
                    continue
                # LPA holds the reader exclusively and enable/disable triggers REFRESH
                # (looks like remove+insert). Keep last-known state; skip insert/remove.
                if hub.lpa_busy.get(name):
                    if entry is not None:
                        entry.update(identity_state="pending", identity_reason="lpa_busy", identity_retry_at=0)
                    if entry is None:
                        hub.cards[name] = {**st, "iccid": None, "matched": None,
                                           "imsi": None, "pin_enabled": None,
                                           "pin_tries": None}
                        changed = True
                    elif entry.get("index") != st["index"]:
                        entry["index"] = st["index"]
                        changed = True
                    continue
                if entry is None:
                    # reader newly plugged in (or first scan after manager start)
                    if not first:
                        log.info("reader plugged in: %s", name)
                        await hub.broadcast({"type": "engine", "instance": "",
                                             "event": "reader_added", "args": [name]})
                    if st["present"]:
                        await _on_card_insert(
                            name, st["index"], verify=not first or targeted,
                            operation_id=rescan_id if targeted else "")
                    else:
                        hub.cards[name] = {**st, "iccid": None, "matched": None,
                                           "imsi": None, "pin_enabled": None,
                                           "pin_tries": None}
                        if targeted:
                            hub.card_probe_results[name] = rescan_id
                    changed = True
                    continue
                if entry.get("index") != st["index"]:
                    entry["index"] = st["index"]     # indices shift on unplug
                    # The physical reader behind this name/index may have changed — refresh the
                    # stable USB port binding so the display + ICCID->port learning stay correct.
                    try:
                        entry["reader_port"] = await asyncio.to_thread(
                            usbreader.port_for_index, st["index"])
                    except Exception:  # noqa
                        pass
                    changed = True
                if bool(entry.get("present")) != st["present"]:
                    # eUICC REFRESH during LPA looks like remove+insert — keep last-known
                    # state and do not stop engines / probe until the LPA op finishes.
                    if hub.lpa_busy.get(name):
                        entry["present"] = st["present"]
                        changed = True
                        continue
                    if st["present"]:
                        await _on_card_insert(
                            name, st["index"], verify=not first or targeted,
                            operation_id=rescan_id if targeted else "")
                    else:
                        await _on_card_remove(entry)
                        if targeted:
                            hub.card_probe_results[name] = rescan_id
                    changed = True
                    continue
                if targeted:
                    if st["present"]:
                        await _on_card_insert(
                            name, st["index"], verify=True, operation_id=rescan_id)
                    else:
                        hub.cards[name] = {
                            **st, "iccid": None, "matched": None, "imsi": None,
                            "pin_enabled": None, "pin_tries": None,
                        }
                        hub.card_probe_results[name] = rescan_id
                    changed = True
                    continue
                if st["present"] and (name in maintenance_readers
                                      or _identity_retry_due(entry)):
                    maintenance_readers.discard(name)
                    if (entry.get("identity_state") != "confirmed"
                            or not _esim_verified_reader_current(name, entry, maintenance_epoch)):
                        await _on_card_insert(name, st["index"], verify=True)
                        changed = True
                        continue
                if st["present"] and await _reconcile_vpcd_card_identity(name, st["index"]):
                    changed = True
            # The first completed scan is always announced, even when it found nothing:
            # it is what turns the UI's "detecting devices" state into a real answer.
            if changed or first or force_rescan:
                await hub.broadcast({"type": "cards", "cards": _client_cards()})
            # Only a completed scan counts: a failed first scan must retry as "first"
            # (readers seen later may belong to already-running engines).
            hub.scanned = True
            if force_rescan:
                pending = [name for name, state in current.items()
                           if rescan_target(name, state) and state.get("present")
                           and hub.card_probe_results.get(name) != rescan_id]
                if not pending and _rescan_waiting_for_vpcd_presence(
                        rescan_status, current, rescan_target):
                    pending = ["vpcd_connecting"]
                if pending:
                    # Host discovery is only the first phase. Keep the operation open while
                    # its exact-generation SIM reads still own PC/SC, including after the
                    # eight-second UI soft deadline.
                    hub.scanned = False
                else:
                    hub.device_rescan_applied = rescan_id
            first = False
        except Exception as e:  # noqa
            log.debug("card monitor error: %r", e)
        # Instant wake on any reader/card change; the timeout bounds the worst case for
        # changes that slip between a scan and the next wait (fresh-snapshot window).
        # The short sleep bounds the rescan rate if something reports changes endlessly.
        await asyncio.to_thread(card.wait_for_change, 2.5)
        await asyncio.sleep(0.25)


# Lines of the engine log that carry the public identity the carrier bound at registration.
# "IMS public identity" is the patched Asterisk's own NOTICE (engine/patches/asterisk/
# ims_public_identity_log.py), emitted on every ordinary REGISTER and refresh — reading it
# costs nothing and perturbs nothing. The raw header is still matched so a container running
# with Asterisk debug (SIP tracing) enabled is read just the same.
_IMS_IDENTITY_LINE = re.compile(
    r'^.*(?:IMS public identity:|P-Associated-Uri:).*$', re.I | re.M)
_IMS_IDENTITY_NUMBER = re.compile(r'(?:tel|sip):(\+\d{5,})', re.I)
_IMS_IDENTITY_SIP = re.compile(
    r'sip:(\+\d{5,})@([a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?)', re.I)


def extract_ims_identity(iid) -> dict:
    """Learn the dialable number and its home domain from P-Associated-URI.

    The newest identity wins: a ported number is the same SIM being answered with a different
    public identity, so the last registration is the only one that still describes the line.
    Within one line the first dialable URI wins — carriers list the IMSI-derived IMPU (no
    number in it) alongside the E.164 identities, and the first `+` URI is the primary one.
    A SIP URI for that same number additionally names the carrier-published home domain used to
    qualify home-local short numbers. Raw identities never leave this parser.
    """
    logs = engine.logs(iid, MSISDN_LOG_TAIL_LINES)
    for line in reversed(_IMS_IDENTITY_LINE.findall(logs)):
        found = _IMS_IDENTITY_NUMBER.search(line)
        if found:
            number = found.group(1)
            domain = next((cfg.normalize_ims_home_domain(match.group(2))
                           for match in _IMS_IDENTITY_SIP.finditer(line)
                           if match.group(1) == number), "")
            return {"msisdn": number, "home_domain": domain}
    return {}


def extract_msisdn(iid):
    """Compatibility wrapper for callers that need only the registered telephone number."""
    return extract_ims_identity(iid).get("msisdn")


def _needs_ims_msisdn_learning(inst: dict) -> bool:
    """Whether the line number still has to be read out of the IMS registration.

    ModemManager OwnNumbers is only a hint: modems commonly retain a stale value across SIM
    swaps, omit the leading '+', or expose a service number instead of the IMS public identity.
    Only an unknown or hinted number justifies the initial learning loop; a number already learned
    from IMS is re-checked on a much slower cadence (see _verify_ims_msisdn).
    """
    return (not str(inst.get("msisdn") or "").strip()
            or inst.get("msisdn_source") == "modemmanager")


async def _verify_ims_msisdn(iid: str, inst: dict) -> None:
    """Follow the telephone identity the carrier hands out at registration.

    A ported number is exactly this: the same SIM, registering normally, answered with a
    different public identity. Treating the first IMS answer as permanent left the line
    presenting its previous number as caller identity indefinitely.

    This reads the identity the engine already logged for its own registrations. It used to
    force one REGISTER with the SIP packet logger enabled instead, which some IMS cores answer
    with "503 Service Unavailable" (issue #8) — a rejected registration that the health policy
    then acts on, so asking a healthy line for its number was enough to take it down.

    A manually entered number is never overridden: that is a deliberate operator choice. For
    the narrowly matched home-local carrier profile, its validated SIP identity domain is still
    learned independently because it is routing evidence rather than a replacement number.
    """
    local_codes = cfg.carrier_home_local_voice_codes(
        inst.get("mcc", ""), inst.get("mnc", ""), inst.get("carrier_identity") or {})
    number_is_ims_managed = inst.get("msisdn_source") == "ims"
    # A manual number remains authoritative, but a carrier-published home domain is separate
    # routing evidence and can still be learned for this carrier's local service number.
    if not number_is_ims_managed and not local_codes:
        return
    # A freshly booted host can have a monotonic clock below the interval.  Treat a missing
    # entry as "never checked" instead of comparing it with the clock's zero point.
    if (iid in hub._msisdn_checked
            and time.monotonic() - hub._msisdn_checked[iid]
            < MSISDN_VERIFY_INTERVAL_SECONDS):
        return
    hub._msisdn_checked[iid] = time.monotonic()
    try:
        observed_identity = await asyncio.to_thread(extract_ims_identity, iid)
    except Exception as exc:  # noqa: a transient log read failure is retried on the next interval
        log.debug("IMS number verification failed for line %s: %s", iid, type(exc).__name__)
        hub._msisdn_checked[iid] = (
            time.monotonic() - MSISDN_VERIFY_INTERVAL_SECONDS
            + MSISDN_VERIFY_FAILURE_RETRY_SECONDS)
        return
    observed = str(observed_identity.get("msisdn") or "")
    stored = str(inst.get("msisdn") or "")
    observed_domain = cfg.normalize_ims_home_domain(
        observed_identity.get("home_domain", "")) if local_codes else ""
    stored_domain = cfg.normalize_ims_home_domain(inst.get("ims_home_domain", ""))
    number_changed = bool(number_is_ims_managed and observed and observed != stored)
    domain_changed = bool(observed_domain and observed_domain != stored_domain)
    if not observed or (not number_changed and not domain_changed):
        return
    if number_changed:
        log.warning("line %s number changed at the carrier: %s -> %s", iid, stored, observed)
    if domain_changed:
        # The value is carrier routing material and can identify a private deployment. Record
        # only that it changed; never copy the domain into ordinary logs.
        log.info("line %s learned a new IMS home domain", iid)
    # instance.json and Asterisk's dialplan are snapshots taken at container start, so the
    # line would keep presenting the old number as caller identity until it is rebuilt. Rebuild
    # BEFORE committing the new number: if fail-closed egress or Docker rejects the rebuild, the
    # stored old value makes the next verification retry instead of declaring a half-applied
    # change complete.
    update = {"id": iid}
    if number_changed:
        update.update(msisdn=observed, msisdn_source="ims")
    if domain_changed:
        update["ims_home_domain"] = observed_domain
    candidate = {**inst, **update}
    try:
        await hub.drop_ami(iid)
        await asyncio.to_thread(_start_engine_checked, candidate, cfg.get_settings(),
                                os.environ.get("MDD_DEV_MOUNTS", "") == "1",
                                "ims-identity-changed")
        updated = await asyncio.to_thread(cfg.upsert_instance, update)
    except Exception as exc:  # noqa: background verification must never leak an unhandled task
        hub._msisdn_checked[iid] = (
            time.monotonic() - MSISDN_VERIFY_INTERVAL_SECONDS
            + MSISDN_VERIFY_FAILURE_RETRY_SECONDS)
        log.warning("IMS identity change could not be applied for line %s (%s); will retry",
                    iid, type(exc).__name__)
        return
    client = hub.ami.get(iid)
    if client and number_changed:
        client.msisdn = observed
    await hub.broadcast({"type": "engine", "instance": iid,
                         "event": ("msisdn_updated" if number_changed
                                   else "ims_home_domain_updated"), "args": []})
    if number_changed:
        asyncio.create_task(asyncio.to_thread(
            notify_push.dispatch, cfg.get_settings(), notify_push.EV_NUMBER_CHANGED, updated,
            observed, f"{stored or '(未知)'} → {observed}\n"
                      "运营商在 IMS 注册时下发了新号码（通常是携号转网）。线路已重建，"
                      "主叫身份和短信发信人已同步更新。"))


async def learn_msisdn(iid):
    """Read the line number out of the identity the engine logged for its own registration.

    Nothing is sent to the carrier. The previous implementation enabled the SIP packet logger
    and forced an extra REGISTER to produce a 200 OK it could read; some IMS cores answer that
    unsolicited re-registration with 503 (issue #8), which Asterisk reports as a rejected
    registration and the health policy acts on — so a line that had just come up was dropped
    purely by the attempt to learn its number. A registration the line makes anyway carries the
    same P-Associated-URI.

    An attempt that finds nothing holds the per-line learning slot for the retry interval, so
    the capped retries in _poll_instance_status span the settling period instead of being spent
    in one burst; each registration refresh re-announces the identity in any case.
    """
    try:
        observed_identity = await asyncio.to_thread(extract_ims_identity, iid)
        msisdn = str(observed_identity.get("msisdn") or "")
        if not msisdn:
            # Hold this line's learning slot for the interval: the caller's attempt cap is
            # what stops the loop, and spending it in one burst would give up seconds after
            # the line registered instead of across the window a slow log tail needs.
            await asyncio.sleep(MSISDN_LEARN_RETRY_SECONDS)
            return
        current = cfg.get_instance(iid) or {}
        # IMS registration is authoritative and may correct an OwnNumbers value
        # previously learned from ModemManager. Never overwrite a manual value.
        if current.get("msisdn") and current.get("msisdn_source") != "modemmanager":
            return
        home_codes = cfg.carrier_home_local_voice_codes(
            current.get("mcc", ""), current.get("mnc", ""),
            current.get("carrier_identity") or {})
        home_domain = cfg.normalize_ims_home_domain(
            observed_identity.get("home_domain", "")) if home_codes else ""
        identity_changed = (str(current.get("msisdn") or "") != msisdn
                            or bool(home_domain and home_domain !=
                                    cfg.normalize_ims_home_domain(
                                        current.get("ims_home_domain", ""))))
        update = {"id": iid, "msisdn": msisdn, "msisdn_source": "ims"}
        if home_domain:
            update["ims_home_domain"] = home_domain
        updated = cfg.upsert_instance(update)
        c = hub.ami.get(iid)
        if c:
            c.msisdn = msisdn
        log.info("learned line number for instance %s", iid)
        # instance.json and Asterisk's pjsip/dialplan are snapshots from container start.
        # When IMS corrected a ModemManager hint, persist-only is insufficient: outgoing
        # INVITEs would keep sending the stale P-Preferred-Identity and the carrier would
        # immediately terminate them (observed as 487 -> browser-side 603). Recreate the
        # running engine once so registration, From and PPI all use the authoritative value.
        if identity_changed and await asyncio.to_thread(engine.is_running, iid):
            await hub.drop_ami(iid)
            await asyncio.to_thread(_start_engine_checked, updated, cfg.get_settings(),
                                    os.environ.get("MDD_DEV_MOUNTS", "") == "1")
            hub.reset_health(iid, "configuration_restart")
            log.info("restarted instance %s to apply IMS line identity", iid)
        await hub.broadcast({"type": "engine", "instance": iid, "event": "msisdn", "args": [msisdn]})
    except Exception as e:  # noqa
        log.debug("learn_msisdn error: %r", e)
    finally:
        hub._learning.discard(iid)


async def sync_modem_msisdns():
    """Fill empty line numbers from ModemManager, gated by the current SIM ICCID.

    OwnNumbers can lag behind a physical SIM swap on some modems. Requiring both a
    non-empty current SIM ICCID and an exact configured-line match prevents a stale
    modem value from being assigned to whichever line happens to use the device.
    """
    observed = device_state.status().get("devices") or {}
    identities = _device_identities()
    for device_id, device in observed.items():
        cellular = (device or {}).get("cellular") or {}
        identity = identities.get(device_id) or {}
        if (_device_bridge_identity_current(identity, device)
                and identity["iccid"] != cellular.get("sim_iccid")):
            continue
        msisdn = str(cellular.get("msisdn") or "").strip()
        sim_iccid = str(cellular.get("sim_iccid") or "").strip()
        if not msisdn or not sim_iccid:
            continue
        inst = _match_instance_by_iccid(sim_iccid)
        if not inst:
            continue
        iid = str(inst["id"])
        stored = str(inst.get("msisdn") or "").strip()
        source = str(inst.get("msisdn_source") or "")
        # A manual/IMS identity is authoritative. A ModemManager hint may be corrected later
        # when host-side MCC evidence proves that only the leading international '+' was lost.
        if stored and source != "modemmanager":
            continue
        if stored == msisdn and source == "modemmanager":
            continue
        cfg.upsert_instance({"id": iid, "msisdn": msisdn,
                             "msisdn_source": "modemmanager"})
        client = hub.ami.get(iid)
        if client:
            client.msisdn = msisdn
        log.info("learned line number from modem for instance %s", iid)
        await hub.broadcast({"type": "engine", "instance": iid,
                             "event": "msisdn_updated", "args": []})


def _line_state_kind(st: dict) -> str | None:
    """Map the status machine onto the states the connectivity timeline records.

    Returns None when a sample carries no evidence about connectivity, which must not be
    written as a disconnect. compute() only reaches REGISTERING after the tunnel is
    installed, so a registration of "unknown" there means the read itself failed — the
    management timeout this codebase already refuses to treat as a carrier failure. Charting
    it as an outage makes a healthy line look like it keeps dropping.
    """
    state = str((st or {}).get("state") or "").upper()
    if state == "OK":
        return "up"
    if state == "STOPPED":
        return "off"
    detail = (st or {}).get("detail") or {}
    if state == "REGISTERING" and str(detail.get("registration") or "unknown").lower() == "unknown":
        return None
    return "down"


def _outage_detail(st: dict) -> str:
    """Compact structured evidence behind a disconnect's reason code.

    The database keeps this JSON as text for schema compatibility. The WebUI localises its
    evidence code into a short "which side failed to answer what" sentence; older free-form
    rows still render unchanged.
    """
    code = str((st or {}).get("reason_code") or "")
    detail = (st or {}).get("detail") or {}
    fqdn = str(detail.get("epdg_fqdn") or "")
    def evidence(evidence_code: str, **values) -> str:
        return json.dumps({"code": evidence_code,
                          **{key: value for key, value in values.items() if value not in (None, "", [])}},
                         ensure_ascii=False, separators=(",", ":"))

    if code == "epdg_unresolved":
        return evidence("client_dns_unresolved", peer=fqdn,
                        servers=[str(s) for s in (detail.get("nameservers") or [])])
    if code == "epdg_placeholder":
        return evidence("server_epdg_placeholder", peer=fqdn)
    if code == "tunnel_child_rekey_timeout":
        return evidence("server_epdg_child_rekey_unanswered", peer=fqdn)
    if code == "tunnel_ike_rekey_timeout":
        return evidence("server_epdg_ike_rekey_unanswered", peer=fqdn)
    if code == "tunnel_rekey_send_error":
        return evidence("client_rekey_send_failed", peer=fqdn)
    if code == "tunnel_network":
        return evidence("server_epdg_ike_unanswered", peer=fqdn)
    if code == "tunnel_sim_auth":
        return evidence("client_sim_auth_failed", peer=fqdn)
    if code == "tunnel_not_authorized":
        return evidence("server_epdg_identity_rejected", peer=fqdn)
    if code == "tunnel_no_eap":
        return evidence("server_epdg_eap_request_missing", peer=fqdn)
    if code == "tunnel_proposal":
        return evidence("server_epdg_proposal_rejected", peer=fqdn)
    if code == "tunnel_setup":
        # CONNECTING is a recovery state, not a root cause. If no timeout, rejection or
        # local send failure has appeared yet, say the earlier fault was not captured
        # instead of presenting the rebuild itself as the reason for the outage.
        return evidence("tunnel_cause_not_captured", peer=fqdn)
    if code == "reg_unanswered":
        return evidence("server_pcscf_register_unanswered", peer=detail.get("pcscf"))
    if code in {"reg_rejected", "reg_reauth_failed"}:
        return evidence("server_pcscf_sip_rejected", peer=detail.get("pcscf"),
                        status=detail.get("sip_status"))
    if code == "registering":
        return evidence("client_registration_incomplete", peer=detail.get("pcscf"))
    if code == "maintenance_rebuild":
        return evidence("client_maintenance_rebuild")
    if code == "client_engine_failure":
        return evidence("client_engine_worker_failed")
    return ""


async def _record_line_state(iid: str, st: dict) -> None:
    """Persist one observation, skipping writes that would only repeat the known state.

    Status is sampled every few seconds; committing that to SQLite unchanged would be a
    constant write load on the SD card an appliance boots from. A transition is always
    written immediately — it is the event the timeline exists to show — and an unchanged
    state is refreshed often enough to stay well inside the segment continuity window.
    """
    iid = str(iid)
    kind = _line_state_kind(st)
    if kind is None:
        # Leave the timeline untouched. A brief blind spot is absorbed by the segment
        # continuity window; a long one falls outside it and surfaces as `unknown`, which is
        # exactly what the record can honestly claim. Forget the last write so the next real
        # observation is committed immediately rather than waiting out the refresh interval.
        _line_state_written.pop(iid, None)
        return
    previous = _line_state_written.get(iid)
    if (previous and previous[0] == kind
            and time.monotonic() - previous[1] < LINE_STATE_WRITE_INTERVAL_SECONDS):
        return
    _line_state_written[iid] = (kind, time.monotonic())
    # Only a disconnect needs explaining. The first down sample carries the cause; the store
    # keeps it for the whole segment.
    reason = str((st or {}).get("reason_code") or "") if kind == "down" else ""
    try:
        await asyncio.to_thread(store.record_line_state, iid, kind, reason=reason,
                                detail=_outage_detail(st) if reason else "")
    except Exception as exc:  # noqa
        # History is diagnostic only; never let it interrupt status sampling.
        _line_state_written.pop(iid, None)
        log.debug("line state record failed instance=%s: %r", iid, exc)
    if kind == "up":
        # The timeline is pruned after three days, so it cannot answer "when was this number
        # last on a network" for a SIM kept for number-keeping. Keep one durable timestamp,
        # refreshed at most hourly: this is a number-keeping fact, not a diagnostic sample,
        # and the SD card should not pay per status poll for it.
        last = _line_registered_written.get(iid, 0.0)
        if time.monotonic() - last >= LINE_REGISTERED_WRITE_INTERVAL_SECONDS:
            _line_registered_written[iid] = time.monotonic()
            try:
                await asyncio.to_thread(store.touch_line_registered, iid)
            except Exception as exc:  # noqa
                _line_registered_written.pop(iid, None)
                log.debug("registered stamp failed instance=%s: %r", iid, exc)


def _status_poll_delay(instances: list[dict]) -> float:
    """Fast only while a running line is actively converging.

    Enabled lines can legitimately have no container while their reader is absent. PC/SC and
    Docker events wake those paths immediately, so treating STOPPED/NO_CARD as perpetually busy
    kept the whole gateway on the four-second cadence for no useful reason.
    """
    active = []
    for inst in instances:
        if not inst.get("enabled", True):
            continue
        cached = hub.status_cache.get(str(inst["id"])) or {}
        active.append((cached.get("state"),
                       (cached.get("presentation") or {}).get("actual")))
    return (STATUS_POLL_FAST_SECONDS
            if any(state in {"REGISTERING", "TUNNEL_DOWN"} or presented == "starting"
                   for state, presented in active)
            else STATUS_POLL_HEALTHY_SECONDS)


def _proxy_context(iid: str):
    settings = cfg.get_settings()
    if not proxy_health.enabled(settings):
        return None
    inst = cfg.get_instance(str(iid))
    if not inst or not inst.get("enabled", True):
        return None
    return egress.runtime_probe_context(inst, settings)


def _with_proxy_health(inst: dict, st: dict) -> dict:
    if not proxy_health.enabled(cfg.get_settings()):
        # Switched off: no probe result exists, so none is shown — not even a stale one.
        return proxy_health.annotate(st, None)
    context = _proxy_context(str(inst["id"])) if st.get("state") != "STOPPED" else None
    return proxy_health.annotate(st, hub.proxy_health.snapshot(context))


async def proxy_health_poller():
    """Probe shared active exits off the status/HTTP paths. Results are advisory only."""
    while True:
        try:
            contexts = {}
            # The operator turned the probe off (issue #275): send nothing through any exit
            # and forget earlier verdicts so re-enabling starts from a clean slate.
            probe_enabled = proxy_health.enabled(cfg.get_settings())
            if not probe_enabled:
                hub.exit_probe_passed.clear()
            instances = cfg.list_instances() if probe_enabled else []
            for inst in instances:
                iid = str(inst["id"])
                if (not inst.get("enabled", True) or inst.get("provisioning_state") == "draft"
                        or (hub.status_cache.get(iid) or {}).get("state") in (None, "STOPPED")):
                    continue
                context = _proxy_context(iid)
                if context is not None:
                    contexts.setdefault(hub.proxy_health.key(context), (iid, context))
            hub.proxy_health.prune(context for _, context in contexts.values())
            if contexts:
                before = [hub.proxy_health.snapshot(context) for _, context in contexts.values()]
                results = await asyncio.gather(*(hub.proxy_health.refresh(
                    context, lambda iid=iid: _proxy_context(iid))
                    for iid, context in contexts.values()))
                for (_, context), result in zip(contexts.values(), results):
                    if isinstance(result, dict) and result.get("state") == "passed":
                        _remember_exit_probe_passed(context)
                if before != [hub.proxy_health.snapshot(context) for _, context in contexts.values()]:
                    hub.status_wakeup.set()
        except Exception as exc:
            log.debug("proxy health collector failed: %s", type(exc).__name__)
        await asyncio.sleep(5)


async def status_poller():
    last_prune = 0.0
    while True:
        # Clear before sampling: an event arriving during the work remains set and causes an
        # immediate next pass instead of being lost between the sample and the wait.
        hub.status_wakeup.clear()
        instances = []
        try:
            instances = cfg.list_instances()
            await sync_modem_msisdns()
            await asyncio.gather(*(_poll_instance_status(inst)
                                   for inst in instances))
            await _check_line_offline(instances)
            if time.monotonic() - last_prune >= LINE_HISTORY_PRUNE_INTERVAL_SECONDS:
                last_prune = time.monotonic()
                await asyncio.to_thread(store.prune_line_states,
                                        int(time.time()) - store.LINE_STATE_RETENTION_SECONDS)
        except Exception as e:  # noqa
            log.debug("poller error: %r", e)
        try:
            await asyncio.wait_for(hub.status_wakeup.wait(), timeout=_status_poll_delay(instances))
        except asyncio.TimeoutError:
            pass


def _line_offline_observation(inst: dict) -> tuple[str | None, str]:
    """Classify a line's latest sample for the offline notification.

    Driven by the user's intent rather than by the status label: an enabled line whose
    container is not running reads STOPPED, which the timeline files as "off", but nobody
    asked for it to be off and it is exactly the kind of silent outage this exists to report.
    """
    iid = str(inst["id"])
    if not inst.get("enabled", True) or inst.get("provisioning_state") == "draft":
        return line_offline.IGNORE, ""
    st = hub.status_cache.get(iid)
    if not st:
        return None, ""
    if st.get("reason_code") in {"line_limit", "ports_unavailable"}:
        return line_offline.IGNORE, ""
    state = str(st.get("state") or "").upper()
    if state == "OK":
        return line_offline.UP, ""
    if _line_state_kind(st) is None:
        return None, ""
    allowed, blocked = _line_auto_start_allowed(inst)
    if not allowed and blocked != "no_card":
        return line_offline.IGNORE, ""
    return line_offline.DOWN, line_offline.reason_text(state, str(st.get("reason_code") or ""))


def _line_offline_state_path() -> str:
    return os.path.join(cfg.DATA_DIR, "line-offline-state.json")


def _load_line_offline_state() -> dict[str, dict]:
    try:
        with open(_line_offline_state_path(), encoding="utf-8") as handle:
            return line_offline.restore(json.load(handle))
    except (OSError, ValueError):
        return {}


def _save_line_offline_state(state: dict) -> None:
    path = _line_offline_state_path()
    try:
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(temporary, path)
    except OSError as exc:
        log.debug("cannot persist line offline state: %r", exc)


def _line_offline_clock(wall: float) -> str:
    return datetime.fromtimestamp(wall, _local_tz()).strftime("%m-%d %H:%M")


async def _check_line_offline(instances: list[dict]) -> None:
    """Announce lines that stayed offline past the threshold, and their recovery."""
    try:
        if hub.line_offline_state is None:
            hub.line_offline_state = await asyncio.to_thread(_load_line_offline_state)
        settings = cfg.get_settings()
        observations = {str(inst["id"]): _line_offline_observation(inst) for inst in instances}
        went_offline, recovered, changed = line_offline.evaluate(
            hub.line_offline_state, observations, line_offline.threshold_seconds(settings),
            time.time(), time.monotonic())
        if changed:
            await asyncio.to_thread(_save_line_offline_state,
                                    line_offline.persistable(hub.line_offline_state))
        by_id = {str(inst["id"]): inst for inst in instances}
        for event, entries in ((notify_push.EV_LINE_OFFLINE, went_offline),
                               (notify_push.EV_LINE_RECOVERED, recovered)):
            if entries:
                _announce_line_offline(settings, event, entries, by_id)
    except Exception as exc:  # noqa - a notification must never stall status sampling
        log.debug("line offline check failed: %r", exc)


def _announce_line_offline(settings: dict, event: str, entries: list[dict],
                           by_id: dict[str, dict]) -> None:
    offline = event == notify_push.EV_LINE_OFFLINE
    for entry in entries:
        log.warning("line %s %s %.0fs offline", entry["instance"],
                    "has been" if offline else "recovered after", entry["duration"])

    def describe(entry: dict) -> str:
        head = (f"已离线 {line_offline.format_duration(entry['duration'])}"
                f"（自 {_line_offline_clock(entry['since'])} 起）")
        return f"{head}。\n{entry['reason']}" if offline and entry.get("reason") else f"{head}。"

    if len(entries) == 1:
        entry = entries[0]
        inst = by_id.get(entry["instance"]) or {"id": entry["instance"]}
        tail = ("网关仍在自动重试，恢复后会再通知。" if offline
                else "线路已重新注册，可以正常收发短信和通话。")
        text = f"{describe(entry)}\n{tail}"
        source = inst.get("msisdn") or ""
        target, match = inst, None
    else:
        # Lines that drop together share a cause — the uplink, the exit, the power — and one
        # message says so better than a burst of identical ones. Feishu bots routed by line
        # still receive it when any of their lines is among them.
        names = []
        for entry in entries:
            inst = by_id.get(entry["instance"]) or {}
            name = inst.get("name") or f"线路 {entry['instance']}"
            names.append(f"• {name}：{describe(entry).replace(chr(10), ' ')}")
        tail = ("多条线路同时离线，通常是网络、出口或供电问题。网关仍在自动重试。" if offline
                else "以上线路已重新注册。")
        text = "\n".join([*names, "", tail])
        target = {"id": "", "name": f"{len(entries)} 条线路"}
        source, match = "", [entry["instance"] for entry in entries]
    asyncio.create_task(asyncio.to_thread(
        notify_push.dispatch, settings, event, target, source, text, match))


HOST_ALERT_POLL_SECONDS = 60.0
# Re-announce a condition that simply persists, rather than staying silent for days.
HOST_ALERT_REPEAT_SECONDS = float(os.environ.get("MDD_HOST_ALERT_REPEAT", "21600"))
# A condition has to stay absent this long before it counts as recovered. Without it, a
# measurement sitting near its threshold crosses back and forth all day and each re-entry
# looks like a new problem worth notifying about.
HOST_ALERT_CLEAR_SECONDS = float(os.environ.get("MDD_HOST_ALERT_CLEAR", "1800"))

HOST_ALERT_TEXT = {
    "undervoltage_now": "供电电压不足（正在发生）。网口、蜂窝模块和读卡器共用同一路供电，"
                        "欠压会让所有线路同时掉线。请更换更强的电源或为 USB 设备加独立供电。",
    "undervoltage_seen": "检测到历史欠压事件。所有线路会在欠压瞬间同时中断。",
    "throttled_now": "CPU 正在降频/节流，处理能力下降。",
    "temperature_high": "主机温度过高，已接近或进入热节流。",
    "disk_critical": "磁盘空间即将耗尽，可能损坏历史数据并导致线路无法写入运行状态。",
    "disk_low": "磁盘空间偏低。",
    "swap_pressure": "正在频繁换页。在 SD 卡上换页会拖慢所有操作并造成状态查询超时。",
    "default_route_changed": "默认路由在上行之间发生了切换，所有出站连接的源地址随之改变。",
}


# A text longer than one SMS is split by the SMSC into several SMS-DELIVER PDUs, each tagged
# in its User Data Header with (reference, total, sequence). The engine's Asterisk exposes that
# triplet (patches/asterisk/mt_concat_udh.py) and the dialplan appends it to the sms_in event,
# so the parts can be put back together here rather than surfacing as N separate messages.
# A gap left by a part that never arrives is marked with this, so a message that lost one reads
# as incomplete instead of quietly losing text. Language-neutral: the UI is bilingual and the
# message body is stored as the carrier sent it.
SMS_GAP_MARK = "[…]"


def _concat_triplet(args: list) -> tuple[int, int, int] | None:
    """Parse the (ref, total, seq) segment triplet trailing an sms_in event.

    Returns None for an ordinary single-part SMS — where the dialplan passes three empty
    strings — and for anything malformed, so such a message takes the normal path and is
    stored on its own. Also None for an older engine image that does not send the fields at
    all, which keeps the manager compatible with an engine that has not been rebuilt yet."""
    if len(args) < 5:
        return None
    try:
        ref, total, seq = (int(str(a).strip()) for a in args[2:5])
    except (TypeError, ValueError):
        return None
    if total < 2 or not 1 <= seq <= total:
        return None
    return ref, total, seq


def _join_sms_parts(bodies: list[str], seqs: list[int], total: int) -> str:
    return store.join_sms_parts(bodies, seqs, total)


def _ensure_modem_storage_cleanup() -> bool:
    """Retire legacy retention choices; device copies follow durable per-SIM history."""
    if cfg.get_settings().get("cellular_sms_storage") == "delete":
        return False
    cfg.update_settings({"cellular_sms_storage": "delete"})
    log.info("modem SMS copies will be released after durable local preservation")
    return True


def _line_subscriber(iid: str) -> str:
    """The SIM a line's messages belong to, for message identity: ICCID, else IMSI."""
    inst = cfg.get_instance(iid) or {}
    iccid = cellular_sms._normalize_iccid(inst.get("iccid"))
    if iccid:
        return f"iccid:{iccid}"
    imsi = cellular_sms._normalize_imsi(inst.get("imsi"))
    return f"imsi:{imsi}" if imsi else ""


# Opens the push sent when a late part completes a text already pushed incomplete, so the
# second notification reads as the rest of the first rather than as a new message.
SMS_COMPLETED_MARK = "（补全）"


async def _publish_completed_sms(rec: dict) -> None:
    """Announce a text that a late part has just made whole (#193).

    Its incomplete form was published when the reaper gave up waiting -- pushed like any text,
    since that is what stored it -- and many people read only the push, where the missing part
    may have been the code they were waiting for. So the whole text is pushed once more, once
    the last part is in rather than for each part on the way. It is not a new arrival for read
    state: the message stays where the reader saw it, marked completed.
    """
    iid = str(rec["instance"])
    await asyncio.to_thread(_harvest_allowance_reply, iid, rec["peer"])
    _dispatch_push(notify_push.EV_INCOMING_SMS, iid, rec["peer"],
                   SMS_COMPLETED_MARK + rec["body"])


async def _publish_incoming_sms(rec: dict) -> None:
    """Announce one newly stored inbound text, whichever transport delivered it."""
    iid = str(rec["instance"])
    await hub.broadcast({"type": "sms", "instance": iid, "message": rec})
    if (rec.get("kind") or "sms") == "mms":
        # Pushed by the MMS worker once there is content to show, or once it is clear there
        # will not be; a push now could only say "an MMS is on its way".
        hub.mms_wakeup.set()
        return
    await asyncio.to_thread(_harvest_allowance_reply, iid, rec["peer"])
    _dispatch_push(notify_push.EV_INCOMING_SMS, iid, rec["peer"], rec["body"])


def _mms_push_text(rec: dict) -> str:
    mms_state = rec.get("mms") or {}
    parts = [p for p in mms_state.get("parts") or []
             if not str(p.get("content_type", "")).startswith(("text/", "application/smil"))]
    summary = "[MMS]"
    if mms_state.get("subject"):
        summary += f" {mms_state['subject']}"
    if rec.get("body") and rec["body"] != mms_state.get("subject"):
        summary += f"\n{rec['body']}"
    if parts:
        summary += f"\n({len(parts)} attachment{'s' if len(parts) != 1 else ''})"
    elif mms_state.get("state") in ("notified", "failed", "expired") and mms_state.get("size"):
        summary += f" ({int(mms_state['size']) // 1024 or 1} KB, not downloaded)"
    return summary


# How often the MMS worker looks for attachment files an interrupted save or deletion left,
# and for uploads of a message that was never sent.
MMS_SWEEP_SECONDS = 3600


async def mms_worker():
    """Retrieve notified MMS from the MMSC, retrying on the schedule mms.download() sets."""
    try:
        await asyncio.to_thread(store.reset_interrupted_mms)
    except Exception as exc:  # noqa
        log.debug("MMS state recovery failed: %r", exc)
    swept = time.monotonic()
    while True:
        try:
            await asyncio.wait_for(hub.mms_wakeup.wait(), timeout=20)
        except asyncio.TimeoutError:
            pass
        hub.mms_wakeup.clear()
        if time.monotonic() - swept > MMS_SWEEP_SECONDS:
            swept = time.monotonic()
            try:
                removed = await asyncio.to_thread(store.sweep_mms_orphans)
                if removed:
                    log.info("removed %d unreferenced MMS file(s)", removed)
                removed = await asyncio.to_thread(mms_staging.sweep)
                if removed:
                    log.info("removed %d abandoned MMS attachment upload(s)", removed)
            except Exception as exc:  # noqa
                log.debug("MMS sweep failed: %r", exc)
        try:
            due = await asyncio.to_thread(store.due_mms_downloads)
        except Exception as exc:  # noqa
            log.debug("MMS queue read failed: %r", exc)
            continue
        # Lines on different modems download in parallel; mms.io_lock() serialises the
        # exchanges that share one modem.
        await asyncio.gather(*(_process_mms_download(row) for row in due))


async def _process_mms_download(row: dict) -> None:
    mid, iid = int(row["message_id"]), str(row["instance"])
    try:
        inst = await asyncio.to_thread(cfg.get_instance, iid)
        settings = (mms_transport.resolve_settings(inst) if inst else {})
        forced = mid in hub.mms_forced
        if not inst or not settings.get("enabled") or not (settings.get("auto_download")
                                                           or forced):
            # Parked until someone asks for it; say once that it arrived.
            await asyncio.to_thread(store.set_mms_state, mid, row["state"],
                                    next_attempt_ts=None)
            rec = await asyncio.to_thread(store.get_message, mid)
            if rec and int(row.get("attempts") or 0) == 0:
                _dispatch_push(notify_push.EV_INCOMING_SMS, iid, rec["peer"], _mms_push_text(rec))
            return
        hub.mms_forced.discard(mid)
        result = await asyncio.to_thread(mms.download, inst, mid)
        rec = await asyncio.to_thread(store.get_message, mid)
        if not rec:
            return
        await hub.broadcast({"type": "sms", "instance": iid, "message": rec})
        if result.get("ok"):
            log.info("retrieved MMS %d on line %s", mid, iid)
            _dispatch_push(notify_push.EV_INCOMING_SMS, iid, rec["peer"], _mms_push_text(rec))
        else:
            log.info("MMS %d on line %s not retrieved: %s", mid, iid, result.get("error"))
            if (result.get("final") and not result.get("expired") and not forced
                    and int(row.get("attempts") or 0) == 0):
                _dispatch_push(notify_push.EV_INCOMING_SMS, iid, rec["peer"],
                               _mms_push_text(rec))
    except Exception as exc:  # noqa
        log.warning("MMS download %d failed unexpectedly: %r", mid, exc)
        # Last resort when mms.download() could not record the failure itself (the database
        # was unavailable too): put the MMS back on the retry schedule.
        try:
            await asyncio.to_thread(store.release_stuck_mms_download, mid)
        except Exception as inner:  # noqa
            log.warning("MMS %d could not be requeued: %r", mid, inner)


async def _publish_binary_sms(result: dict) -> None:
    """Announce what a binary SMS turned out to be: an MMS, a delivery report, or a filed
    payload nobody reads (which refreshes a count, never a toast or a push)."""
    iid = str(result["instance"])
    if result.get("message"):
        await _publish_incoming_sms(result["message"])
    elif result.get("delivery"):
        await hub.broadcast({"type": "sms", "instance": iid, "message": result["delivery"]})
    elif result.get("filed"):
        await hub.broadcast({"type": "sms", "instance": iid, "binary": True})


def _ingest_binary_sms(iid: str, sender: str, data: bytes, *, transport: str,
                       sent_ts: int | None = None, pdu=None, segment=None,
                       body_text: str = "") -> dict:
    """Route one binary SMS payload: an MMS push to the MMS store, anything else to filing.

    Returns {"binary": True, "instance", "message"|"delivery"|"filed"} so the caller can
    announce it; falsy "message" with "handled" means a notification already held.
    """
    result = mms.handle_wap_push(iid, sender, data, transport=transport, sent_ts=sent_ts)
    if result.get("handled"):
        return {**result, "binary": True, "instance": str(iid),
                "direction": "in"} if (result.get("message") or result.get("delivery")) else None
    rec = store.add_binary_sms(
        iid, sender, ts=sent_ts, transport=transport,
        tp_pid=getattr(pdu, "tp_pid", None), tp_dcs=getattr(pdu, "tp_dcs", None),
        concat=segment, udh_hex=getattr(pdu, "udh_hex", ""),
        tpdu_hex=getattr(pdu, "tpdu_hex", ""), body_hex=bytes(data).hex())
    log.info("filed a non-text SMS from %s on line %s (pid=%s dcs=%s, %d bytes) — "
             "not shown as a message", sender, iid, rec["tp_pid"], rec["tp_dcs"],
             len(rec["body_hex"]) // 2)
    return {"binary": True, "instance": str(iid), "direction": "in", "filed": rec}


async def sms_segment_reaper():
    """Store what a multi-part SMS collected when the rest of its parts never arrive.

    Carriers deliver the parts of one text within seconds, so a group still incomplete after
    store.SEGMENT_TIMEOUT is not going to be completed. Publishing the partial text (with the
    gaps marked) is strictly better than holding it forever: the user still sees who wrote and
    most of what they said."""
    while True:
        await asyncio.sleep(60)
        try:
            stale = await asyncio.to_thread(store.take_stale_sms_segments, publish=True)
        except Exception as exc:  # noqa
            log.debug("SMS segment sweep failed: %r", exc)
            continue
        try:
            for group in await asyncio.to_thread(store.take_stale_sms_segments, kind="wap"):
                for seq, body in zip(group["seqs"], group["bodies"]):
                    await asyncio.to_thread(
                        store.add_binary_sms, str(group["instance"]), group["peer"],
                        ts=group["first_ts"], body_hex=body,
                        concat=(group["concat_ref"], group["total"], seq))
        except Exception as exc:  # noqa
            log.debug("stale WAP Push sweep failed: %r", exc)
        try:
            await asyncio.to_thread(store.prune_late_sms_groups)
        except Exception as exc:  # noqa
            log.debug("late SMS group prune failed: %r", exc)
        for group in stale:
            iid = str(group["instance"])
            body = _join_sms_parts(group["bodies"], group["seqs"], group["total"])
            log.info("incomplete multi-part SMS on line %s from %s: parts %s of %d — storing "
                     "what arrived", iid, group["peer"],
                     ",".join(str(n) for n in group["seqs"]), group["total"])
            rec = group["message"]
            await _publish_incoming_sms(rec)


def _host_alert_summary(alerts: list[dict]) -> str:
    lines = []
    for item in alerts:
        detail = ", ".join(f"{k}={v}" for k, v in (item.get("detail") or {}).items())
        text = HOST_ALERT_TEXT.get(item["code"], item["code"])
        lines.append(f"[{item['severity']}] {text}" + (f" ({detail})" if detail else ""))
    return "\n".join(lines)


def _visible_host_alerts(alerts: list[dict], state: dict) -> list[dict]:
    """Hide acknowledged conditions until the poller observes a sustained recovery."""
    return [item for item in alerts
            if not (state.get(item["code"]) or {}).get("acknowledged")]


async def host_health_poller():
    """Announce host conditions that take every line down at once.

    Displaying this only in a panel is not enough: the whole point is that it explains an
    outage nobody would otherwise attribute to the box. Notifications fire on the transition
    into a condition, then only on a long repeat interval, so a persistent brown-out does not
    become a stream nobody reads.

    The suppression state is persisted because it is measured in hours: keeping it in memory
    meant every manager restart re-announced everything that was already known, and an
    appliance is restarted for upgrades far more often than these conditions change.
    """
    if hub.host_alert_state is None:
        hub.host_alert_state = _load_host_alert_state()
    state = hub.host_alert_state
    streaks: dict[str, int] = {}
    previous_alerts = None
    while True:
        try:
            # Docker df walks every image-layer xattr on DSM and can occupy dockerd for minutes.
            # The minute health sampler needs host health, not an inventory of reclaimable
            # layers; explicit cleanup actions refresh that inventory after the operator asks.
            snapshot = await asyncio.to_thread(
                sysinfo.collect, cfg.DATA_DIR, include_docker_storage=False)
            # Rate-based conditions need the previous sample; the first pass reports none.
            alerts = sysinfo.alerts(snapshot, hub.host_snapshot or None)
            alerts = _sustained_alerts(alerts, streaks)
            now = time.time()
            codes = {item["code"] for item in alerts}
            for code, entry in list(state.items()):
                if code in codes:
                    entry.pop("missing_since", None)
                    continue
                missing_since = entry.setdefault("missing_since", now)
                if now - missing_since >= HOST_ALERT_CLEAR_SECONDS:
                    state.pop(code, None)       # genuinely recovered; a return may notify again
            visible = _visible_host_alerts(alerts, state)
            hub.host_snapshot, hub.host_alerts = snapshot, visible
            fresh = [item for item in visible
                     if now - float((state.get(item["code"]) or {}).get("at", 0))
                     >= HOST_ALERT_REPEAT_SECONDS]
            if fresh:
                for item in fresh:
                    state[item["code"]] = {"at": now}
                    log.warning("host alert %s (%s): %s", item["code"], item["severity"],
                                item.get("detail"))
                await hub.broadcast({"type": "host_alert",
                                     "alerts": [item["code"] for item in fresh]})
                asyncio.create_task(asyncio.to_thread(
                    notify_push.dispatch, cfg.get_settings(), notify_push.EV_HOST_ALERT,
                    {"id": "host", "name": snapshot.get("model") or "gateway"},
                    snapshot.get("model") or "gateway", _host_alert_summary(fresh)))
            if fresh or codes != previous_alerts:
                previous_alerts = codes
                await asyncio.to_thread(_save_host_alert_state, state)
        except Exception as exc:  # noqa
            log.debug("host health poll failed: %r", exc)
        await asyncio.sleep(HOST_ALERT_POLL_SECONDS)


def _sustained_alerts(alerts: list[dict], streaks: dict[str, int]) -> list[dict]:
    """Drop conditions that have not held long enough to be worth acting on.

    A one-sample spike is real but not actionable: it is what a container start costs on this
    hardware. Reporting it anyway is how an indicator earns the reputation that makes people
    ignore the one explaining a genuine outage.
    """
    present = {item["code"] for item in alerts}
    for code in list(streaks):
        if code not in present:
            del streaks[code]
    kept = []
    for item in alerts:
        code = item["code"]
        if code not in SUSTAINED_ALERT_CODES:
            kept.append(item)
            continue
        streaks[code] = streaks.get(code, 0) + 1
        if streaks[code] >= SUSTAINED_ALERT_SAMPLES:
            kept.append({**item, "detail": {**(item.get("detail") or {}),
                                            "samples": streaks[code]}})
    return kept


def _save_exit_ledgers() -> None:
    path = _exit_ledger_path()
    try:
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(hub.exit_ledgers, handle)
        os.replace(temporary, path)
    except OSError as exc:
        log.debug("cannot persist exit failover ledger: %r", exc)


def _peer_line_registered(iid: str, country: str) -> bool:
    """Whether another line of the same country is registered right now.

    Lines of one country share one exit. A registered peer is living proof the exit can carry
    IMS — and a tunnel that moving the exit would tear down, which is the disruption this
    design exists to avoid. While one holds, eviction is off the table.
    """
    if not country:
        return False
    for other in cfg.list_instances():
        oid = str(other.get("id") or "")
        if oid == str(iid) or not other.get("enabled", True):
            continue
        if egress.line_country(other) != country:
            continue
        if (hub.status_cache.get(oid) or {}).get("state") == "OK":
            return True
    return False


def _distinct_cards_present() -> int:
    """How many different SIMs this host can currently see.

    Decides only how a SW=9862 is worded, so an unreadable cache falls back to the cautious
    plural reading rather than asserting a single-SIM host that may not be one.
    """
    try:
        return len({str(entry.get("iccid") or "")
                    for entry in hub.cards.values() if entry.get("iccid")}) or 2
    except Exception:  # noqa - the card cache is a hint here, never the decision itself
        return 2


def _local_card_fault(iid: str, inst: dict) -> str:
    """Why this line's own reader binding, not its exit, explains the freeze — or "".

    No exit node can make a line open the wrong SIM, yet that failure arrives looking exactly
    like one the exit caused: the tunnel comes up, IMS registration is rejected, and the freeze
    lands on the failover path. Attributed to the exit it walks the whole candidate pool and
    tears down sibling lines' working tunnels, while the real fault — a reader binding pointing
    at another line's card — sits untouched and unmentioned for as long as anyone is willing to
    watch containers rebuild. Checked before classify() so the exit is never blamed for it.
    """
    pin = engine.read_run_json(iid, "pin_status.json") or {}
    swu = engine.read_run_json(iid, "swu_status.json") or {}
    usim = engine.read_run_json(iid, "usim_status.json") or {}
    # pin_keeper, ami_usim and swu_ike each check the card they were handed, so any of the three
    # can be the one that caught it.
    if "WRONG_CARD" in (pin.get("state"), usim.get("state"), swu.get("state")):
        detail = str(pin.get("detail") or usim.get("detail") or "").strip()
        if not detail and swu.get("iccid"):
            detail = f"the tunnel reader holds ICCID {swu['iccid']}"
        return detail or "the bound reader holds another line's SIM"
    # A reader NAME that differs from the stored one is not by itself a fault. The USB-port
    # binding exists precisely so a line keeps opening the reader that physically holds its SIM
    # after pcscd renames or re-enumerates it. When the card in that reader identified itself as
    # this line's, the name is settled evidence of nothing and must not be second-guessed:
    # treating it as a fault would hold the line forever and, worse, silently disable exit
    # failover for a line whose real problem is its exit. The name only speaks when the card
    # would not — which is exactly the case the check was added for.
    card_iccid = str(pin.get("iccid") or "").strip()
    line_iccid = str(inst.get("iccid") or "").strip()
    card_confirmed = bool(card_iccid and line_iccid and card_iccid == line_iccid)
    # Only full PC/SC names are comparable: legacy numeric indexes and imsi:/iccid: specs name
    # a search, not a slot.
    bound = str(inst.get("pin_reader") or "").strip()
    opened = str(pin.get("reader") or "").strip()
    comparable = bound and not bound.isdigit() and not bound.startswith(("imsi:", "iccid:"))
    if not card_confirmed and comparable and opened and opened != bound:
        return f"the engine opened {opened!r} but this line is bound to {bound!r}"
    # SW=9862 is "incorrect MAC": the card computed a different response to the carrier's AKA
    # challenge than the network expected. Which cause that points at depends on how many SIMs
    # the host can even see — a mix-up is physically impossible with one, and naming it anyway
    # sends the operator to the hardware when the answer is on the carrier's side.
    if "9862" in str(usim.get("detail") or ""):
        if _distinct_cards_present() > 1:
            return ("USIM AUTHENTICATE returned SW=9862 (incorrect MAC) — with more than one "
                    "SIM on this host, the reader is most likely holding another line's SIM")
        return ("USIM AUTHENTICATE returned SW=9862 (incorrect MAC) — the carrier rejected "
                "this SIM's key material; on a single-SIM host that points at provisioning "
                "or subscription, not at a reader mix-up")
    return ""


def _judge_exit_failure(iid: str, inst: dict, st: dict, stable_for: float,
                       *, failed_probe: dict | None = None) -> str:
    """Attribute one line freeze and act on it: hold, move the exit, back off, or stop.

    Runs on the freeze path only, so reading the tunnel's own evidence here costs nothing in
    the steady state. Both reads are deliberately cheap — the full diagnostic snapshot is
    captured separately and must not be on this decision's critical path.
    """
    iid = str(iid)
    if failed_probe is not None and egress.exit_probe_context(
            inst, cfg.get_settings()) != failed_probe:
        return failover.HOLD
    local = _local_card_fault(iid, inst)
    if local:
        log.warning("line %s froze (%s): %s — a local binding fault, not evidence against "
                    "this line's exit", iid, st.get("reason_code"), local)
        return failover.HOLD
    country = egress.line_country(inst)
    exits = (egress.status().get("exits") or {}).get(country) or {}
    if failed_probe is not None and any(
            exits.get(key) != failed_probe.get(key) for key in
            ("node", "node_tag", "proxy_host", "proxy_port", "candidates")):
        return failover.HOLD
    if (not cfg.get_settings().get("proxy", {}).get("enabled", False)
            or exits.get("mode") != "subscription"):
        # Direct, single-node and disabled routes have no pool to walk, so a ledger for them
        # is stale by definition.
        if hub.exit_ledgers.pop(iid, None) is not None:
            _save_exit_ledgers()
        return failover.HOLD
    if not exits.get("node"):
        # A subscription exit whose node is momentarily unknown: the host blanks it on every
        # status cycle until the Clash API answers, so a slow query or a sing-box restart
        # leaves it empty for one cycle. That says nothing about the exit — keep the walk
        # (tried, exhausted, given_up) intact and judge again on the next freeze.
        return failover.HOLD
    node = str(exits.get("node") or "")
    candidates = [str(name) for name in (exits.get("candidates") or [])]
    pinned = exits.get("selection") == "manual"
    peer_registered = _peer_line_registered(iid, country)
    swu, retransmits = "", None
    if failed_probe is None:
        try:
            swu = (engine.read_run_json(iid, "swu_status.json") or {}).get("state") or ""
        except Exception as exc:  # noqa
            log.debug("cannot read tunnel evidence for line %s: %r", iid, exc)
        try:
            evidence = engine.ike_evidence(iid) or {}
            if evidence.get("available", True) and evidence.get("retransmits") is not None:
                retransmits = int(evidence["retransmits"])
        except Exception as exc:
            log.debug("cannot read IKE evidence for line %s: %r", iid, exc)
    # Current end-to-end UDP failure outweighs historical uptime and stale CONNECTED
    # files from a removed engine. The ordinary freeze path keeps its conservative policy.
    verdict = (failover.BLAMES_EXIT if failed_probe is not None else
               failover.classify(swu, retransmits, stable_for,
                                 egress.RESELECT_MIN_STABLE_SECONDS,
                                 reason_code=st.get("reason_code") or "unknown"))
    revision = egress.country_connection_revision(cfg.get_settings().get("proxy") or {}, country)
    previous = hub.exit_ledgers.get(iid) or {}
    if previous.get("config_revision") != revision:
        previous = {}
    was_backing_off = bool(previous.get("exhausted"))
    action, ledger = failover.record(previous, verdict, node,
                                     pinned, candidates, peer_registered=peer_registered)
    ledger["config_revision"] = revision
    hub.exit_ledgers[iid] = ledger
    _save_exit_ledgers()
    log.info("line %s froze (%s) after %.0fs healthy; tunnel=%s ike_retransmits=%s "
             "-> blames %s, action %s (node=%s strikes=%d tried=%d/%d peer=%s)",
             iid, st.get("reason_code"), stable_for, swu or "unknown", retransmits,
             verdict, action, node or "unknown", ledger.get("strikes") or 0,
             len(ledger.get("tried") or []), len(candidates), peer_registered)
    if action == failover.SWITCH:
        try:
            reselect_options = {"stable_for": stable_for}
            if failed_probe is not None:
                reselect_options.update(stable_for=0.0, probe_context=failed_probe)
            egress.request_reselect(inst, f"health-freeze:{st['reason_code']}",
                                    **reselect_options)
        except Exception as exc:  # noqa
            log.warning("exit reselect request failed for line %s: %s", iid, exc)
    elif verdict == failover.BLAMES_EXIT and not peer_registered and country:
        # The exit is at fault and we are NOT moving off it — either the strike count is still
        # short, the pool is exhausted, or the node is pinned. Holding is right, but it leaves
        # one recoverable failure unattended: a sing-box session whose outbound died is kept
        # alive by this line's own IKE retransmits (each one refreshes the idle timer), so the
        # rebuild loop feeds packets to a connection that can never answer and the line never
        # recovers on its own. Ask the host to close that country's sessions so the next
        # attempt dials afresh.
        #
        # Safe by construction against the failover principles: it changes no node, respects a
        # pin, and the peer check above means no sibling line is registered over this exit, so
        # nothing that currently works is torn down.
        try:
            egress.report_stalled_exit(
                country, node, f"health-freeze:{st['reason_code']}", iid,
                config_revision=str(exits.get("config_revision") or ""))
        except Exception as exc:  # noqa
            log.debug("stalled-exit report failed for line %s: %r", iid, exc)
    # Independent of the branch above, not an alternative to it: closing dead sessions and
    # telling the operator the line is stuck are different jobs, and a backed-off line needs
    # both. (Chaining this onto the same if/elif silently swallowed the notification.)
    if action in (failover.GIVE_UP, failover.REPORT) or (
            action == failover.BACK_OFF and not was_backing_off):
        text = failover.summarise(ledger, action, country, pinned)
        log.warning("line %s: %s", iid, text)
        asyncio.create_task(asyncio.to_thread(
            notify_push.dispatch, cfg.get_settings(), notify_push.EV_LINE_UNRECOVERABLE,
            inst, node or country.upper(), text))
    return action


# How long a recent registration shields an exit whose DNS/STUN probe goes unanswered
# (issue #275). Applies only when the probe was merely unanswered (not a SOCKS5/relay
# error) AND the node has never passed a public UDP probe before — once a node has answered
# DNS/STUN, a sudden probe failure alongside a failed engine start means the exit went dead,
# not that it blocks public probes. Kept short (5 min) so even an opaque node that dies is
# walked away from promptly rather than leaving a line offline for ~40 minutes.
EXIT_CARRIED_IMS_SECONDS = 300.0
_EXIT_IDENTITY = ("country", "config_fingerprint", "node", "node_tag")


def _remember_exit_carried_ims(inst: dict) -> None:
    """Note that this line's current exit is carrying a registration right now."""
    try:
        context = egress.runtime_probe_context(inst, cfg.get_settings())
    except Exception as exc:  # noqa: bookkeeping must never break status sampling
        log.debug("cannot identify exit for line %s: %r", inst.get("id"), exc)
        return
    if context and context.get("node") and context.get("country"):
        hub.exit_carried_ims[context["country"]] = {
            **{key: context.get(key) for key in _EXIT_IDENTITY}, "at": time.monotonic()}


def _exit_recently_carried_ims(context: dict) -> bool:
    seen = hub.exit_carried_ims.get(str(context.get("country") or "")) or {}
    return (bool(seen) and all(seen.get(key) == context.get(key) for key in _EXIT_IDENTITY)
            and time.monotonic() - float(seen.get("at") or 0) <= EXIT_CARRIED_IMS_SECONDS)


def _exit_identity(context: dict | None) -> tuple | None:
    if not context or not context.get("node") or not context.get("country"):
        return None
    return tuple(context.get(key) for key in _EXIT_IDENTITY)


def _remember_exit_probe_passed(context: dict | None) -> None:
    """Note that this exit answered public DNS/STUN at least once."""
    identity = _exit_identity(context)
    if identity is None or not proxy_health.enabled(cfg.get_settings()):
        return
    country, fingerprint = identity[0], identity[1]
    hub.exit_probe_passed = {
        entry for entry in hub.exit_probe_passed
        if entry[0] != country or entry[1] == fingerprint}
    hub.exit_probe_passed.add(identity)


def _exit_passed_udp_probe(context: dict) -> bool:
    identity = _exit_identity(context)
    return identity is not None and identity in hub.exit_probe_passed


async def _judge_failed_start_exit(iid: str, inst: dict) -> str:
    """Revisit exit attribution when recovery cannot even start a replacement engine."""
    if not proxy_health.enabled(cfg.get_settings()):
        # The operator turned the DNS/STUN probe off because it misjudges their exits. No
        # probe means no evidence against the exit, so nothing here may move it; the normal
        # retry cadence and the offline notification carry on unchanged.
        return failover.HOLD
    country = egress.line_country(inst)
    if _peer_line_registered(str(iid), country):
        return failover.HOLD
    health = hub.health_for(iid)
    evidence = await asyncio.to_thread(egress.probe_current_exit, inst, cfg.get_settings())
    settings = cfg.get_settings()
    if not proxy_health.enabled(settings):
        return failover.HOLD
    current_inst = cfg.get_instance(str(iid))
    if (evidence is None or hub.health.get(str(iid)) is not health or not current_inst
            or not _line_auto_start_allowed(current_inst)[0]
            or _peer_line_registered(str(iid), country)):
        return failover.HOLD
    context = evidence["context"]
    if egress.exit_probe_context(current_inst, settings) != context:
        return failover.HOLD
    if evidence["reachable"]:
        _remember_exit_probe_passed(context)
        ledger = hub.exit_ledgers.get(str(iid)) or {}
        if (ledger.get("node") == context["node"]
                and ledger.get("config_revision") == context["config_revision"]
                and ledger.get("strikes")):
            ledger["strikes"] = 0
            _save_exit_ledgers()
        return failover.HOLD
    if (evidence.get("unanswered") and not _exit_passed_udp_probe(context)
            and _exit_recently_carried_ims(context)):
        return failover.HOLD
    log.warning("line %s failed startup and its current country exit failed the UDP probe; "
                "re-evaluating automatic exit selection", iid)
    return _judge_exit_failure(str(iid), current_inst, {"reason_code": "egress_unavailable"},
                               0.0, failed_probe=context)


def _host_alert_state_path() -> str:
    return os.path.join(cfg.DATA_DIR, "host-alert-state.json")


def _load_host_alert_state() -> dict:
    try:
        with open(_host_alert_state_path(), encoding="utf-8") as handle:
            loaded = json.load(handle)
        return {str(k): v for k, v in loaded.items() if isinstance(v, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def _save_host_alert_state(state: dict) -> None:
    path = _host_alert_state_path()
    try:
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(temporary, path)
    except OSError as exc:
        log.debug("cannot persist host alert state: %r", exc)


async def _publish_cellular_sms(discovered: list[dict], scanner: cellular_sms.Scanner,
                                *, notify: bool = True) -> int:
    """Persist modem SMS, publish it, then release only its proven durable modem copy."""
    imported = 0
    for item in discovered:
        if item.get("_local_only"):
            preserved = await asyncio.to_thread(
                store.local_modem_sms_is_preserved,
                item["instance"], item.get("_modem_iccid") or "",
                item.get("_daemon_epoch") or "", item.get("_modem_path") or "",
                item.get("_sms_path") or "",
                cellular_sms._content_hash(item["peer"], item["body"]))
            if preserved:
                await asyncio.to_thread(scanner.delete_preserved, item)
            continue
        rec = await asyncio.to_thread(
            store.add_imported_message, item["fingerprint"], item["instance"],
            item["direction"], item["peer"], item["body"], item["ts"],
            item["transport"])
        if rec:
            imported += 1
            await hub.broadcast({"type": "sms", "instance": rec["instance"],
                                 "message": rec})
            if notify and rec["direction"] == "in":
                await asyncio.to_thread(
                    _harvest_allowance_reply, rec["instance"], rec["peer"])
                _dispatch_push(notify_push.EV_INCOMING_SMS, rec["instance"],
                               rec["peer"], rec["body"])
        # Visible imports need their exact durable row. The regular scanner separately
        # archives opaque, historical and cleared-history copies without resurrecting them.
        preserved = await asyncio.to_thread(
            store.imported_cellular_message_is_preserved,
            item["fingerprint"], item["instance"], item["direction"],
            item["peer"], item["body"], item["ts"], item["transport"])
        if preserved:
            await asyncio.to_thread(scanner.delete_preserved, item)
    return imported


async def cellular_sms_poller():
    """Import SMS received by the 4G modem even when its VoWiFi engine is stopped."""
    scanner = cellular_sms.Scanner(local_sms_tracker=store)

    def ingest(record: dict) -> dict | None:
        if record.get("data"):
            result = _ingest_binary_sms(record["instance"], record["peer"], record["data"],
                                        transport="cellular", sent_ts=record["ts"] or None)
            # Keep the exact binary payload as the durable cleanup proof even when an MMS
            # notification is a duplicate or has been deliberately removed from the UI.
            store.add_binary_sms(record["instance"], record["peer"], ts=record["ts"] or None,
                                 transport="cellular", body_hex=record["data"].hex())
            return result
        return store.add_imported_message(
            record["fingerprint"], record["instance"], record["direction"], record["peer"],
            record["body"], record["ts"], "cellular")

    while True:
        try:
            async with hub.cellular_sms_lock:
                # Reload the saved SIM bindings; legacy retention choices cannot disable
                # release of device copies after durable preservation.
                conf = await asyncio.to_thread(cfg.load)
                settings = conf.get("settings") or {}
                stored = await asyncio.to_thread(
                    scanner.poll, list((conf.get("instances") or {}).values()), ingest,
                    policy=cellular_sms.storage_policy(settings))
                for rec in stored:
                    if rec.get("binary"):
                        await _publish_binary_sms(rec)
                    elif rec["direction"] == "in":
                        await _publish_incoming_sms(rec)
                    else:
                        await hub.broadcast({"type": "sms", "instance": rec["instance"],
                                             "message": rec})
        except Exception as exc:  # noqa
            log.debug("cellular SMS poll failed: %r", exc)
        await asyncio.sleep(5)


def _queue_saved_proxy_change(previous: dict) -> None:
    # Worker-thread responses may complete out of order. Always queue the latest durable
    # settings once this callback reaches the control event loop.
    _queue_changed_country_exits(previous, cfg.get_settings().get("proxy") or {})


def _queue_changed_country_exits(previous: dict, current: dict) -> None:
    """A saved link change invalidates only the lines and failure history using that exit."""
    changed = False
    for inst in cfg.list_instances():
        iid, country = str(inst["id"]), egress.line_country(inst)
        if not country:
            continue
        if egress.country_connection_revision(previous, country) == \
                egress.country_connection_revision(current, country):
            if iid in hub.egress_updates:
                # A display-only save must not strand an already pending connection edit.
                hub.egress_updates[iid]["revision"] = egress.country_exit_revision(current, country)
            continue
        changed = hub.exit_ledgers.pop(iid, None) is not None or changed
        hub.ok_since.pop(iid, None)
        health = hub.health_for(iid)
        # A node edit is not permission to retry a blocked/wrong SIM PIN or enable a line.
        if (not inst.get("enabled", True)
                or health.get("frozen_code") in {"pin_wrong", "pin_invalid", "pin_blocked", "pin_required"}
                or (current.get("enabled") and not
                    ((current.get("exits") or {}).get(country) or {}).get("enabled"))):
            hub.egress_updates.pop(iid, None)
            continue
        hub.egress_updates[iid] = {
            "revision": egress.country_exit_revision(current, country),
            "running": False, "retry_at": 0.0,
        }
    if changed:
        _save_exit_ledgers()


async def _apply_changed_country_exit(iid: str, ticket: dict) -> None:
    """Rebuild through the ordinary identity/PIN/route gates, retaining a newer queued edit."""
    epoch = hub.hotplug_epochs.get(iid, 0)
    if iid in hub.egress_rebuilding or iid in hub._learning or hub.health_for(iid).get("auto_retrying"):
        ticket.update(running=False, retry_at=time.monotonic() + 2)
        return
    hub.egress_rebuilding.add(iid)
    try:
        inst = await asyncio.to_thread(cfg.get_instance, iid)
        if not inst or not _line_auto_start_allowed(inst)[0]:
            if hub.egress_updates.get(iid) is ticket:
                hub.egress_updates.pop(iid, None)
            return
        settings = await asyncio.to_thread(cfg.get_settings)
        country = egress.line_country(inst)
        if (hub.egress_updates.get(iid) is not ticket
                or egress.country_exit_revision(settings.get("proxy") or {}, country)
                != ticket["revision"]):
            return
        runtime = await hub.runtime.get(iid, force=True)
        if runtime.get("running"):
            ami = await hub.ami_for(iid, runtime)
            channels = await ami.active_channel_count() if ami else None
            # Let a live call finish. Unknown AMI on an established tunnel is not zero calls.
            if channels or (channels is None and await asyncio.to_thread(engine.tunnel_installed, iid)):
                ticket["retry_at"] = time.monotonic() + 5
                return
        if hub.egress_updates.get(iid) is not ticket:
            return
        await _start_instance(iid, health_reason="maintenance_rebuild",
                              engine_reason="country-exit-updated", automatic_epoch=epoch)
        hub.runtime.invalidate(iid)
        if hub.egress_updates.get(iid) is ticket:
            hub.egress_updates.pop(iid, None)
        _record_lifecycle(iid, "recovery_succeeded", "maintenance_rebuild", card_present=True)
    except Exception as exc:
        code = _recovery_failure_code(exc)
        if code == "shutdown_pending":
            _mark_shutdown_pending(iid)
        if hub.egress_updates.get(iid) is not ticket:
            return
        if code == "recovery_cancelled":
            hub.egress_updates.pop(iid, None)
            return
        blocked = code in {"pin_required", "pin_invalid", "pin_wrong", "pin_blocked",
                           "card_mismatch", "no_card", "card_unreadable", "line_limit",
                           "shutdown_pending", egress.EPDG_PLACEHOLDER}
        if blocked:
            hub.egress_updates.pop(iid, None)
            health = hub.health_for(iid)
            reason = "SIM or line configuration requires attention before starting."
            if code == egress.EPDG_PLACEHOLDER:
                reason = status_mod.REASONS[code]
            if code == health.get("frozen_code") and health.get("frozen_reason"):
                reason = health["frozen_reason"]
            health.update(frozen_code=code, next_retry_at=None, frozen_reason=reason)
        else:
            ticket["retry_at"] = time.monotonic() + 30
        _record_lifecycle(iid, "recovery_cancelled" if blocked else "recovery_failed", code,
                          delay_seconds=0 if blocked else 30)
        log.warning("saved country exit update could not start line %s (%s)", iid, code)
    finally:
        ticket["running"] = False
        hub.egress_rebuilding.discard(iid)


async def _poll_instance_status(inst: dict) -> None:
    """Sample one line in the background; slow carrier state never blocks HTTP pages."""
    iid = str(inst["id"])

    def shutdown_pending():
        return hub.health_for(iid).get("frozen_code") == "shutdown_pending"

    try:
        # One inspect supplies both running state and bridge IP to the whole sample. Previously
        # ami_for(), compute() and the grace-path each queried Docker independently.
        runtime = await hub.runtime.get(iid)
        hub.seed_restart_baseline(iid, runtime)
        # A disabled line is authoritative user intent. Automatic recovery must never
        # resurrect a stale container left behind by an earlier retry or process restart;
        # doing so can retain the SIM/PCSC channel and disrupt another active line.
        if not inst.get("enabled", True) and not shutdown_pending():
            # The poll list is a snapshot. A reader-enable request may have persisted ON after
            # this iteration began; re-read before enforcing OFF so an old snapshot cannot stop
            # the container that the request is about to start.
            current = await asyncio.to_thread(cfg.get_instance, iid)
            if current and current.get("enabled", True):
                inst = current
            elif not shutdown_pending():
                hub.egress_updates.pop(iid, None)
                if runtime["running"]:
                    await asyncio.to_thread(engine.stop, iid)
                    await hub.drop_ami(iid)
                hub.reset_health(iid, "line_disabled")
                stopped = _with_status_activity(iid, {
                    "state": "STOPPED", "label": status_mod.LABELS["STOPPED"],
                    "reason_code": "stopped", "reason": "Stopped.", "detail": {},
                    "retry": {"count": 0, "max": 0}})
                hub.status_cache[iid] = stopped
                hub.status_sampled_at[iid] = time.monotonic()
                await _record_line_state(iid, stopped)
                await hub.broadcast({"type": "status", "instance": iid, **stopped})
                return
        ami = None if shutdown_pending() else await hub.ami_for(iid, runtime)
        update = hub.egress_updates.get(iid)
        if shutdown_pending():
            st = {"state": "STOPPED", "detail": {}}
        elif update:
            if not update["running"] and time.monotonic() >= update["retry_at"]:
                update["running"] = True
                asyncio.create_task(_apply_changed_country_exit(iid, update))
            st = {"state": "REGISTERING", "label": "Applying saved country exit",
                  "reason_code": "maintenance_rebuild",
                  "reason": "Applying the saved proxy configuration and rebuilding the VoWiFi line.",
                  "detail": {"registration": "unknown"}, "retry": {"count": 0, "max": 0}}
        else:
            st = await status_mod.compute(inst, ami, runtime)
        if (not shutdown_pending() and not update and st.get("reason_code") == "wrong_card"
                and iid not in hub.hotplug_starts
                and time.monotonic() >= hub.reader_binding_retry_at.get(iid, 0)):
            asyncio.create_task(_auto_start_hotplugged_line(iid))
        registration = str((st.get("detail") or {}).get("registration") or "unknown")
        previous = hub.status_cache.get(iid)
        previous_sampled_at = hub.status_sampled_at.get(iid)
        observed_at = time.monotonic()
        held_previous = False
        # A single management timeout is not evidence that a known-good registration vanished.
        # Hold the last confirmed OK briefly, but never refresh that timestamp from unknown
        # samples: a dead Asterisk must become unhealthy after the bounded grace period.
        if (not update and st.get("state") == "REGISTERING" and registration == "unknown"
                and (previous or {}).get("state") == "OK"
                and observed_at - hub.status_sampled_at.get(iid, 0) <= STATUS_OK_GRACE_SECONDS
                and runtime["running"]):
            st = previous
            held_previous = True
        recovering_ims = not (shutdown_pending() or update) and await ims_recovery.hold(
            iid, inst, st, runtime, ami, should_cancel=shutdown_pending)
        if shutdown_pending():
            st = apply_health(iid, inst, st, runtime.get("container_id"))
            held_previous = False
        elif recovering_ims:
            hub.health_for(iid)["fail_start"] = None
            st["retry"] = {"count": 0, "max": 0}
        elif not update:
            st = apply_health(iid, inst, st, runtime.get("container_id"))
        identity_unresolved = (st["state"] == "OK"
                               and _needs_ims_msisdn_learning(inst))
        identity_settling = (identity_unresolved
                             and (iid in hub._learning
                                  or hub._msisdn_tries.get(iid, 0) < 4))
        if identity_unresolved and iid not in hub._learning \
                and hub._msisdn_tries.get(iid, 0) < 4:
            hub._learning.add(iid)
            hub._msisdn_tries[iid] = hub._msisdn_tries.get(iid, 0) + 1
            asyncio.create_task(learn_msisdn(iid))
            identity_settling = True
        elif st["state"] == "OK" and not identity_settling:
            asyncio.create_task(_verify_ims_msisdn(iid, inst))
        if st["state"] == "OK":
            asyncio.create_task(_maybe_run_keepalive(iid, inst))
            _remember_exit_carried_ims(inst)
        st = _with_status_activity(iid, _with_proxy_health(inst, st))
        if identity_settling:
            # The first IMS registration is operationally healthy, but it may reveal the
            # authoritative telephone identity only after Asterisk is already online. The
            # resulting one-time Engine rebuild is intentional. Keep health/history as OK
            # while preventing the UI from flashing "On" before that final identity has been
            # applied and the replacement registration has settled.
            st = _with_ims_identity_settling(st)
        hub.status_cache[iid] = st
        await asyncio.to_thread(stability.sample, inst, st, runtime)
        if held_previous and previous_sampled_at is not None:
            # apply_health(OK) clears health and its related cache bookkeeping. Restore the
            # original authoritative timestamp, never the current poll time, so unknown
            # samples cannot extend the grace window indefinitely.
            hub.status_sampled_at[iid] = previous_sampled_at
        elif not held_previous:
            hub.status_sampled_at[iid] = observed_at
        await _record_line_state(iid, st)
        await hub.broadcast({"type": "status", "instance": iid, **st})
    except Exception as exc:  # noqa
        log.debug("status sample failed instance=%s: %r", iid, exc)


def _cached_line_status(inst: dict) -> dict:
    """Return an immediate status snapshot without contacting Docker/Asterisk/AMI."""
    iid = str(inst["id"])
    cached = hub.status_cache.get(iid)
    # A disabled line is stopped by definition, so the last sample taken while it ran says
    # nothing about it now. Serving that cache is what left a device reading "no SIM card"
    # after VoWiFi was switched off, until the next poll happened to overwrite it.
    if cached and (inst.get("enabled", True) or cached.get("state") == "STOPPED"
                   or cached.get("reason_code") == "shutdown_pending"):
        return _with_status_activity(iid, _with_proxy_health(inst, cached))
    if not inst.get("enabled", True):
        return _with_status_activity(iid, {
            "state": "STOPPED", "label": status_mod.LABELS["STOPPED"],
            "reason_code": "stopped", "reason": "Stopped.", "detail": {}})
    return _with_status_activity(iid, {
        "state": "REGISTERING", "label": status_mod.LABELS["REGISTERING"],
        "reason_code": "registering", "reason": "Refreshing line status…", "detail": {}})


def _with_status_activity(iid: str, st: dict) -> dict:
    """Explain the status machine in user terms: now, why, and what happens next."""
    st = dict(st)
    state = str(st.get("state") or "").upper()
    detail = st.get("detail") or {}
    retry = st.get("retry") or {}
    health = hub.health_for(str(iid))
    retrying = bool(health.get("auto_retrying"))
    remaining = st.get("automatic_retry_in")

    if retrying or st.get("reason_code") == "maintenance_rebuild":
        current = "Rebuilding the VoWiFi line automatically"
        next_action = "The SIM will be read again, then ePDG and IMS will reconnect."
    elif st.get("frozen") and st.get("reason_code") == "shutdown_pending":
        current = st.get("reason") or "Engine shutdown is incomplete."
        next_action = "Inspect the engine and retry the stop once it is ready."
    elif st.get("frozen") and remaining:
        current = "Automatic recovery is waiting"
        next_action = "The VoWiFi line will be rebuilt in {seconds} seconds."
    elif st.get("frozen"):
        current = st.get("reason") or "Waiting for manual attention"
        next_action = ("Verify the SIM PIN before automatic setup can continue."
                       if str(st.get("reason_code") or "").startswith("pin_")
                       else "Restart the line after resolving the reported problem.")
    elif state == "OK":
        current = "IMS is registered and the line is being monitored"
        next_action = "Automatic recovery will run if the connection is lost."
    elif state == "STOPPED":
        current = "The VoWiFi line is stopped"
        next_action = "Enable VoWiFi to start the line."
    elif state == "NO_CARD":
        if st.get("reason_code") == "wrong_card":
            current = status_mod.REASONS["wrong_card"]
            next_action = "The line will recover when its SIM is confirmed in an available reader."
        else:
            current = "Waiting for the SIM card"
            next_action = "Insert the SIM card to continue automatically."
    elif state == "PIN_PROBLEM":
        current = "Waiting for SIM PIN attention"
        next_action = "Verify the SIM PIN before automatic setup can continue."
    elif state == "EPDG_UNRESOLVED":
        current = "Resolving the carrier ePDG gateway"
        next_action = "The backend will retry automatically."
    elif state == "TUNNEL_DOWN":
        current = "Establishing the secure ePDG tunnel"
        next_action = "If the tunnel remains unavailable, the line will be rebuilt automatically."
    elif state == "REGISTERING" and detail.get("pcscf"):
        current = "Contacting the carrier IMS through P-CSCF"
        next_action = "If IMS remains unavailable, the ePDG session will be rebuilt automatically."
    elif state == "REGISTERING":
        current = "Waiting for carrier P-CSCF discovery"
        next_action = "IMS registration starts automatically after discovery."
    else:
        current = st.get("label") or "Checking the VoWiFi line"
        next_action = "The backend will keep monitoring the line."

    st["activity"] = {
        "current": current,
        "next": next_action,
        "automatic": (state not in {"STOPPED", "NO_CARD", "PIN_PROBLEM"}
                      and not (st.get("frozen") and not remaining)),
        "retry_count": int(retry.get("count") or 0),
        "retry_max": int(retry.get("max") or 0),
        "seconds": int(remaining or 0),
    }
    return st


def _with_ims_identity_settling(st: dict) -> dict:
    """Overlay the intentional first-registration identity step for UI consumers only."""
    st = dict(st)
    activity = dict(st.get("activity") or {})
    activity.update({
        "current": "Confirming the carrier-provided IMS identity",
        "next": "If the identity must be applied, VoWiFi will re-register once automatically.",
    })
    st["activity"] = activity
    st["presentation"] = {
        "actual": "starting",
        "label": "Finalizing IMS identity",
        "reason": ("IMS is registered; confirming the carrier-provided line identity before "
                   "marking VoWiFi ready."),
        "current": activity["current"],
        "next": activity["next"],
    }
    return st


def _frozen(h, st, rmax):
    remaining = max(0, int((h.get("next_retry_at") or 0) - time.monotonic()))
    return {"state": "ERROR", "label": status_mod.LABELS["ERROR"],
            "reason_code": h["frozen_code"], "reason": h["frozen_reason"],
            "detail": st.get("detail", {}), "retry": {"count": rmax, "max": rmax},
            "frozen": True, "automatic_retry_in": remaining or None}


_lifecycle_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mdd-lifecycle")


def _record_lifecycle(iid: str, event: str, reason_code: str = "", **facts) -> None:
    """Best-effort bounded recovery audit; it must never affect line operation."""
    try:
        future = _lifecycle_writer.submit(
            engine.record_lifecycle, str(iid), event, reason_code=reason_code, **facts)
        future.add_done_callback(
            lambda done: log.debug(
                "lifecycle record failed instance=%s event=%s: %s",
                iid, event, type(done.exception()).__name__) if done.exception() else None)
    except Exception as exc:  # noqa - diagnostic persistence cannot break recovery
        log.debug("lifecycle record failed instance=%s event=%s: %s",
                  iid, event, type(exc).__name__)


def _recovery_failure_code(exc: Exception) -> str:
    """Reduce arbitrary start errors to a support-safe closed reason code."""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        code = str(detail.get("code") or "")
        if engine.valid_lifecycle_reason(code):
            return code
    if isinstance(exc, engine_retirement.RetirementError):
        return "shutdown_pending"
    if isinstance(exc, egress.EpdgPlaceholderError):
        return egress.EPDG_PLACEHOLDER
    if isinstance(exc, egress.EgressError):
        return "egress_unavailable"
    return "engine_start_failed"


def _esim_recovery_failure_code(exc: Exception) -> str:
    """Closed reason for profile/bridge/baseband recovery, separate from Engine start."""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        code = str(detail.get("code") or "")
        if code in {"slot_identity_unconfirmed", "card_unreadable", "device_changed", "subscription_unavailable"}:
            return code
    if isinstance(exc, HTTPException):
        return "bridge_rebuild_failed" if exc.status_code >= 500 else "profile_recovery_failed"
    return "profile_recovery_failed"


async def _auto_recover_instance(iid: str, inst: dict, delay: int, expected_health=None):
    if expected_health is not None and hub.health.get(str(iid)) is not expected_health:
        return
    h = hub.health_for(iid)
    try:
        allowed, blocked_reason = _line_auto_start_allowed(inst)
        if not allowed:
            no_card = blocked_reason == "no_card"
            if no_card:
                # Card discovery is a sampled cache, not an authoritative removal event. A
                # native reader can briefly lose its ICCID/match while pcscd settles after the
                # health policy removes the old container. Clearing the frozen state here made
                # that one missed sample terminal: the ordinary poller then saw only STOPPED
                # and had no recovery timer left to recreate the line. A real card-removal
                # event still cancels recovery in _on_card_remove(); this path merely re-arms
                # the cheap eligibility check until the cache identifies the card again.
                h["auto_retrying"] = False
                h["next_retry_at"] = time.monotonic() + delay
                h["frozen_reason"] = (
                    "The SIM card is temporarily unavailable; automatic recovery will retry.")
                if h.get("last_blocked_reason") != "no_card":
                    _record_lifecycle(
                        iid, "recovery_blocked", "no_card", retry_count=h.get("retry_count"),
                        delay_seconds=delay, card_present=False)
                h["last_blocked_reason"] = "no_card"
            else:
                # A disabled line or VoWiFi switch is durable user intent, unlike a transient
                # card-cache miss. It must cancel a pending automatic start.
                _record_lifecycle(
                    iid, "recovery_cancelled", blocked_reason,
                    retry_count=h.get("retry_count"), card_present=True)
                hub.reset_health(iid, None)
            stopped = _with_status_activity(iid, {
                "state": "NO_CARD" if no_card else "STOPPED",
                "label": "No SIM card" if no_card else status_mod.LABELS["STOPPED"],
                "reason_code": blocked_reason,
                "reason": ("SIM card is not available." if no_card
                           else "The line or its device VoWiFi switch is disabled."),
                "detail": {}, "retry": {
                    "count": h.get("retry_count", 0) if no_card else 0,
                    "max": h.get("retry_count", 0) if no_card else 0,
                }})
            hub.status_cache[str(iid)] = stopped
            hub.status_sampled_at[str(iid)] = time.monotonic()
            await hub.broadcast({"type": "status", "instance": str(iid), **stopped})
            return
        h["last_blocked_reason"] = None
        _record_lifecycle(
            iid, "recovery_started", h.get("frozen_code") or "unhealthy",
            retry_count=h.get("retry_count"), card_present=True)
        recovering = _with_status_activity(iid, {
            "state": "REGISTERING", "label": status_mod.LABELS["REGISTERING"],
            "reason_code": h.get("frozen_code") or "registering",
            "reason": h.get("frozen_reason") or "Automatic recovery is rebuilding the line.",
            "detail": {}, "retry": {"count": 0, "max": 0}})
        hub.status_cache[str(iid)] = recovering
        hub.status_sampled_at[str(iid)] = time.monotonic()
        await hub.broadcast({"type": "status", "instance": str(iid), **recovering})
        async with hub.instance_locks.setdefault(str(iid), asyncio.Lock()):
            if hub.health.get(str(iid)) is not h:
                return
            await asyncio.to_thread(
                _start_engine_checked, inst, cfg.get_settings(),
                os.environ.get("MDD_DEV_MOUNTS", "") == "1",
                # Records why the health policy gave up on the previous container, so the captured
                # snapshot explains itself without cross-referencing the journal.
                f"auto-recover:{h.get('frozen_code') or 'unhealthy'}", recovery_health=h)
        if hub.health.get(str(iid)) is not h:
            return
        recovered_reason = h.get("frozen_code") or "unhealthy"
        hub.reset_health(iid, None)
        _record_lifecycle(iid, "recovery_succeeded", recovered_reason, card_present=True)
        starting = _with_status_activity(iid, {
            "state": "REGISTERING", "label": status_mod.LABELS["REGISTERING"],
            "reason_code": "registering", "reason": "The line was rebuilt successfully.",
            "detail": {}, "retry": {"count": 0, "max": 0}})
        hub.status_cache[str(iid)] = starting
        hub.status_sampled_at[str(iid)] = time.monotonic()
        await hub.broadcast({"type": "status", "instance": str(iid), **starting})
    except Exception as exc:
        if hub.health.get(str(iid)) is not h:
            return
        h["auto_retrying"] = False
        h["next_retry_at"] = time.monotonic() + delay
        h["frozen_reason"] = str(getattr(exc, "detail", exc))
        code = _recovery_failure_code(exc)
        retry_delay = delay
        if code == "shutdown_pending":
            retry_delay = None
            h.update(frozen_code=code, next_retry_at=None)
        elif code == egress.EPDG_PLACEHOLDER:
            # The carrier answered with a placeholder ePDG. Rebuilding on a timer repeats the
            # same DNS answer, and the exit is not implicated, so neither probe it nor retry:
            # a person restarting the line (or fixing its ePDG) is the only useful next step.
            retry_delay = None
            h["next_retry_at"] = None
            h["frozen_code"] = code
            h["frozen_reason"] = str((getattr(exc, "detail", None) or {}).get("message")
                                     or egress.EPDG_PLACEHOLDER_MESSAGE)
        elif code == "egress_unavailable":
            try:
                action = await _judge_failed_start_exit(str(iid), inst)
                # A user stop/disable while the probe was running owns the recovery state.
                if hub.health.get(str(iid)) is not h:
                    return
                if action == failover.BACK_OFF:
                    retry_delay = int(failover.EXHAUSTED_RETRY_SECONDS)
                elif action == failover.GIVE_UP:
                    retry_delay = None
                h["next_retry_at"] = (time.monotonic() + retry_delay
                                      if retry_delay is not None else None)
            except Exception as probe_exc:
                # Missing diagnostic evidence must not cancel ordinary recovery.
                log.warning("exit probe judgement failed for line %s: %s",
                            iid, type(probe_exc).__name__)
        detail = getattr(exc, "detail", None)
        source_matches = None
        if code == "hardware_imei_required" and isinstance(detail, dict):
            saved_source = str(inst.get("imei_source_device_id") or "")
            failed_source = str(detail.get("device_id") or "")
            source_matches = bool(saved_source and failed_source
                                  and saved_source == failed_source)
        h["last_blocked_reason"] = None
        _record_lifecycle(
            iid, "recovery_failed", code, retry_count=h.get("retry_count"),
            delay_seconds=retry_delay, card_present=True, imei_valid=False
            if code == "hardware_imei_required" else None,
            imei_source_matches=source_matches)


async def _retire_unhealthy(iid, inst, health, reason, container_id):
    if not container_id or hub.health.get(str(iid)) is not health:
        return
    health["frozen_container_id"] = container_id
    health["retiring"] = True
    try:
        await asyncio.to_thread(engine.capture_and_stop, iid, inst, reason, container_id)
    except Exception as exc:
        log.warning("line %s shutdown pending: %s", iid, type(exc).__name__)
        if hub.health.get(str(iid)) is health:
            health.update(frozen_code="shutdown_pending", next_retry_at=None)
            health["frozen_reason"] = "Engine shutdown is incomplete; the existing line is retained."
            _record_lifecycle(iid, "recovery_blocked", "shutdown_pending")
    finally:
        health["retiring"] = False


def apply_health(iid, inst, st, container_id: str | None = None):
    """Overlay bounded auto-retry state. After max attempts of continuous failure (with the
    SIM still present) the engine is stopped and the status frozen to ERROR + reason, until
    the user retries/re-provisions or the card is re-inserted."""
    rcfg = inst.get("retry") or cfg.get_settings().get("retry", {})
    rmax = max(1, int(rcfg.get("max", 3)))
    rint = max(5, int(rcfg.get("interval", 40)))
    h = hub.health_for(iid)
    state = st["state"]
    now = time.monotonic()

    if h.get("frozen_code") == "shutdown_pending":
        return _frozen(h, st, rmax)

    if not inst.get("enabled", True):
        hub.reset_health(iid, "line_disabled")
        return {"state": "STOPPED", "label": status_mod.LABELS["STOPPED"],
                "reason_code": "stopped", "reason": "Stopped.", "detail": {},
                "retry": {"count": 0, "max": rmax}}

    if state == "OK":
        # Set once per healthy stretch: this is when the current exit last proved it can
        # carry IMS, and reset_health() below would otherwise lose it.
        hub.ok_since.setdefault(str(iid), time.monotonic())
        # A registration proves the current exit works, so nothing the ledger holds against it
        # still stands. Clearing here is also what lets a reported line report again later.
        if hub.exit_ledgers.pop(str(iid), None) is not None:
            _save_exit_ledgers()
        hub.reset_health(iid, "line_recovered")
        st["retry"] = {"count": 0, "max": rmax}
        return st
    if h.get("frozen_code"):
        # PIN/PUK failures require a person. Network, tunnel and IMS failures recover after a
        # cooldown so a brief carrier rejection never leaves WiFi Calling stopped forever.
        if (h.get("frozen_code") not in {"pin_wrong", "pin_blocked", "pin_required"}
                and time.monotonic() >= (h.get("next_retry_at") or float("inf"))
                and not h.get("auto_retrying") and not h.get("retiring")):
            h["auto_retrying"] = True
            asyncio.create_task(_auto_recover_instance(iid, inst, max(60, rint * 4), h))
        return _frozen(h, st, rmax)
    if state == "STOPPED":
        pending = hub.hotplug_pending.get(str(iid))
        if pending:
            allowed, reason = _line_auto_start_allowed(inst)
            if (not allowed or pending.get("iccid") != inst.get("iccid")
                    or pending.get("epoch") != hub.hotplug_epochs.get(str(iid), 0)):
                hub.hotplug_pending.pop(str(iid), None)
            else:
                code = pending.get("reason_code", "egress_unavailable")
                st = {**st, "reason_code": code,
                      "reason": START_WAIT_REASONS.get(code, START_WAIT_REASONS["egress_unavailable"]),
                      "automatic_retry_in": max(0, int(pending["retry_at"] - now))}
                if now >= pending["retry_at"] and iid not in hub.hotplug_starts:
                    pending["retry_at"] = now + 60
                    asyncio.create_task(_auto_start_hotplugged_line(str(iid)))
        st["retry"] = {"count": 0, "max": rmax}
        return st
    if state == "NO_CARD":
        # SIM removed/absent -> handled by the card monitor; don't count as a retry.
        h["fail_start"] = None
        h["retry_count"] = 0
        st["retry"] = {"count": 0, "max": rmax}
        return st
    if state == "EPDG_UNRESOLVED" and st.get("reason_code") == egress.EPDG_PLACEHOLDER:
        # DNS answered, but only with a placeholder (loopback/unroutable) ePDG. That answer
        # is the carrier's, it repeats on every rebuild, and it says nothing about the exit:
        # stop without a retry timer and without consulting the failover ledger.
        h["frozen_code"] = egress.EPDG_PLACEHOLDER
        h["frozen_reason"] = st.get("reason") or status_mod.REASONS[egress.EPDG_PLACEHOLDER]
        h["next_retry_at"] = None
        _record_lifecycle(iid, "recovery_cancelled", egress.EPDG_PLACEHOLDER,
                          retry_count=h.get("retry_count"), card_present=True)
        asyncio.create_task(_retire_unhealthy(iid, inst, h, f"health-freeze:{egress.EPDG_PLACEHOLDER}", container_id))
        asyncio.create_task(hub.drop_ami(str(iid)))
        return _frozen(h, st, rmax)
    if state == "EPDG_UNRESOLVED":
        support = vowifi_support.for_instance(inst)
        if support["source"] == "carrier_table":
            # The user chose to try a carrier that does not offer Wi-Fi Calling. Retrying on
            # a timer only repeats the same DNS answer; stop and say why. Only the carrier
            # table is trusted this far: a missing DNS answer can also be an outage.
            h["frozen_code"] = st["reason_code"]
            h["frozen_reason"] = support["reason"]
            h["next_retry_at"] = None
            _record_lifecycle(iid, "recovery_cancelled", "carrier_unsupported",
                              retry_count=h.get("retry_count"), card_present=True)
            asyncio.create_task(_retire_unhealthy(iid, inst, h, "health-freeze:carrier_unsupported", container_id))
            asyncio.create_task(hub.drop_ami(str(iid)))
            return _frozen(h, st, rmax)
    if state == "PIN_PROBLEM":
        # wrong/blocked PIN won't recover by retrying — surface immediately.
        h["frozen_code"] = st["reason_code"]
        h["frozen_reason"] = st["reason"]
        h["next_retry_at"] = None
        _record_lifecycle(
            iid, "recovery_cancelled", st["reason_code"],
            retry_count=h.get("retry_count"), card_present=True)
        return _frozen(h, st, rmax)

    if st.get("reason_code") == "tunnel_not_authorized":
        # 3GPP TS 24.302 no-retry rejects describe durable carrier policy for this SIM/PLMN,
        # not a transient path failure. Stop after the first conclusive response: repeatedly
        # rebuilding the same container cannot change the subscription, can hammer the ePDG,
        # and misleadingly makes the UI alternate between "setting up" and the real rejection.
        h["retry_count"] = rmax
        h["frozen_code"] = st["reason_code"]
        h["frozen_reason"] = st["reason"]
        h["next_retry_at"] = None
        h["auto_retrying"] = False
        _record_lifecycle(
            iid, "recovery_cancelled", st["reason_code"],
            retry_count=h.get("retry_count"), card_present=True)
        if container_id:
            asyncio.create_task(asyncio.to_thread(
                engine.capture_and_stop, iid, inst,
                f"health-freeze:{st['reason_code']}", container_id))
        asyncio.create_task(hub.drop_ami(str(iid)))
        return _frozen(h, st, rmax)

    # Asterisk has already spent a complete SIP transaction proving that this established
    # P-CSCF session no longer answers.  If AMI also proves no call is active, skip the generic
    # retry budget and rebuild the exact container generation.  Missing logs, missing AMI, an
    # active call, a missing generation, or the rate limiter all fall through unchanged.
    fast_unanswered = False
    if (st.get("reason_code") == "reg_unanswered"
            and (st.get("detail") or {}).get("active_channels") == 0
            and container_id):
        last_fast = hub.reg_unanswered_recovery_at.get(str(iid), float("-inf"))
        if now - last_fast >= REG_UNANSWERED_MIN_INTERVAL_SECONDS:
            fast_unanswered = True
            hub.reg_unanswered_recovery_at[str(iid)] = now
            # Reuse the established freeze/capture/failover path below.  Backdating fail_start
            # makes this observation exhaust only this reason's retry budget immediately.
            h["fail_start"] = now - (rmax * rint)
            log.warning("line %s IMS registration is unanswered with no active channels; "
                        "fast recovery will rebuild container generation %s", iid,
                        str(container_id)[:12])

    # EPDG_UNRESOLVED / TUNNEL_DOWN / REGISTERING -> the engine keeps retrying internally;
    # we bound the total time and then give up.
    if h["fail_start"] is None:
        h["fail_start"] = now
        h.pop("tunnel_loss_generation", None)
    detail = st.get("detail") or {}
    if (state == "TUNNEL_DOWN" and detail.get("ike_state") == "DOWN" and container_id
            and detail.get("ike_terminal_reason") in {"rekey_timeout", "ike_rekey_timeout",
                                                      "rekey_send_error", "ike_rekey_send_error",
                                                      "liveness_timeout"}):
        h["tunnel_loss_generation"] = container_id
    elapsed = now - h["fail_start"]
    count = min(rmax, int(elapsed // rint) + 1)
    h["retry_count"] = count
    budget = rmax * rint
    if (container_id and h.get("tunnel_loss_generation") == container_id
            and ((state == "TUNNEL_DOWN" and detail.get("ike_state") == "CONNECTING")
                 or (st.get("reason_code") == "registering" and detail.get("pcscf")))):
        # Only a new attach or IMS registration following this engine's observed tunnel
        # loss earns time. All retries share this same deadline from the original failure.
        budget += min(45, rmax * rint)
    if elapsed >= budget:
        h["frozen_code"] = st["reason_code"]
        h["frozen_reason"] = st["reason"]
        # A connected tunnel with an unresponsive IMS/P-CSCF is commonly one bad carrier
        # session or endpoint. Re-establish it after one normal retry interval so discovery can
        # return a healthy P-CSCF; keep the long cooldown for auth/network/provisioning failures
        # to avoid hammering the carrier.
        if fast_unanswered:
            cooldown = max(1.0, REG_UNANSWERED_RECOVERY_DELAY_SECONDS)
        else:
            cooldown = (max(20, rint) if st["reason_code"] == "registering"
                        else max(60, rint * 4))
        h["next_retry_at"] = now + cooldown
        # Capture before removal, off the event loop: reading the container's logs and asking
        # Asterisk for its registration state both block, and the cooldown leaves ample time
        # before the rebuild. Any failure here still leaves the container for stop() to remove.
        asyncio.create_task(_retire_unhealthy(iid, inst, h, f"health-freeze:{st['reason_code']}", container_id))
        # Giving up on a line is a signal that its exit node may be the problem — but only
        # when the line never worked on it. A node that carried a registered line for a long
        # time and then broke is being blamed for something else (a carrier-side problem, or
        # a rekey that a marginal path failed to survive), and moving the exit costs another
        # tunnel teardown while changing nothing. Blaming it also evicts a node the operator
        # deliberately pinned.
        stable_for = max(0.0, time.monotonic() - hub.ok_since.pop(str(iid), time.monotonic()))
        try:
            action = _judge_exit_failure(str(iid), inst, st, stable_for)
        except Exception as exc:  # noqa
            log.warning("exit failover judgement failed for line %s: %s", iid, exc)
            action = failover.HOLD
        exit_gave_up = (action == failover.GIVE_UP
                        or bool((hub.exit_ledgers.get(str(iid)) or {}).get("given_up")))
        if exit_gave_up:
            # Stop the automatic rebuild the same way a PIN problem does: the operator pinned
            # this exit and it has had its chances, so rebuilding again is pure churn. A
            # person (or a successful start) clears this.
            h["next_retry_at"] = None
        elif action == failover.BACK_OFF:
            # Every exit failed the same way, which points upstream of the nodes — a host-side
            # outage, a dead subscription. Those pass, so instead of stopping (or churning
            # every few minutes) the line re-tests its exit on a slow cadence and registers
            # by itself when the outside world comes back.
            h["next_retry_at"] = now + failover.EXHAUSTED_RETRY_SECONDS
        # The SIP code that condemned a reg_rejected line (403 vs 5xx points at completely
        # different fixes) is only in the status detail at this moment; issue #33 shipped a
        # bundle where it had already rotated out of every log, so persist it with the record.
        frozen_sip_status = (st.get("detail") or {}).get("sip_status")
        if h.get("next_retry_at") is not None:
            _record_lifecycle(
                iid, "recovery_scheduled", h.get("frozen_code") or "unhealthy",
                retry_count=h.get("retry_count"),
                delay_seconds=max(0, int(h["next_retry_at"] - now)),
                sip_status=frozen_sip_status)
        else:
            _record_lifecycle(
                iid, "recovery_cancelled", "exit_give_up" if exit_gave_up else
                (h.get("frozen_code") or "unhealthy"),
                retry_count=h.get("retry_count"),
                sip_status=frozen_sip_status)
        asyncio.create_task(hub.drop_ami(str(iid)))
        return _frozen(h, st, rmax)
    st["retry"] = {"count": count, "max": rmax}
    return st


@asynccontextmanager
async def lifespan(app: FastAPI):
    hub.event_loop = asyncio.get_running_loop()
    _ensure_modem_storage_cleanup()
    store.set_subscriber_resolver(_line_subscriber)
    store.init()
    await asyncio.to_thread(esim_download_operations.interrupt_running)
    # Legacy history used a free-form line name. Map only unique, non-numeric current names;
    # numeric ids are reusable and therefore unsafe to guess across deleted/recreated lines.
    aliases: dict[str, list[str]] = {}
    for item in cfg.list_instances():
        alias = re.sub(r"[^a-z0-9]+", "", str(item.get("name") or "").lower())
        if alias and not alias.isdigit():
            aliases.setdefault(alias, []).append(str(item["id"]))
    unique_aliases = {alias: ids[0] for alias, ids in aliases.items() if len(ids) == 1}
    migrated = store.migrate_legacy_history(unique_aliases)
    if migrated["calls"] or migrated["messages"]:
        log.info("merged legacy history: %d call(s), %d message(s)",
                 migrated["calls"], migrated["messages"])
    # Restore known serial-modem lines from passive bridge metadata before card_monitor can
    # block on a discovery APDU.  Each recovered line is then handed to the same guarded
    # hotplug auto-start path used for a physical insertion.
    recovered_modem_lines = await asyncio.to_thread(_bootstrap_saved_modem_cards)
    # Re-publish after every manager restart so the host orchestrator can reconstruct routes and
    # modem services from persistent config without waiting for a settings edit/line restart.
    egress.publish()
    await hub.runtime.start(hub.runtime_changed)
    poller = asyncio.create_task(status_poller())
    monitor = asyncio.create_task(card_monitor())
    sms_poller = asyncio.create_task(cellular_sms_poller())
    host_poller = asyncio.create_task(host_health_poller())
    proxy_poller = asyncio.create_task(proxy_health_poller())
    segment_reaper = asyncio.create_task(sms_segment_reaper())
    esim_recovery_poller = asyncio.create_task(esim_cellular_recovery_poller())
    mms_runner = asyncio.create_task(mms_worker())
    for iid in recovered_modem_lines:
        asyncio.create_task(_auto_start_hotplugged_line(iid))
    yield
    hub.event_loop = None
    poller.cancel()
    monitor.cancel()
    sms_poller.cancel()
    host_poller.cancel()
    proxy_poller.cancel()
    segment_reaper.cancel()
    mms_runner.cancel()
    esim_recovery_poller.cancel()
    downloads = list(esim_download_tasks)
    capability_changes = list(capability_tasks)
    for task in downloads:
        task.cancel()
    for task in capability_changes:
        task.cancel()
    # Reap the cancelled tasks (the monitor may be parked in a to_thread wait for up to
    # its timeout; awaiting keeps shutdown deterministic instead of leaking the error).
    await asyncio.gather(poller, monitor, sms_poller, host_poller,
                         segment_reaper, mms_runner, esim_recovery_poller, *downloads,
                         proxy_poller, *capability_changes, *_background_tasks,
                         return_exceptions=True)
    await hub.proxy_health.close()
    await hub.runtime.close()
    for c in hub.ami.values():
        await c.close()
    await asyncio.to_thread(engine.close_client)


app = FastAPI(title="MDD Sim Gateway", lifespan=lifespan)
app.include_router(backup_transfer_router)


@app.exception_handler(engine_retirement.RetirementError)
async def engine_shutdown_pending(request, exc):
    return JSONResponse({"detail": {"code": "shutdown_pending", "message": str(exc)}},
                        status_code=409)


# Authentication for every API request and WebSocket handshake; see gate.py.
app.add_middleware(gate.Gate)


@app.get("/api/auth/status")
def api_auth_status(request: Request):
    who = gate.current(request)
    body = {"configured": auth.configured(), "authenticated": who.kind == "admin",
            "username": auth.username(), "csrf": who.csrf,
            # What this gateway offers a client app, which may be newer or older than it.
            "api": 1, "features": ["client_tokens"]}
    if who.kind == "client":
        # A client that reaches this is signed in: its token was checked on the way.
        body.update({"authenticated": True, "kind": "client", "client_id": who.client_id})
    return body


@app.post("/api/auth/setup")
def api_auth_setup(body: dict, request: Request):
    if auth.configured():
        raise HTTPException(409, "administrator account is already configured")
    try:
        auth.setup(str(body.get("password") or ""), str(body.get("username") or "admin"))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # Setting up again follows `install.sh reset-admin` -- typically because a phone or a
    # password was lost -- so nothing signed in with the old account survives it.
    clients.revoke_all()
    gate.revoke_kind("session")
    gate.revoke_kind("client")
    remember = bool(body.get("remember"))
    result = auth.login(str(body.get("username") or "admin"), str(body.get("password") or ""),
                        request.client.host if request.client else "", remember=remember)
    token, csrf = result
    response = JSONResponse({"ok": True, "authenticated": True, "csrf": csrf})
    response.set_cookie(auth.SESSION_COOKIE, token,
                        max_age=auth.SESSION_TTL_REMEMBER if remember else auth.SESSION_TTL,
                        httponly=True, secure=True, samesite="strict", path="/")
    return response


@app.post("/api/auth/login")
def api_auth_login(body: dict, request: Request):
    if not auth.configured():
        raise HTTPException(409, "administrator setup is required")
    peer = request.client.host if request.client else ""
    retry = auth.throttled(peer)
    if retry:
        return JSONResponse({"detail": "too many attempts", "retry_after": retry},
                            status_code=429, headers={"Retry-After": str(retry)})
    remember = bool(body.get("remember"))
    result = auth.login(str(body.get("username") or "admin"), str(body.get("password") or ""),
                        peer, remember=remember)
    if not result:
        raise HTTPException(401, "invalid username or password")
    token, csrf = result
    response = JSONResponse({"ok": True, "authenticated": True, "csrf": csrf})
    # The cookie has to outlive the session it names, or the browser discards a credential the
    # gateway would still have honoured.
    response.set_cookie(auth.SESSION_COOKIE, token,
                        max_age=auth.SESSION_TTL_REMEMBER if remember else auth.SESSION_TTL,
                        httponly=True, secure=True, samesite="strict", path="/")
    return response


@app.post("/api/auth/logout")
def api_auth_logout(request: Request):
    auth.logout(request.cookies.get(auth.SESSION_COOKIE))
    gate.revoke(gate.current(request).credential)
    response = JSONResponse({"ok": True})
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return response


@app.post("/api/auth/password")
def api_auth_password(body: dict, request: Request):
    try:
        auth.change_password(str(body.get("current_password") or ""),
                             str(body.get("new_password") or ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    # A new password ends every sign-in made with the old one: browsers and client apps alike.
    clients.revoke_all()
    gate.revoke_kind("session")
    gate.revoke_kind("client")
    response = JSONResponse({"ok": True, "reauthenticate": True})
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return response


@app.post("/api/auth/client/login")
def api_auth_client_login(body: dict, request: Request):
    """Sign a client app in with the administrator's credentials; it gets a bearer token.

    The token is returned this once. Only its digest is stored, so it cannot be shown again."""
    if not auth.configured():
        raise HTTPException(409, "administrator setup is required")
    peer = request.client.host if request.client else ""
    retry = auth.throttled(peer)
    if retry:
        return JSONResponse({"detail": "too many attempts", "retry_after": retry},
                            status_code=429, headers={"Retry-After": str(retry)})
    if not auth.verify(str(body.get("username") or "admin"), str(body.get("password") or ""),
                       peer):
        raise HTTPException(401, "invalid username or password")
    for evicted in clients.make_room():
        gate.revoke(f"client:{evicted}")
    try:
        client, token = clients.register(str(body.get("name") or ""),
                                         str(body.get("platform") or "other"),
                                         str(body.get("app_version") or ""))
    except clients.ClientError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"token": token, "client": client}


@app.post("/api/auth/client/logout")
def api_auth_client_logout(request: Request):
    who = gate.current(request)
    if who.kind != "client":
        raise HTTPException(400, "only a client app signs itself out here")
    clients.revoke(who.client_id)
    gate.revoke(who.credential)
    return {"ok": True}


@app.get("/api/auth/clients")
def api_auth_clients():
    return {"clients": clients.list_clients()}


@app.delete("/api/auth/clients/{client_id}")
def api_auth_client_revoke(client_id: int):
    if not clients.revoke(client_id):
        raise HTTPException(404, "no such client")
    gate.revoke(f"client:{client_id}")
    return {"ok": True}


def _audit_client(request: Request, settings: dict) -> str:
    peer = request.client.host if request.client else ""
    if gate.trusted_proxy(peer, settings):
        forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return peer


@app.middleware("http")
async def audit_mutations(request: Request, call_next):
    response = await call_next(request)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.url.path.startswith("/api/"):
        settings = cfg.get_settings()
        _write_audit_record({"at": int(time.time()), "method": request.method,
                             "path": request.url.path, "status": response.status_code,
                             "client": _audit_client(request, settings),
                             "actor": gate.current(request).label}, settings)
    return response


def _write_audit_record(record: dict, settings: dict | None = None) -> None:
    """Append one administrative action from the authenticated control surface."""
    settings = settings if settings is not None else cfg.get_settings()
    if not (settings.get("security") or {}).get("audit_enabled", True):
        return
    path = os.path.join(cfg.DATA_DIR, "audit", "operations.jsonl")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        log.warning("could not write administrative audit record")


# ----------------------------- SIM / readers -----------------------------
@app.get("/api/readers")
def api_readers():
    try:
        return {"readers": sim.list_readers(), "stale": False}
    except Exception as exc:  # noqa
        # The card monitor already owns a last-known, index-sorted view. Returning it is
        # safer than telling the UI there are zero readers after one transient pcsc-lite
        # context failure. The stale flag asks the browser to retry in the background.
        cached = [str(item.get("name") or "") for item in hub.cards_list()
                  if item.get("name")]
        if cached:
            log.warning("PC/SC reader enumeration temporarily unavailable; using %d cached readers: %r",
                        len(cached), exc)
            return {"readers": cached, "stale": True}
        log.warning("PC/SC reader enumeration unavailable and no cache exists: %r", exc)
        raise HTTPException(503, "card readers are temporarily unavailable") from exc


@app.get("/api/sim/detect")
async def api_sim_detect(reader_index: int = 0):
    rlist = await asyncio.to_thread(sim.list_readers)
    if reader_index < 0 or reader_index >= len(rlist):
        raise HTTPException(400, "reader index out of range")
    name = rlist[reader_index]
    async with hub.reader_lock(name):
        card = await asyncio.to_thread(sim.read_card, reader_index)
    # This read used to reach only the form. A draft waiting on a field the insertion read
    # missed then stayed a draft until the operator also pressed Save.
    entry = hub.cards.get(name)
    if entry is not None and _merge_card_read(entry, card):
        iid = str(entry.get("matched") or "")
        if iid and not _draft_needs_card_read(name):
            asyncio.create_task(_auto_start_hotplugged_line(iid))
    return _client_card_info(card.dict())


def _resolve_reader_index(body: dict) -> int:
    """Resolve the target reader for index-taking SIM APIs. When the caller supplies the
    physical reader NAME we re-resolve the index at request time. A configured line's
    ``reader`` value may instead be a logical selector (``imsi:...``), which must never be
    mistaken for a PC/SC name. Prefer stable port/card identity over a cached enumeration
    index so hotplug cannot redirect a PIN or provisioning request to another SIM."""
    rlist = sim.list_readers()
    if not rlist:
        raise HTTPException(409, "no PC/SC readers connected")
    try:
        cached_idx = int(body.get("reader_index", 0))
    except (TypeError, ValueError):
        cached_idx = 0
    rname = str(body.get("reader") or "").strip()
    logical_selector = rname.startswith(("imsi:", "iccid:"))

    if rname and not logical_selector:
        if rname not in rlist:
            raise HTTPException(409, "the selected card reader is no longer connected")
        return rlist.index(rname)

    port = str(body.get("reader_port") or "").strip()
    if port:
        try:
            port_idx = usbreader.index_for_port(port)
        except Exception as exc:  # noqa
            log.debug("request port->index resolve failed for %s: %r", port, exc)
            port_idx = None
        if port_idx is not None and 0 <= int(port_idx) < len(rlist):
            return int(port_idx)

    iccid = str(body.get("iccid") or "").strip()
    imsi = str(body.get("imsi") or "").strip()
    if rname.startswith("iccid:"):
        iccid = rname.split(":", 1)[1].strip()
    elif rname.startswith("imsi:"):
        imsi = rname.split(":", 1)[1].strip()
    if iccid or imsi:
        for card_info in hub.cards.values():
            if not card_info.get("present"):
                continue
            if ((iccid and str(card_info.get("iccid") or "") == iccid)
                    or (imsi and str(card_info.get("imsi") or "") == imsi)):
                idx = card_info.get("index")
                if idx is not None and 0 <= int(idx) < len(rlist):
                    return int(idx)
        raise HTTPException(409, "the SIM for this line is no longer connected")

    if cached_idx < 0 or cached_idx >= len(rlist):
        raise HTTPException(409, "the selected card reader is no longer connected")
    return cached_idx


@app.post("/api/sim/verify-pin")
async def api_verify_pin(body: dict):
    idx = await asyncio.to_thread(_resolve_reader_index, body)
    rlist = await asyncio.to_thread(sim.list_readers)
    name = rlist[idx] if 0 <= idx < len(rlist) else ""
    async with hub.reader_lock(name or f"idx:{idx}"):
        res = await asyncio.to_thread(sim.verify_pin, body["pin"], idx)
        if res.get("ok"):
            # PIN now satisfied — re-read the (previously locked) IMSI + SMSC and refresh the
            # detected-card entry so the dashboard can move from "locked" to "ready to provision".
            try:
                c = await asyncio.to_thread(sim.read_card, idx, body["pin"])
                # Key strictly by the reader NAME the read actually used — an index-keyed
                # lookup could merge this card's identity into a stale entry of a reader
                # that was just unplugged.
                card_entry = hub.cards.get(c.reader) or {"index": idx, "name": c.reader,
                                                         "present": True}
                card_entry.update(present=True, iccid=c.iccid, imsi=c.imsi, mcc=c.mcc,
                                  mnc=c.mnc, mnc_len=getattr(c, "mnc_len", None),
                                  pin_enabled=c.pin_enabled, pin_tries=c.pin_tries,
                                  smsc=c.smsc, reader_port=c.reader_port,
                                  carrier_identity=_carrier_identity(c))
                inst = _match_instance_by_iccid(c.iccid)
                if inst and _verified_subscription_update(inst, c):
                    await asyncio.to_thread(cfg.upsert_instance, {
                        "id": str(inst["id"]), **_verified_subscription_update(inst, c)})
                card_entry.update(identity_state="confirmed", identity_source="card",
                                  identity_reason="", identity_retry_at=None,
                                  verified_at=time.time())
                card_entry["matched"] = inst["id"] if inst else None
                hub.cards[c.reader] = card_entry
                res["card"] = _client_card_info(card_entry)
                await hub.broadcast({"type": "cards", "cards": _client_cards()})
            except Exception as e:  # noqa
                log.debug("post-verify re-read failed: %r", e)
    return res


@app.post("/api/sim/change-pin")
async def api_change_pin(body: dict):
    idx = await asyncio.to_thread(_resolve_reader_index, body)
    rlist = await asyncio.to_thread(sim.list_readers)
    name = rlist[idx] if 0 <= idx < len(rlist) else f"idx:{idx}"
    async with hub.reader_lock(name):
        return await asyncio.to_thread(sim.change_pin, body["old"], body["new"], idx)


@app.post("/api/sim/pin-enabled")
async def api_pin_enabled(body: dict):
    idx = await asyncio.to_thread(_resolve_reader_index, body)
    rlist = await asyncio.to_thread(sim.list_readers)
    name = rlist[idx] if 0 <= idx < len(rlist) else f"idx:{idx}"
    async with hub.reader_lock(name):
        return await asyncio.to_thread(
            sim.set_pin_enabled, body["pin"], bool(body["enabled"]), idx)


def _refresh_card_matches():
    """Recompute each detected card's matched instance against current config. Only for
    entries whose ICCID is known — entries mapped via a running engine's pin_status
    (identity not probed) must keep that match instead of being wiped to None."""
    for c in hub.cards.values():
        if c.get("present") and c.get("iccid"):
            inst = _match_instance_by_iccid(c.get("iccid"))
            c["matched"] = inst["id"] if inst else None



def _esim_resolve_reader(reader_index: int | None = None, reader: str | None = None) -> tuple[str, int]:
    """Resolve (reader_name, index) for eSIM APIs. Prefer NAME when provided."""
    rlist = sim.list_readers()
    if not rlist:
        raise HTTPException(409, "no PC/SC readers connected")
    if reader:
        if reader not in rlist:
            raise HTTPException(409, f"reader '{reader}' is no longer connected")
        return reader, rlist.index(reader)
    idx = 0 if reader_index is None else int(reader_index)
    if idx < 0 or idx >= len(rlist):
        raise HTTPException(400, "reader index out of range")
    return rlist[idx], idx


def _esim_imei_for_reader(name: str, override: str | None = None) -> str:
    if override and str(override).strip():
        return str(override).strip()
    if device_state.vpcd_modem_hardware_id(name):
        # The hardware identity file belongs to the bridge that currently owns this modem.
        # Never borrow an IMEI from the stale line association the card monitor may still hold
        # during re-enumeration.
        identity = _modem_identity_for_reader(name) or {}
        imei = cfg.normalize_imei(identity.get("imei", ""))
        return imei if len(imei) == 15 else ""
    entry = hub.cards.get(name) or {}
    matched = entry.get("matched")
    if matched:
        inst = cfg.get_instance(matched)
        if inst and inst.get("imei"):
            return str(inst["imei"])
    # A profile switch changes the ICCID before a matching line exists. Native readers keep
    # their configured device identity in devices-hardware.json, so downloads and automatic
    # provisioning must still be able to resolve that physical reader's IMEI in this gap.
    hardware_imei, _device_id, _device_type = _hardware_imei_for_card(entry)
    if hardware_imei:
        return hardware_imei
    return ""


def _esim_resolve_se(
    name: str,
    idx: int,
    se_id: str | None = None,
    aid: str | None = None,
    *,
    require: bool = False,
) -> dict:
    """Resolve which ISD-R / SE to target. Dual-SE cards need se_id or aid when require=True."""
    ses = estkme.discover_ses(name, idx)
    try:
        if require and len(ses) > 1 and not (se_id or aid):
            raise KeyError("eUICC SE is required for dual-SE cards")
        return estkme.resolve_se(ses, se_id=se_id, aid=aid)
    except KeyError as e:
        raise HTTPException(400, str(e)) from e


async def _esim_resolve_se_owned(name, idx, se_id=None, aid=None, *, require=False,
                                 switch_locked=False, require_card_identity=False):
    if not switch_locked:
        async with hub.esim_switch_lock(_esim_switch_identity(name)[0]):
            return await _esim_resolve_se_owned(
                name, idx, se_id, aid, require=require, switch_locked=True,
                require_card_identity=require_card_identity)
    async with hub.reader_lock(name):
        hardware_id = device_state.vpcd_modem_hardware_id(name)
        names = _esim_modem_reader_names(name, hardware_id) if hardware_id else [name]
        if require_card_identity:
            _esim_require_confirmed_card(name)
        for reader in names:
            await asyncio.to_thread(_esim_guard_engine, reader)
        # A cancelled HTTP request must not release ownership while the thread is using PC/SC.
        worker = asyncio.create_task(asyncio.to_thread(
            _esim_resolve_se, name, idx, se_id, aid, require=require))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await worker
            raise


def _esim_require_confirmed_card(name: str) -> None:
    """Refuse an LPA transaction until the card monitor has a stable identity.

    A profile switch can trigger a REFRESH/remove-insert edge while a normal card probe is
    still draining.  Sending EnableProfile in that window makes the probe report
    ``reader_changed`` and leaves lpac's result ambiguous.  The monitor's confirmed row is
    the only safe admission proof; it contains no card identifier in the public error.
    """
    info = hub.cards.get(name) or {}
    if info.get("present") and info.get("identity_state") == "confirmed":
        return
    raise HTTPException(409, {
        "code": "card_identity_unconfirmed",
        "message": "The card reader is still being verified. Wait for the card status to become ready and retry.",
        "state": str(info.get("identity_state") or "unknown"),
        "reason": str(info.get("identity_reason") or "card_not_present"),
    })


async def _esim_wait_for_confirmed_card(name: str, timeout: float | None = None) -> None:
    """Let the card monitor finish a transient post-LPA verification before switching.

    EnableProfile can produce a REFRESH/remove-insert edge.  The monitor then needs one or
    more bounded retries to prove the same card again; rejecting the next user click during
    that window makes a safe, recoverable switch look permanently broken.  Do not acquire a
    reader lock here: the monitor owns that lock while draining its probe.  The final LPA
    reservation still rechecks the identity while holding the lock.
    """
    wait = max(0.0, float(ESIM_CARD_CONFIRM_WAIT_SECONDS if timeout is None else timeout))
    deadline = time.monotonic() + wait
    while True:
        info = hub.cards.get(name) or {}
        if info.get("present") and info.get("identity_state") == "confirmed":
            return
        state = str(info.get("identity_state") or "unknown")
        if state not in {"pending", "reading"}:
            _esim_require_confirmed_card(name)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _esim_require_confirmed_card(name)
        await asyncio.sleep(min(ESIM_CARD_REFRESH_INTERVAL, remaining, 0.5))


async def _esim_reserve_lpa_busy(name: str, hardware_id: str,
                                 readers: list[str] | None = None,
                                 *, guard_engine: bool = False) -> list[str]:
    """Drain card probes and atomically reserve the physical eUICC's readers for LPA.

    Locks are acquired before checking identity, so a probe that was already in progress is
    allowed to finish.  The reservation is written while those locks are still held; no new
    probe can slip between the stability check and ``lpa_busy`` publication.
    """
    names = list(readers or _esim_modem_reader_names(name, hardware_id))
    ordered = sorted(set(names))
    locks = []
    seen_locks = set()
    for reader in ordered:
        lock = hub.reader_lock(reader)
        if id(lock) not in seen_locks:
            seen_locks.add(id(lock))
            locks.append(lock)
    acquired = []
    try:
        for lock in locks:
            await lock.acquire()
            acquired.append(lock)
        _esim_require_confirmed_card(name)
        for reader in names:
            info = hub.cards.get(reader) or {}
            if info.get("present") and info.get("identity_state") != "confirmed":
                raise HTTPException(409, {
                    "code": "card_identity_unconfirmed",
                    "message": "A reader for this eSIM is still being verified. Retry after all card statuses are ready.",
                    "state": str(info.get("identity_state") or "unknown"),
                    "reason": str(info.get("identity_reason") or "card_not_ready"),
                })
            if guard_engine:
                await asyncio.to_thread(_esim_guard_engine, reader)
        for reader in names:
            (hub.cards.get(reader) or {}).pop("esim_verified_bridge", None)
            hub.lpa_busy[reader] = True
        return names
    except BaseException:
        raise
    finally:
        for lock in reversed(acquired):
            lock.release()


def _esim_bridge_cleanup_blocked(hardware_id: str, metadata: dict) -> bool:
    if metadata.get("channel_error_code") == "sim_access_cleanup_incomplete":
        return True
    observed = (device_state.status().get("devices") or {}).get(hardware_id) or {}
    recovery = observed.get("bridge_recovery") or {}
    return recovery.get("error_code") == "sim_access_cleanup_incomplete"


async def _esim_enable_verified(name, iccid, *, aid=None, hardware_id="", **kwargs):
    """A failed command may have committed EnableProfile before REFRESH lost the reply."""
    previous_iccid = str((hub.cards.get(name) or {}).get("iccid") or "")
    before_bridge = ((_device_identities().get(hardware_id)
                      or _modem_identity_for_reader(name) or {})
                     if hardware_id else {})
    before_pid = int(before_bridge.get("bridge_pid") or 0)
    before_gen = str(before_bridge.get("bridge_generation") or "")
    started_at = time.time()
    try:
        return await lpa.profile_enable(name, iccid, aid=aid, **kwargs)
    except lpa.LpaError as error:
        # Read the selected SE afresh; neither cached profiles nor AT identity prove this.
        enabled = []
        listed_valid = False
        saw_card_unavailable = False

        async def _probe_enabled():
            nonlocal enabled, listed_valid, saw_card_unavailable
            try:
                profiles = await lpa.profile_list(name, aid=aid, timeout=10)
                if not isinstance(profiles, list) or any(not isinstance(p, dict) for p in profiles):
                    enabled = []
                    return "invalid"
                listed_valid = True
                enabled = [str(p.get("iccid") or "") for p in profiles
                           if p.get("profileState") == "enabled"]
                return "listed"
            except lpa.LpaError as list_error:
                enabled = []
                if lpa.classify_lpa_error(list_error) in {
                        "card_unavailable", "reader_unavailable", "reader_busy"}:
                    saw_card_unavailable = True
                    return "unavailable"
                return "error"

        async def _confirm_enabled(source: str):
            log.warning("eSIM enable reply failed; selected SE confirms target enabled "
                        "source=%s category=%s", source, lpa.classify_lpa_error(error))
            if kwargs.get("process_notifications", True):
                await lpa.maybe_process_notifications(
                    name, aid=aid, on_processed=kwargs.get("on_notifications_processed"),
                    on_status=kwargs.get("on_notification_status"))

        for attempt in range(3):
            if attempt:
                await asyncio.sleep(ESIM_CARD_REFRESH_INTERVAL)
            outcome = await _probe_enabled()
            if outcome == "listed" and enabled == [iccid]:
                await _confirm_enabled("immediate")
                return

        if hardware_id and saw_card_unavailable and not listed_valid:
            # An eUICC REFRESH can retire the modem VPCD bridge while committing EnableProfile.
            # Wait boundedly for the replacement bridge to expose the refreshed card, then prove
            # the result directly from the selected SE without ever replaying EnableProfile.
            deadline = time.monotonic() + max(0.0, ESIM_ENABLE_BRIDGE_RECHECK_TIMEOUT)
            while time.monotonic() < deadline:
                current_meta = (_device_identities().get(hardware_id)
                                or _modem_identity_for_reader(name) or {})
                if _esim_bridge_cleanup_blocked(hardware_id, current_meta):
                    break
                current_pid = int(current_meta.get("bridge_pid") or 0)
                current_gen = str(current_meta.get("bridge_generation") or "")
                same_bridge = ((before_pid and current_pid == before_pid)
                               or (before_gen and current_gen == before_gen))
                fresh_bridge = (
                    not same_bridge
                    and (bool(current_pid) or bool(current_gen)
                         or float(current_meta.get("updated_at") or 0) >= started_at)
                )
                bridge_ready = (
                    fresh_bridge
                    and current_meta.get("channel_status") == "ready"
                    and int(current_meta.get("channel_allocated") or 0) >= 1
                    and current_meta.get("iccid_verified") is True
                    and current_meta.get("iccid_source") == "card"
                )
                if bridge_ready:
                    outcome = await _probe_enabled()
                    if outcome == "listed" and enabled == [iccid]:
                        await _confirm_enabled("bridge_refresh")
                        return
                    if outcome in {"listed", "error"}:
                        break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(ESIM_CARD_REFRESH_INTERVAL, remaining))

        if previous_iccid and previous_iccid != iccid and enabled == [previous_iccid]:
            raise error
        raise HTTPException(409, {
            "code": "profile_enable_unconfirmed",
            "message": "The enable result is uncertain. Lines remain stopped until the active SIM is verified.",
            "diagnostic": error.diagnostic(),
        }) from error


def _esim_cat_busy_http_error(error: BaseException) -> bool:
    """Recognize the card-confirmed CAT busy result that can be repaired by UIM reset."""
    if not isinstance(error, HTTPException) or not isinstance(error.detail, dict):
        return False
    diagnostic = error.detail.get("diagnostic") or {}
    return (diagnostic.get("step") == "es10c_enable_profile"
            and diagnostic.get("card_result") == 5)


def _esim_guard_engine(name: str):
    """Refuse LPA while a VoWiFi engine holds the card (lpac needs exclusive PC/SC).

    The detail is structured so the WebUI can offer "stop the blocking line and
    retry" instead of leaving the user to guess which line holds the reader (the
    UI's own lineRunning view can be stale right after a hotplug auto-start)."""
    inst = _find_running_by_reader(name)
    if inst is not None:
        raise HTTPException(
            409,
            {"code": "engine_running",
             "message": f"Line {inst.get('id')} is running on this reader — "
                        "stop it before eSIM operations",
             "instance_id": str(inst.get("id") or "")},
        )


async def _esim_await_owned(coro):
    """Cancellation cannot release reader ownership while bounded card work still runs."""
    worker = asyncio.create_task(coro)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise


async def _esim_pause_for_operation(name, idx, names, body, maintenance):
    """Opt-in temporary stop, reserved under the physical eUICC lock by the caller."""
    iid = str(body.get("resume_line_id") or "")
    if not iid:
        for reader in names:
            await asyncio.to_thread(_esim_guard_engine, reader)
        return
    info = hub.cards.get(name) or {}
    inst = cfg.get_instance(iid)
    expected = str(body.get("expected_iccid") or "")
    if (not inst or not expected or inst.get("iccid") != expected
            or info.get("iccid") != expected or not info.get("present")
            or info.get("identity_state") not in (None, "confirmed")
            or info.get("generation") != body.get("expected_generation")):
        raise HTTPException(409, {"code": "card_changed",
                                 "message": "The selected SIM changed. Refresh before retrying."})
    matched = False
    for reader in names:
        running = await asyncio.to_thread(_find_running_by_reader, reader)
        if running:
            if str(running.get("id")) != iid:
                raise HTTPException(409, "Another line is using this physical eSIM card.")
            matched = True
    if not matched:
        # Never turn an already stopped line into an automatic recovery request.
        return
    hardware_id = _esim_switch_identity(name)[1]
    observed = (device_state.status().get("devices") or {}).get(hardware_id) or {}
    if hardware_id and (not observed.get("present") or not observed.get("usb_generation")):
        raise HTTPException(409, "The modem connection is not confirmed. Wait before retrying.")
    maintenance.update(iid=iid, iccid=expected, name=name, idx=idx,
                       hardware_id=hardware_id, usb_generation=observed.get("usb_generation"),
                       reader_port=info.get("reader_port"), generation=info.get("generation"), stopped=False)
    await _stop_instance(iid, "esim_maintenance")
    maintenance.update(stopped=True, epoch=hub.hotplug_epochs.get(iid, 0))
    # Stop/selection may race a real card replacement. Read the identity before LPA.
    async with hub.reader_lock(name):
        actual = await asyncio.to_thread(
            sim.read_iccid_bounded, idx, CARD_ICCID_HARD_TIMEOUT_SECONDS)
    if actual != expected:
        maintenance["identity_changed"] = True
        raise HTTPException(409, {"code": "card_changed",
                                 "message": "The active SIM could not be confirmed before the operation."})


async def _esim_finish_operation(maintenance, names, *, cancelled=False):
    """Restore channels, then the exact original line, with current intent/card gates."""
    state = "not_needed"
    try:
        if not maintenance.get("stopped"):
            if maintenance.get("mark_pending") and not maintenance.get("identity_ready"):
                for reader in names:
                    info = hub.cards.get(reader)
                    if info:
                        _identity_pending(info, "lpa_finished")
            return state
        state = "cancelled" if cancelled else "failed"
        if cancelled or maintenance.get("identity_changed"):
            return state
        name, idx = maintenance["name"], maintenance["idx"]
        hardware_id, iccid = maintenance["hardware_id"], maintenance["iccid"]
        if hardware_id:
            observed = (device_state.status().get("devices") or {}).get(hardware_id) or {}
            if (not observed.get("present") or not maintenance.get("usb_generation")
                    or observed.get("usb_generation") != maintenance["usb_generation"]):
                return "cancelled"
        else:
            current = hub.cards.get(name) or {}
            if (current.get("reader_port") != maintenance["reader_port"]
                    or current.get("generation") != maintenance["generation"]):
                return "cancelled"
        async with hub.reader_lock(name):
            if hardware_id:
                await _esim_restart_modem_bridge(hardware_id, iccid, cellular_refresh=False)
                info, _ = await _esim_refresh_modem_readers(name, hardware_id, iccid)
            else:
                info = await _esim_refresh_card(
                    name, idx, auto_start=False, expect_iccid=iccid,
                    attempts=ESIM_CARD_REFRESH_ATTEMPTS)
            if info.get("iccid") != iccid or info.get("identity_state") != "confirmed":
                return "failed"
        # No card operation remains. PIN preflight and the auto-start policy need this released.
        for reader in names:
            hub.lpa_busy.pop(reader, None)
        iid = maintenance["iid"]
        inst = cfg.get_instance(iid)
        if (not inst or inst.get("iccid") != iccid
                or hub.hotplug_epochs.get(iid, 0) != maintenance["epoch"]
                or not _line_auto_start_allowed(inst)[0]):
            return "cancelled"
        if not await asyncio.to_thread(engine.is_running, iid):
            await _start_instance(iid, automatic_epoch=maintenance["epoch"],
                                  health_reason="esim_maintenance", engine_reason="esim_maintenance")
        state = "started"
    except Exception as exc:
        # Generated bridge settings and card identities never belong in this result.
        log.warning("eSIM original line recovery failed error_type=%s", type(exc).__name__)
        for reader in names:
            info = hub.cards.get(reader)
            if info and info.get("iccid") == maintenance.get("iccid"):
                _identity_pending(info, "esim_recovery_failed")
    finally:
        for reader in names:
            hub.lpa_busy.pop(reader, None)
    return state


async def _esim_probe_card(idx: int, *, expect_iccid: str | None = None, attempts: int = 1):
    """Read the card, retrying through the eUICC REFRESH window a profile switch opens.

    Right after `profile enable` the card resets itself; a single probe lands inside that
    window often enough that the reader keeps showing the previous profile forever (the
    remove/insert events REFRESH generates are deliberately ignored while lpa_busy is set,
    so this probe is the only chance to observe the new identity). Retry until the read
    succeeds — and, when the caller knows which ICCID must appear, until the card reports
    it. The last successful read wins even if the expectation never matched: the card's
    answer is the truth, however unexpected.
    """
    last_error: Exception | None = None
    result = None
    for attempt in range(max(1, int(attempts))):
        if attempt:
            await asyncio.sleep(ESIM_CARD_REFRESH_INTERVAL)
        try:
            result = await asyncio.to_thread(
                sim.read_card_bounded, idx, None, CARD_PROBE_HARD_TIMEOUT_SECONDS)
        except Exception as e:  # noqa
            last_error = e
            continue
        if not expect_iccid or str(result.iccid or "") == str(expect_iccid):
            return result
    if result is not None:
        return result
    raise last_error if last_error else RuntimeError("card probe produced no result")


async def _esim_refresh_card(
    name: str,
    idx: int,
    card_data=None,
    *,
    auto_start: bool = True,
    broadcast: bool = True,
    expect_iccid: str | None = None,
    attempts: int = 1,
):
    """Re-probe USIM identity after profile enable/disable/download and broadcast."""
    info = dict(hub.cards.get(name) or {"index": idx, "name": name, "present": True})
    try:
        c = card_data if card_data is not None else await _esim_probe_card(
            idx, expect_iccid=expect_iccid, attempts=attempts)
        if (not c.iccid or not c.imsi or getattr(c, "transport_error", False)
                or (expect_iccid and c.iccid != expect_iccid)):
            raise RuntimeError("target identity not confirmed")
        info.update(
            identity_state="confirmed", identity_source="card", verified_at=time.time(),
            generation=int(info.get("generation") or 0) + 1, identity_attempts=0,
            identity_retry_at=None, identity_reason="",
            present=True, index=idx, name=name,
            iccid=c.iccid, imsi=c.imsi, mcc=c.mcc, mnc=c.mnc,
            mnc_len=getattr(c, "mnc_len", None),
            pin_enabled=c.pin_enabled, pin_tries=c.pin_tries, smsc=c.smsc,
            carrier_identity=_carrier_identity(c),
        )
        inst = _match_instance_by_iccid(c.iccid)
        if inst and _verified_subscription_update(inst, c):
            inst = await asyncio.to_thread(cfg.upsert_instance, {
                "id": str(inst["id"]), **_verified_subscription_update(inst, c)})
        if not inst and c.iccid and not cfg.card_auto_create_suppressed(c.iccid):
            # REFRESH arrives while lpa_busy is set, so the normal card-insert callback
            # deliberately keeps the previous ICCID and cannot create/start the newly active
            # profile. Do it from the authoritative post-LPA probe instead.
            inst = await asyncio.to_thread(_ensure_card_draft, info)
        info["matched"] = inst["id"] if inst else None
    except Exception as e:  # noqa
        log.debug("post-LPA card refresh failed: %r", e)
        info.update(index=idx, name=name, present=True)
        _identity_pending(info, "refresh_failed")
    hub.cards[name] = info
    if broadcast:
        await hub.broadcast({"type": "cards", "cards": _client_cards()})
    if expect_iccid and info.get("identity_state") != "confirmed":
        raise HTTPException(409, {"code": "card_unreadable", "message": "Target profile identity is not confirmed."})
    if auto_start and info.get("matched") and info.get("identity_state") == "confirmed":
        asyncio.create_task(_auto_start_hotplugged_line(str(info["matched"])))
    return info


def _esim_switch_identity(name: str) -> tuple[str, str]:
    identity = _modem_identity_for_reader(name) or {}
    hardware_id = str(identity.get("hardware_id")
                      or device_state.vpcd_modem_hardware_id(name) or "")
    return (hardware_id or f"reader:{name}", hardware_id)


def _esim_modem_reader_names(
    name: str,
    hardware_id: str,
    available: list[str] | None = None,
) -> list[str]:
    """Active generated VPCD readers for one physical modem, in PC/SC order.

    libifdvpcd is deliberately built with one spare slot, while the EC25 bridge allocates
    only the three logical channels published in its identity document.  pcscd still lists
    that spare reader (``00 03``), but it has no bridge socket/card behind it and must not
    make a completed profile switch fail its all-channel identity check.
    """
    if not hardware_id:
        return [name]
    identity = _modem_identity_for_reader(name) or {}
    active_slots = set()
    for item in identity.get("logical_channels") or []:
        try:
            slot = int(item.get("slot"))
        except (AttributeError, TypeError, ValueError):
            continue
        if 0 <= slot < 3:
            active_slots.add(slot)
    if not active_slots:
        try:
            # A generated reader name can survive briefly before its bridge identity file.
            # _modem_identity_for_reader then returns the conservative UI fallback slots=1;
            # it is not an observed bridge limit, so keep all three possible live readers.
            observed = identity.get("channel_allocated")
            if observed is None and identity.get("channel_status"):
                observed = identity.get("slots")
            count = int(observed or 3)
        except (TypeError, ValueError):
            count = 3
        active_slots = set(range(max(1, min(3, count))))

    def active(reader: str) -> bool:
        return (device_state.vpcd_modem_hardware_id(reader) == hardware_id
                and device_state.vpcd_modem_reader_slot(reader) in active_slots)

    if available is None:
        names = []
        try:
            names = [reader for reader in sim.list_readers() if active(reader)]
        except Exception:  # noqa
            pass
        for reader in hub.cards:
            if active(reader) and reader not in names:
                names.append(reader)
    else:
        names = [reader for reader in available if active(reader)]
    return names or [name]


def _esim_instance_uses_modem(inst: dict, hardware_id: str) -> bool:
    if not hardware_id:
        return False
    iid = str(inst.get("id") or "")
    wanted = str(inst.get("iccid") or "")
    owners = {device_state.vpcd_modem_hardware_id(card.get("name")) or "native-reader"
              for card in hub.cards.values() if card.get("present") and card.get("name")
              and ((wanted and str(card.get("iccid") or "") == wanted)
                   or (iid and str(card.get("matched") or "") == iid))}
    if len(owners) > 1:
        _raise_ambiguous_reader_binding()
    if owners:
        return owners == {hardware_id}
    # A native USB port is stronger evidence than channel names left over from a modem.
    # While card identity is unavailable, don't stop another reader on that stale claim.
    if inst.get("reader_port"):
        return False
    if str(inst.get("imei_source_device_id") or "") == hardware_id:
        return True
    return any(device_state.vpcd_modem_hardware_id(inst.get(key)) == hardware_id
               for key in ("pin_reader", "swu_reader", "ami_reader"))


async def _esim_prepare_profile_switch(hardware_id: str) -> dict[str, dict]:
    """Persist a fail-closed line state and return enough information for LPA rollback."""
    previous: dict[str, dict] = {}
    if not hardware_id:
        return previous
    affected = [inst for inst in cfg.list_instances()
                if _esim_instance_uses_modem(inst, hardware_id)]
    for inst in affected:
        iid = str(inst["id"])
        state = previous[iid] = {"enabled": bool(inst.get("enabled", True)), "running": False,
                                 "stopped": False, "uncertain": False,
                                 "epoch": hub.hotplug_epochs.get(iid, 0)}
        try:
            state["running"] = await asyncio.to_thread(engine.is_running, iid)
            if state["enabled"]:
                await asyncio.to_thread(cfg.upsert_instance, {"id": iid, "enabled": False})
            hub.reset_health(iid, "esim_profile_switch")
            if state["running"]:
                await asyncio.to_thread(engine.stop, iid)
                state["stopped"] = True
                await hub.drop_ami(iid)
        except Exception as exc:
            state["uncertain"] = True
            if isinstance(exc, engine_retirement.RetirementError):
                _mark_shutdown_pending(iid)
            await _esim_restore_profile_switch(previous)
            raise
    if previous:
        try:
            egress.publish()
        except Exception:
            await _esim_restore_profile_switch(previous)
            raise
    return previous


async def _esim_prepare_reader_profile_switch(name: str) -> dict[str, dict]:
    """Fail-close the line whose profile a native reader is switching away from.

    The modem path disables every affected line before touching the eUICC; without the
    same step here the old profile's line keeps `enabled` after a successful switch, so
    the UI shows the old and new SIM as active at the same time and auto-start can try
    to revive a line whose profile no longer answers. Only the saved intent flag is
    touched — a running engine is still rejected by the LPA guard, and a failure path
    restores the flag through `_esim_restore_profile_switch`.
    """
    entry = hub.cards.get(name) or {}
    iid = str(entry.get("matched") or "")
    if not iid:
        inst = _match_instance_by_iccid(str(entry.get("iccid") or ""))
        iid = str(inst["id"]) if inst else ""
    inst = cfg.get_instance(iid) if iid else None
    if not inst:
        return {}
    previous = {iid: {"enabled": bool(inst.get("enabled", True)), "running": False}}
    if inst.get("enabled", True):
        await asyncio.to_thread(cfg.upsert_instance, {"id": iid, "enabled": False})
        hub.reset_health(iid, "esim_profile_switch")
        egress.publish()
    return previous


async def _esim_restore_profile_switch(previous: dict[str, dict]):
    """Restore both saved intent and the exact running snapshot after an LPA failure."""
    restart = []
    for iid, state in previous.items():
        inst = cfg.get_instance(iid)
        if not inst:
            continue
        enabled = bool(state.get("enabled"))
        if bool(inst.get("enabled", True)) != enabled:
            inst = await asyncio.to_thread(
                cfg.upsert_instance, {"id": iid, "enabled": enabled})
        if enabled and state["running"] and state["stopped"] and not state["uncertain"]:
            restart.append((iid, inst, state.get("epoch")))
    if previous:
        try:
            egress.publish()
        except Exception as exc:
            log.warning("could not publish restored eSIM exits: %s", type(exc).__name__)
    for iid, inst, epoch in restart:
        async with hub.instance_locks.setdefault(iid, asyncio.Lock()):
            if iid in hub.manual_stops or (epoch is not None and hub.hotplug_epochs.get(iid, 0) != epoch):
                continue
            try:
                await asyncio.to_thread(
                    _start_engine_checked, inst, cfg.get_settings(),
                    os.environ.get("MDD_DEV_MOUNTS", "") == "1")
            except Exception as exc:  # noqa
                log.warning("could not restore line %s after failed eSIM switch: %s", iid, exc)


def _esim_write_bridge_restart_request(
    hardware_id: str, iccid: str, *, cellular_refresh: bool = True,
    uim_reset: bool = False,
) -> tuple[str, str]:
    request_id = f"esim-{int(time.time() * 1000)}-{random.randrange(1_000_000):06d}"
    root = os.path.join(cfg.DATA_DIR, "orchestrator")
    request_dir = os.path.join(root, "bridge-restart-requests")
    status_path = os.path.join(root, "bridge-restart-status", f"{request_id}.json")
    os.makedirs(request_dir, mode=0o700, exist_ok=True)
    path = os.path.join(request_dir, f"{request_id}.json")
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"request_id": request_id, "device_id": hardware_id,
                   "expected_iccid_sha256": hashlib.sha256(iccid.encode()).hexdigest(),
                   "usb_generation": str(((device_state.status().get("devices") or {}).get(
                       hardware_id) or {}).get("usb_generation") or ""),
                   "cellular_refresh": bool(cellular_refresh),
                   "uim_reset": bool(uim_reset),
                   "requested_at": time.time()}, handle)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return request_id, status_path


async def _esim_restart_modem_bridge(
    hardware_id: str,
    iccid: str,
    timeout: float = ESIM_BRIDGE_RESTART_TIMEOUT,
    *,
    cellular_refresh: bool = True,
    uim_reset: bool = False,
) -> dict:
    request_id, status_path = await asyncio.to_thread(
        _esim_write_bridge_restart_request, hardware_id, iccid,
        cellular_refresh=cellular_refresh, uim_reset=uim_reset)
    deadline = time.monotonic() + timeout
    last_state = "requested"
    while time.monotonic() < deadline:
        status = _read_json_file(status_path)
        if status.get("request_id") == request_id:
            last_state = str(status.get("state") or last_state)
            if last_state == "channels_ready":
                return status
            if last_state == "failed":
                raise HTTPException(
                    503, status.get("error") or "VPCD bridge rebuild failed")
        await asyncio.sleep(.25)
    raise HTTPException(
        503, f"timed out waiting for VPCD bridge rebuild (last stage: {last_state})")


def _modem_active_slot_capacity(hardware_id: str, sibling_count: int) -> int:
    """How many VPCD readers must carry the active profile for this modem.

    Bridges may enumerate more pcscd reader names than logical channels they
    allocated (ML307X exposes 00..03 while only 3 channels are ready).  Empty
    trailing slots must not fail profile-switch recovery.
    """
    identity = (_device_identities().get(hardware_id)
                or _modem_identity_for_reader(f"VoWiFi Modem {hardware_id} 00 00")
                or {})
    # A card with too few channels still serves every slot on a shared one.
    raw = (identity.get("slots_served")
           or identity.get("channel_allocated")
           or identity.get("channel_capacity")
           or identity.get("slots")
           or sibling_count)
    try:
        capacity = int(raw)
    except (TypeError, ValueError):
        capacity = sibling_count
    return max(1, min(sibling_count, capacity))


async def _esim_refresh_modem_readers(
    name: str,
    hardware_id: str,
    iccid: str,
) -> tuple[dict, list[str]]:
    """Prove that every allocated slot now belongs to the requested active profile."""
    last_error = ""
    for _attempt in range(max(1, ESIM_CARD_REFRESH_ATTEMPTS)):
        try:
            readers = await asyncio.to_thread(sim.list_readers)
            active_names = set(await asyncio.to_thread(
                _esim_modem_reader_names, name, hardware_id, readers))
            siblings = [reader for reader in readers if reader in active_names]
            if not siblings:
                raise RuntimeError("replacement VPCD readers are not enumerated")
            # The VMware reader helper filters known logical-channel metadata. Keep the
            # upstream capacity bound as a second guard for older bridge documents that expose
            # only channel_allocated/channel_capacity.
            active = siblings[:_modem_active_slot_capacity(hardware_id, len(siblings))]
            primary_name = name if name in active else active[0]
            primary_idx = readers.index(primary_name)
            before = _modem_identity_for_reader(primary_name) or {}
            maintenance_epoch = _pcsc_maintenance_epoch()
            card_data = await asyncio.to_thread(
                sim.read_card_bounded, primary_idx, None, CARD_PROBE_HARD_TIMEOUT_SECONDS)
            actual = str(card_data.iccid or "")
            if actual != str(iccid):
                raise RuntimeError("primary SIM slot does not match the target profile")
            if not card_data.imsi:
                raise HTTPException(409, {
                    "code": "subscription_unavailable",
                    "message": "The profile is enabled, but its SIM subscription is not readable yet.",
                })
            # All logical readers terminate at channels opened by the same freshly spawned
            # bridge.  Keep proving every slot's ICCID, but avoid repeating the full IMSI,
            # carrier-files and SMSC scan on each serial channel: field measurements were
            # 7.7-8.7s per full scan versus about 1.4s for EF_ICCID alone.
            for sibling in active:
                if sibling == primary_name:
                    continue
                idx = readers.index(sibling)
                actual = str(await asyncio.to_thread(
                    sim.read_iccid_bounded, idx, CARD_ICCID_HARD_TIMEOUT_SECONDS) or "")
                if actual != str(iccid):
                    raise RuntimeError(
                        "allocated SIM slot does not match the target profile")
            refreshed = []
            primary = None
            after = _modem_identity_for_reader(primary_name) or {}
            reusable = (_bridge_card_evidence(before) and _bridge_card_evidence(after)
                        and after.get("iccid") == iccid and after.get("bridge_generation")
                        and all(before.get(key) == after.get(key)
                                for key in ("bridge_generation", "bridge_pid", "bridge_start"))
                        and maintenance_epoch == _pcsc_maintenance_epoch())
            for sibling in active:
                idx = readers.index(sibling)
                info = await _esim_refresh_card(
                    sibling, idx, card_data=card_data, auto_start=False, broadcast=False,
                    expect_iccid=iccid)
                if reusable:
                    info.update(bridge_generation=after["bridge_generation"],
                                esim_verified_bridge=after["bridge_generation"],
                                esim_verified_maintenance=maintenance_epoch)
                refreshed.append(sibling)
                if sibling == name or primary is None:
                    primary = info
            _refresh_card_matches()
            await hub.broadcast({"type": "cards", "cards": _client_cards()})
            return primary or {}, refreshed
        except Exception as exc:  # noqa
            if (isinstance(exc, HTTPException) and isinstance(exc.detail, dict)
                    and exc.detail.get("code") == "subscription_unavailable"):
                raise
            last_error = type(exc).__name__
        await asyncio.sleep(ESIM_CARD_REFRESH_INTERVAL)
    log.warning("eSIM slot verification failed error_type=%s", last_error or "unknown")
    raise HTTPException(503, {
        "code": "slot_identity_unconfirmed",
        "message": "The target eSIM identity was not confirmed on every allocated SIM slot.",
    })


async def _esim_wait_notification_reader(name: str, iccid: str) -> None:
    """Bridge sockets being ready does not prove pcscd has inserted this slot yet."""
    deadline = time.monotonic() + 20
    for attempt in range(max(1, ESIM_CARD_REFRESH_ATTEMPTS)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            readers = await asyncio.to_thread(sim.list_readers)
            if name in readers:
                actual = await asyncio.to_thread(
                    sim.read_iccid_bounded, readers.index(name), min(remaining, 3.0))
                if actual == iccid:
                    return
        except Exception:  # readiness only; never publish card identifiers or raw errors
            pass
        await asyncio.sleep(min(ESIM_CARD_REFRESH_INTERVAL, max(0, deadline - time.monotonic())))
    raise HTTPException(503, {
        "code": "slot_identity_unconfirmed",
        "message": "The notification reader has not confirmed the target eSIM identity.",
    })


async def _esim_recover_profile_switch(name: str, hardware_id: str, iccid: str,
                                     *, after_bridge=None, recovery_task_id: str = "",
                                     on_notification_deferred=None, uim_reset: bool = False) -> dict:
    """Rebuild the modem bridge, publish the new line, and return before Engine startup.

    Country egress can need longer than one startup attempt to resolve and route a new ePDG.
    Engine startup therefore runs in the bounded background worker below; keeping it out of
    this request also lets the UI confirm the physical profile switch as soon as it is true.
    """
    started_at = time.monotonic()
    if recovery_task_id:
        await _update_esim_recovery(
            recovery_task_id, "bridge_recovery", phase="bridge_recovery")
    bridge = await _esim_restart_modem_bridge(hardware_id, iccid, uim_reset=uim_reset)
    bridge_ready_at = time.monotonic()
    cellular_recovery = bridge.get("cellular_recovery") or {}
    if recovery_task_id:
        host_state = str(cellular_recovery.get("state") or "pending")
        state = ("waiting_flight_mode" if host_state == "waiting_flight_mode"
                 else "waiting_baseband" if host_state not in {"ready", "failed", "cancelled"}
                 else "automatic_selection" if host_state == "ready" else "failed")
        await _update_esim_recovery(
            recovery_task_id, state,
            phase=("baseband_initialization" if state != "automatic_selection"
                   else "automatic_selection"),
            bridge_request_id=str(bridge.get("request_id") or ""),
            error_code=str(cellular_recovery.get("error_code") or ""))
    host_state = str(cellular_recovery.get("state") or "")
    bridge_ready = str(bridge.get("state") or "") == "channels_ready"
    # lpac uses the host network. A verified card bridge can deliver with RF off.
    defer_notification = host_state == "waiting_baseband" or (
        host_state == "waiting_flight_mode" and not bridge_ready)
    if after_bridge and not defer_notification:
        async with hub.reader_lock(name):
            await _esim_wait_notification_reader(name, iccid)
    notification_status = None
    if after_bridge and defer_notification:
        reason = "flight_mode" if host_state == "waiting_flight_mode" else "baseband_initialization"
        notification_status = {"state": "pending", "reason_code": reason,
                               "attempts": 0, "stage": "notification_process",
                               "elapsed_ms": 0}
        if on_notification_deferred:
            result = on_notification_deferred(notification_status)
            if asyncio.iscoroutine(result):
                result = await result
            if result is not None:
                notification_status = result
    elif after_bridge:
        notification_status = await after_bridge()
    notifications_done_at = time.monotonic()
    info, readers = await _esim_refresh_modem_readers(name, hardware_id, iccid)
    refreshed_at = time.monotonic()
    target = _match_instance_by_iccid(iccid)
    if not target:
        raise HTTPException(409, "the active eSIM profile could not be provisioned as a line")
    if target.get("provisioning_state") == "draft":
        target = await asyncio.to_thread(
            _auto_promote_card_draft, target, info, hub.cards_list())
    if target.get("provisioning_state") == "draft":
        missing = ", ".join(target.get("auto_provision_missing") or [])
        raise HTTPException(
            409, f"the active eSIM profile still needs line configuration: {missing}")
    target = await asyncio.to_thread(_refresh_instance_reader_binding, target)
    enabled = _esim_vowifi_requested(hardware_id)
    target = await asyncio.to_thread(
        cfg.upsert_instance, {"id": str(target["id"]), "enabled": enabled,
                              **_esim_automatic_selection()})
    network_operations.reset((str(hardware_id), str(target["id"]), str(iccid)))
    egress.publish()
    if recovery_task_id:
        await _update_esim_recovery(
            recovery_task_id, None, local_identity_verified=True,
            instance_id=str(target["id"]))
    log.info(
        "eSIM profile recovery complete bridge_ms=%d notification_ms=%d card_refresh_ms=%d",
        round((bridge_ready_at - started_at) * 1000),
        round((notifications_done_at - bridge_ready_at) * 1000),
        round((refreshed_at - notifications_done_at) * 1000),
    )
    return {"card": info, "readers": readers, "instance_id": str(target["id"]),
            "bridge": bridge, "start_allowed": enabled, "notification_status": notification_status,
            "cellular_recovery": cellular_recovery,
            "pin_preflight_proof": {
                "iccid": str(iccid), "pin_enabled": info.get("pin_enabled"),
                "observed_at": refreshed_at,
                "readers": [{"name": reader, "index": (hub.cards.get(reader) or {}).get("index"),
                             "reader_port": (hub.cards.get(reader) or {}).get("reader_port") or ""}
                            for reader in readers],
            } if info.get("present") and str(info.get("iccid") or "") == str(iccid) else None,
            }


def _esim_vowifi_requested(hardware_id: str) -> bool:
    desired = device_state.desired()
    wanted = (desired.get("devices") or {}).get(hardware_id) or desired.get("defaults") or {}
    return bool(wanted.get("vowifi_enabled", True))


def _esim_automatic_selection() -> dict:
    return {"cellular_network_mode": "automatic", "cellular_operator_id": "",
            "cellular_operator_name": "", "cellular_operator_technology": ""}


async def _esim_restore_cellular_selection(device_id: str, iccid: str) -> dict | None:
    """An enabled eSIM always starts with automatic visited-network selection.

    Use the regular tracked network operation so progress/failure survives navigation.
    A later user action, active data bearer, flight mode or another profile wins.
    """
    if capability_lock.locked() or network_operations.busy():
        return None
    try:
        _observed, inst, _path = _cellular_network_target(device_id)
        if str(inst.get("iccid") or "") != str(iccid):
            return None
        return await api_device_cellular_network_select(device_id, {
            "mode": "automatic", "operator_id": "",
        }, background=True)
    except HTTPException:
        # No available radio is normal on a VoWiFi-only device. Profile recovery is
        # independent of roaming registration, which has its own operation feedback.
        return None


async def _publish_esim_recovery(task: dict | None) -> None:
    if not task:
        return
    public = esim_recoveries.public(task)
    iccid = str(task.get("iccid") or "")
    if iccid:
        try:
            await asyncio.to_thread(
                _esim_cache_update_profile, iccid, recovery_status=public)
        except OSError as exc:
            log.warning("could not persist eSIM recovery status error=%s", type(exc).__name__)
    await hub.broadcast({
        "type": "esim_recovery_status", "reader": str(task.get("reader") or ""),
        "iccid": iccid, "recovery_status": public,
    })


async def _update_esim_recovery(task_id: str, state: str | None = None, **fields) -> dict | None:
    task = await asyncio.to_thread(esim_recoveries.update, task_id, state, **fields)
    await _publish_esim_recovery(task)
    return task


def _esim_host_recovery(task: dict, observed: dict) -> dict:
    """A previous card's host success/failure is never this request's result."""
    recovery = observed.get("cellular_recovery") or {}
    request_id = str(task.get("bridge_request_id") or "")
    return recovery if request_id and recovery.get("operation_id") == request_id else {}


async def _defer_unreadable_subscription(task_id: str, exc: Exception) -> bool:
    if _esim_recovery_failure_code(exc) != "subscription_unavailable":
        return False
    task = await asyncio.to_thread(esim_recoveries.update, task_id)
    if not task or not task.get("bridge_request_id"):
        return False
    observed = (device_state.status().get("devices") or {}).get(task.get("device_id")) or {}
    host_state = str(_esim_host_recovery(task, observed).get("state") or "")
    if host_state in {"ready", "failed", "cancelled"}:
        return False
    waiting = (observed.get("desired") or {}).get("flight_mode") or host_state == "waiting_flight_mode"
    await _update_esim_recovery(
        task_id, "waiting_flight_mode" if waiting else "waiting_baseband",
        phase="baseband_initialization", error_code="subscription_unavailable",
        local_identity_verified=False)
    return True


async def _reconcile_failed_profile_outcomes() -> None:
    """Recover only the latest failed enable proved committed on the same USB/card generation.

    Older releases cancelled recovery solely because the command lost its reply. Never
    replay EnableProfile or resurrect a user's cancellation, replacement card or device.
    """
    if capability_lock.locked() or network_operations.busy():
        return
    for task in await asyncio.to_thread(esim_recoveries.latest_all):
        if (task.get("state") not in {"failed", "cancelled"}
                or task.get("phase") != "profile_enable"
                or task.get("error_code") not in {"profile_enable_failed", "profile_enable_unconfirmed"}
                or task.get("outcome_result") == "different_profile"
                or time.time() - float(task.get("outcome_checked_at") or 0)
                    < (5 if int(task.get("outcome_checks") or 0) < 3 else 60)):
            continue
        device_id, iccid, reader = (str(task.get(key) or "") for key in ("device_id", "iccid", "reader"))
        def same_generation():
            observed = (device_state.status().get("devices") or {}).get(device_id) or {}
            identity = _device_identities().get(device_id) or {}
            return (bool(task.get("hardware_generation")) and observed.get("present")
                    and observed.get("usb_generation") == task.get("hardware_generation")
                    and _bridge_card_evidence(identity) and identity.get("iccid") == iccid)
        if not reader or not iccid or not same_generation():
            continue
        lock = hub.esim_switch_lock(device_id)
        if lock.locked():
            continue
        async with capability_lock, lock, hub.reader_lock(reader):
            if not same_generation():
                continue
            names = _esim_modem_reader_names(reader, device_id)
            if any(hub.lpa_busy.get(name) for name in names):
                continue
            await asyncio.to_thread(esim_recoveries.update, task['id'],
                                   outcome_checks=int(task.get("outcome_checks") or 0) + 1,
                                   outcome_checked_at=time.time())
            unavailable = False
            listed = False
            profiles = []
            try:
                for name in names:
                    await asyncio.to_thread(_esim_guard_engine, name)
                if int(task.get("outcome_checks") or 0) < 3:
                    profiles = await lpa.profile_list(reader, aid=task.get("se_aid") or None, timeout=10)
                    listed = True
                else:
                    unavailable = True
            except lpa.LpaError as exc:
                unavailable = lpa.classify_lpa_error(exc) in {
                    "reader_busy", "card_unavailable", "notification_timeout"}
                if not unavailable:
                    await asyncio.to_thread(esim_recoveries.update, task['id'], outcome_result="different_profile")
            except HTTPException:
                continue
            if (unavailable and int(task.get("outcome_checks") or 0) >= 2
                    and same_generation()):
                # Restore access to the exact card selected by the accepted operation.
                # This is a bounded SIM-session repair, NOT proof of EnableProfile success.
                # No profile/line is marked enabled until a fresh selected-SE read succeeds.
                resumed = await asyncio.to_thread(
                    esim_recoveries.schedule, device_id, iccid, reader, task["hardware_generation"])
                await _update_esim_recovery(
                    resumed['id'], "access_recovery", phase="card_access",
                    profile_confirmation_pending=True, resumed_from=task['id'],
                    se_id=task.get("se_id") or "", se_aid=task.get("se_aid") or "")
                log.info("scheduled bounded eSIM access recovery for the same card generation")
                continue
            enabled = [p.get("iccid") for p in profiles if isinstance(p, dict)
                       and p.get("profileState") == "enabled"]
            if enabled != [iccid] or not same_generation():
                if listed:
                    await asyncio.to_thread(esim_recoveries.update, task['id'], outcome_result="different_profile")
                continue
            resumed = await asyncio.to_thread(
                esim_recoveries.schedule, device_id, iccid, reader, task["hardware_generation"])
            await _update_esim_recovery(
                resumed['id'], "profile_enabled", phase="profile_enabled",
                se_id=task.get("se_id") or "", se_aid=task.get("se_aid") or "",
                resumed_from=task['id'])
            log.info("resumed failed eSIM enable after same-generation profile confirmation")
            await _esim_profile_operation_resolved(iccid)


async def _esim_access_recovery_ready(task: dict, observed: dict) -> bool:
    """Passive host waiting must not own the locks needed to turn flight mode off."""
    if not task.get("bridge_request_id"):
        return True
    host = _esim_host_recovery(task, observed)
    state = str(host.get("state") or "")
    if state in {"failed", "cancelled"}:
        await _update_esim_recovery(
            str(task['id']), "failed", phase="card_access",
            error_code=str(host.get("error_code") or "baseband_initialization_failed"))
        return False
    if (observed.get("desired") or {}).get("flight_mode") or state == "waiting_flight_mode":
        if task.get("state") != "waiting_flight_mode":
            await _update_esim_recovery(str(task['id']), "waiting_flight_mode", phase="card_access")
        return False
    if state != "ready" or time.time() - float(task.get("profile_checked_at") or 0) < 30:
        if task.get("state") == "waiting_flight_mode":
            await _update_esim_recovery(str(task['id']), "waiting_baseband", phase="card_access")
        return False
    return True


async def _recover_unconfirmed_profile_access(task: dict, observed: dict) -> None:
    """Repair access once, then prove profile state before the ordinary recovery path."""
    if capability_lock.locked() or network_operations.busy():
        return
    if not await _esim_access_recovery_ready(task, observed):
        return
    reader, device_id = str(task.get("reader") or ""), str(task.get("device_id") or "")
    task_id, iccid = str(task['id']), str(task.get("iccid") or "")
    async with capability_lock, hub.esim_switch_lock(device_id):
        names = _esim_modem_reader_names(reader, device_id)
        current = (device_state.status().get("devices") or {}).get(device_id) or {}
        identity = _device_identities().get(device_id) or {}
        if (not current.get("present") or current.get("usb_generation") != task.get("hardware_generation")
                or (not task.get("bridge_request_id")
                    and (not _bridge_card_evidence(identity) or identity.get("iccid") != iccid))):
            await _update_esim_recovery(task_id, "cancelled", phase="card_access", error_code="device_changed")
            return
        # Recheck after acquiring physical ownership: a newer host observation may
        # have arrived while another eSIM operation held the switch lock.
        if not await _esim_access_recovery_ready(task, current):
            return
        if any(hub.lpa_busy.get(name) for name in names):
            return
        async with hub.reader_lock(reader):
            for name in names:
                await asyncio.to_thread(_esim_guard_engine, name)
        previous = {name: hub.lpa_busy.get(name) for name in names}
        for name in names:
            hub.lpa_busy[name] = True
        try:
            if not task.get("bridge_request_id"):
                request_id, _ = await asyncio.to_thread(
                    _esim_write_bridge_restart_request, device_id, iccid)
                task = await _update_esim_recovery(
                    task_id, "waiting_baseband", phase="card_access",
                    bridge_request_id=request_id) or task
                return
            if task.get("state") == "waiting_flight_mode":
                await _update_esim_recovery(task_id, "waiting_baseband", phase="card_access")
            if not _bridge_card_evidence(identity) or identity.get("iccid") != iccid:
                return
            checks = int(task.get("profile_checks") or 0) + 1
            await _update_esim_recovery(task_id, profile_checks=checks, profile_checked_at=time.time())
            try:
                async with hub.reader_lock(reader):
                    profiles = await lpa.profile_list(reader, aid=task.get("se_aid") or None, timeout=20)
            except lpa.LpaError:
                if checks >= 3:
                    await _update_esim_recovery(task_id, "failed", phase="card_access",
                                               error_code="profile_enable_unconfirmed")
                return
            current = (device_state.status().get("devices") or {}).get(device_id) or {}
            identity = _device_identities().get(device_id) or {}
            enabled = [p.get("iccid") for p in profiles if p.get("profileState") == "enabled"]
            if (not current.get("present") or current.get("usb_generation") != task.get("hardware_generation")
                    or not _bridge_card_evidence(identity) or identity.get("iccid") != iccid):
                await _update_esim_recovery(task_id, "cancelled", phase="card_access", error_code="device_changed")
            elif enabled == [iccid]:
                await _update_esim_recovery(task_id, "profile_enabled", phase="profile_enabled",
                                           profile_confirmation_pending=False)
                await _esim_profile_operation_resolved(iccid)
            else:
                await _update_esim_recovery(task_id, "failed", phase="card_access",
                                           error_code="profile_enable_unconfirmed")
        finally:
            for name, value in previous.items():
                if value is None:
                    hub.lpa_busy.pop(name, None)
                else:
                    hub.lpa_busy[name] = value


async def _resume_persisted_esim_bridge(task: dict) -> None:
    """Continue a profile enable that survived Control but not its bridge transaction."""
    if capability_lock.locked() or network_operations.busy():
        return
    device_id = str(task.get("device_id") or "")
    iccid = str(task.get("iccid") or "")
    reader = str(task.get("reader") or "")
    if not device_id or not iccid or not reader:
        await _update_esim_recovery(
            str(task.get("id") or ""), "failed", phase="bridge_recovery",
            error_code="invalid_recovery_context")
        return
    readers = _esim_modem_reader_names(reader, device_id)
    async with capability_lock:
        async with hub.esim_switch_lock(device_id):
            # Drain an already-running card probe before the bridge transaction starts.
            async with hub.reader_lock(reader):
                pass
            observed = (device_state.status().get("devices") or {}).get(device_id) or {}
            if (not observed.get("present") or (task.get("hardware_generation")
                    and task["hardware_generation"] != observed.get("usb_generation"))):
                return
            uim_reset = (not task.get("bridge_request_id")
                         and task.get("uim_reset", observed.get("uim_reset_supported")) is True)
            if uim_reset and observed.get("uim_reset_supported") is not True:
                return
            for name in readers:
                hub.lpa_busy[name] = True
            try:
                await asyncio.to_thread(_esim_cache_update_profile, iccid, state="enabled")
                report_notification = _esim_notification_status_callback(reader, iccid)

                async def process_after_bridge():
                    async def status_changed(status):
                        await report_notification(status)
                    await _esim_run(
                        reader,
                        int((hub.cards.get(reader) or {}).get("index") or 0),
                        lpa.maybe_process_notifications(
                            reader, aid=str(task.get("se_aid") or "") or None,
                            on_status=status_changed,
                            on_processed=_esim_notifications_processed_callback(
                                reader, iccid, str(task.get("se_id") or "") or None)),
                        keep_busy=True)

                recovery = await _esim_recover_profile_switch(
                    reader, device_id, iccid,
                    uim_reset=uim_reset,
                    after_bridge=process_after_bridge,
                    recovery_task_id=str(task.get("id") or ""),
                    on_notification_deferred=report_notification)
                if recovery.get("start_allowed", True):
                    asyncio.create_task(_esim_start_profile_line(
                        reader, device_id, iccid, str(recovery["instance_id"]),
                        pin_preflight_proof=recovery.get("pin_preflight_proof")))
            except Exception as exc:  # noqa - persisted task receives a closed failure code
                if await _defer_unreadable_subscription(str(task.get("id") or ""), exc):
                    return
                await _update_esim_recovery(
                    str(task.get("id") or ""), "failed", phase="bridge_recovery",
                    error_code=_esim_recovery_failure_code(exc))
            finally:
                for name in readers:
                    hub.lpa_busy.pop(name, None)


async def _advance_esim_cellular_recovery(task: dict) -> None:
    task_id = str(task.get("id") or "")
    device_id = str(task.get("device_id") or "")
    iccid = str(task.get("iccid") or "")
    state = str(task.get("state") or "")
    observed = (device_state.status().get("devices") or {}).get(device_id) or {}
    current_generation = str(observed.get("usb_generation") or "")
    expected_generation = str(task.get("hardware_generation") or "")
    if expected_generation and current_generation and current_generation != expected_generation:
        await _update_esim_recovery(
            task_id, "cancelled", phase="cancelled", error_code="device_generation_changed")
        return
    if not observed.get("present", False):
        return

    if state in {"switching", "profile_enabled", "bridge_recovery"} and capability_lock.locked():
        return
    identity = _device_identities().get(device_id) or {}
    bridge_iccid = str(identity.get("iccid") or "") if _bridge_card_evidence(identity) else ""
    # EnableProfile without REFRESH can leave the original bridge reporting its
    # pre-switch EF_ICCID until the requested UIM cycle. Never excuse a new bridge.
    pending_reset = (state in {"profile_enabled", "bridge_recovery"}
                     and task.get("uim_reset") is True and not task.get("bridge_request_id"))
    original_bridge = (pending_reset and task.get("source_bridge_generation")
                       and identity.get("bridge_generation") == task["source_bridge_generation"])
    if bridge_iccid and bridge_iccid != iccid and not original_bridge:
        await _update_esim_recovery(
            task_id, "cancelled", phase="cancelled", error_code="profile_changed")
        return
    if task.get("profile_confirmation_pending"):
        if bridge_iccid == iccid or task.get("bridge_request_id"):
            await _recover_unconfirmed_profile_access(task, observed)
        return
    if state == "switching":
        # A restart during lpac has no success envelope. Resume only with positive current-card
        # evidence; otherwise expire as interrupted rather than repeating a profile write.
        if bridge_iccid == iccid:
            task = await _update_esim_recovery(
                task_id, "profile_enabled", phase="profile_enabled") or task
            state = "profile_enabled"
        elif time.time() - float(task.get("updated_at") or 0) > 60:
            await _update_esim_recovery(
                task_id, "failed", phase="profile_enable", error_code="interrupted")
            return
        else:
            return
    if state == "profile_enabled" or pending_reset:
        await _resume_persisted_esim_bridge(task)
        return
    if not task.get("local_identity_verified"):
        if task.get("bridge_request_id"):
            host_state = str(_esim_host_recovery(task, observed).get("state") or "")
            if host_state in {"failed", "cancelled"}:
                await _update_esim_recovery(task_id, host_state, phase="baseband_initialization",
                                           error_code="baseband_initialization_failed")
                return
            if (observed.get("desired") or {}).get("flight_mode") or host_state == "waiting_flight_mode":
                if state != "waiting_flight_mode":
                    await _update_esim_recovery(task_id, "waiting_flight_mode", phase="baseband_initialization")
                return
            if host_state != "ready":
                if state != "waiting_baseband":
                    await _update_esim_recovery(task_id, "waiting_baseband", phase="baseband_initialization")
                return
        if bridge_iccid == iccid:
            await _resume_persisted_esim_bridge(task)
        return

    host_recovery = _esim_host_recovery(task, observed)
    host_state = str(host_recovery.get("state") or "")
    if host_state in {"failed", "cancelled"}:
        await _update_esim_recovery(
            task_id, "failed" if host_state == "failed" else "cancelled",
            phase="baseband_initialization",
            error_code=str(host_recovery.get("error_code") or "baseband_initialization_failed"))
        return
    desired = observed.get("desired") or {}
    if bool(desired.get("flight_mode")) or host_state == "waiting_flight_mode":
        if state != "waiting_flight_mode":
            await _update_esim_recovery(
                task_id, "waiting_flight_mode", phase="baseband_initialization")
        return
    if host_state != "ready":
        if state != "waiting_baseband":
            await _update_esim_recovery(
                task_id, "waiting_baseband", phase="baseband_initialization")
        return

    if state == "registering":
        cellular = observed.get("cellular") or {}
        inst = _match_instance_by_iccid(str(cellular.get("sim_iccid") or ""))
        if not inst or str(inst.get("iccid") or "") != iccid:
            return
        key = (device_id, str(inst.get("id") or ""), iccid)
        operation = network_operations.view(key).get("operation") or {}
        if not operation:
            await _update_esim_recovery(
                task_id, "automatic_selection", phase="automatic_selection")
            return
        if operation.get("state") == "running":
            return
        if operation.get("state") == "success":
            await _update_esim_recovery(
                task_id, "success", phase="complete", error_code="")
            return
        error = operation.get("error") or {}
        code = str(error.get("code") or "automatic_selection_failed")
        if code == "network_rejected":
            await _update_esim_recovery(
                task_id, "network_rejected", phase="registration",
                error_code=code, network_reject=error.get("network_reject") or {})
        else:
            await _update_esim_recovery(
                task_id, "failed", phase="automatic_selection", error_code=code)
        return

    if capability_lock.locked() or network_operations.busy():
        return
    started = await _esim_restore_cellular_selection(device_id, iccid)
    if started:
        await _update_esim_recovery(
            task_id, "registering", phase="automatic_selection")


async def esim_cellular_recovery_poller() -> None:
    while True:
        try:
            if not _device_rescan_in_progress():
                await _reconcile_failed_profile_outcomes()
                for task in await asyncio.to_thread(esim_recoveries.active):
                    await _advance_esim_cellular_recovery(task)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa - one damaged task must not stop later recovery
            log.warning("eSIM cellular recovery coordinator failed error=%s", type(exc).__name__)
        await asyncio.sleep(1)


async def _esim_profile_event(
    reader: str,
    iccid: str,
    event: str,
    *,
    profile_state: str = "",
    reason_code: str = "",
) -> None:
    """Publish a profile-scoped update to authenticated clients already allowed its ICCID."""
    payload = {"type": "esim_profile", "reader": reader, "iccid": iccid, "event": event,
               "generation": (hub.cards.get(reader) or {}).get("generation")}
    if profile_state:
        payload["profile_state"] = profile_state
    if reason_code:
        payload["reason_code"] = reason_code
    await hub.broadcast(payload)


def _esim_prewarm_target_egress(iccid: str) -> bool:
    """Publish a non-persistent enabled preview so the target ePDG resolves during LPA work.

    The real line remains disabled in config until the new profile is proven active.  This
    preview only gives the host orchestrator a head start on the target country route; a later
    ordinary ``egress.publish()`` always restores the durable configuration view.
    """
    target = _match_instance_by_iccid(iccid)
    if not target or target.get("provisioning_state") == "draft":
        return False
    iid = str(target.get("id") or "")
    instances = [({**inst, "enabled": True} if str(inst.get("id") or "") == iid else inst)
                 for inst in cfg.list_instances()]
    try:
        egress.publish(instances=instances)
        return True
    except Exception as exc:  # noqa - prewarming is an optimization, never switch authority
        log.warning("could not prewarm eSIM target egress (%s)", type(exc).__name__)
        return False


async def _esim_start_profile_line(
    reader: str,
    switch_key: str,
    iccid: str,
    iid: str,
    *,
    pin_preflight_proof: dict | None = None,
) -> None:
    """Start a switched profile with bounded retries for transient country-egress startup."""
    iid = str(iid)
    if not iid or iid in hub.esim_line_recoveries:
        return
    hub.esim_line_recoveries.add(iid)
    attempts = max(1, ESIM_LINE_RECOVERY_ATTEMPTS)
    try:
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(max(0.0, ESIM_LINE_RECOVERY_RETRY_DELAY))
            # A later switch on the same eUICC wins. Holding the physical switch lock only
            # around one start attempt prevents this background worker from reopening the old
            # profile while lpac/bridge recovery owns the card; retry sleeps remain unlocked.
            async with hub.esim_switch_lock(switch_key):
                inst = cfg.get_instance(iid)
                if not switch_key.startswith("reader:") and not _esim_vowifi_requested(switch_key):
                    await _esim_profile_event(reader, iccid, "line_disabled", profile_state="enabled")
                    return
                current = any(
                    card_info.get("present")
                    and str(card_info.get("iccid") or "") == str(iccid)
                    for card_info in hub.cards.values())
                if (not inst or not inst.get("enabled", True) or iid in hub.manual_stops
                        or str(inst.get("iccid") or "") != str(iccid) or not current):
                    _record_lifecycle(
                        iid, "recovery_cancelled", "profile_changed",
                        retry_count=attempt, card_present=current)
                    return
                if await asyncio.to_thread(engine.is_running, iid):
                    await _esim_profile_event(
                        reader, iccid, "line_started", profile_state="enabled")
                    return
                try:
                    if pin_preflight_proof and attempt == 0:
                        await _start_instance(
                            iid,
                            pin_preflight_proof=pin_preflight_proof,
                            health_reason="esim_profile_switch",
                            engine_reason="esim_profile_switch",
                        )
                    else:
                        await api_instance_start(iid)
                except Exception as exc:  # noqa - reduce arbitrary start detail to a safe code
                    code = _recovery_failure_code(exc)
                    if code == "egress_unavailable" and attempt + 1 < attempts:
                        _record_lifecycle(
                            iid, "recovery_scheduled", code, retry_count=attempt + 1,
                            delay_seconds=max(0, int(ESIM_LINE_RECOVERY_RETRY_DELAY)),
                            card_present=True)
                        await _esim_profile_event(
                            reader, iccid, "recovery_retry", profile_state="enabled",
                            reason_code=code)
                        continue
                    _record_lifecycle(
                        iid, "recovery_failed", code, retry_count=attempt + 1,
                        card_present=True)
                    await _esim_profile_event(
                        reader, iccid, "recovery_error", profile_state="enabled",
                        reason_code=code)
                    return
                _record_lifecycle(
                    iid, "recovery_succeeded", "esim_profile_switch",
                    retry_count=attempt + 1, card_present=True)
                await _esim_profile_event(
                    reader, iccid, "line_started", profile_state="enabled")
                return
    except Exception as exc:  # noqa - background tasks must never leak an unhandled failure
        code = _recovery_failure_code(exc)
        _record_lifecycle(iid, "recovery_failed", code, card_present=True)
        try:
            await _esim_profile_event(
                reader, iccid, "recovery_error", profile_state="enabled",
                reason_code=code)
        except Exception:  # noqa - no connected browser is required for safe recovery
            pass
    finally:
        hub.esim_line_recoveries.discard(iid)


async def _esim_run(
    name: str,
    idx: int,
    coro,
    *,
    refresh: bool = False,
    keep_busy: bool = False,
    refresh_expect_iccid: str | None = None,
    switch_locked: bool = False,
    profile_iccid: str = "",
):
    """Serialize LPA and profile switching across all slots of one physical card."""
    if not switch_locked and not keep_busy:
        switch_key, _ = _esim_switch_identity(name)
        try:
            async with hub.esim_switch_lock(switch_key):
                return await _esim_run(
                    name, idx, coro, refresh=refresh, keep_busy=keep_busy,
                    refresh_expect_iccid=refresh_expect_iccid, switch_locked=True,
                    profile_iccid=profile_iccid)
        finally:
            # A gate or cancellation can reject the operation before it is awaited.
            if asyncio.iscoroutine(coro):
                coro.close()
    async with hub.reader_lock(name):
        # No proof from an earlier operation may suppress a later identity check.
        hardware_id = device_state.vpcd_modem_hardware_id(name)
        names = _esim_modem_reader_names(name, hardware_id) if hardware_id else [name]
        previous_busy = {reader: hub.lpa_busy.get(reader, False) for reader in names}
        try:
            for reader in names:
                await asyncio.to_thread(_esim_guard_engine, reader)
            for reader in names:
                (hub.cards.get(reader) or {}).pop("esim_verified_bridge", None)
                hub.lpa_busy[reader] = True
            result = await coro
            if refresh:
                await _esim_refresh_card(
                    name, idx, expect_iccid=refresh_expect_iccid,
                    attempts=ESIM_CARD_REFRESH_ATTEMPTS if refresh_expect_iccid else 1)
            if profile_iccid:
                await _esim_profile_operation_result(profile_iccid)
            return result
        except lpa.LpaError as e:
            detail = e.public_detail()
            if profile_iccid:
                await _esim_profile_operation_result(profile_iccid, detail)
            raise HTTPException(400, detail) from e
        except HTTPException as e:
            if (profile_iccid and isinstance(e.detail, dict)
                    and e.detail.get("code") == "profile_enable_unconfirmed"):
                await _esim_profile_operation_result(profile_iccid, e.detail)
            raise
        except FileNotFoundError as e:
            raise HTTPException(503, str(e)) from e
        finally:
            if asyncio.iscoroutine(coro):
                coro.close()
            if not keep_busy:
                for reader in names:
                    if not previous_busy[reader]:
                        hub.lpa_busy.pop(reader, None)
                    info = hub.cards.get(reader)
                    if info and (not refresh or info.get("identity_state") != "confirmed"):
                        _identity_pending(info, "lpa_finished")


@app.get("/api/cards")
async def api_cards():
    """Physically detected readers/cards (from the real-time monitor)."""
    if not hub.scanned:
        # The monitor hasn't finished its first scan yet (manager just started) — answer
        # from a live reader scan so the UI never sees a false "no readers" flash. Map
        # present cards to running engines by pin_status reader name (no card access).
        def scan():
            out = []
            for st in card.reader_states() or []:
                inst = _find_running_by_reader(st["name"]) if st["present"] else None
                out.append({**st,
                            "iccid": inst.get("iccid") if inst else None,
                            "imsi": inst.get("imsi") if inst else None,
                            "matched": inst["id"] if inst else None,
                            "pin_enabled": None, "pin_tries": None})
            return out
        cards = await asyncio.to_thread(scan)
        return {"cards": _with_detected_imei(cards)}
    _refresh_card_matches()
    return {"cards": _client_cards()}


@app.get("/api/ports/suggest")
def api_ports_suggest():
    """Preview the SIP port the automatic allocator would pick for a NEW line right now
    (conflict-checked against other lines + live host listeners). Lets the manual-port UI
    show a sensible default and the auto option show what it will use."""
    try:
        block = engine.suggest_ports()
        return {"auto_sip_udp": block["sip_udp"], "auto_sip_tls": block["sip_tls"],
                "min": cfg.MIN_USER_PORT, "max": cfg.MAX_USER_PORT}
    except Exception as e:  # noqa
        raise HTTPException(409, f"no free port block: {e}")


def _reader_index_for_instance(inst: dict) -> int | None:
    """Resolve the PC/SC reader index this instance should address, preferring the STABLE
    physical USB port binding over the (unstable) enumeration index/ICCID.

    Priority:
      1. inst.reader_port -> live index via the USB port map. This is authoritative: it sticks
         to the physical reader socket even when pcscd flips the indices of two identical
         readers. It does not require the card to be readable/matched by the monitor.
      2. ICCID match against the live card monitor (works once the card's identity is known).
    Returns None if neither resolves (card/reader not present)."""
    # A VPCD multi-slot bridge intentionally exposes the same physical SIM on
    # several logical readers. ICCID matching is therefore ambiguous; preserve
    # the dedicated SWu slot selected by the instance instead of collapsing to
    # the first matching slot (which is reserved for pin_keeper).
    swu_name = inst.get("swu_reader")
    if swu_name:
        for c in hub.cards.values():
            if c.get("name") == swu_name:
                return c.get("index")
    if inst.get("pin_reader") and inst.get("ami_reader"):
        try:
            return int(inst.get("reader_index", 1))
        except (TypeError, ValueError):
            return 1
    port = inst.get("reader_port")
    if port:
        try:
            idx = usbreader.index_for_port(port)
        except Exception as e:  # noqa
            log.debug("port->index resolve failed for %s: %r", port, e)
            idx = None
        if idx is not None:
            return idx
    iccid = inst.get("iccid")
    for c in hub.cards.values():
        if c.get("present") and iccid and c.get("iccid") == iccid:
            return c.get("index")
    return None


def _reader_port_for_instance(inst: dict) -> str | None:
    """The stable USB port path this instance's SIM currently sits at. Resolved from the live
    card monitor by ICCID (the port is captured per-reader on each scan). Used to (re)learn /
    refresh a line's reader_port binding at start time so it self-heals if the SIM was moved."""
    iccid = inst.get("iccid")
    if iccid:
        for c in hub.cards.values():
            if c.get("present") and c.get("iccid") == iccid and c.get("reader_port"):
                return c.get("reader_port")
    return None


def _live_reader_binding_for_instance(inst: dict) -> dict:
    """The reader_port/reader_index where the card monitor sees this line's SIM right now.

    Only for a line on an ordinary PC/SC reader: a modem's virtual readers carry one SIM on
    several logical slots and are rebound from the bridge metadata instead. Uses what the
    monitor has already read -- no APDU is sent, so a running engine is never raced. Empty
    when the SIM is not seen, or when more than one present reader claims it.
    """
    wanted = str(inst.get("iccid") or "").strip()
    if not wanted or inst.get("swu_reader"):
        return {}
    holders = [c for c in hub.cards.values()
               if c.get("present") and c.get("iccid") == wanted and c.get("reader_port")
               and not str(c.get("name") or "").startswith("VoWiFi Modem ")]
    if len(holders) != 1:
        return {}
    found = holders[0]
    binding = {"reader_port": str(found["reader_port"])}
    if found.get("index") is not None:
        binding["reader_index"] = int(found["index"])
    return binding


def _card_identity_mismatch(inst: dict) -> dict | None:
    """Detect that the reader this line uses now holds a DIFFERENT SIM identity — the
    signature of an eSIM profile switch (enable/disable/download changes the eUICC's
    active profile, so the same physical reader re-enumerates with a new ICCID/IMSI).

    Starting the line anyway is what used to break things: the engine grabs whatever
    card is in the reader, runs EAP-AKA with the OLD line's IMSI against the NEW
    profile's keys, the carrier rejects it (tunnel_sim_auth), and the bounded retry
    loop stops the container. Refuse the start up-front with a structured error
    instead. Only a positive, known conflict blocks — absent readers/unknown ICCIDs
    keep the existing fail-open behavior (engine start surfaces NO_CARD as before)."""
    want = (inst.get("iccid") or "").strip()
    if not want:
        return None
    try:
        inst = _refresh_instance_reader_binding(inst, persist=False)
    except HTTPException:
        return {"ambiguous": True}
    # A generated modem reader name can remain live while ownership has changed to the other
    # physical card. Check the bridge's authoritative identity before treating that name as a
    # successful match.
    bound_name = inst.get("swu_reader") or inst.get("pin_reader") or inst.get("ami_reader")
    try:
        live_name = bool(bound_name and bound_name in sim.list_readers())
    except Exception:
        live_name = False
    modem_iccid = _live_vpcd_iccid(bound_name) if live_name else ""
    if modem_iccid and modem_iccid != want:
        return {
            "reader": (inst.get("swu_reader") or inst.get("pin_reader")
                       or inst.get("ami_reader")),
            "iccid": modem_iccid,
        }
    # The bridge identity is authoritative but not always published (no bridge, or a card
    # read that has not landed yet). Fall back to the live reader list: a modem exposes the
    # same UICC through several logical slots, and an ICCID match on the pin slot must not
    # hide a stale, explicitly configured SWu slot.
    swu_name = str(inst.get("swu_reader") or "").strip()
    if swu_name:
        for c in hub.cards.values():
            if c.get("name") != swu_name or not c.get("present"):
                continue
            got = str(c.get("iccid") or "").strip()
            if got and got != want:
                return {"reader": swu_name, "iccid": got}
    if _reader_index_for_instance(inst) is not None:
        return None      # this line's SIM/profile is present somewhere — all good
    # Prefer the stable USB port binding when present; fall back to stored index.
    port = (inst.get("reader_port") or "").strip()
    idx = inst.get("reader_index")
    for c in hub.cards.values():
        if not c.get("present"):
            continue
        if port and c.get("reader_port") == port:
            pass
        elif not port and c.get("index") == idx:
            pass
        else:
            continue
        got = (c.get("iccid") or "").strip()
        if got and got != want:
            return {"reader": c.get("name") or (f"USB {port}" if port else f"reader {idx}"),
                    "iccid": got}
    return None


def _raise_card_mismatch(inst: dict, mism: dict):
    raise HTTPException(409, {
        "code": "card_mismatch",
        "message": ("The SIM currently in this reader does not match this line. "
                    "Activate this line's eSIM profile, or select the line for the current SIM."),
    })


def _preflight_pin_locked(inst: dict, idx: int, pin_proof: dict | None = None) -> dict:
    """PIN preflight body — caller must already hold the reader asyncio.Lock.
    Sync so it can run under asyncio.to_thread (PC/SC is blocking)."""
    if _verified_pin_disabled_card_matches(inst, pin_proof, idx):
        try:
            actual = str(sim.read_iccid(idx) or "")
        except Exception:
            actual = ""
        if actual and actual != str(inst.get("iccid") or ""):
            return {"ok": False, "code": "card_mismatch"}
        if actual:
            return {"ok": True, "need_pin": False}
    try:
        probe = sim.read_card(idx)          # no VERIFY: learns pin_enabled + presence
    except Exception as e:  # noqa
        log.debug("preflight probe failed: %r", e)
        return {"ok": True, "need_pin": bool(inst.get("pin"))}
    want = (inst.get("iccid") or "").strip()
    if not probe.present:
        # Nothing readable at the reader index this line binds to. Carry the expected ICCID
        # so the operator-facing error can say which SIM we were looking for (support bundles
        # get only the closed reason code, never the identifier).
        return {"ok": False, "code": "no_card", "line_iccid": want}
    # Real-time identity check. _card_identity_mismatch runs first but off the (sampled) card
    # monitor cache; inside an eSIM REFRESH/profile-switch window that cache lags, so a live
    # read here is what actually catches "the reader now holds a different profile" instead of
    # letting it fall through to a misleading no_card.
    got = (probe.iccid or "").strip()
    if want and got and got != want:
        return {"ok": False, "code": "card_mismatch", "card_iccid": got, "line_iccid": want}
    if probe.pin_enabled is None:
        # The card answered, but read_card never got far enough to learn its PIN state (an
        # ADF.USIM select that failed leaves every PIN field unset). Falling through would
        # report 'pin_required' with an unknown retry counter, and the UI would ask for a PIN
        # that cannot help — the dead end issues #51 and #60 both ended in. Report the read
        # failure itself so the operator sees a fixable fact.
        return {"ok": False, "code": "card_unreadable", "error": probe.error or ""}
    if probe.pin_enabled is False:
        return {"ok": True, "need_pin": False}
    saved = inst.get("pin")
    if not saved:
        return {"ok": False, "code": "pin_required", "tries": probe.pin_tries}
    try:
        chk = sim.read_card(idx, saved)
    except Exception as e:  # noqa
        log.debug("preflight verify failed: %r", e)
        return {"ok": True, "need_pin": True}     # couldn't verify now; let the engine try
    if chk.error and "PIN" in (chk.error or "").upper():
        return {"ok": False, "code": "pin_invalid", "clear": True, "tries": chk.pin_tries}
    return {"ok": True, "need_pin": True}


async def _preflight_pin(inst: dict, *, pin_proof: dict | None = None) -> dict:
    """Actively check the SIM's PIN state BEFORE starting the engine (so we never spin up
    the SWu tunnel/IMS against a locked card). Reads the physical card:
      - card absent                         -> {ok:False, code:'no_card'}
      - card present but unreadable         -> {ok:False, code:'card_unreadable'}
      - PIN not required (disabled)          -> {ok:True,  need_pin:False}
      - PIN required, no saved PIN           -> {ok:False, code:'pin_required'}
      - PIN required, saved PIN verifies     -> {ok:True,  need_pin:True}
      - PIN required, saved PIN wrong/blocked -> {ok:False, code:'pin_invalid', clear:True}
    On 'pin_invalid' the saved PIN is stale and should be cleared so the user re-enters it.
    If the card can't be located/read we fail OPEN (ok:True) rather than block a start that
    might otherwise work (e.g. an engine already holds the card)."""
    idx = _reader_index_for_instance(inst)
    if idx is None:
        # Card not seen by the monitor — could be held by a running engine, or truly gone.
        # Don't block here; engine start + status FSM will surface NO_CARD if it's absent.
        return {"ok": True, "need_pin": bool(inst.get("pin"))}
    # Skip while LPA owns the reader (exclusive PC/SC) — let the engine try later.
    rlist = await asyncio.to_thread(sim.list_readers)
    rname = rlist[idx] if 0 <= idx < len(rlist) else None
    if rname and hub.lpa_busy.get(rname):
        return {"ok": True, "need_pin": bool(inst.get("pin"))}
    lock = hub.reader_lock(rname or f"idx:{idx}")
    # asyncio.Lock has no blocking=False; try a short acquire, fail-open if busy.
    try:
        await asyncio.wait_for(lock.acquire(), timeout=0.05)
    except asyncio.TimeoutError:
        return {"ok": True, "need_pin": bool(inst.get("pin"))}
    try:
        if isinstance(pin_proof, dict) and any(
                bound.get("name") == rname and bound.get("index") == idx
                for bound in pin_proof.get("readers") or []):
            return await asyncio.to_thread(_preflight_pin_locked, inst, idx, pin_proof)
        return await asyncio.to_thread(_preflight_pin_locked, inst, idx)
    finally:
        lock.release()


def _verified_pin_disabled_card_matches(inst: dict, proof: dict | None, idx: int) -> bool:
    """Only reuse a recent full read from this eSIM recovery on the same reader binding.

    The caller still reads ICCID under the reader lock. This avoids a second multi-file
    scan, without using the sampled card cache as authority for the card currently present.
    """
    if not isinstance(proof, dict) or proof.get("pin_enabled") is not False:
        return False
    want = str(inst.get("iccid") or "")
    if not want or str(proof.get("iccid") or "") != want:
        return False
    observed = proof.get("observed_at")
    if not isinstance(observed, (int, float)) or not 0 <= time.monotonic() - observed <= 30:
        return False
    for bound in proof.get("readers") or []:
        current = hub.cards.get(bound.get("name")) or {}
        if (bound.get("index") == idx and current.get("index") == idx
                and current.get("present") and current.get("pin_enabled") is False
                and str(current.get("iccid") or "") == want
                and str(current.get("reader_port") or "") == str(bound.get("reader_port") or "")):
            return True
    return False


def _pin_preflight_http(pf: dict) -> HTTPException:
    """A readable 409 whose message remains safe when subscriber details are hidden."""
    code = str(pf.get("code") or "preflight_failed")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
        code = "preflight_failed"
    tries = pf.get("tries")
    if type(tries) is not int or not 0 <= tries <= 15:
        tries = None
    left = f" ({tries} tries left)" if tries is not None else ""
    messages = {
        "no_card": ("No readable SIM is ready at this line's reader. An eSIM may reset "
                    "briefly while switching; activate this line's profile before starting."),
        "pin_required": f"The SIM requires a PIN and none is saved{left}. Enter the SIM PIN.",
        "pin_invalid": f"The saved SIM PIN was rejected{left}. Re-enter the PIN.",
        "card_unreadable": ("The SIM was detected but its application could not be read. "
                            "This is not a PIN problem; check the card and reader connection."),
        "card_mismatch": "The reader's active SIM does not match this line. Select the matching profile.",
    }
    return HTTPException(409, {"code": code, "tries": tries,
                              "message": messages.get(code, f"SIM preflight failed: {code}")})


def _raise_preflight_block(iid: str, pf: dict):
    """Record a closed-schema lifecycle event for the refused start (so support bundles
    show the preflight decision without any identifier) and raise the operator-facing 409.

    A live ICCID conflict is reported as the existing card_mismatch error — same shape the
    cache-based guard produces — so the UI's message is identical however it was detected."""
    code = pf.get("code") or ""
    facts: dict = {}
    if code in {"pin_required", "pin_invalid", "card_mismatch", "card_unreadable"}:
        facts["card_present"] = True
    elif code == "no_card":
        facts["card_present"] = False
    if code == "card_mismatch":
        facts["iccid_matches"] = False
    _record_lifecycle(str(iid), "preflight_blocked", reason_code=code, **facts)
    if code == "card_mismatch":
        _raise_card_mismatch({"iccid": pf.get("line_iccid") or ""},
                             {"reader": pf.get("reader") or "the reader",
                              "iccid": pf.get("card_iccid") or ""})
    raise _pin_preflight_http(pf)


async def _start_provisioned_engine_locked(inst: dict, start_epoch: int):
    iid = str(inst["id"])
    hub._msisdn_tries.pop(iid, None)
    hub.reset_health(iid, "user_requested")
    await hub.drop_ami(iid)
    iccid = inst.get("iccid")
    if (hub.hotplug_epochs.get(iid, 0) != start_epoch
            or (iccid and not any(c.get("present") and c.get("iccid") == iccid for c in hub.cards_list()))):
        _raise_preflight_block(iid, {"code": "no_card"})
    return await asyncio.to_thread(_start_engine_checked, inst, cfg.get_settings(),
                                   dev_mounts=os.environ.get("MDD_DEV_MOUNTS", "") == "1")


@app.post("/api/provision")
async def api_provision(body: dict):
    """Provision a detected card: verify PIN, read identity, create the line and start it.
    PIN is required only when CHV1 is enabled. A modem's IMEI is read from bridge metadata;
    a native PC/SC reader may omit DEVICE_IDENTITY because it has no equipment IMEI.
    Optional: imeisv (auto-derived from imei if blank), name, smsc,
    reader_index, reader (name), sip, webrtc, id, port_mode ('auto'|'manual'), sip_port
    (int, when manual), apn (default 'ims'), idr_mode ('apn'|'fqdn', default 'apn')."""
    idx = await asyncio.to_thread(_resolve_reader_index, body)
    pin = body.get("pin", "")
    rlist = await asyncio.to_thread(sim.list_readers)
    rname = rlist[idx] if 0 <= idx < len(rlist) else body.get("reader") or f"idx:{idx}"
    async with hub.reader_lock(rname):
        c = await asyncio.to_thread(sim.read_card, idx, pin or None)
    if c.error and "PIN" in (c.error or "").upper():
        raise HTTPException(400, f"PIN error: {c.error} ({c.pin_tries} tries left)")
    if not c.imsi:
        raise HTTPException(400, "could not read IMSI (is the PIN correct?)")
    # Preserve only caller-supplied SIP overrides; carrier profile defaults are merged
    # dynamically by render_instance_json() so profile updates reach auto lines.
    sip = dict(body.get("sip") or {"transport": "udp", "external": []})
    sip.setdefault("webrtc", {"enable": bool(body.get("webrtc", True))})
    # SMSC: manual override wins; otherwise read from the SIM (EF_SMSP, authoritative).
    # It is needed only for mobile-originated SMS, not IKE/IMS registration or voice calls.
    # Keep it blank when unreadable instead of blocking VoWiFi; the send endpoint reports the
    # narrower feature limitation if the operator later tries to send a message.
    smsc = str((body.get("smsc") or "").strip() or c.smsc or "")
    live_cards = hub.cards_list()
    live_card = next((item for item in live_cards
                      if (item.get("name") == c.reader or item.get("index") == idx
                          or (c.iccid and item.get("iccid") == c.iccid))), {})
    if not live_card:
        # The card monitor may still be catching up with this explicit detect request.  Preserve
        # the modem/reader distinction without inventing an identity: modem bridge metadata is
        # authoritative when available; an ordinary PC/SC reader is identity-less by design.
        modem_identity = _modem_identity_for_reader(c.reader)
        live_card = {
            "name": c.reader, "index": idx, "reader_port": c.reader_port or "",
            "iccid": c.iccid, "hardware_kind": "modem" if modem_identity else "reader",
            "hardware_id": (modem_identity or {}).get("hardware_id") or "",
        }
    imei, _hardware_id, _hardware_type = _hardware_imei_for_card(live_card, live_cards)
    if _hardware_type != "reader" and len(imei) != 15:
        raise HTTPException(422, "imei_unavailable: configure a 15-digit IMEI in "
                                 "Device > Hardware before provisioning this SIM.")
    inst = {
        "id": str(body.get("id") or ""),
        "name": body.get("name") or f"{c.mcc}-{c.mnc}",
        "provisioning_state": "ready",
        "imsi": c.imsi, "mcc": c.mcc, "mnc": c.mnc, "iccid": c.iccid,
        **_carrier_identity_update(c),
        # Blank means automatic MCC->ISO country mapping; a two-letter value is a per-line
        # override for MVNO/roaming/operator edge cases.
        "proxy_country": egress.normalize_country(body.get("proxy_country")),
        "imei": imei,
        "imei_source_device_id": _hardware_id,
        # A blank native-reader identity stays blank all the way into the engine.  Never fall
        # back to a sample or generated equipment identity.
        "imeisv": (((body.get("imeisv") or "").strip()
                     or cfg.imeisv_from_imei(imei, svn=_random_svn())) if imei else ""),
        "pin": pin,
        "reader": f"imsi:{c.imsi}",
        "reader_index": idx,  # store the physical reader index for USB device passthrough
        # Stable USB port path of the reader this SIM was provisioned in. This is the primary
        # binding used at start time (resolved back to a live index), so the line sticks to its
        # physical reader socket even if pcscd re-enumerates two identical readers in a different
        # order. Falls back to reader_index/ICCID when absent.
        "reader_port": c.reader_port or usbreader.port_for_index(idx) or "",
        "smsc": smsc,
        "msisdn": body.get("msisdn", ""),
        "msisdn_source": "manual" if str(body.get("msisdn") or "").strip() else "",
        "enabled": True, "sip": sip,
        # APN + ePDG identity (IDr) encoding for the SWu tunnel. Pass explicit keys through
        # to upsert_instance so sending idr_mode='auto'/'' (or epdg='') clears an existing
        # override, while omitting the key preserves any stored value on re-provision.
        "apn": cfg.normalize_apn(body.get("apn", "")),
        **({"idr_mode": body.get("idr_mode", "")} if "idr_mode" in body else {}),
        "cp_mode": cfg.normalize_cp_mode(body.get("cp_mode", "")),
        **({"epdg": body.get("epdg_address", body.get("epdg", ""))}
           if "epdg_address" in body or "epdg" in body else {}),
        # Full Asterisk debug writes SIP identities and authentication headers to the container
        # log. Nothing the control plane does needs it: the line number is read from the
        # identity Asterisk announces for its own registrations.
        "debug": {**(body.get("debug") or {}), "asterisk": False},
    }
    # A modem is represented as one UI device but has three internal logical channels so PIN
    # keeping, SWu authentication and Asterisk/SMS can operate independently. Native readers
    # omit virtual_slots and keep the legacy single-reader behaviour.
    virtual = body.get("virtual_slots") or []
    if virtual:
        def slot(pos):
            return virtual[min(pos, len(virtual) - 1)]
        inst["pin_reader"] = slot(0).get("name") or str(slot(0).get("index", 0))
        inst["swu_reader"] = slot(1).get("name") or str(slot(1).get("index", idx))
        inst["ami_reader"] = slot(2).get("name") or str(slot(2).get("index", idx))
        inst["reader_index"] = int(slot(1).get("index", idx))
    # Save the requested policy, without reserving ports for an inactive record.
    inst["port_mode"] = "manual" if body.get("port_mode") == "manual" else "auto"
    if inst["port_mode"] == "manual":
        try:
            inst["sip_port"] = int(body.get("sip_port", 0))
            cfg.ports_from_sip_base({"instances": {}}, inst["sip_port"], check_host=False)
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, f"port_error: {exc}") from exc
    else:
        inst.update(ports={}, sip_port=None)
    inst = cfg.upsert_instance(inst)
    iid = str(inst["id"])
    start_epoch = hub.hotplug_epochs.get(iid, 0)
    async with hub.instance_locks.setdefault(iid, asyncio.Lock()):
        await _start_provisioned_engine_locked(inst, start_epoch)
    _refresh_card_matches()
    await hub.broadcast({"type": "cards", "cards": _client_cards()})
    safe = {k: v for k, v in inst.items()
            if k not in ("pin", "carrier_identity", "ims_home_domain")}
    return {"ok": True, "instance": safe}


# ----------------------------- unified physical devices -----------------------------
def _read_json_file(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _device_sources() -> tuple[dict, dict, dict]:
    """Return desired, observed and hardware assignment state from the host orchestrator."""
    desired = device_state.desired()
    observed = device_state.status()
    hardware = _read_json_file(os.path.join(cfg.DATA_DIR, "orchestrator", "hardware-state.json"))
    return desired, observed, hardware.get("assignments") or {}


def _device_identities() -> dict[str, dict]:
    identities = {}
    for path in glob.glob(os.path.join(cfg.DATA_DIR, "modems", "*.json")):
        value = _read_json_file(path)
        device_id = str(value.get("hardware_id") or "")
        if device_id:
            identities[device_id] = value
    return identities


def _instance_for_device(device_id: str, identity: dict, cards: list[dict],
                         observed: dict | None = None) -> dict | None:
    """Match a line only from the SIM that is live in this device right now.

    Bridge identity files survive unplugging and intentionally retain hardware facts.
    Their last ICCID must never make an offline modem appear permanently attached to
    the last SIM it happened to contain.
    """
    # An eUICC REFRESH can leave MM's SIM object cached on the previous profile.
    # A live bridge's direct-card proof outranks that cache, but never a confirmed removal.
    if _device_bridge_identity_current(identity, observed):
        return _match_instance_by_iccid(str(identity["iccid"]))
    live_iccid = str((((observed or {}).get("cellular") or {}).get("sim_iccid")) or "")
    if live_iccid:
        return _match_instance_by_iccid(live_iccid)
    card_info = next((item for item in cards
                      if item.get("hardware_id") == device_id and item.get("present")), None)
    if card_info and card_info.get("iccid"):
        return _match_instance_by_iccid(card_info["iccid"])
    return None


def _device_bridge_identity_current(identity: dict, observed: dict | None) -> bool:
    observed = observed or {}
    cellular = observed.get("cellular") or {}
    return bool(observed.get("present")
                and (observed.get("actual") or {}).get("vowifi_bridge_active")
                and cellular.get("failed_reason") != "sim-missing"
                and _bridge_card_evidence(identity))


def _device_for_card(card_info: dict, cards: list[dict] | None = None) -> tuple[str, str]:
    """Return (device_id, device_type) for a live card-monitor entry."""
    cards = cards or hub.cards_list()
    hardware_id = str(card_info.get("hardware_id") or "")
    hardware_kind = str(card_info.get("hardware_kind") or "")
    if hardware_kind == "reader" and hardware_id:
        return hardware_id, "reader"
    if hardware_kind == "modem" and hardware_id:
        return hardware_id, "modem"
    name = str(card_info.get("name") or "")
    modem_id = device_state.vpcd_modem_hardware_id(name)
    if modem_id:
        return modem_id, "modem"
    port = str(card_info.get("reader_port") or "")
    for device_id, candidate in device_state.native_reader_devices(cards).items():
        if ((name and candidate.get("name") == name)
                or (port and candidate.get("reader_port") == port)):
            return device_id, "reader"
    return "", ""


def _hardware_imei_for_card(card_info: dict, cards: list[dict] | None = None,
                            *, migrate_legacy: bool = True) -> tuple[str, str, str]:
    """Resolve device IMEI for the hardware currently holding a SIM."""
    cards = cards or hub.cards_list()
    device_id, device_type = _device_for_card(card_info, cards)
    if device_type == "modem":
        identity = _device_identities().get(device_id) or {}
        imei = cfg.normalize_imei(identity.get("imei", ""))
        if len(imei) == 15:
            return imei, device_id, device_type
        # A modem without a USB serial uses its port path as device_id.  A different module
        # plugged into that same port therefore has the same id, so a per-line snapshot is not
        # proof of physical identity and must never be borrowed.  The bridge itself retains a
        # verified IMEI across transient refresh failures while it owns the same open device.
        return "", device_id, device_type
    if device_type == "reader":
        record = device_state.hardware().get(device_id) or {}
        imei = cfg.normalize_imei(record.get("imei", ""))
        if len(imei) == 15:
            return imei, device_id, device_type
        # One-time migration: older releases stored a reader's device identity on
        # whichever SIM line was inserted. Move it to the physical reader record.
        inst = _match_instance_by_iccid(card_info.get("iccid"))
        legacy = cfg.normalize_imei((inst or {}).get("imei", ""))
        # The per-line source marker was written only after this reader's IMEI had been
        # verified.  If the hardware document is briefly unreadable during recovery, the
        # matching marker is safer than stopping a present card forever; a marker naming a
        # different reader remains unusable so moving the SIM still adopts the new device.
        if (len(legacy) == 15
                and str((inst or {}).get("imei_source_device_id") or "") == device_id):
            return legacy, device_id, device_type
        if migrate_legacy and len(legacy) == 15 and not (inst or {}).get("imei_source_device_id"):
            device_state.set_hardware(device_id, {
                "device_type": "reader", "name": card_info.get("name") or "Smart-card reader",
                "stable_path": card_info.get("reader_port") or "", "imei": legacy})
            cfg.upsert_instance({"id": str(inst["id"]), "imei_source_device_id": device_id})
            return legacy, device_id, device_type
    return "", device_id, device_type


def _apply_current_hardware_imei(inst: dict) -> dict:
    """Snapshot the current physical device IMEI into the engine line before start."""
    iccid = str(inst.get("iccid") or "")
    cards = hub.cards_list()
    card_info = next((item for item in cards
                      if item.get("present") and str(item.get("iccid") or "") == iccid), None)
    if not card_info:
        return inst
    imei, _device_id, _device_type = _hardware_imei_for_card(card_info, cards)
    if len(imei) != 15:
        if _device_type == "reader":
            # A SIM moved from a modem to a plain reader must not keep presenting the modem's
            # identity.  Clear the stale snapshot and let swu_ike omit DEVICE_IDENTITY.
            if (cfg.normalize_imei(inst.get("imei", "")) or inst.get("imeisv")
                    or str(inst.get("imei_source_device_id") or "") != _device_id):
                return cfg.upsert_instance({
                    "id": str(inst["id"]), "imei": "", "imeisv": "",
                    "imei_source_device_id": _device_id,
                })
            return inst
        # A line snapshot is not current hardware evidence. In particular, a serial-less
        # modem id contains its USB path, which another module can later occupy. The bridge
        # already retains a verified IMEI across transient refresh failures while it owns the
        # same open device; if that proof is unavailable, stop rather than reuse stale state.
        raise HTTPException(409, {
            "code": "hardware_imei_required",
            "message": "configure a 15-digit IMEI in Device > Hardware before starting VoWiFi",
            "device_id": _device_id,
        })
    if imei == cfg.normalize_imei(inst.get("imei", "")):
        return inst
    previous_imeisv = str(inst.get("imeisv") or "")
    svn = previous_imeisv[-2:] if len(previous_imeisv) == 16 and previous_imeisv[-2:].isdigit() else _random_svn()
    return cfg.upsert_instance({"id": str(inst["id"]), "imei": imei,
                                "imei_source_device_id": _device_id,
                                "imeisv": cfg.imeisv_from_imei(imei, svn=svn)})


def _masked_identifier(value) -> str:
    text = str(value or "")
    return ("*" * max(0, len(text) - 4) + text[-4:]) if text else ""


def _vowifi_capability(desired: bool, observed: dict, running: bool,
                       line_status: dict | None) -> dict:
    transitioning = bool(observed.get("transitioning"))
    bridge = bool((observed.get("actual") or {}).get("vowifi_bridge_active"))
    error = str(observed.get("error") or "")
    if not desired:
        # A modem-wide transition/error may belong only to cellular data or flight mode.  Once
        # the VoWiFi line is stopped, neither that shared state nor the always-on SIM bridge may
        # turn an explicit operator choice back into a misleading "stopping"/"error" state.
        actual, error = ("stopping", "") if running else ("off", "")
    elif error:
        actual = "error"
    elif transitioning:
        actual = "starting"
    elif not bridge:
        actual = "starting"
    elif (line_status or {}).get("reason_code") in {"line_limit", "ports_unavailable"}:
        actual, error = "degraded", line_status["reason"]
    elif not running:
        actual, error = "degraded", "VoWiFi is enabled but no configured line is running"
    else:
        presented = device_state.vowifi_presentation(line_status)
        raw = str((line_status or {}).get("state") or (line_status or {}).get("label") or "").lower()
        if presented:
            actual, error = presented["actual"], presented["reason"]
        elif raw in {"ok", "working", "registered"}:
            actual = "on"
        elif raw in {"error", "failed", "stopped"}:
            actual = "error"
            error = str((line_status or {}).get("reason") or (line_status or {}).get("detail") or "")
        else:
            actual = "starting"
    return {"desired": desired, "actual": actual, "reason": error}


def _follow_imei_source(old_id: str, new_id: str) -> list[str]:
    """Repoint lines that name a device id the reader migration just retired.

    The field records which physical device supplied a line's IMEI, and doubles as the marker
    that the one-time legacy migration already ran for that line. It is not load-bearing — the
    IMEI is resolved from whichever device currently holds the card — so a stale value is
    harmless to the engine but reads as a device that no longer exists, and clearing it would
    be worse than leaving it: an empty marker lets the legacy migration run a second time.
    """
    followed = []
    for inst in cfg.list_instances():
        if str(inst.get("imei_source_device_id") or "") != old_id:
            continue
        cfg.upsert_instance({"id": str(inst["id"]), "imei_source_device_id": new_id})
        followed.append(str(inst["id"]))
    return followed


async def _unified_devices() -> list[dict]:
    desired_doc, observed_doc, assignments = _device_sources()
    desired_devices = desired_doc.get("devices") or {}
    observed_devices = observed_doc.get("devices") or {}
    identities = _device_identities()
    cards = hub.cards_list()
    native_readers = device_state.native_reader_devices(cards)
    # A reader that moved to a different USB port derives a new id and strands its saved
    # record, which this list would then render as a second, permanently offline copy of a
    # connected reader. Move the record first: it holds the IMEI the line presents.
    if cards:
        try:
            moved = await asyncio.to_thread(device_state.migrate_reader_records, native_readers)
            for old_id, new_id in moved:
                log.info("reader record migrated: %s -> %s (same reader on a new USB port)",
                         old_id, new_id)
                followed = await asyncio.to_thread(_follow_imei_source, old_id, new_id)
                if followed:
                    log.info("line(s) %s now name the migrated reader as their IMEI source",
                             ", ".join(followed))
        except Exception as exc:  # noqa
            log.debug("reader record migration failed: %r", exc)
    hardware_records = device_state.hardware()
    saved_reader_ids = {device_id for device_id, record in hardware_records.items()
                        if record.get("device_type") == "reader"}
    saved_modem_ids = set(hardware_records) - saved_reader_ids
    modem_ids = (set(assignments) | set(desired_devices) | set(observed_devices)
                 | set(identities) | saved_modem_ids)
    device_ids = sorted(modem_ids | set(native_readers) | saved_reader_ids)
    # A saved assignment says where a modem belongs, not that it is physically connected.
    # Presence must come from the live orchestrator observation; otherwise an unplugged modem
    # retains its desired toggles and is misleadingly rendered as "starting/stopping" forever.
    present_ids = sorted(device_id for device_id in modem_ids
                         if bool((observed_devices.get(device_id) or {}).get("present", False)))
    shared = observed_doc.get("shared") or {}

    settings = cfg.get_settings()
    capability_snapshots = await asyncio.to_thread(
        capability_operation_store.latest_all)
    egress_snapshot = egress.status()
    configured_exits = settings.get("proxy", {}).get("exits", {}) or {}
    available_countries = sorted(country for country, value in configured_exits.items()
                                 if isinstance(value, dict) and value.get("enabled", False))
    # Host routing publishes per-line state, while the container SOCKS transport publishes
    # one shared listener/state per country.  Device presentation must understand both
    # contracts: a working container exit otherwise appears as "Not connected" even while
    # the Engine is actively sending IKE through it.
    egress_state = egress.status()
    egress_lines = egress_state.get("lines") or {}
    egress_exits = egress_state.get("exits") or {}
    result = []
    for device_id in device_ids:
        native_card = native_readers.get(device_id)
        hardware_record = hardware_records.get(device_id) or {}
        is_native_reader = native_card is not None or hardware_record.get("device_type") == "reader"
        assignment = assignments.get(device_id) or {}
        observed = observed_devices.get(device_id) or {}
        identity = identities.get(device_id) or {}
        device_present = (bool(native_card is not None) if is_native_reader
                          else bool(observed.get("present", False)))
        host_cell = observed.get("cellular") or {}
        cellular_recovery = observed.get("cellular_recovery") or {}
        host_cell_current = bool(shared.get("modemmanager_active")
                                 and host_cell.get("available"))
        bridge_current = _device_bridge_identity_current(identity, observed)
        # A stopped/unavailable ModemManager retains its last SIM snapshot. That
        # cache cannot prove ongoing refresh work (especially in flight mode).
        # Keep mismatched live samples hidden, without promoting stale ones to
        # a capability transition or masking explicit recovery wait/failure states.
        identity_pending = bool(host_cell_current and bridge_current and host_cell.get("sim_iccid")
                                and host_cell["sim_iccid"] != identity["iccid"])
        if identity_pending:
            # Do not attach the old profile's number/registration to the new SIM.
            host_cell_current = False
        inst = (_match_instance_by_iccid(native_card.get("iccid"))
                if native_card and native_card.get("present") and native_card.get("iccid")
                else _instance_for_device(device_id, identity, cards, observed)
                if device_present else None)
        wanted = ({"cellular_enabled": False,
                   "vowifi_enabled": bool((inst or {}).get("enabled", bool(inst))),
                   "flight_mode": False}
                  if is_native_reader else desired_devices.get(device_id)
                  or desired_doc.get("defaults") or {
                      "cellular_enabled": False, "vowifi_enabled": True,
                      "flight_mode": True})
        cell_desired = bool(wanted.get("cellular_enabled"))
        vowifi_desired = bool(wanted.get("vowifi_enabled"))
        if inst and not is_native_reader:
            # A modem's switch is device-wide, but the line it would start can be disabled on
            # its own (a carrier without VoWiFi is provisioned that way). Showing the switch on
            # over a disabled line read as "enabled but no line is running" forever.
            vowifi_desired = vowifi_desired and bool(inst.get("enabled", True))
        flight_desired = bool(wanted.get("flight_mode"))
        line_status = _cached_line_status(inst) if inst else None
        running = bool(inst) and (line_status or {}).get("state") != "STOPPED"
        vowifi = (device_state.native_vowifi_capability(vowifi_desired, running, line_status)
                  if is_native_reader else
                  _vowifi_capability(vowifi_desired, observed, running, line_status))
        is_draft = bool(inst) and inst.get("provisioning_state") == "draft"
        if not device_present:
            vowifi.update(actual="off", available=False, reason="Device not connected")
        elif not inst:
            vowifi.update(available=False, reason="Insert a readable SIM before enabling VoWiFi")
        elif is_draft:
            vowifi.update(available=False,
                          reason="Automatic setup is waiting for SIM or hardware information")
        support_source = inst or native_card or {}
        vowifi["support"] = vowifi_support.for_instance(
            support_source if support_source.get("mcc") else {})
        if (vowifi["support"]["status"] == vowifi_support.UNSUPPORTED
                and vowifi.get("actual") == "off" and not vowifi.get("reason")):
            vowifi["reason"] = vowifi["support"]["reason"]

        actual_state = observed.get("actual") or {}
        # Published by the orchestrator when this gateway is configured VoWiFi-only
        # (hardware.modem_backend = serial): ModemManager never runs, so cellular is a
        # capability this host does not have — not a fault to keep retrying.
        serial_only = actual_state.get("cellular_supported") is False
        is_cellular_target = (not is_native_reader and not serial_only
                              and device_id in present_ids)
        cell_reason = ""
        cell_actual = "unsupported" if (is_native_reader or serial_only) else "off"
        radio_on = bool(actual_state.get("cellular_radio_enabled"))
        if is_native_reader:
            cell_reason = "A smart-card reader supports VoWiFi only"
        elif serial_only:
            cell_reason = "This gateway is configured for VoWiFi only (ModemManager disabled)"
        cellular_view = None
        if is_cellular_target:
            if host_cell_current:
                registration = str(host_cell.get("registration") or "unknown").lower()
                radio_on = bool(actual_state.get("cellular_radio_enabled",
                                                 host_cell.get("radio_enabled",
                                                               host_cell.get("powered"))))
                registered = registration in {"home", "roaming", "registered"}
                cell_state = str(host_cell.get("state") or "").lower()
                if not cell_desired and (host_cell.get("data_active") or cell_state == "disconnecting"):
                    cell_actual = "stopping"
                elif not cell_desired:
                    cell_actual = "off"
                elif flight_desired:
                    cell_actual, cell_reason = "off", "Flight mode is enabled"
                elif cell_state == "failed":
                    cell_actual = "error"
                    cell_reason = (
                        "ModemManager could not start this modem. Check the SIM."
                        if host_cell.get("failed_reason") == "sim-missing" else
                        "ModemManager could not start this modem. Reconnect it after checking its model and SIM.")
                elif radio_on and registered and host_cell.get("data_active"):
                    cell_actual = "on"
                elif radio_on and cell_state in {"enabling", "connecting"}:
                    cell_actual = "starting"
                elif radio_on:
                    cell_actual = "degraded"
                    cell_reason = (
                        "Cellular data bearer is not connected"
                        if registered else
                        f"Waiting for cellular registration ({registration})"
                    )
                else:
                    cell_actual, cell_reason = "error", "Cellular radio is not enabled"
                visited = carrier_id.visited_network(host_cell.get("operator_code"), host_cell.get("operator"))
                cellular_view = {
                    "registration": registration, "operator": visited["name"],
                    "operator_zh": visited["name_zh"],
                    "operator_reported": visited["reported_name"],
                    "operator_name_conflict": visited["name_conflict"],
                    "observed_at": float(host_cell.get("observed_at") or 0),
                    "operator_code": visited["operator_id"],
                    "access_technology": host_cell.get("access_technology") or "",
                    "packet_service": host_cell.get("packet_service") or "",
                    "signal": host_cell.get("signal"), "apn": host_cell.get("apn") or "",
                    "ip": host_cell.get("ip") or "",
                    "data_active": bool(host_cell.get("data_active")),
                    "roaming": registration == "roaming",
                    "rx_bytes": int(host_cell.get("rx_bytes") or 0),
                    "tx_bytes": int(host_cell.get("tx_bytes") or 0),
                    "profile": host_cell.get("profile") or "",
                    "interface": host_cell.get("network_interface") or "",
                }
                rejection = host_cell.get("network_reject") or {}
                if rejection:
                    cellular_view["network_reject"] = {
                        key: rejection[key] for key in (
                            "observed_at", "service_domain", "rat", "cause",
                            "cause_code", "operator_id") if key in rejection}
            elif cell_desired:
                if shared.get("error"):
                    cell_actual = "error"
                    cell_reason = str(shared.get("error"))
                else:
                    cell_actual = "starting"
        card_info = native_card or next((item for item in cards
                                         if item.get("hardware_id") == device_id
                                         and item.get("present")
                                         and (not bridge_current or item.get("iccid") == identity["iccid"])), {})
        if device_present and not inst:
            if card_info.get("iccid") and card_info.get("imsi"):
                vowifi.update(available=False, reason="Configure the inserted SIM before enabling VoWiFi")
        # Keep physical SIM state independent from the optional VoWiFi PC/SC
        # bridge.  A connected cellular modem can have a readable SIM even when
        # every virtual reader slot is empty or VoWiFi is disabled.
        live_modem_iccid = (str(host_cell.get("sim_iccid") or "")
                            if device_present and not is_native_reader
                            and host_cell_current
                            and host_cell.get("sim_present") is True else "")
        current_iccid = str(identity["iccid"]) if bridge_current else live_modem_iccid
        if current_iccid and not card_info:
            card_info = {
                "present": True, "iccid": current_iccid,
                "hardware_id": device_id, "hardware_kind": "modem",
                "mcc": (inst or {}).get("mcc", ""),
                "mnc": (inst or {}).get("mnc", ""),
                "imsi": (inst or {}).get("imsi", ""),
                "smsc": (inst or {}).get("smsc", ""),
                "mnc_len": (inst or {}).get("mnc_len"),
                "carrier_identity": (inst or {}).get("carrier_identity") or {},
            }
        carrier = _carrier_description(inst, card_info, cellular_view)
        if is_native_reader:
            if native_card:
                hardware_imei, _hardware_id, hardware_type = _hardware_imei_for_card(
                    native_card, cards)
                hardware_record = device_state.hardware().get(device_id) or hardware_record
            else:
                hardware_imei = cfg.normalize_imei(hardware_record.get("imei", ""))
                hardware_type = "reader"
        else:
            hardware_imei = cfg.normalize_imei(identity.get("imei", ""))
            hardware_type = "modem"
        masked_imei = _masked_identifier(hardware_imei)
        bridge_active = bool(actual_state.get("vowifi_bridge_active"))
        logical_channels = (None if is_native_reader else
                            device_state.logical_channel_view(identity, bridge_active))
        if is_native_reader:
            sim_present = bool(card_info.get("present"))
        elif bridge_current:
            sim_present = True
        elif host_cell_current:
            # ModemManager's current SIM object/failure reason outranks a VPCD card cache.
            # A hot removal recreates the MM object and can leave the old bridge identity
            # visible briefly; presenting that as an inserted card is materially wrong.
            sim_present = host_cell.get("sim_present") is True
        elif shared.get("modemmanager_active"):
            # During an MM object-generation change there is no current card proof. The old
            # bridge cache must not fill that gap with the SIM removed from the prior object.
            sim_present = False
        elif (actual_state.get("vowifi_backend") == "direct-serial"
              and not bridge_active):
            # A stopped/crashing direct bridge has not proven that the old VPCD card is
            # still inserted. Fail closed until a fresh bridge publishes current identity.
            sim_present = False
        else:
            sim_present = bool(card_info.get("present"))
        if not device_present:
            cell_actual, cell_reason = "off", "Device not connected"
            flight_actual, flight_available = "off", False
        elif identity_pending:
            cell_actual, cell_reason = "starting", "Refreshing cellular SIM identity after profile switch"
            flight_actual, flight_available = ("on" if flight_desired else "off"), not serial_only
        elif cellular_recovery.get("state") in {
                "pending", "waiting_device", "waiting_modemmanager", "waiting_qmi",
                "resetting_sim", "waiting_identity", "retry_wait"}:
            cell_actual = "starting"
            cell_reason = "Completing cellular SIM initialization after profile switch"
            flight_actual = "on" if flight_desired else "stopping"
            flight_available = not serial_only
        elif cellular_recovery.get("state") == "waiting_flight_mode":
            cell_reason = "Cellular SIM initialization will continue when flight mode is disabled"
            flight_actual, flight_available = "on", not serial_only
        elif cellular_recovery.get("state") == "failed":
            cell_actual = "error"
            cell_reason = "Cellular SIM initialization failed after profile switch"
            flight_actual = "on" if flight_desired else "off" if radio_on else "stopping"
            flight_available = not serial_only
        elif not is_native_reader and host_cell_current and not sim_present:
            cell_actual, cell_reason = "off", "No SIM inserted"
            flight_actual = "on" if flight_desired else "off"
            flight_available = not serial_only
        else:
            flight_actual = ("unsupported" if is_native_reader or serial_only else
                             "on" if flight_desired and not radio_on else
                             "off" if not flight_desired and radio_on else
                             "starting" if flight_desired else "stopping")
            flight_available = not is_native_reader and not serial_only
        provisioning_missing = (_draft_provisioning_missing(
            inst, card_info, hardware_imei, hardware_type)
                                if is_draft else [])
        provisioning_warnings = (_provisioning_warnings(
            inst or {}, card_info, hardware_imei, hardware_type) if inst else [])
        if is_native_reader:
            hardware_name = str(card_info.get("name") or hardware_record.get("name") or "")
            default_name = (card_info.get("default_name")
                            or _default_reader_display_name(hardware_name))
        else:
            hardware_name = str(assignment.get("name") or observed.get("name")
                                or identity.get("model") or hardware_record.get("name") or "")
            default_name = (card_info.get("default_name") or hardware_name
                            or "Cellular modem")
        display_name = str(hardware_record.get("display_name")
                           or card_info.get("display_name") or "").strip()
        route_country = egress.line_country(inst or card_info)
        line_route = (egress_snapshot.get("lines") or {}).get(
            str(inst["id"]) if inst else "", {})
        country_route = (egress_snapshot.get("exits") or {}).get(route_country, {})
        esim_recovery_status = esim_recoveries.public(
            await asyncio.to_thread(esim_recoveries.latest, device_id))
        result.append({
            "id": device_id, "device_type": "reader" if is_native_reader else "modem",
            "name": display_name or default_name,
            "display_name": display_name,
            "default_name": default_name,
            "hardware_name": hardware_name,
            "present": device_present,
            "model": identity.get("model") or observed.get("model") or "",
            "firmware": identity.get("firmware") or observed.get("firmware") or "",
            "imei": hardware_imei,
            "imei_masked": masked_imei,
            "stable_path": ((card_info.get("reader_port") or hardware_record.get("stable_path") or "")
                            if is_native_reader else
                            assignment.get("usb_path") or identity.get("usb_path")
                            or hardware_record.get("stable_path") or ""),
            "hardware_generation": str(observed.get("usb_generation")
                                       or assignment.get("usb_generation") or ""),
            "reader": card_info.get("name") or "", "instance_id": str(inst["id"]) if inst else None,
            "status": line_status,
            "logical_channels": logical_channels,
            "custom_model": (None if is_native_reader
                             else _custom_model_view(assignment, identity)),
            "sim": {"name": (((inst or {}).get("name")
                             or (cellular_view or {}).get("operator") or "SIM") if inst else ""),
                    "number": (inst or {}).get("msisdn") or "",
                    "number_country": phone_identity.number_country((inst or {}).get("msisdn") or ""),
                    "home_country": egress.country_for_mcc((inst or card_info).get("mcc")),
                    "present": sim_present,
                    "carrier": carrier},
            "cellular": cellular_view,
            "cellular_recovery": cellular_recovery,
            "esim_recovery": esim_recovery_status,
            "capability_operation": capability_snapshots.get(device_id) or {},
            "cellular_network": {
                "mode": str((inst or {}).get("cellular_network_mode") or "automatic"),
                "operator_id": str((inst or {}).get("cellular_operator_id") or ""),
                "operator_name": carrier_id.visited_network(
                    (inst or {}).get("cellular_operator_id"), (inst or {}).get("cellular_operator_name"))["name"],
                "operator_name_zh": carrier_id.visited_network(
                    (inst or {}).get("cellular_operator_id"), (inst or {}).get("cellular_operator_name"))["name_zh"],
                "access_technology": str((inst or {}).get("cellular_operator_technology") or ""),
            },
            "vowifi": {"epdg": (line_status or {}).get("detail") or "",
                       "ims": ((line_status or {}).get("presentation") or {}).get("label")
                              or (line_status or {}).get("label") or "",
                       "rekey_minutes": (inst or {}).get("rekey_minutes",
                           (cfg.get_settings().get("rekey") or {}).get("minutes", 30)),
                       "ike_rekey_minutes": (inst or {}).get("ike_rekey_minutes",
                           (cfg.get_settings().get("rekey") or {}).get("ike_minutes", 150)),
                       "accept_epdg_rekey": bool((inst or {}).get("accept_epdg_esp_rekey",
                           (cfg.get_settings().get("rekey") or {}).get("accept_epdg", False)))},
            "egress": {"node": line_route.get("node") or "",
                "mode": line_route.get("mode") or "",
                "ready": bool(line_route.get("ready")),
                # The picker lives on the settings page, so without these the device page shows
                # a node that silently disagrees with what the operator chose.
                **{key: (country_route.get(key) or "")
                   for key in ("pinned_node", "pin_mode", "selection",
                               # Why the exit moved, and whether the pinned node is still
                               # serving a cooldown — otherwise a mismatch looks arbitrary.
                               "last_change", "pinned_cooldown_seconds")},
                "country": route_country,
                "detected_country": egress.country_for_mcc((inst or card_info).get("mcc")),
                "override": egress.normalize_country((inst or {}).get("proxy_country")),
                "available_countries": available_countries},
            "provisioning": {"state": "draft" if is_draft else "ready" if inst else "detecting",
                             "missing": provisioning_missing,
                             "warnings": provisioning_warnings},
            "capabilities": {"cellular": {"desired": cell_desired, "actual": cell_actual,
                                             "reason": cell_reason},
                             "flight": {"desired": flight_desired,
                                        "actual": flight_actual,
                                        "available": flight_available,
                                        "reason": ("Device not connected" if not device_present
                                                   else "This gateway is configured for VoWiFi "
                                                        "only (ModemManager disabled)"
                                                   if serial_only else "")},
                             "vowifi": vowifi},
            "shared": shared,
        })
    return result


@app.get("/api/devices")
async def api_devices():
    # Sessions are memory-only, so a sign-in usually follows a control-plane restart — right
    # when the card monitor is still completing its first scan and smart-card readers are not
    # in the list yet. `discovering` lets the UI say so instead of reporting a confident zero.
    rescan = operations.device_rescan_status()
    discovering = (not hub.scanned or (
        rescan.get("scope") in {None, "all"}
        and rescan.get("state") in {"requested", "running"}))
    return {"devices": await _unified_devices(), "discovering": discovering,
            "shared": device_state.status().get("shared") or {}}


async def _retry_failed_esim_recoveries(device_ids: set[str] | None = None) -> None:
    tasks = (await asyncio.to_thread(esim_recoveries.latest_all) if device_ids is None
             else [await asyncio.to_thread(esim_recoveries.latest, device_id)
                   for device_id in device_ids])
    for task in tasks:
        if (task or {}).get("state") != "failed":
            continue
        await _update_esim_recovery(
            str(task.get("id") or ""), "waiting_baseband",
            phase="baseband_initialization", error_code="",
            deadline_at=time.time() + esim_recoveries.timeout)


@app.post("/api/devices/rescan")
async def api_devices_rescan():
    """Request one root-owned, all-backend hardware rediscovery."""
    if capability_lock.locked() or network_operations.busy():
        raise HTTPException(409, "wait for the current device operation before rediscovery")
    try:
        async with capability_lock:
            result = await asyncio.to_thread(operations.request_device_rescan)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "could not publish the device rediscovery request") from exc
    await _retry_failed_esim_recoveries()
    await hub.broadcast({"type": "device", "event": "rediscovery_requested"})
    return result


@app.post("/api/devices/{device_id}/rescan")
async def api_device_rescan(device_id: str):
    if capability_lock.locked() or network_operations.busy():
        raise HTTPException(409, "wait for the current device operation before rediscovery")
    device = next((item for item in await _unified_devices()
                   if str(item.get("id")) == str(device_id)), None)
    if not device:
        raise HTTPException(404, "no such known communication device")
    device_type = "reader" if device.get("device_type") == "reader" else "modem"
    try:
        async with capability_lock:
            result = await asyncio.to_thread(
                operations.request_device_rescan, str(device_id), device_type)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "could not publish the device rediscovery request") from exc
    if device_type == "modem":
        await _retry_failed_esim_recoveries({str(device_id)})
    await hub.broadcast({"type": "device", "device": str(device_id),
                         "event": "rediscovery_requested"})
    return result


@app.get("/api/devices/rescan/progress")
def api_devices_rescan_progress():
    status = dict(operations.device_rescan_status())
    operation_id = str(status.get("operation_id") or "")
    if (status.get("state") == "success" and operation_id
            and hub.device_rescan_applied != operation_id):
        # The host backends are ready, but the Control cache has not yet reconciled its first
        # authoritative PC/SC snapshot. Keep the browser waiting rather than announcing a
        # complete scan that still contains the previous reader generation.
        try:
            control_age = (max(0.0, time.time() - float(status["updated_at"]))
                           if status.get("updated_at") else 0.0)
        except (TypeError, ValueError):
            control_age = 0.0
        if control_age > DEVICE_RESCAN_CONTROL_TIMEOUT_SECONDS:
            return {**status, "state": "failed",
                    "error_code": "rescan.error.pcsc_timeout"}
        return {**status, "state": "running", "phase": "pcsc"}
    if status.get("state") == "success" and status.get("scope") == "device":
        target = str(status.get("device_id") or "")
        cards = hub.cards_list()
        if status.get("device_type") == "modem":
            present = int(status.get("modems_detected") or 0) > 0
            target_cards = [item for item in cards
                            if device_state.vpcd_modem_hardware_id(item.get("name")) == target]
        else:
            native = device_state.native_reader_devices(cards)
            present = target in native
            target_cards = [native[target]] if present else []
        if not present:
            return {**status, "state": "failed",
                    "error_code": "rescan.error.device_not_present"}
        if any(item.get("present") and item.get("identity_state") == "confirmed"
               and item.get("iccid") for item in target_cards):
            status["sim_state"] = "readable"
        elif any(item.get("present") and item.get("identity_state") == "pin_required"
                 for item in target_cards):
            status["sim_state"] = "pin_required"
        elif any(item.get("present") for item in target_cards):
            status["sim_state"] = "unreadable"
        else:
            status["sim_state"] = "not_present"
        observed = (device_state.status().get("devices") or {}).get(target) or {}
        status["registration_state"] = str(
            (observed.get("cellular") or {}).get("registration") or "unknown")
    if status.get("state") == "success" and status.get("scope") in {None, "all"}:
        status["readers_detected"] = len(
            device_state.native_reader_devices(hub.cards_list()))
    return status
# ------------------------------------------------------------ unrecognised USB modems
# The host side (orchestrator or Hardware container) lists modem-like USB devices that match
# no model and tests one on request; Control cannot see /sys and only relays.
MODEM_PROBE_TIMEOUT = 60.0
USB_CANDIDATES_MAX_AGE = 120.0


def _orchestrator_path(*parts: str) -> str:
    return os.path.join(cfg.DATA_DIR, "orchestrator", *parts)


def _usb_candidates() -> list[dict]:
    document = _read_json_file(_orchestrator_path("usb-candidates.json"))
    try:
        fresh = time.time() - float(document.get("updated_at") or 0) < USB_CANDIDATES_MAX_AGE
    except (TypeError, ValueError):
        fresh = False
    candidates = document.get("candidates") if fresh else []
    return [item for item in candidates or [] if isinstance(item, dict)]


def _modem_profile_key(profile: dict) -> tuple[str, str]:
    return (str(profile.get("vid") or "").lower(), str(profile.get("pid") or "").lower())


def _custom_model_view(assignment: dict, identity: dict) -> dict | None:
    """How the device page describes a model added through a probe, or None."""
    key = _modem_profile_key(assignment)
    profile = next((item for item in (cfg.get_settings().get("hardware") or {})
                    .get("modem_profiles") or []
                    if isinstance(item, dict) and item.get("source") == "probe"
                    and _modem_profile_key(item) == key), None)
    if not profile:
        return None
    # Saved without a SIM to test on: proven by the bridge opening its channels since.
    verified = bool(profile.get("verified")) or identity.get("channel_status") == "ready"
    return {"vid": key[0], "pid": key[1], "name": str(profile.get("name") or ""),
            "verified": verified}


def _write_modem_probe_request(candidate: dict) -> tuple[str, str]:
    request_id = f"probe-{int(time.time() * 1000)}-{random.randrange(1_000_000):06d}"
    request_dir = _orchestrator_path("modem-probe-requests")
    os.makedirs(request_dir, mode=0o700, exist_ok=True)
    path = os.path.join(request_dir, f"{request_id}.json")
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"request_id": request_id, "usb_path": candidate["usb_path"],
                   "vid": candidate["vid"], "pid": candidate["pid"],
                   "usb_generation": candidate.get("usb_generation", ""),
                   "requested_at": time.time()}, handle)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return request_id, _orchestrator_path("modem-probe-status", f"{request_id}.json")


def _save_probed_modem_profile(status: dict) -> dict:
    hardware = dict(cfg.get_settings().get("hardware") or {})
    key = (str(status["vid"]).lower(), str(status["pid"]).lower())
    profiles = [item for item in hardware.get("modem_profiles") or []
                if isinstance(item, dict) and _modem_profile_key(item) != key]
    profile = {"name": str(status.get("name") or f"USB modem {key[0]}:{key[1]}")[:80],
               "vid": key[0], "pid": key[1], "at_interface": int(status["at_interface"]),
               "source": "probe", "verified": status.get("result") == "usable"}
    hardware["modem_profiles"] = profiles + [profile]
    cfg.update_settings({"hardware": hardware})
    return profile


@app.get("/api/hardware/usb-candidates")
async def api_usb_candidates():
    return {"candidates": [
        {key: item.get(key) for key in ("usb_path", "vid", "pid", "manufacturer", "product")}
        | {"serial_ports": len(item.get("interfaces") or {}),
           "claimed_by_modemmanager": bool(item.get("mm_object"))}
        for item in _usb_candidates()]}


@app.post("/api/hardware/usb-candidates/{usb_path}/probe")
async def api_probe_usb_candidate(usb_path: str):
    """Test one unrecognised device and, if it can reach a SIM, add it as a model."""
    # Unknown devices have no bridge yet. Serialize discovery with all capability writes;
    # retain ownership until the bounded host probe has completed even if HTTP disconnects.
    async def owned():
        async with capability_lock:
            candidate = next((item for item in _usb_candidates() if item.get("usb_path") == usb_path),
                             None)
            if candidate is None:
                raise HTTPException(404, "this USB device is no longer listed")
            request_id, status_path = await asyncio.to_thread(_write_modem_probe_request, candidate)
            deadline = time.monotonic() + MODEM_PROBE_TIMEOUT
            status: dict = {}
            while time.monotonic() < deadline:
                status = _read_json_file(status_path)
                if status.get("request_id") == request_id and status.get("state") == "done":
                    break
                await asyncio.sleep(.5)
            else:
                raise HTTPException(504, "the hardware service did not finish the test in time")
            result = str(status.get("result") or "")
            saved = None
            if result in {"usable", "unverified"} and status.get("at_interface") is not None:
                saved = await asyncio.to_thread(_save_probed_modem_profile, status)
                egress.publish(settings=cfg.get_settings())
            return {"result": result, "detail": status.get("detail") or "",
                    "steps": status.get("steps") or [], "saved": saved}
    return await _esim_await_owned(owned())


@app.delete("/api/hardware/modem-profiles/{vid}/{pid}")
async def api_delete_modem_profile(vid: str, pid: str):
    """Remove a model added through a probe. Built-in models cannot be removed."""
    key = (vid.lower(), pid.lower())
    hardware = dict(cfg.get_settings().get("hardware") or {})
    profiles = [item for item in hardware.get("modem_profiles") or [] if isinstance(item, dict)]
    target = next((item for item in profiles if _modem_profile_key(item) == key), None)
    if target is None:
        raise HTTPException(404, "no such modem model")
    if target.get("source") != "probe":
        raise HTTPException(400, "built-in modem models cannot be removed")
    hardware["modem_profiles"] = [item for item in profiles if item is not target]
    cfg.update_settings({"hardware": hardware})
    egress.publish(settings=cfg.get_settings())
    return {"removed": {"vid": key[0], "pid": key[1]}}


@app.post("/api/devices/{device_id}/sim/reread")
async def api_device_sim_reread(device_id: str):
    """Read this device's SIM again; a draft completed by it is promoted and started."""
    cards = hub.cards_list()
    name = next((str(card.get("name") or "") for card in cards
                 if card.get("present") and _device_for_card(card, cards)[0] == device_id), "")
    if not name:
        raise HTTPException(404, "no SIM is present in this device")
    filled = await _reread_card(name)
    iid = str((hub.cards.get(name) or {}).get("matched") or "")
    inst = cfg.get_instance(iid) if iid else None
    is_draft = bool(inst and inst.get("provisioning_state") == "draft")
    missing = _draft_missing(inst, hub.cards.get(name) or {}, hub.cards_list()) if is_draft else []
    # Only a complete draft is handed on; one still waiting for the IMEI or a PIN reports that.
    completing = is_draft and not missing
    if completing:
        asyncio.create_task(_auto_start_hotplugged_line(iid))
    await hub.broadcast({"type": "cards", "cards": _client_cards()})
    return {"ok": True, "updated": filled, "completing": completing, "missing": missing}


@app.put("/api/devices/{device_id}/hardware")
async def api_device_hardware(device_id: str, body: dict):
    """Save an operator display name and, for native readers, optional hardware IMEI."""
    body = body or {}
    if not body or set(body) - {"name", "imei"}:
        raise HTTPException(400, "provide name and/or imei only")
    device = next((item for item in await _unified_devices() if item["id"] == device_id), None)
    if not device:
        raise HTTPException(404, "no such physical device")
    is_reader = device.get("device_type") == "reader"
    if "imei" in body and not is_reader:
        raise HTTPException(400, "a modem reports its hardware IMEI automatically")
    try:
        display_name = (_normalize_device_display_name(body["name"])
                        if "name" in body else None)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    imei = cfg.normalize_imei(device.get("imei", ""))
    patch = {
        "device_type": "reader" if is_reader else "modem",
        # Keep the raw name separate: reader-record migration uses it as hardware evidence.
        "name": (device.get("hardware_name") or
                 (device_state.hardware().get(device_id) or {}).get("name") or
                 device.get("default_name") or device.get("name") or
                 ("Smart-card reader" if is_reader else "Cellular modem")),
        "stable_path": device.get("stable_path") or "",
    }
    if display_name is not None:
        patch["display_name"] = display_name
    if "imei" in body:
        raw = str(body.get("imei") or "").strip()
        imei = cfg.normalize_imei(raw)
        if raw and len(imei) != 15:
            raise HTTPException(422, "IMEI must contain exactly 15 digits")
        patch["imei"] = imei
    record = device_state.set_hardware(device_id, patch)

    # A running line renders the device identity inside its container. Apply a hardware
    # change immediately to the SIM currently inserted in this reader. Native reader IMEI
    # remains optional; saving it does not bypass draft subscription/PIN requirements.
    iid = str(device.get("instance_id") or "")
    applied = False
    if iid and "imei" in body:
        inst = cfg.get_instance(iid) or {}
        previous_imeisv = str(inst.get("imeisv") or "")
        svn = (previous_imeisv[-2:] if len(previous_imeisv) == 16
               and previous_imeisv[-2:].isdigit() else _random_svn())
        inst = cfg.upsert_instance({"id": iid, "imei": imei,
                                    "imei_source_device_id": device_id,
                                    "imeisv": (cfg.imeisv_from_imei(imei, svn=svn)
                                                if imei else "")})
        if await asyncio.to_thread(engine.is_running, iid):
            await hub.drop_ami(iid)
            await asyncio.to_thread(_start_engine_checked, inst, cfg.get_settings(),
                                    dev_mounts=os.environ.get("MDD_DEV_MOUNTS", "") == "1")
            hub.reset_health(iid, "configuration_restart")
            applied = True
        elif inst.get("provisioning_state") != "draft":
            allowed, _reason = _line_auto_start_allowed(inst)
            if allowed:
                await asyncio.to_thread(_start_engine_checked, inst, cfg.get_settings(),
                                        dev_mounts=os.environ.get("MDD_DEV_MOUNTS", "") == "1")
                hub.reset_health(iid, "hardware_identity_completed")
                applied = True
    await hub.broadcast({"type": "hardware", "device": device_id})
    saved_display_name = str(record.get("display_name") or "")
    return {"ok": True,
            "name": saved_display_name or device.get("default_name") or device.get("name"),
            "display_name": saved_display_name,
            "imei_masked": _masked_identifier(record.get("imei")),
            "applied": applied}


def _remove_device_from_document(path: str, device_id: str, mapping_key: str) -> None:
    document = _read_json_file(path)
    mapping = document.get(mapping_key)
    if not isinstance(mapping, dict) or device_id not in mapping:
        return
    mapping.pop(device_id, None)
    document["updated_at"] = int(time.time())
    temporary = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


@app.delete("/api/devices/{device_id}")
async def api_device_delete(device_id: str):
    """Forget an offline physical device without deleting any SIM/line configuration."""
    device = next((item for item in await _unified_devices() if item["id"] == device_id), None)
    if not device:
        raise HTTPException(404, "no such physical device")
    if device.get("present"):
        raise HTTPException(409, "disconnect the physical device before forgetting it")
    device_state.remove_desired(device_id)
    device_state.remove_hardware(device_id)
    orchestrator_root = os.path.join(cfg.DATA_DIR, "orchestrator")
    _remove_device_from_document(os.path.join(orchestrator_root, "hardware-state.json"),
                                 device_id, "assignments")
    _remove_device_from_document(os.path.join(orchestrator_root, "devices-status.json"),
                                 device_id, "devices")
    for path in glob.glob(os.path.join(cfg.DATA_DIR, "modems", "*.json")):
        identity = _read_json_file(path)
        if str(identity.get("hardware_id") or "") == device_id:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
    await hub.broadcast({"type": "hardware", "device": device_id, "event": "forgotten"})
    return {"ok": True, "device_id": device_id, "lines_preserved": True}


@app.get("/api/devices/{device_id}/cellular")
async def api_device_cellular(device_id: str):
    device = next((item for item in await _unified_devices() if item["id"] == device_id), None)
    if not device:
        raise HTTPException(404, "no such physical device")
    return {"device_id": device_id, "capability": device["capabilities"]["cellular"],
            "cellular": device.get("cellular")}


def _cellular_network_target(device_id: str) -> tuple[dict, dict, str]:
    """Resolve one live modem to its current MM object and configured SIM line."""
    if operations.device_rescan_status().get("state") in {"requested", "running"}:
        raise HTTPException(409, "wait for device rediscovery before selecting a cellular network")
    observed = (device_state.status().get("devices") or {}).get(str(device_id))
    if not observed or not observed.get("present"):
        raise HTTPException(404, "no such connected cellular modem")
    cellular = observed.get("cellular") or {}
    identity = _device_identities().get(device_id) or {}
    if (_device_bridge_identity_current(identity, observed)
            and identity["iccid"] != cellular.get("sim_iccid")):
        raise HTTPException(409, {"code": "device_changed"})
    if not cellular.get("available"):
        raise HTTPException(409, "ModemManager has no usable object for this modem")
    if cellular.get("sim_present") is not True:
        raise HTTPException(409, "insert a readable SIM before selecting a cellular network")
    if bool((observed.get("desired") or {}).get("flight_mode")) \
            or bool((observed.get("actual") or {}).get("flight_mode_active")):
        raise HTTPException(409, "turn off flight mode before selecting a cellular network")
    if cellular.get("data_active"):
        raise HTTPException(409, "turn off cellular data before selecting a cellular network")
    modem_path = str(observed.get("mm_object") or cellular.get("mm_object") or "")
    if not cellular_network.MODEM_PATH_RE.fullmatch(modem_path):
        raise HTTPException(409, "the current ModemManager object is unavailable")
    inst = _match_instance_by_iccid(str(cellular.get("sim_iccid") or ""))
    if not inst:
        raise HTTPException(409, "the inserted SIM is not configured as a line")
    return observed, inst, modem_path


def _cellular_operation_key(device_id, inst, observed):
    return (str(device_id), str(inst.get("id") or ""),
            str((observed.get("cellular") or {}).get("sim_iccid") or ""))


@app.get("/api/devices/{device_id}/cellular/network-operation")
async def api_device_cellular_network_operation(device_id: str):
    observed = (device_state.status().get("devices") or {}).get(device_id) or {}
    if not observed.get("present"):
        raise HTTPException(404, "no such connected cellular modem")
    identity = _device_identities().get(device_id) or {}
    iccid = (str(identity["iccid"]) if _device_bridge_identity_current(identity, observed)
             else str((observed.get("cellular") or {}).get("sim_iccid") or ""))
    if not iccid:
        active = network_operations.active
        if active and active[0] == device_id:
            return network_operations.view(active)
        raise HTTPException(503, "cellular operation context is temporarily unavailable")
    inst = _match_instance_by_iccid(iccid) or {}
    return {**network_operations.view((str(device_id), str(inst.get("id") or ""), iccid)),
            "esim_recovery": esim_recoveries.public(
                await asyncio.to_thread(esim_recoveries.latest, device_id)),
            "saved_selection": {"mode": inst.get("cellular_network_mode") or "automatic",
                                "operator_id": inst.get("cellular_operator_id") or ""}}


def _start_cellular_operation(device_id, action, selection, worker):
    if capability_lock.locked():
        raise HTTPException(409, "A cellular network operation is already running.")
    observed, inst, _modem_path = _cellular_network_target(device_id)
    key = _cellular_operation_key(device_id, inst, observed)

    async def guarded_worker():
        fresh, line, _ = _cellular_network_target(device_id)
        if _cellular_operation_key(device_id, line, fresh) != key:
            raise HTTPException(409, {"code": "device_changed"})
        return await worker()

    try:
        return network_operations.start(key, action, selection, guarded_worker)
    except cellular_operations.OperationBusy as exc:
        raise HTTPException(409, str(exc)) from exc


async def _scan_cellular_network(device_id: str):
    """Scan only the selected modem through MM, including its managed AT command path."""
    async with capability_lock:
        _observed, _inst, modem_path = _cellular_network_target(device_id)
        key = _cellular_operation_key(device_id, _inst, _observed)
        operation = network_operations.view(key).get("operation") or {}
        loop = asyncio.get_running_loop()
        def progress(phase, networks):
            loop.call_soon_threadsafe(network_operations.progress, key, operation.get("id"),
                                     phase, _display_cellular_networks(networks) if networks is not None else None)
        try:
            networks = await asyncio.to_thread(cellular_network.scan, modem_path,
                progress=progress,
                previous={"mode": _inst.get("cellular_network_mode") or "automatic",
                          "operator_id": _inst.get("cellular_operator_id") or ""})
        except cellular_network.CellularScanError as exc:
            raise HTTPException(503, {**exc.detail, "networks": _display_cellular_networks(exc.detail["networks"])}) from exc
        except cellular_network.CellularNetworkError as exc:
            raise HTTPException(503, str(exc)) from exc
    return {"device_id": device_id, "networks": _display_cellular_networks(networks)}


def _display_cellular_networks(networks):
    return [{**item, **carrier_id.visited_network(item.get("operator_id"), item.get("name"))}
            for item in networks]


@app.post("/api/devices/{device_id}/cellular/networks/scan")
async def api_device_cellular_network_scan(device_id: str, background: bool = False):
    if background:
        return _start_cellular_operation(device_id, "scan", {}, lambda: _scan_cellular_network(device_id))
    if network_operations.busy():
        raise HTTPException(409, "A cellular network operation is already running.")
    return await _scan_cellular_network(device_id)


def _validate_cellular_selection(body):
    """Request automatic registration or one exact scanned MCC/MNC on this modem."""
    body = body or {}
    mode = str(body.get("mode") or "").lower()
    operator_id = str(body.get("operator_id") or "").strip()
    if set(body) - {"mode", "operator_id"}:
        raise HTTPException(400, "provide mode and optional operator_id only")
    if mode not in {"automatic", "manual"}:
        raise HTTPException(400, "mode must be automatic or manual")
    if mode == "manual" and not cellular_network.OPERATOR_ID_RE.fullmatch(operator_id):
        raise HTTPException(400, "manual mode requires a 5-6 digit operator MCC/MNC")
    return mode, operator_id


async def _network_reject_after(device_id: str, since: float) -> dict:
    """Wait briefly for the host snapshot carrying a same-generation rejection."""
    latest = {}
    for attempt in range(7):
        observed = (device_state.status().get("devices") or {}).get(device_id) or {}
        latest = ((observed.get("cellular") or {}).get("network_reject") or {})
        if float(latest.get("observed_at") or 0) >= float(since or 0):
            return {key: latest[key] for key in (
                "observed_at", "service_domain", "rat", "cause",
                "cause_code", "operator_id") if key in latest}
        if attempt < 6:
            await asyncio.sleep(.5)
    return {}


async def _select_cellular_network(device_id: str, body: dict):
    mode, operator_id = _validate_cellular_selection(body)
    async with capability_lock:
        _observed, inst, modem_path = _cellular_network_target(device_id)
        key = _cellular_operation_key(device_id, inst, _observed)
        operation = network_operations.view(key).get("operation") or {}
        operation_started_at = float(operation.get("started_at") or time.time())
        loop = asyncio.get_running_loop()
        def progress(phase):
            loop.call_soon_threadsafe(network_operations.progress, key, operation.get("id"), phase)
        try:
            selection = await asyncio.to_thread(
                cellular_network.register, modem_path,
                mode=mode, operator_id=operator_id, progress=progress,
                deadline=network_operations.deadline(key, operation.get("id")),
                previous={"mode": inst.get("cellular_network_mode") or "automatic",
                          "operator_id": inst.get("cellular_operator_id") or ""})
        except cellular_network.CellularRegistrationError as exc:
            rejection = await _network_reject_after(device_id, operation_started_at)
            detail = dict(exc.detail)
            if rejection:
                detail.update(code="network_rejected", network_reject=rejection)
            raise HTTPException(503, detail) from exc
        except cellular_network.CellularNetworkError as exc:
            raise HTTPException(503, str(exc)) from exc
        fresh = (device_state.status().get("devices") or {}).get(device_id) or {}
        if (not fresh.get("present") or str((fresh.get("cellular") or {}).get("sim_iccid") or "")
                != str((_observed.get("cellular") or {}).get("sim_iccid") or "")):
            raise HTTPException(409, {"code": "device_changed"})
        saved = {
            "id": str(inst["id"]),
            "cellular_network_mode": selection["mode"],
            "cellular_operator_id": selection["operator_id"],
        }
        networks = network_operations.view(_cellular_operation_key(device_id, inst, _observed))["networks"]
        chosen = next((item for item in networks if item["operator_id"] == selection["operator_id"]), None)
        if chosen:
            saved.update(cellular_operator_name=chosen["name"],
                         cellular_operator_technology=chosen["access_technology"])
        elif mode == "automatic" and "cellular_operator_name" in inst:
            saved.update(cellular_operator_name="", cellular_operator_technology="")
        await asyncio.to_thread(cfg.upsert_instance, saved)
    await hub.broadcast({"type": "cellular", "device": device_id,
                         "network_selection": selection})
    return {"ok": True, "device_id": device_id, **selection}


@app.put("/api/devices/{device_id}/cellular/network")
async def api_device_cellular_network_select(device_id: str, body: dict, background: bool = False):
    mode, operator_id = _validate_cellular_selection(body)
    if background:
        return _start_cellular_operation(device_id, "apply", {"mode": mode, "operator_id": operator_id},
                                         lambda: _select_cellular_network(device_id, body))
    cancelled = await asyncio.to_thread(
        esim_recoveries.cancel_device, device_id, "user_network_selection")
    if cancelled:
        await _publish_esim_recovery(
            await asyncio.to_thread(esim_recoveries.latest, device_id))
    if network_operations.busy():
        raise HTTPException(409, "A cellular network operation is already running.")
    return await _select_cellular_network(device_id, body)
def _device_modem_path(device_id: str) -> str:
    """The live ModemManager object of a present modem, or ""."""
    _desired, observed, _assignments = _device_sources()
    item = (observed.get("devices") or {}).get(device_id) or {}
    if not item.get("present"):
        return ""
    return str((item.get("cellular") or {}).get("mm_object") or item.get("mm_object") or "")


def _modem_operation_evidence(device_id: str) -> tuple:
    _desired, observed, _assignments = _device_sources()
    item = (observed.get("devices") or {}).get(device_id) or {}
    identity = _device_identities().get(device_id) or {}
    cellular = item.get("cellular") or {}
    path = _device_modem_path(device_id)
    generation = str(item.get("usb_generation") or "")
    iccid = str(identity.get("iccid") or cellular.get("iccid") or "")
    if not path or not generation or not iccid:
        raise HTTPException(409, "A current USB and SIM identity is required for modem operations.")
    return (path, generation, iccid)


async def _modem_capability_operation(device_id: str, operation, *args, writing=False):
    async with capability_lock, hub.esim_switch_lock(device_id):
        evidence = _modem_operation_evidence(device_id)
        if network_operations.busy():
            raise HTTPException(409, "A cellular network operation is already running.")
        names = [name for name in hub.cards if _esim_switch_identity(name)[1] == device_id]
        if any(hub.lpa_busy.get(name) for name in names):
            raise HTTPException(409, "This physical SIM is busy.")
        if writing:
            for name in names:
                await asyncio.to_thread(_esim_guard_engine, name)
        def guarded_run(*command, **kwargs):
            if _modem_operation_evidence(device_id) != evidence:
                raise HTTPException(409, "The USB or SIM generation changed.")
            return subprocess.run(*command, **kwargs)
        return await _esim_await_owned(asyncio.to_thread(operation, evidence[0], *args,
                                                        runner=guarded_run))


@app.get("/api/devices/{device_id}/ims")
async def api_device_ims(device_id: str):
    if not _device_modem_path(device_id):
        return {"supported": False, "reason": "The modem is not available."}
    return await _modem_capability_operation(device_id, modem_ims.status)


@app.get("/api/devices/{device_id}/voice-audio")
async def api_device_voice_audio(device_id: str):
    if not _device_modem_path(device_id):
        return {"status": modem_voice.UNKNOWN, "reason": "The modem is not available."}
    return await _modem_capability_operation(device_id, modem_voice.status)


@app.put("/api/devices/{device_id}/ims")
async def api_device_ims_set(device_id: str, body: dict):
    enabled = (body or {}).get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(400, "enabled must be boolean")
    result = await _modem_capability_operation(device_id, modem_ims.set_enabled, enabled, writing=True)
    if not result.get("ok"):
        raise HTTPException(409, result.get("error") or "the modem rejected the change")
    await hub.broadcast({"type": "capability", "device": device_id, "ims": enabled})
    return result


@app.post("/api/devices/{device_id}/diagnostics")
async def api_device_diagnostics(device_id: str):
    device = next((item for item in await _unified_devices() if item["id"] == device_id), None)
    if not device:
        raise HTTPException(404, "no such physical device")
    checks = [
        {"name": "hardware", "ok": bool(device.get("present")),
         "detail": "detected" if device.get("present") else "not detected"},
        {"name": "cellular", "ok": device["capabilities"]["cellular"]["actual"] in {"on", "off", "unsupported"},
         "detail": device["capabilities"]["cellular"]["actual"]},
        {"name": "vowifi", "ok": device["capabilities"]["vowifi"]["actual"] in {"on", "off"},
         "detail": device["capabilities"]["vowifi"]["actual"]},
        {"name": "country_egress", "ok": (not device["capabilities"]["vowifi"]["desired"]
                                             or bool(device.get("egress", {}).get("node"))),
         "detail": device.get("egress", {}).get("node") or "not selected"},
    ]
    return {"ok": all(item["ok"] for item in checks), "device_id": device_id,
            "checked_at": int(time.time()), "checks": checks}


async def _wait_for_device_request(device_id: str, wanted: dict, timeout: float = 120,
                                   *, requested: dict | None = None) -> dict:
    deadline = time.monotonic() + timeout
    latest = {}
    while time.monotonic() < deadline:
        latest = device_state.status()
        current = (latest.get("devices") or {}).get(device_id) or {}
        observed_wanted = current.get("desired") or {}
        if (all(observed_wanted.get(key) == value for key, value in wanted.items())
                and not current.get("transitioning")
                and not (latest.get("shared") or {}).get("transitioning")):
            # A shared MM shutdown resets the USB modem. The orchestrator can publish one
            # intermediate "not connected" sample after the desired state is applied; wait for
            # re-enumeration instead of reporting a failed toggle that actually succeeded.
            if not current.get("present", True) or current.get("error") == "device is not connected":
                await asyncio.sleep(.5)
                continue
            # A bridge being respawned is a separate SIM-access observation, not
            # proof that RF enable failed. Wait for the requested actual radio/data
            # facts, while retaining terminal bridge and shared backend failures.
            bridge_retry = (str(current.get("error") or "").startswith("The SIM bridge keeps exiting (")
                            and not (current.get("bridge_recovery") or {}).get("error_code"))
            if (current.get("error") and not bridge_retry) or (latest.get("shared") or {}).get("error"):
                raise RuntimeError(current.get("error") or latest["shared"]["error"])
            actual = current.get("actual") or {}
            cellular = current.get("cellular") or {}
            radio_target = not bool(wanted.get("flight_mode"))
            check_radio = requested is None or "flight_mode" in requested or bool(requested.get("cellular_enabled"))
            if check_radio and radio_target and cellular.get("failed_reason"):
                raise RuntimeError("The modem has not initialized its SIM; radio enable was not confirmed.")
            if check_radio and actual.get("cellular_radio_enabled") is not radio_target:
                await asyncio.sleep(.5)
                continue
            data_target = radio_target and bool(wanted.get("cellular_enabled"))
            if bool(cellular.get("data_active")) != data_target:
                await asyncio.sleep(.5)
                continue
            return latest
        await asyncio.sleep(.5)
    raise TimeoutError("device capability transition timed out")


async def _resume_instances(instance_ids: set[str], skip: set[str] | None = None) -> dict:
    failed = {}
    for iid in sorted(instance_ids - (skip or set())):
        inst = cfg.get_instance(iid)
        if not inst:
            continue
        try:
            # Use the full manual-start path so a retry clears frozen health, refreshes the
            # current reader binding, checks PIN/card identity and drops a stale AMI client.
            await api_instance_start(iid)
        except Exception as exc:
            failed[iid] = str(getattr(exc, "detail", exc))
    return failed


async def _capability_progress(operation_id: str, phase: str) -> None:
    if operation_id:
        await asyncio.to_thread(
            capability_operation_store.update, operation_id,
            state="running", phase=phase)


async def _wait_for_vowifi_bridge(device_id: str, timeout: float = 120) -> dict:
    """Wait only for this modem's SIM bridge, never unrelated RF/data work."""
    deadline = time.monotonic() + timeout
    latest = {}
    while time.monotonic() < deadline:
        latest = device_state.status()
        current = (latest.get("devices") or {}).get(device_id) or {}
        desired = current.get("desired") or {}
        actual = current.get("actual") or {}
        if desired.get("vowifi_enabled") is True \
                and actual.get("vowifi_bridge_active") is True:
            return latest
        # A transient MM refusal is precisely what triggers the bounded direct-serial
        # fallback; its explanatory error must not abort that recovery before the bridge can
        # publish ready. Only the generation-bound terminal gate is conclusive here.
        if (current.get("bridge_recovery") or {}).get("state") == "failed":
            raise RuntimeError("SIM bridge recovery reached a terminal failure")
        await asyncio.sleep(.5)
    raise TimeoutError("VoWiFi SIM bridge transition timed out")


async def _apply_device_capabilities(device_id: str, body: dict,
                                     operation_id: str = ""):
    allowed = {"cellular_enabled", "vowifi_enabled", "flight_mode"}
    if not body or not set(body).issubset(allowed):
        raise HTTPException(400, "provide cellular_enabled, vowifi_enabled and/or flight_mode only")
    if any(not isinstance(value, bool) for value in body.values()):
        raise HTTPException(400, "capability values must be boolean")

    async with capability_lock:
        unified = await _unified_devices()
        device = next((item for item in unified if item["id"] == device_id), None)
        if not device:
            raise HTTPException(404, "no such physical device")
        if device.get("device_type") == "reader":
            if "cellular_enabled" in body or "flight_mode" in body:
                raise HTTPException(400, "a smart-card reader has no cellular radio")
            iid = str(device.get("instance_id") or "")
            if not iid:
                if body.get("vowifi_enabled"):
                    raise HTTPException(409, "configure the SIM before enabling VoWiFi")
                return device
            inst = cfg.get_instance(iid)
            previous = bool((inst or {}).get("enabled", True))
            wanted = bool(body.get("vowifi_enabled", previous))
            retry = bool(wanted and not await asyncio.to_thread(engine.is_running, iid))
            if wanted == previous and not retry:
                return device
            # Persist intent before any Docker/PCSC work. A disconnected browser can then
            # recover the accepted target from config and the durable operation record.
            await _capability_progress(operation_id, "persisting")
            cfg.upsert_instance({"id": iid, "enabled": wanted})
            if wanted:
                await _capability_progress(operation_id, "starting")
                await api_instance_start(iid)
            else:
                await _capability_progress(operation_id, "stopping")
                _record_lifecycle(iid, "vowifi_disabled", "user_requested")
                await _stop_instance(iid, "device_vowifi_disabled")
            refreshed = await _unified_devices()
            return next(item for item in refreshed if item["id"] == device_id)

        desired_doc, observed_doc, assignments = _device_sources()
        known = set(assignments) | set(desired_doc.get("devices") or {}) | set(observed_doc.get("devices") or {})
        if device_id not in known:
            raise HTTPException(404, "no such physical device")
        present = sorted(key for key in known if (observed_doc.get("devices") or {}).get(
            key, {}).get("present", key in assignments))
        previous = (desired_doc.get("devices") or {}).get(device_id) or desired_doc.get("defaults") or {
            "cellular_enabled": False, "vowifi_enabled": True, "flight_mode": True}
        wanted = {**previous, **body}
        cellular_changed = wanted["cellular_enabled"] != bool(previous.get("cellular_enabled"))
        vowifi_changed = wanted["vowifi_enabled"] != bool(previous.get("vowifi_enabled"))
        flight_changed = bool(wanted.get("flight_mode")) != bool(previous.get("flight_mode"))

        identities = _device_identities()
        cards = hub.cards_list()
        target_observed = (observed_doc.get("devices") or {}).get(device_id) or {}
        target_instance = _instance_for_device(
            device_id, identities.get(device_id) or {}, cards, target_observed)
        target_iid = str(target_instance["id"]) if target_instance else ""
        # Repeating an ON request is an explicit retry when the device-level intent says ON
        # but the line is disabled or its engine has stopped. Do not discard it as a no-op.
        vowifi_retry = bool(
            body.get("vowifi_enabled") is True and target_instance
            and (not target_instance.get("enabled", True)
                 or not await asyncio.to_thread(engine.is_running, target_iid)))
        if not cellular_changed and not vowifi_changed and not flight_changed and not vowifi_retry:
            if {"flight_mode", "cellular_enabled"} & set(body):
                await _capability_progress(operation_id, "reconciling")
                await _wait_for_device_request(device_id, wanted, requested=body)
            devices = await _unified_devices()
            return next(item for item in devices if item["id"] == device_id)
        vowifi_action = vowifi_changed or vowifi_retry
        if vowifi_action and target_iid and not wanted["vowifi_enabled"]:
            _record_lifecycle(target_iid, "vowifi_disabled", "user_requested")
            hub.reset_health(target_iid, "device_vowifi_disabled")
        # Save the line intent and operation target before waiting on a graceful container
        # stop, ModemManager, USB re-enumeration or carrier registration. The operation
        # snapshot acknowledges the click immediately without tearing down a bridge underneath
        # an Engine that has not released its PC/SC session yet.
        await _capability_progress(operation_id, "persisting")
        if target_iid and vowifi_action:
            target_instance = cfg.upsert_instance({
                "id": target_iid, "enabled": bool(wanted["vowifi_enabled"])})
        # Data bearer and flight-mode changes are reconciled underneath the existing line.
        # Only a VoWiFi toggle intentionally stops/starts that line.
        affected_instances = [target_instance] if vowifi_action and target_instance else []
        running_ids = []
        if affected_instances:
            await _capability_progress(operation_id, "stopping")
        for inst in affected_instances:
            if inst and await asyncio.to_thread(engine.is_running, str(inst["id"])):
                running_ids.append(str(inst["id"]))
                await asyncio.to_thread(engine.stop, str(inst["id"]))
                await hub.drop_ami(str(inst["id"]))
                if not wanted["vowifi_enabled"]:
                    # Record the stop the way an explicit line stop does. Otherwise the last
                    # observation of the running line — NO_CARD, REGISTERING, whatever it was
                    # — stays authoritative until the next poll and the UI reports a problem
                    # with a line the operator just switched off.
                    hub.status_cache[str(inst["id"])] = _with_status_activity(
                        str(inst["id"]),
                        {"state": "STOPPED", "label": status_mod.LABELS["STOPPED"],
                         "reason_code": "stopped", "reason": "Stopped.", "detail": {}})
                    hub.status_sampled_at[str(inst["id"])] = time.monotonic()

        # The Engine has released PC/SC before the host is told to remove a modem bridge.
        # The durable operation record already acknowledged the target to refreshing pages,
        # so preserving this hardware ordering does not put HTTP latency back on the user.
        device_state.set_desired(device_id,
                                 cellular_enabled=wanted["cellular_enabled"],
                                 vowifi_enabled=wanted["vowifi_enabled"],
                                 flight_mode=bool(wanted.get("flight_mode")))
        egress.publish()
        skip_resume = {target_iid} if target_iid and not wanted["vowifi_enabled"] else set()
        try:
            if cellular_changed or flight_changed:
                await _capability_progress(operation_id, "reconciling")
                await _wait_for_device_request(device_id, wanted, requested=body)
            elif vowifi_action and wanted["vowifi_enabled"]:
                await _capability_progress(operation_id, "reconciling")
                await _wait_for_vowifi_bridge(device_id)
        except TimeoutError as exc:
            await _resume_instances(set(running_ids), skip_resume)
            raise HTTPException(504, str(exc)) from exc
        except RuntimeError as exc:
            await _resume_instances(set(running_ids), skip_resume)
            raise HTTPException(503, str(exc)) from exc

        resume_ids = set(running_ids)
        if vowifi_action and wanted["vowifi_enabled"] and target_instance:
            resume_ids.add(str(target_instance["id"]))
        if resume_ids - skip_resume:
            await _capability_progress(operation_id, "starting")
        failed = await _resume_instances(resume_ids, skip_resume)
        await hub.broadcast({"type": "capability", "device": device_id, "desired": wanted,
                             "resume_failed": failed})
        devices = await _unified_devices()
        response = next(item for item in devices if item["id"] == device_id)
        if failed:
            response["resume_failed"] = failed
        return response


def _capability_error_code(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "interrupted"
    if isinstance(exc, HTTPException):
        detail = exc.detail
        code = str(detail.get("code") or "") if isinstance(detail, dict) else ""
        if code in capability_operations.ERROR_CODES:
            return code
        if exc.status_code == 404:
            return "not_found"
        if exc.status_code == 504:
            return "transition_timeout"
        if exc.status_code == 503:
            return "device_unavailable"
        if exc.status_code == 409:
            return "device_unavailable"
    if isinstance(exc, TimeoutError):
        return "transition_timeout"
    if isinstance(exc, RuntimeError):
        return "device_unavailable"
    return "failed"


async def _run_capability_operation(operation_id: str, device_id: str, body: dict) -> None:
    operation = {}
    try:
        result = await _apply_device_capabilities(device_id, body, operation_id)
        failed = bool((result or {}).get("resume_failed"))
        operation = await asyncio.to_thread(
            capability_operation_store.update, operation_id,
            state="failed" if failed else "success",
            error_code="resume_failed" if failed else "")
    except asyncio.CancelledError:
        operation = await asyncio.to_thread(
            capability_operation_store.update, operation_id,
            state="interrupted", error_code="interrupted")
        raise
    except Exception as exc:  # closed code only; arbitrary runtime text stays server-side
        log.warning("device capability operation failed device=%s error_type=%s error_code=%s",
                    device_id, type(exc).__name__, _capability_error_code(exc))
        operation = await asyncio.to_thread(
            capability_operation_store.update, operation_id,
            state="failed", error_code=_capability_error_code(exc))
    finally:
        await hub.broadcast({"type": "capability", "device": device_id,
                             "operation": operation or {}})


@app.get("/api/devices/{device_id}/capability-operation")
def api_device_capability_operation(device_id: str):
    return {"operation": capability_operation_store.latest(str(device_id))}


@app.patch("/api/devices/{device_id}/capabilities")
async def api_device_capabilities(device_id: str, body: dict, background: bool = False):
    # Direct callers retain the synchronous contract. The WebUI opts into the durable
    # background contract so its HTTP lifetime is never the hardware-operation lifetime.
    if not background:
        return await _apply_device_capabilities(device_id, body)

    allowed = {"cellular_enabled", "vowifi_enabled", "flight_mode"}
    if not body or not set(body).issubset(allowed) \
            or any(not isinstance(value, bool) for value in body.values()):
        raise HTTPException(400, "capability values must be boolean")
    device = next((item for item in await _unified_devices()
                   if item["id"] == device_id), None)
    if not device:
        raise HTTPException(404, "no such physical device")
    if device.get("device_type") == "reader" \
            and ({"cellular_enabled", "flight_mode"} & set(body)):
        raise HTTPException(400, "a smart-card reader has no cellular radio")
    busy_detail = {"code": "busy",
                   "message": "Another device operation is running. Please wait."}
    if network_operations.busy() \
            or operations.device_rescan_status().get("state") in {"requested", "running"}:
        raise HTTPException(409, busy_detail)
    existing = capability_operation_store.latest(device_id)
    if existing.get("state") in capability_operations.ACTIVE_STATES:
        if existing.get("target") == capability_operations.CapabilityOperations._target(body):
            return {"accepted": True, "operation": existing}
        raise HTTPException(409, busy_detail)
    if capability_lock.locked():
        raise HTTPException(409, busy_detail)
    try:
        operation = capability_operation_store.begin(device_id, body)
    except capability_operations.OperationBusy as exc:
        raise HTTPException(409, busy_detail) from exc
    task = asyncio.create_task(
        _run_capability_operation(operation["operation_id"], device_id, dict(body)))
    capability_tasks.add(task)
    task.add_done_callback(capability_tasks.discard)
    return {"accepted": True, "operation": operation}


# ----------------------------- settings -----------------------------


def _client_settings(settings: dict) -> dict:
    """Settings view for authenticated browsers, with the OpenAI key kept server-side."""
    result = {key: value for key, value in settings.items() if key != "system_name"}
    result["live_translation"] = live_translation.public_config(
        settings.get("live_translation"))
    return result


@app.get("/api/settings")
def api_get_settings():
    return _client_settings(cfg.get_settings())


@app.put("/api/settings")
def api_put_settings(body: dict):
    previous_settings = cfg.get_settings()
    previous_proxy = (previous_settings.get("proxy") or {}) if "proxy" in body else None
    body = {key: (cfg.clean_notification_events(value)
                  if key in {"webhook", "telegram", "pushplus", "feishu"}
                  and isinstance(value, dict) else value)
            for key, value in body.items()}
    # Ignore the legacy field from older cached clients. Product identity is fixed.
    body.pop("system_name", None)
    # Cached clients and legacy retention settings cannot fill the device's receive buffer.
    body["cellular_sms_storage"] = "delete"
    if "max_sim_lines" in body:
        try:
            body["max_sim_lines"] = cfg.validate_sim_line_limit(body["max_sim_lines"])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if "live_translation" in body:
        try:
            body["live_translation"] = live_translation.normalize_config(
                body["live_translation"], previous_settings.get("live_translation"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if "vowifi_mtu" in body:
        mtu = body["vowifi_mtu"]
        if type(mtu) is not int or not cfg.MIN_VOWIFI_MTU <= mtu <= cfg.MAX_VOWIFI_MTU:
            raise HTTPException(400, "VoWiFi MTU must be an integer from 1280 to 1500.")
    proxy = body.get("proxy")
    if proxy is not None:
        if not isinstance(proxy, dict) or not isinstance(proxy.get("profiles", {}), dict) \
                or not isinstance(proxy.get("exits", {}), dict):
            raise HTTPException(400, "invalid proxy library")
        profiles = proxy.get("profiles") or {}
        for profile_id, profile in profiles.items():
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", str(profile_id)) \
                    or not isinstance(profile, dict):
                raise HTTPException(400, "invalid proxy profile id")
            if str(profile.get("type") or "") not in {"subscription", "node", "socks5", "existing"}:
                raise HTTPException(400, "invalid proxy profile type")
            if not str(profile.get("name") or "").strip():
                raise HTTPException(400, "proxy profile name is required")
        for country, exit_cfg in (proxy.get("exits") or {}).items():
            if not egress.normalize_country(country) or not isinstance(exit_cfg, dict):
                raise HTTPException(400, "invalid country exit")
            profile_id = str(exit_cfg.get("profile_id") or "")
            if profile_id and profile_id not in profiles:
                raise HTTPException(400, f"country exit references unknown proxy {profile_id!r}")
    if "timezone" in body:
        try:
            ZoneInfo(str(body.get("timezone") or ""))
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(400, "unknown timezone") from exc
    defaults = body.get("device_defaults")
    if defaults is not None:
        if not isinstance(defaults, dict) or any(
                key not in {"cellular_enabled", "vowifi_enabled", "flight_mode"}
                for key in defaults):
            raise HTTPException(400, "invalid new-device defaults")
        if any(not isinstance(value, bool) for value in defaults.values()):
            raise HTTPException(400, "new-device defaults must be boolean")
    if "proxy_udp_check" in body and not isinstance(body["proxy_udp_check"], bool):
        raise HTTPException(400, "proxy UDP check must be true or false")
    if "line_offline_notify_minutes" in body:
        minutes = body.get("line_offline_notify_minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, int) \
                or not line_offline.MIN_MINUTES <= minutes <= line_offline.MAX_MINUTES:
            raise HTTPException(400, f"offline notification delay must be "
                                     f"{line_offline.MIN_MINUTES}-{line_offline.MAX_MINUTES} minutes")
    for channel in ("webhook", "telegram", "pushplus"):
        try:
            notify_push.validate_message_templates(body.get(channel) or {})
        except ValueError as exc:
            raise HTTPException(400, f"invalid {channel} configuration: {exc}") from exc
    webhook = body.get("webhook") or {}
    if webhook.get("enabled"):
        try:
            sample = notify_push.build_payload(
                notify_push.EV_INCOMING_SMS,
                {"id": "preview", "name": "SIM", "iccid": "", "msisdn": ""},
                "+10000000000", "123456")
            notify_push.build_webhook_request(webhook, sample)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise HTTPException(400, f"invalid webhook configuration: {exc}")
    # Telegram is notification-only. Ignore stale clients that
    # still submit a remote command configuration.
    telegram = body.get("telegram") or {}
    telegram.pop("commands", None)
    telegram_mode = str(telegram.get("proxy_mode") or "direct").lower()
    if telegram_mode not in {"direct", "library", "country", "manual"}:
        raise HTTPException(400, "invalid Telegram proxy mode")
    effective_proxy = (body.get("proxy") if isinstance(body.get("proxy"), dict)
                       else cfg.get_settings().get("proxy")) or {}
    if telegram_mode == "library":
        telegram_profile = (effective_proxy.get("profiles") or {}).get(
            str(telegram.get("proxy_profile_id") or "")) or {}
        if not telegram_profile:
            raise HTTPException(400, "Telegram proxy references an unknown proxy library entry")
        if telegram_profile.get("type") == "subscription":
            raise HTTPException(400, "Telegram cannot select a subscription; use a country exit")
    if telegram_mode == "country" and egress.normalize_country(telegram.get("proxy_country")) \
            not in (effective_proxy.get("exits") or {}):
        raise HTTPException(400, "Telegram proxy references an unknown country exit")
    pushplus = body.get("pushplus") or {}
    if pushplus.get("enabled"):
        if not str(pushplus.get("token") or "").strip():
            raise HTTPException(400, "PushPlus token is required")
        if str(pushplus.get("template") or "html") not in {"html", "txt", "markdown", "json"}:
            raise HTTPException(400, "unsupported PushPlus template")
    feishu = body.get("feishu") or {}
    try:
        channels = notify_push.validate_feishu_channels(feishu)
    except ValueError as exc:
        raise HTTPException(400, f"invalid Feishu configuration: {exc}") from exc
    for channel in channels:
        try:
            if not channel.get("enabled"):
                continue
            sample = notify_push.build_payload(
                notify_push.EV_INCOMING_SMS,
                {"id": "preview", "name": "SIM", "iccid": "", "msisdn": ""},
                "+10000000000", "123456")
            # Validation happens before the HTTP request inside send_feishu. Use a local copy
            # of the same checks here so saving settings never sends a notification.
            notify_push.build_notification_message(sample, channel)
        except ValueError as exc:
            raise HTTPException(400, f"invalid Feishu configuration: {exc}") from exc
    # Release-based update settings are retired in the VMware edition. Ignore stale cached
    # clients instead of persisting hidden updater policy or credentials.
    body.pop("updates", None)
    hardware = body.get("hardware")
    if hardware is not None:
        if not isinstance(hardware, dict):
            raise HTTPException(400, "invalid hardware settings")
        backend = str(hardware.get("modem_backend", "auto") or "auto")
        if backend not in {"auto", "serial"}:
            raise HTTPException(400, "modem_backend must be auto or serial")
        # Settings updates replace top-level keys wholesale; a client sending only the
        # backend switch must not wipe the modem profiles beside it.
        body["hardware"] = {**cfg.get_settings().get("hardware", {}), **hardware,
                            "modem_backend": backend}
    saved = cfg.update_settings(body)
    if defaults is not None:
        device_state.set_defaults(**defaults)
    egress.publish(settings=saved)
    if previous_proxy is not None:
        # FastAPI invokes this synchronous endpoint on a worker thread. Keep the shared
        # health ledger and rebuild queue on the poller's event loop.
        if hub.event_loop is not None and hub.event_loop.is_running():
            hub.event_loop.call_soon_threadsafe(
                _queue_saved_proxy_change, previous_proxy)
        else:
            _queue_changed_country_exits(previous_proxy, saved.get("proxy") or {})
    return _client_settings(saved)


@app.get("/api/live-translation/status")
def api_live_translation_status():
    return live_translation.status(cfg.get_settings().get("live_translation"))


@app.post("/api/live-translation/session")
async def api_live_translation_session():
    settings = cfg.get_settings().get("live_translation")
    safety_identifier = hashlib.sha256(
        f"mdd-live-translation:{cfg.internal_event_token()}".encode("utf-8")
    ).hexdigest()
    try:
        result = await asyncio.to_thread(
            live_translation.create_client_secret, settings, safety_identifier)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except live_translation.LiveTranslationError as exc:
        raise HTTPException(exc.status_code, exc.code) from exc


@app.get("/api/egress/status")
def api_egress_status():
    return egress.status()


@app.post("/api/egress/refresh")
def api_egress_refresh():
    cache = os.path.join(cfg.DATA_DIR, "orchestrator", "subscription.yaml")
    try:
        os.remove(cache)
    except FileNotFoundError:
        pass
    cache_dir = os.path.join(cfg.DATA_DIR, "orchestrator", "subscriptions")
    try:
        for name in os.listdir(cache_dir):
            if name.endswith(".yaml"):
                os.remove(os.path.join(cache_dir, name))
    except FileNotFoundError:
        pass
    egress.publish()
    return {"ok": True, "requested_at": int(time.time())}


def _egress_not_ready_reason(country: str, latest: dict) -> str:
    """Say why an exit never became testable, instead of blaming the node pool.

    "no healthy UDP-capable node is ready" was returned for a disabled exit, a master
    switch left off and an orchestrator that had not published anything — three different
    problems with three different fixes, none of them the node the operator just pasted.
    """
    if latest.get("error"):
        return str(latest["error"])
    proxy = cfg.get_settings().get("proxy") or {}
    if not proxy.get("enabled"):
        return ("country proxy routing is switched off — enable it before testing an exit")
    if not ((proxy.get("exits") or {}).get(country) or {}).get("enabled"):
        return f"the {country.upper()} exit is configured but not enabled"
    document = egress.status()
    updated_at = float(document.get("updated_at") or 0)
    if not updated_at:
        return ("the host orchestrator has not published any exit status yet — check that "
                "mdd-sim-gateway-orchestrator is running")
    age = time.time() - updated_at
    if age > 60:
        return ("the host orchestrator last published exit status "
                f"{int(age)}s ago — it is not reconciling; check its service log")
    return ("the exit did not come up within 25s and reported no error — check the "
            "orchestrator log for sing-box startup failures")


async def _test_egress_country(country: str):
    country = egress.normalize_country(country)
    proxy = cfg.get_settings().get("proxy") or {}
    exits = proxy.get("exits") or {}
    if not country or country not in exits:
        raise HTTPException(404, "country exit is not configured")
    if not proxy.get("enabled"):
        raise HTTPException(503,
                            "country proxy routing is switched off — enable it before testing an exit")
    if not (exits.get(country) or {}).get("enabled", False):
        raise HTTPException(503, f"the {country.upper()} exit is configured but not enabled")
    revision = egress.country_exit_revision(proxy, country)
    egress.publish()
    try:
        token, _requested_at = await asyncio.to_thread(egress.request_test, country)
    except OSError as exc:
        raise HTTPException(503, "the temporary country exit could not be requested — "
                                 "check shared data directory permissions") from exc
    deadline = time.monotonic() + 25
    latest = {}
    try:
        while time.monotonic() < deadline:
            document = egress.status()
            latest = (document.get("exits") or {}).get(country) or {}
            # Resolving other lines' ePDGs can delay the next status publication beyond this
            # request's deadline while this country's listener is already serving traffic.
            # Match the saved assignment instead of waiting for an unrelated newer timestamp;
            # the real UDP round trip below must still prove that the listener is alive.
            matches = latest.get("config_revision") == revision
            if matches and latest.get("ready"):
                if egress.country_exit_revision(
                        cfg.get_settings().get("proxy") or {}, country) != revision:
                    raise HTTPException(409, "country exit configuration changed during UDP test; test again")
                host = str(latest.get("proxy_host") or "")
                port = int(latest.get("proxy_port") or 0)
                if host != "127.0.0.1" or not 0 < port <= 65535:
                    raise HTTPException(503, "country exit has no UDP test endpoint")
                try:
                    latency = await asyncio.to_thread(egress.test_udp_proxy, host, port)
                except egress.UdpProbeUnanswered as exc:
                    raise HTTPException(503, {"message": str(exc), "advisory": True}) from exc
                except egress.EgressError as exc:
                    raise HTTPException(503, str(exc)) from exc
                confirmed = (egress.status().get("exits") or {}).get(country) or {}
                if confirmed.get("config_revision") != revision or not confirmed.get("ready") \
                        or egress.country_exit_revision(
                            cfg.get_settings().get("proxy") or {}, country) != revision:
                    raise HTTPException(409, "country exit configuration changed during UDP test; test again")
                return {"ok": True, "country": country, "node": latest.get("node") or "",
                        "interface": latest.get("interface") or "", "latency_ms": latency}
            if matches and latest.get("error"):
                break
            await asyncio.sleep(.5)
    finally:
        await asyncio.to_thread(egress.finish_test, country, token)
    if latest.get("config_revision") != revision:
        raise HTTPException(503, "country exit configuration has not been applied yet; "
                                 "wait for the host orchestrator and test again")
    raise HTTPException(503, await asyncio.to_thread(
        _egress_not_ready_reason, country, latest))


@app.post("/api/egress/profile/{profile_id}/test")
async def api_egress_profile_test(profile_id: str, body: dict | None = None):
    saved = ((cfg.get_settings().get("proxy") or {}).get("profiles") or {}).get(profile_id)
    profile = body if isinstance(body, dict) and body else saved
    if not isinstance(profile, dict):
        raise HTTPException(404, "save this proxy before testing it")
    if profile.get("type") not in {"node", "socks5"}:
        raise HTTPException(400, "only individual nodes and SOCKS5 proxies can be tested here")
    parsed = await asyncio.to_thread(egress.describe_proxy_profile, profile)
    try:
        latency = await asyncio.to_thread(egress.test_proxy_profile, profile)
    except egress.EgressError as exc:
        # The parsed view travels with the failure: it is what tells an operator whether the
        # gateway read their link the same way their other client did. "advisory" marks the
        # weak kind — the node relayed UDP but public DNS/STUN stayed silent, which some
        # proxies cause while carrying IKE fine (issue #275). Saving the node never depends
        # on this test either way.
        raise HTTPException(503, {"message": str(exc), "parsed": parsed,
                                  "advisory": isinstance(exc, egress.UdpProbeUnanswered)}) from exc
    return {"ok": True, "profile_id": profile_id, "latency_ms": latency, "parsed": parsed}


@app.post("/api/egress/{country}/test")
async def api_egress_test(country: str):
    return await _test_egress_country(country)


def _test_push_payload(event: str = notify_push.EV_INCOMING_SMS) -> dict:
    if event not in notify_push.NOTIFICATION_EVENTS:
        raise ValueError("unknown notification test event")
    return notify_push.build_payload(
        event,
        {"id": "test", "name": "Gateway test", "iccid": "", "msisdn": ""},
        "+10000000000", "MDD Sim Gateway notification test")


def _notification_test_event(body: dict) -> str:
    return str(body.pop("_test_event", notify_push.EV_INCOMING_SMS) or
               notify_push.EV_INCOMING_SMS)


@app.post("/api/notifications/webhook/test")
async def api_webhook_test(body: dict):
    try:
        event = _notification_test_event(body)
        return await asyncio.to_thread(notify_push.send_webhook, body, _test_push_payload(event))
    except (ValueError, RuntimeError, json.JSONDecodeError) as exc:
        raise HTTPException(400 if isinstance(exc, (ValueError, json.JSONDecodeError)) else 502,
                            str(exc)) from exc


@app.post("/api/notifications/telegram/test")
async def api_telegram_test(body: dict):
    try:
        event = _notification_test_event(body)
        return await asyncio.to_thread(notify_push.send_telegram, body, _test_push_payload(event))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/notifications/pushplus/test")
async def api_pushplus_test(body: dict):
    try:
        event = _notification_test_event(body)
        return await asyncio.to_thread(notify_push.send_pushplus, body, _test_push_payload(event))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/notifications/feishu/test")
async def api_feishu_test(body: dict):
    try:
        event = _notification_test_event(body)
        return await asyncio.to_thread(notify_push.send_feishu, body, _test_push_payload(event))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/notifications/deliveries")
def api_notification_deliveries(limit: int = 100):
    return notify_push.delivery_status(limit)


@app.delete("/api/notifications/deliveries")
def api_notification_deliveries_clear():
    notify_push.clear_delivery_history()
    return {"ok": True}


@app.get("/api/system/status")
def api_system_status():
    settings = cfg.get_settings()
    # Served from the poller's sample: collecting here would shell out to vcgencmd/dmesg on
    # every page load of an already power-constrained box.
    host = hub.host_snapshot or sysinfo.collect(
        cfg.DATA_DIR, include_docker_storage=False)
    return {
        "system_name": "MDD Sim Gateway",
        "host": host,
        "host_alerts": hub.host_alerts if hub.host_snapshot else sysinfo.alerts(host),
        # Drives the unread dot on the Calls entry: a message nobody has played is the one
        # thing on this page the user has to act on rather than merely read.
        "unheard_voicemails": sum(store.unheard_voicemail_counts().values()),
        "timezone": settings.get("timezone") or "UTC",
        "version": VERSION,
        "repository_url": "https://github.com/suyi-92/mdd-sim-gateway",
        "security": {
            "https": True,
            "certificate_mode": "self-signed" if (settings.get("tls") or {}).get("self_signed") else "custom",
            "audit_enabled": bool((settings.get("security") or {}).get("audit_enabled", True)),
        },
    }


@app.post("/api/diagnostics/client-events")
async def api_client_diagnostics(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 8192:
            raise HTTPException(413, "client diagnostics too large")
    try:
        count = await asyncio.to_thread(stability.client_events, json.loads(body))
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, "invalid client diagnostics") from exc
    except OSError as exc:
        raise HTTPException(503, "client diagnostics unavailable") from exc
    return {"ok": True, "accepted": count}


@app.get("/api/system/backups")
def api_system_backups():
    try:
        return {
            "backups": operations.list_local_backups(),
            "operation": operations.backup_operation_status(),
        }
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.get("/api/system/backups/operation")
def api_system_backup_operation():
    try:
        return operations.backup_operation_status()
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/system/backups")
def api_system_backup_create():
    try:
        return operations.request_backup_operation("create")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "could not publish the backup request") from exc


@app.post("/api/system/backups/{backup_name}/restore")
def api_system_backup_restore(backup_name: str, body: dict):
    if body.get("confirm") != "RESTORE":
        raise HTTPException(400, "restore confirmation is required")
    try:
        return operations.request_backup_operation("restore", backup_name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "could not publish the restore request") from exc


@app.delete("/api/system/host-alerts")
def api_host_alerts_clear():
    """Acknowledge active host alerts until each condition genuinely clears."""
    if hub.host_alert_state is None:
        hub.host_alert_state = _load_host_alert_state()
    now = time.time()
    cleared = []
    for item in hub.host_alerts:
        code = str(item.get("code") or "")
        if not code:
            continue
        entry = hub.host_alert_state.setdefault(code, {})
        entry["acknowledged"] = True
        entry["acknowledged_at"] = now
        entry.setdefault("at", now)
        cleared.append(code)
    hub.host_alerts = []
    _save_host_alert_state(hub.host_alert_state)
    return {"ok": True, "cleared": cleared}


@app.post("/api/system/maintenance")
async def api_system_maintenance(body: dict):
    action = str(body.get("action") or "")
    if action in {"prune_build_cache", "prune_old_images"}:
        try:
            operation = (operations.prune_dangling_build_cache
                         if action == "prune_build_cache" else operations.prune_old_mdd_images)
            result = await asyncio.to_thread(operation)
        except RuntimeError as exc:
            # Keep Docker's actionable reason instead of returning a generic Internal Error.
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        # Refresh immediately so the button's follow-up status request shows the reclaimed
        # space. Keep alert acknowledgement semantics instead of resurrecting a cleared banner.
        previous = hub.host_snapshot or None
        snapshot = await asyncio.to_thread(sysinfo.collect, cfg.DATA_DIR)
        current_alerts = sysinfo.alerts(snapshot, previous)
        state = hub.host_alert_state or _load_host_alert_state()
        hub.host_snapshot = snapshot
        hub.host_alerts = _visible_host_alerts(current_alerts, state)
        return {**result, "action": action}
    if action == "clear_notification_history":
        notify_push.clear_delivery_history()
        return {"ok": True, "action": action}
    if action == "refresh_egress":
        return api_egress_refresh()
    if action == "restart_lines":
        restarted, failed = [], {}
        # A saved line may be offline because its SIM is absent or its physical device has
        # VoWiFi disabled. Snapshot only containers that were actually running when the
        # operator requested a restart; never turn a restart operation into "start all saved".
        running = []
        for inst in cfg.list_instances():
            if await asyncio.to_thread(engine.is_running, str(inst["id"])):
                running.append(inst)
        for inst in running:
            iid = str(inst["id"])
            try:
                await asyncio.to_thread(engine.stop, iid)
                await hub.drop_ami(iid)
                await asyncio.to_thread(_start_engine_checked, inst, cfg.get_settings(),
                                        dev_mounts=os.environ.get("MDD_DEV_MOUNTS", "") == "1")
                restarted.append(iid)
            except Exception as exc:
                failed[iid] = str(getattr(exc, "detail", exc))
        return {"ok": not failed, "action": action, "restarted": restarted, "failed": failed}
    # Publish one shared request contract. The Pi host orchestrator consumes it externally;
    # container mode launches its bounded Docker executor after the response has been flushed.
    scope = {"restart_control": "control", "restart_services": "services",
             "restart_host": "host"}.get(action)
    if scope:
        result = await asyncio.to_thread(operations.request_service_restart, scope)
        return {**result, "action": action}
    raise HTTPException(400, "unknown maintenance action")


@app.get("/api/system/maintenance/restart-progress")
def api_system_restart_progress():
    """Whether the orchestrator has taken the restart request; the restart itself is observed
    by the API going away and coming back."""
    return operations.service_restart_status()


def _line_diagnostics(inst: dict) -> dict:
    """One line's identity plus the last sampled verdict on it.

    ``reason_code`` is what the health policy acted on, and the retry budget says how close
    that line is to being torn down and rebuilt — the pair that distinguishes a carrier
    rejecting the attach from a tunnel that comes up fine and never registers.
    """
    iid = str(inst.get("id"))
    entry = {"id": inst.get("id"), "name": inst.get("name")}
    status = hub.status_cache.get(iid) or {}
    if not status:
        entry["note"] = "no status sampled yet for this line"
        return entry
    detail = status.get("detail") or {}
    health = (hub.health or {}).get(iid) or {}
    now = time.monotonic()
    entry.update({
        "state": status.get("state"),
        "reason_code": status.get("reason_code"),
        "reason": status.get("reason"),
        "retry": status.get("retry") or {},
        "registration": detail.get("registration"),
        "active_channels": detail.get("active_channels"),
        "frozen_code": health.get("frozen_code"),
        # Elapsed rather than absolute: these are monotonic clock readings, meaningless to a
        # reader, but their distance from now is exactly the retry-budget story.
        "failing_for_seconds": (round(now - health["fail_start"], 1)
                                if health.get("fail_start") else None),
        "ok_for_seconds": (round(now - hub.ok_since[iid], 1)
                           if iid in hub.ok_since else None),
    })
    return entry


@app.get("/api/diagnostics/support-bundle")
async def api_support_bundle():
    settings = cfg.get_settings()
    documents = {"devices": device_state.status(), "egress": egress.status(),
                 # What pcscd is actually exposing right now — the one fact every card-path
                 # report needed and the bundle never carried. Passive: monitor state only.
                 "readers": [{"name": item.get("name"), "present": item.get("present"),
                              "hardware_kind": item.get("hardware_kind")}
                             for item in hub.cards_list()],
                 # Why each line is in the state it is in. A bundle full of tunnel logs that
                 # all end at "CONNECTED" says nothing about why the line kept being rebuilt;
                 # the classified reason and the retry budget are what name the loop.
                 # Passive: the background sampler's last result, never a fresh probe.
                 "instances": [_line_diagnostics(item) for item in cfg.list_instances()]}
    content = await asyncio.to_thread(
        operations.support_bundle, documents,
        (settings.get("maintenance") or {}).get("support_bundle_log_lines", 500))
    headers = {"Content-Disposition": 'attachment; filename="vowifi-support-redacted.zip"'}
    return Response(content, media_type="application/zip", headers=headers)


# Opt-in recording is administrative; client/engine principals are denied by authz.
def _trace_line(iid):
    if not cfg.get_instance(iid):
        raise HTTPException(404, "Line not found")
    try:
        vowifi_trace.directory(iid)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/instances/{iid}/diagnostics/vowifi-trace")
async def api_vowifi_trace_status(iid: str):
    _trace_line(iid)
    return await asyncio.to_thread(vowifi_trace.status, iid)


@app.post("/api/instances/{iid}/diagnostics/vowifi-trace")
async def api_vowifi_trace_start(iid: str, body: dict):
    _trace_line(iid)
    if not await asyncio.to_thread(engine.is_running, iid):
        raise HTTPException(409, "Start VoWiFi before recording")
    try:
        return await asyncio.to_thread(vowifi_trace.start, iid, body.get("minutes", 60))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.delete("/api/instances/{iid}/diagnostics/vowifi-trace")
async def api_vowifi_trace_stop(iid: str):
    _trace_line(iid)
    return await asyncio.to_thread(vowifi_trace.stop, iid)


@app.post("/api/instances/{iid}/diagnostics/vowifi-trace/markers")
async def api_vowifi_trace_mark(iid: str, body: dict):
    _trace_line(iid)
    try:
        return await asyncio.to_thread(vowifi_trace.mark, iid, body.get("result"))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


# ----------------------------- instances -----------------------------
@app.get("/api/instances")
async def api_instances(request: Request):
    out = []
    client = gate.current(request).kind == "client"
    for inst in cfg.list_instances():
        st = _cached_line_status(inst)
        if client:
            # A client app lists lines to talk on; the line's configuration is not its business.
            out.append({"id": inst["id"], "name": inst.get("name", ""),
                        "msisdn": inst.get("msisdn", ""), "enabled": inst.get("enabled", True),
                        "status": authz.status_for(gate.current(request), st)})
            continue
        safe = {k: v for k, v in inst.items()
                if k not in ("pin", "carrier_identity", "ims_home_domain")}
        safe["has_pin"] = bool(inst.get("pin"))
        safe["proxy_country_effective"] = egress.line_country(inst)
        # What the carrier profile turns on when the line leaves a setting unset, so the form can
        # show what is actually in effect. Only the switches: a PANI identity is not for display.
        mcc, mnc = inst.get("mcc"), inst.get("mnc")
        carrier = cfg.carrier_sip_defaults(mcc, mnc, carrier_identity=_carrier_identity(inst))
        safe["epdg_carrier_default"] = carrier_profiles.epdg_override(mcc, mnc)
        safe["idr_mode_carrier_default"] = carrier_profiles.idr_mode_for(mcc, mnc) or "apn"
        safe["sip_carrier_defaults"] = {key: carrier[key] for key in
                                        (*cfg.CARRIER_SIP_FLAGS, *cfg.CARRIER_SIP_TEXT)
                                        if key in carrier}
        # Report the reader index that PHYSICALLY holds this line's SIM right now (ICCID-matched
        # against the live monitor) instead of the stored one. PC/SC indices shift when readers
        # are unplugged, so a stored index can be stale and make the SIM-config "Detect card"
        # button probe a reader that no longer exists ("No SIM card in reader N").
        live_idx = _reader_index_for_instance(inst)
        if live_idx is not None:
            safe["reader_index"] = live_idx
        # Also report the SIM's current USB port (by ICCID from the live monitor) so the UI can
        # show the stable binding and re-persist it if the SIM was moved to another reader socket.
        live_port = _reader_port_for_instance(inst)
        if live_port:
            safe["reader_port"] = live_port
        out.append({**safe, "status": st})
    return {"instances": out}


def _only_instance_name_changed(before: dict | None, after: dict,
                                live_binding: dict | None = None) -> bool:
    """Whether a saved edit changed display metadata and no engine configuration.

    A line name is resolved by the manager whenever it builds UI, notification or diagnostic
    output. It is never consumed by the running IKE/Asterisk engine, so replacing that engine
    for a rename only interrupts working calls and tunnels without applying anything useful.
    Compare the persisted documents rather than trusting a client-side flag: a request that also
    changes any operational field must continue through the normal fail-closed rebuild.

    The WebUI sends the whole form back, and two of its fields differ from the stored document
    without changing anything the engine sees. It pads the MNC to three digits ("15" -> "015"),
    and the engine pads it the same way wherever it uses it. /api/instances also replaces the
    stored reader_index/reader_port with the live binding (``live_binding``), which is the
    binding the running engine already resolves. Either one alone restarted a line on rename.
    """
    if before is None or before == after:
        return False
    ignored = cfg.RUNTIME_ONLY_INSTANCE_FIELDS | {"name"}
    live_binding = live_binding or {}

    def operational(inst: dict) -> dict:
        fields = {key: value for key, value in inst.items() if key not in ignored}
        for key in ("mcc", "mnc"):
            if fields.get(key) not in (None, ""):
                fields[key] = str(fields[key]).zfill(3)
        return fields

    before_runtime, after_runtime = operational(before), operational(after)
    for key, kind in (("reader_index", int), ("reader_port", str)):
        live = live_binding.get(key)
        if (isinstance(live, kind) and not isinstance(live, bool)
                and after_runtime.get(key) == live):
            before_runtime.pop(key, None)
            after_runtime.pop(key, None)
    return before_runtime == after_runtime


@app.post("/api/instances")
async def api_instance_upsert(body: dict):
    if "id" not in body:
        raise HTTPException(400, "id required")
    iid = str(body["id"])
    body = {key: value for key, value in body.items()
            if key not in ("carrier_identity", "ims_home_domain")}
    # Reject an explicit rename onto another line's name rather than silently suffixing it:
    # the operator asked for that exact label, and a duplicate makes the name useless as a
    # handle in the UI and audit history.
    if "name" in body and cfg.instance_name_taken(body.get("name"), exclude_iid=iid):
        raise HTTPException(409, "another line already uses that name")
    previous = cfg.get_instance(iid)
    if "msisdn" in body and str(body.get("msisdn") or "").strip() != str(
            (previous or {}).get("msisdn") or "").strip():
        # A saved operator edit is authoritative even when an older client carries
        # the previous automatic source along with its form.
        body["msisdn_source"] = "manual" if str(body.get("msisdn") or "").strip() else ""
    was_running = await asyncio.to_thread(engine.is_running, iid)
    live_binding = {}
    if previous:
        live_binding = {
            "reader_index": await asyncio.to_thread(_reader_index_for_instance, previous),
            "reader_port": await asyncio.to_thread(_reader_port_for_instance, previous)}
    try:
        inst = cfg.upsert_instance(body)
    except cfg.LineLimitError as exc:
        raise HTTPException(409, {
            "code": "line_limit", "message": str(exc)}) from exc
    name_only_change = _only_instance_name_changed(previous, inst, live_binding)
    applied = False
    # A running line holds its config in the engine container (rendered instance.json:
    # WebRTC credentials, IMEI, SMSC, User-Agent, …). Editing the config alone doesn't reach
    # the running Asterisk — so restart the container to re-render + reload the new config.
    if was_running and not name_only_change:
        try:
            hub._msisdn_tries.pop(iid, None)
            hub.reset_health(iid, "configuration_restart")
            await hub.drop_ami(iid)
            await asyncio.to_thread(_start_engine_checked, inst, cfg.get_settings(),
                                    dev_mounts=os.environ.get("MDD_DEV_MOUNTS", "") == "1")
            applied = True
            asyncio.create_task(push_status(iid))
        except engine_retirement.RetirementError:
            raise
        except Exception as e:  # noqa
            log.warning("apply-on-save restart failed for %s: %r", iid, e)
    elif name_only_change:
        # The host-side desired document carries the label for observability. Its proxy
        # fingerprint excludes line names, so publishing this metadata does not reload sing-box
        # or disturb the line either.
        egress.publish()
    safe = {k: v for k, v in inst.items() if k not in ("pin", "carrier_identity", "ims_home_domain")}
    safe["applied"] = applied      # true => config was re-applied to the running engine
    safe["number_country"] = phone_identity.number_country(inst.get("msisdn") or "")
    await hub.broadcast({"type": "instance_updated", "line": {
        key: safe.get(key, "") for key in
        ("id", "iccid", "name", "msisdn", "msisdn_source", "number_country")}})
    return safe


@app.put("/api/instances/{iid}/country")
async def api_instance_country(iid: str, body: dict):
    """Select a per-line country exit, or clear it to return to MCC auto-detection."""
    if not cfg.get_instance(iid):
        raise HTTPException(404, "no such instance")
    raw = str(body.get("country") or "").strip()
    country = egress.normalize_country(raw)
    if raw and not country:
        raise HTTPException(400, "country must be a two-letter ISO code")
    safe = await api_instance_upsert({"id": str(iid), "proxy_country": country})
    egress.publish()
    return {"ok": True, "country": country,
            "effective_country": egress.line_country(cfg.get_instance(iid) or {}),
            "applied": bool(safe.get("applied"))}


def _line_operation_task(operation):
    """Keep accepted work alive even when its original waiter disconnects."""
    task = asyncio.create_task(operation)
    _background_tasks.add(task)

    def finished(job):
        _background_tasks.discard(job)
        if not job.cancelled():
            job.exception()  # Also consume errors when the original waiter disconnected.

    task.add_done_callback(finished)
    return task


async def _complete_line_operation(operation):
    return await asyncio.shield(_line_operation_task(operation))


def _delete_line_storage(iid, delete_history, cards):
    with engine_retirement.line_lock(engine.DATA_DIR, iid):
        inst = cfg.get_instance(iid)
        if not inst:
            raise HTTPException(404, "no such instance")
        inserted = any(card.get("present") and (
            str(card.get("matched") or "") == iid
            or (inst.get("iccid") and card.get("iccid") == inst["iccid"])) for card in cards)
        replacements = [item for item in cfg.list_instances()
                        if str(item.get("id")) != iid and inst.get("iccid")
                        and str(item.get("iccid") or "") == str(inst["iccid"])]
        engine._stop_locked(iid)
        if inserted and inst.get("iccid") and not replacements:
            cfg.suppress_card_until_removal(inst["iccid"])
        engine.delete_instance_data(iid)
        deleted_messages = deleted_calls = 0
        if delete_history:
            deleted_messages = store.clear_messages(iid)
            deleted_calls = store.clear_calls(iid)
        # Keep the id reserved until its per-line files and history have been retired.
        store.clear_line_states(iid)
        store.clear_allowance_data(iid)
        cfg.delete_instance(iid)
        return inserted, replacements, deleted_messages, deleted_calls


@app.delete("/api/instances/{iid}")
async def api_instance_delete(iid: str, delete_history: bool = True, confirm_id: str = ""):
    """Delete one SIM line and its engine data; optionally retain SMS/call history."""
    if str(confirm_id) != str(iid):
        raise HTTPException(400, "confirm_id must exactly match the SIM line id")
    return await _complete_line_operation(_delete_line(str(iid), delete_history))


async def _delete_line(iid, delete_history):
    lock = hub.instance_locks.setdefault(iid, asyncio.Lock())
    async with lock:
        if not cfg.get_instance(iid):
            raise HTTPException(404, "no such instance")
        _cancel_automatic_start(iid, "line_deleted")
        pending = dict(hub.health_for(iid), frozen_code="shutdown_pending",
                       manual_stop_in_progress=True, next_retry_at=None)
        hub.health[iid] = pending
        try:
            inserted, replacements, deleted_messages, deleted_calls = await asyncio.to_thread(
                _delete_line_storage, iid, delete_history, hub.cards_list())
        except Exception:
            pending.update(manual_stop_in_progress=False, frozen_reason="Engine shutdown is incomplete.")
            hub.status_cache.pop(iid, None)
            raise
        hub.manual_stops.discard(iid)
    hub.status_cache.pop(iid, None)
    hub.status_sampled_at.pop(iid, None)
    hub.health.pop(iid, None)
    hub._msisdn_tries.pop(iid, None)
    _line_state_written.pop(iid, None)
    _line_registered_written.pop(iid, None)
    await hub.drop_ami(iid)
    _refresh_card_matches()
    if inserted and replacements:
        replacement = next((item for item in replacements if item.get("enabled", True)), None)
        if replacement:
            asyncio.create_task(_auto_start_hotplugged_line(str(replacement["id"])))
    await hub.broadcast({"type": "cards", "cards": _client_cards()})
    await hub.broadcast({"type": "line", "instance": str(iid), "event": "deleted"})
    if delete_history:
        await hub.broadcast({"type": "sms", "instance": str(iid),
                             "deleted": deleted_messages})
        await hub.broadcast({"type": "call", "instance": str(iid),
                             "deleted": deleted_calls})
    return {"ok": True, "history_deleted": bool(delete_history),
            "deleted_messages": deleted_messages, "deleted_calls": deleted_calls}


async def _start_instance(iid: str, body: dict | None = None, **options):
    lock = hub.instance_locks.setdefault(str(iid), asyncio.Lock())
    async with lock:
        return await _start_instance_locked(iid, body, **options)


async def _start_instance_locked(
    iid: str,
    body: dict | None = None,
    *,
    pin_preflight_proof: dict | None = None,
    health_reason: str = "user_requested",
    engine_reason: str = "manual",
    automatic_epoch: int | None = None,
    wrong_card_container_id: str | None = None,
):
    """Start (or restart) a line. Actively checks the SIM PIN state first: if the card
    requires a PIN and we have no valid saved one, the start is refused with a structured
    error so the UI can prompt for the PIN — we never bring up the IPsec/IMS engine against
    a locked card. The eSIM recovery path may reuse its immediately preceding full-card read,
    but only while the live card view still proves the same ICCID has PIN disabled."""
    inst = cfg.get_instance(iid)
    if not inst:
        raise HTTPException(404, "no such instance")

    start_epoch = hub.hotplug_epochs.get(iid, 0)

    def card_snapshot():
        iccid = inst.get("iccid")
        return [(c.get("name"), c.get("generation"), c.get("iccid"))
                for c in hub.cards_list() if c.get("present")
                and (c.get("iccid") == iccid if iccid else str(c.get("matched")) == iid)]

    def automatic_current():
        latest = cfg.get_instance(iid)
        return (latest and hub.hotplug_epochs.get(iid, 0) == automatic_epoch
                and _line_auto_start_allowed(latest)[0])

    if automatic_epoch is not None and not automatic_current():
        raise HTTPException(409, {"code": "recovery_cancelled"})
    repair_binding = None
    if wrong_card_container_id:
        runtime = await hub.runtime.get(iid, force=True)
        repair_binding = await asyncio.to_thread(_native_wrong_card_binding, inst)
        if (not runtime.get("running") or runtime.get("container_id") != wrong_card_container_id
                or not repair_binding):
            raise HTTPException(409, {"code": "recovery_cancelled"})
        ami = await hub.ami_for(iid, runtime)
        channels = await ami.active_channel_count() if ami else None
        if channels or (channels is None and await asyncio.to_thread(engine.tunnel_installed, iid)):
            raise HTTPException(409, {"code": "recovery_cancelled"})
    identity_snapshot = card_snapshot()

    # eSIM-profile-switch guard: never start a line whose reader now holds a different
    # identity — EAP-AKA with mismatched IMSI/keys is guaranteed to be rejected by the
    # carrier (and can burn PIN tries on the wrong profile).
    inst = await asyncio.to_thread(_refresh_instance_reader_binding, inst)
    mism = _card_identity_mismatch(inst)
    if mism:
        _raise_card_mismatch(inst, mism)

    supplied = (body or {}).get("pin")
    candidate = inst
    if supplied:
        if sim._pin_body(supplied) is None:
            raise _pin_preflight_http({"code": "pin_invalid"})
        candidate = {**inst, "pin": supplied}
    pf = (await _preflight_pin(candidate, pin_proof=pin_preflight_proof)
          if pin_preflight_proof is not None and not supplied
          else await _preflight_pin(candidate))
    if not pf["ok"]:
        if pf.get("clear") and not supplied:
            cfg.clear_pin(str(iid))
        _raise_preflight_block(str(iid), pf)
    if supplied:
        inst = cfg.upsert_instance({"id": str(iid), "pin": supplied})

    if automatic_epoch is not None:
        if not automatic_current() or identity_snapshot != card_snapshot():
            raise HTTPException(409, {"code": "recovery_cancelled"})
        inst = cfg.get_instance(iid)

    settings = cfg.get_settings()
    dev = os.environ.get("MDD_DEV_MOUNTS", "") == "1"
    # Bind the line to the reader that CURRENTLY holds its SIM, keyed on the STABLE physical USB
    # port. Two identical readers (no serial) get their pcscd enumeration order — and thus their
    # indices — flipped at boot/pcscd-restart with the cables untouched; a stored index then points
    # at the wrong (or empty) reader, and the engine authenticates against no card -> DEFAULT
    # RES/CK/IK -> carrier rejects EAP-AKA. So:
    #   1. (Re)learn the SIM's current USB port (by ICCID from the live monitor) and persist it —
    #      this refreshes the binding if the SIM was physically moved to another socket.
    #   2. Resolve the live PC/SC index from that port (falls back to ICCID) and persist it too.
    # The engine also self-resolves the port->index in-container, so its self-heal restarts stay
    # correct without the control plane.
    updates: dict = {}
    live_port = await asyncio.to_thread(_reader_port_for_instance, inst)
    if live_port and live_port != inst.get("reader_port"):
        log.info("instance %s: reader port %s -> %s (live ICCID match)",
                 iid, inst.get("reader_port"), live_port)
        updates["reader_port"] = live_port
        inst = {**inst, "reader_port": live_port}
    live_idx = await asyncio.to_thread(_reader_index_for_instance, inst)
    if live_idx is not None and live_idx != inst.get("reader_index"):
        log.info("instance %s: reader index %s -> %s (port/ICCID resolve)",
                 iid, inst.get("reader_index"), live_idx)
        updates["reader_index"] = live_idx
    if updates:
        inst = cfg.upsert_instance({"id": str(iid), **updates})
    hub._msisdn_tries.pop(str(iid), None)
    hub.reset_health(iid, health_reason)
    await hub.drop_ami(iid)      # engine.start recreates the container (maybe new IP) -> stale client
    if wrong_card_container_id:
        runtime = await hub.runtime.get(iid, force=True)
        if (not runtime.get("running") or runtime.get("container_id") != wrong_card_container_id
                or repair_binding != await asyncio.to_thread(_native_wrong_card_binding, inst)):
            raise HTTPException(409, {"code": "recovery_cancelled"})
    current_snapshot = card_snapshot()
    if automatic_epoch is not None:
        if not automatic_current() or identity_snapshot != current_snapshot:
            raise HTTPException(409, {"code": "recovery_cancelled"})
    elif (start_epoch != hub.hotplug_epochs.get(iid, 0)
          or (inst.get("iccid") and not current_snapshot)
          or (identity_snapshot and identity_snapshot != current_snapshot)):
        _raise_preflight_block(iid, {"code": "no_card"})
    cid = await asyncio.to_thread(
        _start_engine_checked, inst, settings, dev_mounts=dev, reason=engine_reason)
    asyncio.create_task(push_status(str(iid)))
    return {"ok": True, "container": cid}


@app.post("/api/instances/{iid}/start")
async def api_instance_start(iid: str, body: dict | None = None):
    """Public line start always performs the active SIM/PIN preflight."""
    hub.manual_stops.discard(str(iid))
    return await _start_instance(iid, body)


@app.post("/api/instances/{iid}/reprovision")
async def api_reprovision(iid: str, body: dict | None = None):
    """Manual re-provision: reset retry state and re-establish the line using the stored
    config (re-reads the SIM, no PIN re-entry). Optional body overrides fields (e.g. sip
    user_agent) before restart. Runs the same PIN preflight as start."""
    iid = str(iid)
    start_epoch = hub.hotplug_epochs.get(iid, 0)
    async with hub.instance_locks.setdefault(iid, asyncio.Lock()):
        inst = cfg.get_instance(iid)
        if not inst:
            raise HTTPException(404, "no such instance")
        if body:
            inst = cfg.upsert_instance({**body, "id": iid})
        inst = await asyncio.to_thread(_refresh_instance_reader_binding, inst)
        mism = _card_identity_mismatch(inst)
        if mism:
            _raise_card_mismatch(inst, mism)
        pf = await _preflight_pin(inst)
        if not pf["ok"]:
            if pf.get("clear"):
                cfg.clear_pin(iid)
            _raise_preflight_block(iid, pf)
        cid = await _start_provisioned_engine_locked(inst, start_epoch)
    asyncio.create_task(push_status(iid))
    return {"ok": True, "container": cid}


@app.post("/api/instances/{iid}/pin/clear")
async def api_clear_pin(iid: str):
    """Delete the saved SIM PIN for a line. If it's running, stop it — the next start must
    re-run the PIN flow (the whole point of forgetting the PIN)."""
    inst = cfg.get_instance(iid)
    if not inst:
        raise HTTPException(404, "no such instance")
    return await _stop_instance(str(iid), "pin_cleared", clear_pin=True)


def _stop_and_clear_pin(iid):
    with engine_retirement.line_lock(engine.DATA_DIR, iid):
        if not cfg.get_instance(iid):
            raise HTTPException(404, "no such instance")
        engine._stop_locked(iid)
        return cfg.clear_pin(iid)


@app.post("/api/instances/{iid}/stop")
async def api_instance_stop(iid: str):
    return await _stop_instance(iid, "user_requested")


async def _stop_instance(iid: str, cancel_reason: str, clear_pin=False) -> dict:
    iid = str(iid)
    if hub.health_for(iid).get("manual_stop_in_progress"):
        raise engine_retirement.RetirementError("A stop is already in progress for this line.")
    _cancel_automatic_start(iid, cancel_reason)
    return await _complete_line_operation(_finish_stop(iid, cancel_reason, clear_pin))


def _cancel_automatic_start(iid, cancel_reason):
    if cancel_reason in {"user_requested", "line_deleted"}:
        hub.manual_stops.add(iid)
        hub.egress_updates.pop(iid, None)
    hub.hotplug_epochs[iid] = hub.hotplug_epochs.get(iid, 0) + 1
    hub.hotplug_pending.pop(iid, None)


async def _finish_stop(iid, cancel_reason, clear_pin):
    lock = hub.instance_locks.setdefault(iid, asyncio.Lock())
    async with lock:
        return await _stop_instance_locked(iid, cancel_reason, clear_pin)


async def _stop_instance_locked(iid, cancel_reason, clear_pin=False):
    # Supersede scheduled recovery before Docker I/O. Preserve the operator's
    # stop intent if a partial drain leaves the line running but unhealthy.
    previous = hub.health_for(iid)
    pending = dict(previous, frozen_code="shutdown_pending", frozen_reason="Stopping the engine.",
                   manual_stop_in_progress=True, auto_retrying=False, next_retry_at=None)
    hub.health[iid] = pending
    result = {"ok": True}
    try:
        if clear_pin:
            result["had_pin"] = await asyncio.to_thread(_stop_and_clear_pin, iid)
        else:
            await asyncio.to_thread(engine.stop, iid)
    except engine_retirement.RetirementError:
        if hub.health.get(iid) is pending:
            pending["manual_stop_in_progress"] = False
            pending["frozen_reason"] = "Engine shutdown is incomplete."
            hub.status_cache.pop(iid, None)
            _record_lifecycle(iid, "recovery_blocked", "shutdown_pending")
        raise
    except Exception:
        if hub.health.get(iid) is pending:
            hub.health[iid] = previous
        raise
    if hub.health.get(iid) is not pending:
        return result
    hub.health[iid] = previous
    hub.reset_health(iid, cancel_reason)
    # Tear down the AMI client too — otherwise its Manager keeps auto-reconnecting to the
    # now-removed container (and floods a container that later reuses the docker IP).
    hub.status_cache[str(iid)] = _with_status_activity(str(iid), {
        "state": "STOPPED", "label": status_mod.LABELS["STOPPED"],
        "reason_code": "stopped", "reason": "Stopped.", "detail": {}})
    hub.status_sampled_at[str(iid)] = time.monotonic()
    await hub.drop_ami(iid)
    if clear_pin:
        asyncio.create_task(push_status(iid))
    return result


@app.get("/api/instances/{iid}/status")
async def api_instance_status(iid: str, request: Request):
    inst = cfg.get_instance(iid)
    if not inst:
        raise HTTPException(404, "no such instance")
    return authz.status_for(gate.current(request), _cached_line_status(inst))


@app.post("/api/instances/{iid}/proxy-health/check")
async def api_proxy_health_check(iid: str):
    inst = cfg.get_instance(str(iid))
    if not inst:
        raise HTTPException(404, "no such instance")
    if not inst.get("enabled", True) or _cached_line_status(inst).get("state") == "STOPPED":
        raise HTTPException(409, "The VoWiFi line is stopped")
    if not proxy_health.enabled(cfg.get_settings()):
        raise HTTPException(409, "The proxy UDP check is turned off in Settings")
    context = _proxy_context(iid)
    if context is None:
        raise HTTPException(409, "This line does not use a proxy")
    result = await hub.proxy_health.refresh(context, lambda: _proxy_context(iid), force=True)
    if isinstance(result, dict) and result.get("state") == "passed":
        _remember_exit_probe_passed(context)
    hub.status_wakeup.set()
    return {"proxy_health": hub.proxy_health.snapshot(_proxy_context(iid))}


def _availability_window(now: int, recorded_since: int | None,
                         span_seconds: int | None = None) -> int:
    """How far back the chart reaches: as far as history goes, bounded on both sides."""
    if span_seconds is not None:
        if (isinstance(span_seconds, bool) or not isinstance(span_seconds, int)
                or not 900 <= span_seconds <= LINE_HISTORY_MAX_SECONDS):
            raise HTTPException(400, "history range must be between 15 minutes and 30 days")
        return span_seconds
    span = (LINE_HISTORY_MIN_SECONDS if recorded_since is None
            else max(LINE_HISTORY_MIN_SECONDS, now - int(recorded_since)))
    return min(span, LINE_HISTORY_AUTO_MAX_SECONDS)


@app.get("/api/instances/{iid}/availability")
async def api_instance_availability(iid: str, span_seconds: int | None = None):
    """VoWiFi connectivity history for one line, as a gap-aware up/down timeline."""
    inst = cfg.get_instance(str(iid))
    if not inst:
        raise HTTPException(404, "no such instance")
    now = int(time.time())
    recorded_since = await asyncio.to_thread(store.line_state_recorded_since, str(iid))
    span = _availability_window(now, recorded_since, span_seconds)
    start = now - span
    segments = await asyncio.to_thread(store.line_state_timeline, str(iid), start, now)
    return {"instance": str(iid), "start": start, "end": now, "span_seconds": span,
            "max_span_seconds": LINE_HISTORY_MAX_SECONDS,
            "recorded_since": int(recorded_since) if recorded_since is not None else None,
            "segments": segments, "summary": store.line_state_summary(segments)}


@app.get("/api/instances/{iid}/logs")
def api_instance_logs(iid: str, tail: int = 200):
    return {"engine": engine.logs(iid, tail),
            "charon": _read_run_text(iid, "charon.log", 200),
            # Survives container rebuilds, unlike the two above.
            "diagnostics": _read_log_text(iid, "diagnostics.jsonl", 50)}


def _read_run_text(iid, name, tail):
    return _read_instance_text(iid, "run", name, tail)


def _read_log_text(iid, name, tail):
    return _read_instance_text(iid, "logs", name, tail)


def _read_instance_text(iid, folder, name, tail):
    path = os.path.join(cfg.DATA_DIR, "instances", str(iid), folder, name)
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-tail:])
    except Exception:
        return ""


@app.post("/api/instances/{iid}/register")
async def api_instance_register(iid: str):
    return {"output": engine.exec_cli(iid, "pjsip send register volte_ims")}


# ----------------------------- address book -----------------------------
# What one screen of conversations can ask about at once. A larger request is a mistake, or an
# attempt to read the whole book out through the resolver.
CONTACT_RESOLVE_LIMIT = 500
# A 5000-contact vCard export with notes is well under this; it is a ceiling on one request,
# not a target.
CONTACT_IMPORT_LIMIT = 4 * 1024 * 1024
# The fields that travel beside the file. This is all starlette's max_part_size bounds -- a
# file part is streamed to a spooled temporary file with no limit of its own -- so the file
# itself is held to the declared body length instead, which is known before anything is read.
CONTACT_FIELD_LIMIT = 64 * 1024


def _owner(request: Request) -> int:
    """Whose address book this request is about.

    An address book belongs to whoever keeps it, not to the gateway, so the rows carry an
    owner and every query names one instead of assuming it. This gateway has a single
    administrator, so that is the answer for every request that gets this far -- the
    administrator's browser, or a client app signed in with the administrator's credentials.
    """
    if gate.current(request).kind not in ("admin", "client"):
        raise HTTPException(401, "authentication required")
    return store.ADMIN_OWNER


def _line_country(inst: dict) -> str:
    """The country a number arriving on this line is written for.

    The SIM's own country first: a VoWiFi line reaches its home network wherever the gateway's
    traffic leaves the internet, and the home network writes a caller's number, and reads a
    dialled one, by its own numbering plan. The operator's country-exit choice
    (egress.line_country) answers only while the SIM has not said where it is from.
    """
    return egress.country_for_mcc(inst.get("mcc")) or egress.line_country(inst)


def _contact_regions() -> tuple[str, ...]:
    """The countries the gateway has lines in: those a number typed nationally is keyed for."""
    return contacts.as_regions(_line_country(inst) for inst in cfg.list_instances())


# The countries the stored per-country keys were last built for; None until the first
# address-book request of this process has checked them.
_contact_keys_for: tuple[str, ...] | None = None


def _contact_regions_current() -> tuple[str, ...]:
    """_contact_regions(), with the stored keys brought up to date for them first.

    The answer changes as lines are added and as a SIM reports where it is, and a number typed
    in national form was keyed for whatever the answer was then (store.contacts_rekey). It is
    checked on every address-book request rather than on each configuration change: that costs
    one comparison, and nothing outside the address book needs to know it exists.
    """
    global _contact_keys_for
    regions = _contact_regions()
    if regions != _contact_keys_for:
        store.contacts_rekey(regions)
        _contact_keys_for = regions
    return regions


class _ContactUploadTooLarge(Exception):
    pass


def _contact_upload(request: Request) -> Request:
    """The request with its body held to one import's worth of bytes as it is read.

    A declared Content-Length is only an early refusal: a chunked or HTTP/2 upload through a
    reverse proxy may carry none, and nothing obliges the body to match it. So the bytes are
    counted as they come off the connection, and reading stops at the first chunk past the
    limit; starlette closes any temporary file it had begun.
    """
    limit = CONTACT_IMPORT_LIMIT + CONTACT_FIELD_LIMIT
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
        except ValueError:
            raise HTTPException(400, "unreadable Content-Length") from None
        if length > limit:
            raise _ContactUploadTooLarge
    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > limit:
                raise _ContactUploadTooLarge
        return message

    return Request(request.scope, receive)


def _line_region(iid: str, regions: tuple[str, ...]) -> str:
    """The country a number arriving on this line is national to, or "" when unknown.

    Without a line there is still an answer when the gateway is in one country only.
    """
    if iid:
        return _line_country(cfg.get_instance(str(iid)) or {})
    return regions[0] if len(regions) == 1 else ""


@app.get("/api/contacts")
async def api_contacts(request: Request, query: str = "", limit: int = 1000):
    owner = _owner(request)
    regions = await asyncio.to_thread(_contact_regions_current)
    items = await asyncio.to_thread(store.contacts_list, owner, query,
                                    max(1, min(int(limit), 2000)), regions)
    return {"contacts": items, "total": await asyncio.to_thread(store.contacts_count, owner)}


@app.post("/api/contacts")
async def api_contact_create(body: dict, request: Request):
    try:
        owner = _owner(request)
        regions = await asyncio.to_thread(_contact_regions_current)
        return {"contact": await asyncio.to_thread(store.contact_create, owner, body, regions)}
    except contacts.ContactError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/contacts/{contact_id}")
async def api_contact_update(contact_id: int, body: dict, request: Request):
    try:
        owner = _owner(request)
        regions = await asyncio.to_thread(_contact_regions_current)
        updated = await asyncio.to_thread(store.contact_update, owner, int(contact_id), body,
                                          regions)
    except contacts.ContactError as exc:
        raise HTTPException(400, str(exc)) from exc
    if updated is None:
        raise HTTPException(404, "no such contact")
    return {"contact": updated}


@app.delete("/api/contacts/{contact_id}")
async def api_contact_delete(contact_id: int, request: Request):
    if not await asyncio.to_thread(store.contact_delete, _owner(request), int(contact_id)):
        raise HTTPException(404, "no such contact")
    return {"ok": True}


@app.post("/api/contacts/resolve")
async def api_contacts_resolve(body: dict, request: Request):
    """Name the numbers on one screen at once, so a conversation list is one extra request.

    `line` says which line they arrived on, because a number written in national form is
    national to that line's country and to no other. Without it the gateway's country stands in
    when it has lines in only one; otherwise only an international spelling can be recognised.
    """
    owner = _owner(request)
    numbers = [str(n) for n in (body.get("numbers") or [])][:CONTACT_RESOLVE_LIMIT]
    regions = await asyncio.to_thread(_contact_regions_current)   # keys current first
    region = await asyncio.to_thread(_line_region, str(body.get("line") or ""), regions)
    return {"contacts": await asyncio.to_thread(store.contacts_resolve, owner, numbers, region)}


def _contact_file(raw: bytes, filename: str) -> tuple[list[dict], list[str]]:
    # Phone exports are UTF-8 or a local code page; a byte that fits neither is replaced rather
    # than failing the whole import, so one bad character cannot cost three hundred contacts.
    return contacts.parse(raw.decode("utf-8", errors="replace"), filename)


@app.post("/api/contacts/import")
async def api_contacts_import(request: Request):
    """Import a vCard or CSV export (multipart field "file", or a JSON body with "text")."""
    owner = _owner(request)
    too_large = HTTPException(413, f"the file is larger than {CONTACT_IMPORT_LIMIT // 1024} KB")
    filename, raw = "", b""
    try:
        counted = _contact_upload(request)
        if "multipart/form-data" in (request.headers.get("content-type") or ""):
            try:
                form = await counted.form(max_files=1, max_fields=8,
                                          max_part_size=CONTACT_FIELD_LIMIT)
            except _ContactUploadTooLarge:
                raise
            except Exception as exc:  # noqa
                raise HTTPException(422, f"unreadable upload: {exc}") from None
            try:
                upload = form.get("file")
                if not hasattr(upload, "read"):
                    raise HTTPException(422, "no file")
                filename = upload.filename or ""
                raw = await upload.read(CONTACT_IMPORT_LIMIT + 1)
            finally:
                # A form parsed here rather than by FastAPI is not closed for us.
                await form.close()
        else:
            try:
                body = await counted.json()
            except ValueError:
                raise HTTPException(400, "the body is not JSON") from None
            if not isinstance(body, dict):
                raise HTTPException(400, "the body must be a JSON object")
            filename = str(body.get("filename") or "")
            raw = str(body.get("text") or "").encode("utf-8")
    except _ContactUploadTooLarge:
        raise too_large from None
    if len(raw) > CONTACT_IMPORT_LIMIT:
        raise too_large
    try:
        # Reading a file of this size takes long enough that it must not hold up the event loop,
        # which carries every call and message on the gateway.
        parsed, problems = await asyncio.to_thread(_contact_file, raw, filename)
        regions = await asyncio.to_thread(_contact_regions_current)
        result = await asyncio.to_thread(store.contacts_import, owner, parsed, regions)
    except contacts.ContactError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**result, "read": len(parsed), "problems": problems[:50]}


@app.get("/api/contacts/export")
async def api_contacts_export(request: Request, format: str = "vcf"):
    owner = _owner(request)
    items = await asyncio.to_thread(store.contacts_list, owner, "",
                                    contacts.MAX_CONTACTS_PER_OWNER)
    if str(format).lower() in ("csv", "text/csv"):
        body, media, name = contacts.to_csv(items), "text/csv; charset=utf-8", "contacts.csv"
    else:
        body, media, name = contacts.to_vcard(items), "text/vcard; charset=utf-8", "contacts.vcf"
    return Response(content=body.encode("utf-8"), media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ----------------------------- SMS -----------------------------
@app.get("/api/instances/{iid}/messages/threads")
def api_threads(iid: str):
    return {"threads": store.list_threads(iid)}


# Declared before /messages/{peer}: a path parameter would otherwise swallow "unread" and
# answer with the conversation with somebody called that.
@app.get("/api/instances/{iid}/messages/unread")
async def api_messages_unread(iid: str, request: Request):
    """Which conversations on this line have not been read, and how many messages each."""
    owner = _owner(request)
    counts = await asyncio.to_thread(store.unread_counts, owner, str(iid))
    return {"unread": counts, "total": sum(counts.values())}


@app.post("/api/instances/{iid}/messages/read")
async def api_messages_read(iid: str, body: dict, request: Request):
    """Mark one conversation read, or the whole line.

    A client's first run marks the line read: an upgrade must not present years of history as
    unread. Afterwards it marks each conversation as the person opens it.
    """
    owner = _owner(request)
    message_id = body.get("message_id")
    if message_id is not None:
        try:
            message_id = int(message_id)
        except (TypeError, ValueError):
            raise HTTPException(400, "message_id must be a message id") from None
    if body.get("all"):
        position = await asyncio.to_thread(store.mark_line_read, owner, str(iid), message_id)
        return {"ok": True, "line": str(iid), "last_read_id": position}
    peer = str(body.get("peer") or "").strip()
    if not peer:
        raise HTTPException(400, "provide peer or all")
    position = await asyncio.to_thread(store.mark_thread_read, owner, str(iid), peer,
                                       message_id)
    return {"ok": True, "peer": peer, "last_read_id": position}


@app.get("/api/messages/unread")
async def api_messages_unread_total(request: Request):
    """One number for a badge, across every line."""
    owner = _owner(request)
    lines = [str(inst.get("id")) for inst in cfg.list_instances()]
    return {"total": await asyncio.to_thread(store.unread_total, owner, lines), "lines": lines}


@app.get("/api/instances/{iid}/messages/binary")
def api_binary_sms(iid: str, limit: int = 200):
    """Non-text payloads received on this line: binary/SIM-addressed SMS that are kept out of
    the conversations. Read-only and deliberately raw — identifying what an encrypted payload
    belongs to needs the PDU as it arrived, not a decode of it.

    Each row carries `tags` saying WHY it was filed. The UI needs that for more than curiosity:
    the classification can be wrong (a carrier mislabelling a real text's TP-DCS would hide it
    for good), so the reason has to be inspectable rather than implicit."""
    rows = store.list_binary_sms(iid, limit)
    for row in rows:
        row["tags"] = sms_pdu.payload_tags(row.get("tp_pid"), row.get("tp_dcs"))
    return {"payloads": rows}


@app.get("/api/instances/{iid}/messages/{peer}")
def api_messages(iid: str, peer: str):
    return {"messages": store.list_messages(iid, peer)}


# Largest file accepted as picked: a camera original is often several megabytes and is
# converted and shrunk here to fit the line's limit (mms.fit_attachments).
MMS_UPLOAD_LIMIT = 25 * 1024 * 1024


async def _mms_line(iid: str) -> tuple[dict, dict]:
    inst = await asyncio.to_thread(cfg.get_instance, iid)
    if not inst:
        raise HTTPException(404, "no such line")
    settings = mms_transport.resolve_settings(inst)
    if not settings.get("enabled"):
        raise HTTPException(409, "MMS is turned off for this line")
    if not settings.get("configured"):
        raise HTTPException(409, "no MMSC is known for this line's carrier")
    return inst, settings


# Largest of the fields that travel with an attachment -- the text, subject and recipients.
# This is all starlette's ``max_part_size`` bounds: a file part is streamed straight to a
# spooled temporary file with no limit of its own, so passing the upload limit here raised the
# ceiling on the fields and did nothing whatever for the files.
MMS_FIELD_LIMIT = 256 * 1024


class _BodyTooLarge(Exception):
    pass


def _spool_upload(*args, **kwargs):
    """Where starlette puts an uploaded file once it passes 1 MB: under the data directory.

    starlette gives no way to choose, so tempfile's default applies -- /tmp, which in the
    control container is a 32 MB tmpfs, less than one /mms/send request may carry, and shared
    by every upload in flight. The files are unnamed (O_TMPFILE, or unlinked at once where that
    is missing), so a process that dies leaves nothing behind."""
    directory = os.path.join(store.DATA_DIR, "uploads")
    os.makedirs(directory, exist_ok=True)
    kwargs.setdefault("dir", directory)
    return tempfile.SpooledTemporaryFile(*args, **kwargs)


starlette_formparsers.SpooledTemporaryFile = _spool_upload


def _limited_request(request: Request, limit: int) -> Request:
    """The request with its body held to `limit` bytes as it is read.

    A file part is measured only once it has been spooled to disk, which is too late to be a
    limit, and a declared Content-Length is not one either: a chunked or HTTP/2 upload through
    a reverse proxy may carry none, and nothing obliges the body to match it. So the bytes are
    counted as the parser pulls them off the connection, and reading stops at the first chunk
    that goes past the limit; starlette then closes the temporary files it had begun. A
    declared length that is already too large is refused before anything is read."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
        except ValueError:
            raise HTTPException(400, "unreadable Content-Length") from None
        if length > limit:
            raise _too_large(limit)
    received = 0

    async def receive():
        nonlocal received
        message = await request.receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > limit:
                raise _BodyTooLarge
        return message

    return Request(request.scope, receive)


def _too_large(limit: int) -> HTTPException:
    return HTTPException(413, f"the request is larger than {limit // (1024 * 1024)} MB")


async def _mms_form(request: Request, *, files: int, limit: int):
    limited = _limited_request(request, limit)
    try:
        return await limited.form(max_files=files, max_fields=40,
                                  max_part_size=MMS_FIELD_LIMIT)
    except _BodyTooLarge:
        raise _too_large(limit) from None
    except Exception as exc:  # noqa
        raise HTTPException(413 if "size" in str(exc).lower() else 422,
                            f"unreadable MMS form: {exc}") from None


async def _read_upload(upload) -> dict:
    data = await upload.read(MMS_UPLOAD_LIMIT + 1)
    if len(data) > MMS_UPLOAD_LIMIT:
        raise HTTPException(413, f"{upload.filename or 'the file'} is larger than "
                                 f"{MMS_UPLOAD_LIMIT // (1024 * 1024)} MB")
    return {"name": upload.filename or "", "content_type": upload.content_type or "",
            "data": data}


def _recipient_list(value) -> list[str]:
    return mms.parse_recipients(value or "")


def _staged_ids(values) -> list[str]:
    """The staged attachments a request names, refused when there are more than a line can
    hold. Every id is loaded into memory to be fitted, so an unbounded list is a way to ask
    the gateway to read the same 25 MB upload a thousand times over."""
    ids = [str(i) for i in values or [] if str(i)]
    if len(ids) > mms_staging.MAX_PER_LINE:
        raise HTTPException(400, f"at most {mms_staging.MAX_PER_LINE} attachments can be sent "
                                 f"in one request")
    return ids


@app.post("/api/instances/{iid}/mms/attachments")
async def api_mms_attachment_add(iid: str, request: Request):
    """Upload one attachment while composing (multipart field "file"). It is checked at once
    -- a format the gateway will not send is refused here, not at sending time -- and kept
    as the original until the MMS is sent or the attachment removed."""
    await _mms_line(iid)
    form = await _mms_form(request, files=1, limit=MMS_UPLOAD_LIMIT + MMS_FIELD_LIMIT)
    try:
        upload = form.get("file")
        if not hasattr(upload, "read"):
            raise HTTPException(422, "no file")
        item = await _read_upload(upload)
    finally:
        # A form parsed here rather than by FastAPI is not closed for us.
        await form.close()
    _checked, problem = await asyncio.to_thread(mms.check_attachments, [item], convert=True)
    if problem:
        raise HTTPException(422, problem)
    try:
        meta = await asyncio.to_thread(mms_staging.stage, iid, item["name"],
                                       item["content_type"], item["data"])
    except OverflowError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"ok": True, "attachment": meta}


@app.post("/api/instances/{iid}/mms/attachments/fit")
async def api_mms_attachments_fit(iid: str, body: dict):
    """What sending would carry: body {ids, text, subject, to, split}. Converts and shrinks the
    staged attachments to fit the line's limit -- together in one message, or with `split`
    each in its own -- and reports each one's size before and after, a preview version token,
    and each message's packaged size (see mms.plan_messages). Sending fits again."""
    _inst, settings = await _mms_line(iid)
    body = body or {}
    ids = _staged_ids(body.get("ids"))
    try:
        items = await asyncio.to_thread(mms_staging.load, iid, ids)
    except KeyError as exc:
        raise HTTPException(404, f"no such attachment: {exc.args[0]}") from None
    messages, problem, summary = await asyncio.to_thread(
        mms.plan_messages, items, str(body.get("text") or ""),
        str(body.get("subject") or "").strip()[:80], _recipient_list(body.get("to")), settings,
        split=bool(body.get("split")))
    fitted = [part for message in messages for part in message["attachments"]]
    for attachment_id, part, entry in zip(ids, fitted, summary.get("attachments") or []):
        entry["id"] = attachment_id
        entry["preview"] = await asyncio.to_thread(
            mms_staging.save_fitted, iid, attachment_id, part["content_type"], part["data"])
    return {"ok": problem is None, "problem": problem, **summary}


@app.get("/api/instances/{iid}/mms/attachments/{aid}/preview")
def api_mms_attachment_preview(iid: str, aid: str, v: str | None = None):
    """A staged attachment as the composer shows it; `v` names a fitted version (the
    "preview" token a fit returned), so a thumbnail never shows another mode's version."""
    found = mms_staging.preview_file(iid, aid, v or None)
    if not found:
        raise HTTPException(404, "no such attachment")
    path, content_type = found
    if not mms_media.previewable(content_type) or not content_type.startswith("image/"):
        raise HTTPException(415, "no preview for this attachment")
    return FileResponse(path, media_type=content_type,
                        headers={"X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "sandbox; default-src 'none'",
                                 # A version token names fixed content; without one the
                                 # latest version is served, which a later fit replaces.
                                 "Cache-Control": "private, max-age=3600" if v else "no-store"})


@app.delete("/api/instances/{iid}/mms/attachments/{aid}")
async def api_mms_attachment_remove(iid: str, aid: str):
    await asyncio.to_thread(mms_staging.remove, iid, [aid])
    return {"ok": True}


@app.post("/api/instances/{iid}/mms/send")
async def api_mms_send(iid: str, request: Request):
    """Compose and submit MMS. multipart/form-data: to (comma-separated), text, subject, any
    number of `attachment_ids` (uploaded with POST .../mms/attachments) and/or `attachments`
    files, and `split` ("1" to send each attachment as its own MMS, the text and subject with
    the first). Every attachment is converted and shrunk to fit the line's limit. Returns at
    once with the stored messages ("message" is the first); the upload to the MMSC can take
    minutes over the modem and is reported over the websocket."""
    _inst, settings = await _mms_line(iid)
    # Attachments sent directly, rather than staged first, are held to the same budget the
    # staging area gives a line: one request can never carry more than the line may hold.
    form = await _mms_form(request, files=mms_staging.MAX_PER_LINE,
                           limit=mms_staging.MAX_BYTES_PER_LINE + MMS_FIELD_LIMIT)
    try:
        recipients = _recipient_list(form.get("to"))
        text = str(form.get("text") or "")
        subject = str(form.get("subject") or "").strip()[:80]
        split = str(form.get("split") or "").lower() in ("1", "true", "yes")
        staged_ids = _staged_ids(form.getlist("attachment_ids"))
        try:
            attachments = await asyncio.to_thread(mms_staging.load, iid, staged_ids)
        except KeyError as exc:
            raise HTTPException(404, f"no such attachment: {exc.args[0]}") from None
        for upload in form.getlist("attachments"):
            if hasattr(upload, "read"):
                attachments.append(await _read_upload(upload))
    finally:
        await form.close()
    messages, problem, _summary = await asyncio.to_thread(
        mms.prepare_outgoing, recipients, text, attachments, settings, subject, split=split)
    if problem:
        raise HTTPException(422, problem)
    records = []
    for message in messages:
        records.append(await asyncio.to_thread(
            mms.create_outgoing, iid, recipients, message["text"], message["attachments"],
            message["subject"]))
    await asyncio.to_thread(mms_staging.remove, iid, staged_ids)
    for rec in records:
        await hub.broadcast({"type": "sms", "instance": str(iid), "message": rec})
    asyncio.create_task(_send_mms_sequence(str(iid), [int(r["id"]) for r in records]))
    return {"ok": True, "message": records[0], "messages": records}


async def _send_mms_sequence(iid: str, mids: list[int]) -> None:
    """Submit several MMS one after another, so they reach the recipient in order."""
    for mid in mids:
        await _send_mms_task(iid, mid)


async def _send_mms_task(iid: str, mid: int) -> None:
    try:
        inst = await asyncio.to_thread(cfg.get_instance, iid)
        result = await asyncio.to_thread(mms.send, inst or {}, mid)
        log.info("MMS %d on line %s: %s%s", mid, iid, result["status"],
                 f" ({result['error']})" if result.get("error") else "")
    except Exception as exc:  # noqa
        log.warning("MMS send %d failed unexpectedly: %r", mid, exc)
        await asyncio.to_thread(store.set_mms_state, mid, "failed", error=str(exc),
                                message_status="failed")
    rec = await asyncio.to_thread(store.get_message, mid)
    if rec:
        await hub.broadcast({"type": "sms", "instance": iid, "message": rec})


@app.post("/api/instances/{iid}/messages/{mid}/mms/download")
async def api_mms_download(iid: str, mid: int):
    """Retrieve (or retry) one inbound MMS now, whatever the line's auto-download setting."""
    if not await asyncio.to_thread(store.schedule_mms_download, iid, mid):
        raise HTTPException(409, "this MMS cannot be downloaded")
    hub.mms_forced.add(int(mid))
    hub.mms_wakeup.set()
    rec = await asyncio.to_thread(store.get_message, mid)
    await hub.broadcast({"type": "sms", "instance": str(iid), "message": rec})
    return {"ok": True, "message": rec}


# Served inline only for media the browser renders without running anything. SVG and HTML
# can carry script, so like every other type they are downloads.
_MMS_INLINE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp",
                     "audio/", "video/", "text/plain")


@app.get("/api/instances/{iid}/messages/{mid}/mms/parts/{pid}")
def api_mms_part(iid: str, mid: int, pid: int, download: bool = False):
    part = store.mms_part_file(iid, mid, pid)
    if not part:
        raise HTTPException(404, "no such MMS part")
    content_type = str(part["content_type"] or "").split(";")[0].strip().lower()
    inline = not download and content_type.startswith(_MMS_INLINE_TYPES)
    media_type = content_type if inline else "application/octet-stream"
    if inline and content_type == "text/plain":
        media_type = f"text/plain; charset={part['charset'] or 'utf-8'}"
    # The same rule as when the name was stored; rows written before it existed get it here.
    name = mms_media.display_name(part["name"] or "", content_type)
    return FileResponse(part["file"], media_type=media_type, filename=name,
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "sandbox; default-src 'none'",
                                 "Cache-Control": "private, max-age=86400"})


_MMS_SETTING_KEYS = ("enabled", "auto_download", "transport", "apn", "mmsc", "proxy",
                     "username", "password", "user_agent", "max_size")


def _mms_settings_view(inst: dict) -> dict:
    effective = mms_transport.resolve_settings(inst)
    effective.pop("password", None)
    if effective.get("detected"):
        effective["detected"] = {k: v for k, v in effective["detected"].items()
                                 if k != "password"}
    own = dict(inst.get("mms") or {})
    own["password_set"] = bool(own.pop("password", ""))
    return {"effective": effective, "line": own, "formats": mms.attachment_formats()}


@app.get("/api/instances/{iid}/mms/settings")
async def api_mms_settings(iid: str):
    inst = await asyncio.to_thread(cfg.get_instance, iid)
    if not inst:
        raise HTTPException(404, "no such line")
    return await asyncio.to_thread(_mms_settings_view, inst)


@app.put("/api/instances/{iid}/mms/settings")
async def api_mms_settings_save(iid: str, body: dict):
    inst = await asyncio.to_thread(cfg.get_instance, iid)
    if not inst:
        raise HTTPException(404, "no such line")
    current = dict(inst.get("mms") or {})
    clean = {}
    for key in _MMS_SETTING_KEYS:
        if key not in (body or {}):
            if key in current:
                clean[key] = current[key]
            continue
        value = body[key]
        if key in ("enabled", "auto_download"):
            clean[key] = bool(value)
        elif key == "transport":
            if value not in mms_transport.TRANSPORTS:
                raise HTTPException(422, "transport must be auto, modem or host")
            clean[key] = value
        elif key == "max_size":
            try:
                clean[key] = max(30 * 1024, min(5 * 1024 * 1024, int(value)))
            except (TypeError, ValueError):
                raise HTTPException(422, "max_size must be a number of bytes") from None
        else:
            text = str(value or "").strip()
            if any(ch in text for ch in "\"\r\n\0"):
                raise HTTPException(422, f"{key} contains characters that are not allowed")
            if key == "mmsc" and text and not text.startswith("http://"):
                raise HTTPException(422, "the MMSC must be an http:// URL")
            if key == "proxy" and text and mms_transport.parse_proxy(text) is None:
                raise HTTPException(422, "the MMS proxy must be host:port")
            if key == "password" and not text and current.get("password") \
                    and not body.get("clear_password"):
                clean[key] = current["password"]      # blank means "unchanged"
                continue
            clean[key] = text
    updated = await asyncio.to_thread(cfg.upsert_instance, {"id": str(iid), "mms": clean})
    hub.mms_wakeup.set()
    return await asyncio.to_thread(_mms_settings_view, updated)


@app.post("/api/instances/{iid}/messages/delete")
async def api_messages_delete(iid: str, body: dict):
    """Delete messages. Body: {ids:[...]} for specific messages, {peer:"..."} for a whole
    conversation, or {all:true} to wipe every message on the line. Broadcasts a refresh."""
    if body.get("all"):
        n = await asyncio.to_thread(store.clear_messages, iid)
    elif body.get("peer") is not None:
        n = await asyncio.to_thread(store.delete_thread, iid, body["peer"])
    elif body.get("ids"):
        n = await asyncio.to_thread(store.delete_messages, iid, body["ids"])
    else:
        raise HTTPException(400, "provide ids, peer, or all")
    await hub.broadcast({"type": "sms", "instance": str(iid), "deleted": n})
    return {"ok": True, "deleted": n}


@app.post("/api/instances/{iid}/messages/reimport-cellular")
async def api_messages_reimport_cellular(iid: str, body: dict):
    """Restore displayable SMS still retained by this line's live cellular modem.

    Existing history must be empty. This prevents a recovery action from duplicating rows that
    are already visible, while the exact line-id confirmation keeps one line from resetting
    another line's durable deletion markers.
    """
    if str(body.get("confirm_id") or "") != str(iid):
        raise HTTPException(400, "confirm_id must exactly match the SIM line id")
    inst = cfg.get_instance(iid)
    if not inst:
        raise HTTPException(404, "no such instance")
    instances = cfg.list_instances()
    modem_path, problem = await asyncio.to_thread(
        cellular_sms.modem_for_instance, instances, iid)
    if not modem_path:
        raise HTTPException(409, {"code": "cellular_unavailable", "message": problem})
    async with hub.cellular_sms_lock:
        settings = cfg.get_settings()
        scanner = cellular_sms.Scanner(
            local_sms_tracker=store,
            drop_mms_wap_push=bool(settings.get("drop_mms_wap_push", True)))
        discovered = await asyncio.to_thread(scanner.discover, [inst])
        try:
            restored = await asyncio.to_thread(
                store.reimport_cellular_messages, iid, discovered)
        except ValueError:
            raise HTTPException(409, {
                "code": "message_import_conflict",
                "message": "Retained modem SMS are already associated with another line.",
            }) from None
        if restored is None:
            raise HTTPException(409, {
                "code": "message_history_not_empty",
                "message": "Clear this line's visible message history before re-importing retained modem SMS.",
            })
        for rec in restored:
            await hub.broadcast({"type": "sms", "instance": rec["instance"],
                                 "message": rec})
    return {"ok": True, "imported": len(restored), "retained": len(discovered)}


SMS_RESP_RE = re.compile(r"Received SIP response")
# The patched (sysmocom) Asterisk logs the raw 3GPP RP PDU of every SMS it parses via
# res_pjsip_messaging.c parse_rpdata. For an MO SMS the SMSC returns an async RP-ACK / RP-ERROR
# "submit report" (an incoming application/vnd.3gpp.sms MESSAGE whose Call-ID is
# <our-outbound-Call-ID>:sm-submit-report) — THIS, not the SIP 202 Accepted, is the authoritative
# delivery verdict. Byte 0 low 3 bits = RP-MTI: 3 = RP-ACK (delivered), 5 = RP-ERROR (failed,
# followed by an RP-Cause). 1 = RP-DATA (a real inbound SMS) which we ignore here.
RPDATA_RE = re.compile(r"parse_rpdata:\s*SMS RP-DATA\s*'([0-9a-fA-F]+)'")
_RP_ACK_MTI = 3
_RP_ERROR_MTI = 5
# RP-Cause value (3GPP TS 24.011 §8.2.5.4, values per TS 24.008) -> human reason.
RP_CAUSE = {
    1: "unassigned/unallocated number", 8: "operator determined barring", 10: "call barred",
    11: "reserved", 21: "short message transfer rejected", 22: "memory capacity exceeded",
    27: "destination out of order", 28: "unidentified subscriber", 29: "facility rejected",
    30: "unknown subscriber", 38: "network out of order", 41: "temporary failure",
    42: "congestion", 47: "resources unavailable", 50: "requested facility not subscribed",
    69: "requested facility not implemented", 81: "invalid short message reference value",
    95: "invalid message", 96: "invalid mandatory information", 97: "message type non-existent",
    98: "message not compatible with SM protocol state", 99: "information element non-existent",
    111: "protocol error", 127: "interworking, unspecified",
}


def _decode_rp_report(pdu_hex: str) -> dict | None:
    """Decode an RP submit-report PDU (hex). Returns {ok, cause, reason} for an RP-ACK/RP-ERROR,
    or None when the PDU is not a submit report (e.g. RP-DATA, a real inbound SMS)."""
    try:
        b = bytes.fromhex(pdu_hex)
    except ValueError:
        return None
    if not b:
        return None
    mti = b[0] & 0x07
    if mti == _RP_ACK_MTI:
        return {"ok": True}
    if mti == _RP_ERROR_MTI:
        # octet0 MTI, octet1 msg-ref, octet2 RP-Cause IE length, octet3 cause value (bit8=ext).
        cause = (b[3] & 0x7f) if len(b) >= 4 else None
        reason = RP_CAUSE.get(cause, f"cause {cause}" if cause is not None else "delivery failed")
        return {"ok": False, "cause": cause, "reason": reason}
    return None


def detect_sms_result(iid: str, since=None) -> dict:
    """Determine the real MO SMS outcome. Two authoritative signals, checked in order:
      1. The SMSC's RP-ACK/RP-ERROR submit report (parse_rpdata) — the true delivery verdict.
      2. A SIP 4xx/5xx to our MESSAGE (IMS rejected it before the SMSC).
    A SIP 202/2xx is NOT success — the carrier accepts almost everything and reports the real
    result via the async RP submit report. Returns {ok: True|False|None, code?, reason?}."""
    raw = engine.logs(iid, 4000, since=since)
    raw = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    # 1. RP submit report (authoritative). Take the LAST ACK/ERROR seen in the window (our send's).
    for h in reversed(RPDATA_RE.findall(raw)):
        d = _decode_rp_report(h)
        if d is not None:
            if d["ok"]:
                return {"ok": True}
            return {"ok": False, "reason": d.get("reason", "delivery failed"),
                    "cause": d.get("cause")}
    # 2. Fall back to a negative SIP response to our MESSAGE.
    result = {"ok": None}
    for b in SMS_RESP_RE.split(raw)[1:]:
        m = re.search(r"SIP/2\.0 (\d{3})([^\n]*)", b)
        if not m:
            continue
        if re.search(r"CSeq:\s*\d+\s+MESSAGE", b):   # a response to our MESSAGE
            code = int(m.group(1))
            result = {"ok": 200 <= code < 300, "code": code, "reason": m.group(2).strip()}
    return result


async def _watch_sms_delivery(iid: str, mid: int, since: int, timeout: float = 40.0):
    """Asynchronously resolve an MO SMS's REAL delivery outcome after the IMS accepted it.
    The message is already stored as 'sent'; here we poll for the SMSC's RP submit report (or a
    SIP 4xx) and update the record to 'delivered' or 'failed' (+ reason), broadcasting each change
    so the open Messages view refreshes. On timeout the message stays 'sent' (accepted, delivery
    unconfirmed — e.g. Asterisk SMS debug off, or the network sent no report)."""
    iid = str(iid)
    loops = max(1, int(timeout // 2))
    for _ in range(loops):
        await asyncio.sleep(2)
        if not await asyncio.to_thread(engine.is_running, iid):
            return
        d = await asyncio.to_thread(detect_sms_result, iid, since)
        if d.get("ok") is True:
            store.set_message_status(mid, "delivered", None)
            await hub.broadcast({"type": "sms", "instance": iid,
                                 "message": {"id": mid, "status": "delivered",
                                             "direction": "out", "error": None}})
            return
        if d.get("ok") is False:
            reason = d.get("reason") or "unknown"
            code = d.get("code")
            err = (f"Carrier rejected the SMS: {reason}"
                   + (f" (SIP {code})" if code else "")).strip()
            store.set_message_status(mid, "failed", err)
            await hub.broadcast({"type": "sms", "instance": iid,
                                 "message": {"id": mid, "status": "failed",
                                             "direction": "out", "error": err}})
            return
    # no verdict within the window — leave as 'sent' (accepted, unconfirmed).


async def _send_sms_vowifi(iid: str, to: str, text: str,
                           ami: AmiClient | None = None) -> dict:
    """Submit one MO SMS through Asterisk/IMS and start its delivery watcher."""
    inst = cfg.get_instance(str(iid)) or {}
    if not str(inst.get("smsc") or "").strip():
        return {"ok": False, "unavailable": True, "message": None,
                "error": ("VoWiFi outbound SMS is disabled because this SIM's SMS centre "
                          "could not be read. Voice calling and registration are unaffected."),
                "transport": "vowifi"}
    ami = ami or await hub.ami_for(iid)
    if not ami:
        return {"ok": False, "unavailable": True, "message": None,
                "error": "VoWiFi is not running / its control channel is unavailable.",
                "transport": "vowifi"}
    since = int(time.time())
    rec = store.add_message(iid, "out", to, text, status="pending", transport="vowifi")
    res = await ami.send_sms(to, text)

    if not res.get("ok"):
        # Asterisk itself refused to dispatch (endpoint down, bad address, etc.) — final failure.
        err = res.get("detail") or res.get("error") or "Send rejected by the line."
        store.set_message_status(rec["id"], "failed", err)
        rec["status"], rec["error"] = "failed", err
        await hub.broadcast({"type": "sms", "instance": str(iid), "message": rec})
        return {"ok": False, "message": rec, "error": err, "transport": "vowifi"}

    # IMS accepted the MESSAGE (SIP 202). That is NOT delivery confirmation — mark the message
    # 'sent' now and resolve the REAL outcome asynchronously from the SMSC's RP submit report,
    # flipping it to 'delivered' or 'failed' (+ reason) when it arrives. This keeps the send
    # snappy and stops the old false "success" on carrier/SMSC rejections.
    store.set_message_status(rec["id"], "sent", None)
    rec["status"], rec["error"] = "sent", None
    await hub.broadcast({"type": "sms", "instance": str(iid), "message": rec})
    asyncio.create_task(_watch_sms_delivery(iid, rec["id"], since))
    return {"ok": True, "message": rec, "error": None, "transport": "vowifi",
            "pending_delivery": True}


async def _registered_vowifi_ami(iid: str) -> AmiClient | None:
    """Return a sender only when IMS registration is confirmed before submission.

    This preflight is used solely by ``auto`` routing. If it cannot prove that VoWiFi is ready,
    no SMS has been attempted yet and selecting cellular is safe. Once either transport's send
    operation begins, ``auto`` never retries on the other transport: an action timeout may still
    mean that the first copy reached the SMSC.
    """
    if not str((cfg.get_instance(str(iid)) or {}).get("smsc") or "").strip():
        return None
    ami = await hub.ami_for(iid)
    if not ami or not ami.connected:
        return None
    state = await ami.registration_state()
    return ami if state == "Registered" else None


async def _send_sms_cellular(iid: str, to: str, text: str) -> dict:
    """Submit one MO SMS through the physical modem managed by ModemManager."""
    instances = await asyncio.to_thread(cfg.list_instances)
    result = await asyncio.to_thread(
        cellular_sms.send, instances, iid, to, text, local_sms_tracker=store)
    message_id = result.pop("message_id", None)
    if result.get("unavailable"):
        return {**result, "message": None}

    # ModemManager's successful ``Send`` means submitted, not handset delivery-confirmed.
    # A timeout is explicitly unknown and must remain visible as such; treating it as failed
    # encourages a retry that may create a duplicate and an extra roaming charge.
    message_status = ("sent" if result.get("ok") else
                      "unknown" if result.get("uncertain") else "failed")
    rec = (await asyncio.to_thread(store.get_message, message_id)
           if message_id is not None else None)
    if rec is None:
        rec = store.add_message(iid, "out", to, text, status=message_status,
                                transport="cellular")
    error = result.get("error")
    store.set_message_status(rec["id"], message_status, error)
    rec["status"], rec["error"] = message_status, error
    await hub.broadcast({"type": "sms", "instance": str(iid), "message": rec})
    return {**result, "message": rec, "transport": "cellular"}


async def send_sms_on_line(iid: str, to: str, text: str,
                           transport: str = "auto") -> dict:
    """Send one MO SMS using ``auto``, ``vowifi`` or ``cellular``.

    ``auto`` prefers a *confirmed registered* VoWiFi route. It selects cellular only before any
    VoWiFi submission has been attempted, and never retries across transports after an error or
    timeout because SMS has no cross-transport idempotency key.
    """
    iid, transport = str(iid), str(transport or "auto").lower()
    if transport not in {"auto", "vowifi", "cellular"}:
        return {"ok": False, "unavailable": True, "message": None,
                "error": "Unknown SMS transport; use auto, vowifi, or cellular."}

    lock = hub.sms_send_locks.setdefault(iid, asyncio.Lock())
    async with lock:
        if transport == "vowifi":
            return await _send_sms_vowifi(iid, to, text)
        if transport == "cellular":
            return await _send_sms_cellular(iid, to, text)

        vowifi_sms_configured = bool(str(
            (cfg.get_instance(iid) or {}).get("smsc") or "").strip())
        ami = await _registered_vowifi_ami(iid)
        if ami:
            result = await _send_sms_vowifi(iid, to, text, ami=ami)
        else:
            result = await _send_sms_cellular(iid, to, text)
            if result.get("unavailable"):
                cellular_error = result.get("error") or "Cellular SMS is unavailable."
                vowifi_error = ("VoWiFi outbound SMS is disabled because the SMS centre is "
                                 "unavailable." if not vowifi_sms_configured
                                 else "VoWiFi is not registered.")
                result["error"] = f"{vowifi_error} {cellular_error}"
        result["requested_transport"] = "auto"
        return result


@app.post("/api/instances/{iid}/sms/send")
async def api_sms_send(iid: str, body: dict):
    to = str((body or {}).get("to") or "").strip()
    text = (body or {}).get("body")
    transport = str((body or {}).get("transport") or "auto").lower()
    if not to or not isinstance(text, str) or not text:
        raise HTTPException(422, "recipient and non-empty message body are required")
    if transport not in {"auto", "vowifi", "cellular"}:
        raise HTTPException(422, "transport must be auto, vowifi, or cellular")
    result = await send_sms_on_line(iid, to, text, transport)
    if result.pop("unavailable", False):
        raise HTTPException(409, result["error"])
    return result


# ----------------------------- Allowance / balance -----------------------------
def _allowance_instance(iid: str) -> dict:
    inst = cfg.get_instance(str(iid))
    if not inst:
        raise HTTPException(404, "instance not found")
    return {**inst, "id": str(iid)}


def _allowance_rule(inst: dict) -> dict:
    return allowance.query_rule(inst, carrier_id.lookup(inst))


@app.get("/api/instances/{iid}/allowance")
def api_allowance(iid: str):
    _allowance_instance(iid)
    return {"allowance": allowance.reconcile(str(iid))}


@app.put("/api/instances/{iid}/allowance")
def api_allowance_save(iid: str, body: dict):
    _allowance_instance(iid)
    try:
        values = allowance.clean_allowance(body or {})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"allowance": store.save_allowance(str(iid), values, source="manual")}


@app.get("/api/instances/{iid}/allowance/query-rule")
def api_allowance_query_rule(iid: str):
    return {"rule": _allowance_rule(_allowance_instance(iid))}


@app.put("/api/instances/{iid}/allowance/query-rule")
def api_allowance_query_rule_save(iid: str, body: dict):
    inst = _allowance_instance(iid)
    try:
        recipient, text = allowance.validate_rule((body or {}).get("recipient"),
                                                   (body or {}).get("body"))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    store.save_allowance_query_rule(str(iid), recipient, text)
    return {"rule": _allowance_rule(inst)}


@app.delete("/api/instances/{iid}/allowance/query-rule")
def api_allowance_query_rule_reset(iid: str):
    inst = _allowance_instance(iid)
    store.delete_allowance_query_rule(str(iid))
    return {"rule": _allowance_rule(inst)}


@app.post("/api/instances/{iid}/allowance/query")
async def api_allowance_query(iid: str, body: dict):
    inst = _allowance_instance(iid)
    rule = _allowance_rule(inst)
    effective = rule.get("effective")
    if not effective:
        raise HTTPException(409, "allowance query method is unknown; configure it in the allowance panel")
    transport = str((body or {}).get("transport") or "auto").lower()
    if transport not in {"auto", "vowifi", "cellular"}:
        raise HTTPException(422, "transport must be auto, vowifi, or cellular")
    query = store.start_allowance_query(
        str(iid), effective["recipient"], effective["body"],
        rule.get("carrier_key") or "", transport)
    result = await send_sms_on_line(str(iid), effective["recipient"],
                                    effective["body"], transport)
    if result.get("unavailable"):
        store.set_allowance_query_status(query["id"], "failed")
        raise HTTPException(409, result.get("error") or "SMS transport unavailable")
    store.set_allowance_query_status(
        query["id"], "sent" if result.get("ok") else
        "unknown" if result.get("uncertain") else "failed")
    return {"ok": bool(result.get("ok")), "query": query, "rule": rule,
            "send": result}


# ----------------------------- Number keeping -----------------------------
KEEPALIVE_ACTIONS = {"sms", "balance_watch"}
KEEPALIVE_MAX_INTERVAL_DAYS = 365


def _local_tz() -> ZoneInfo:
    """The user's configured zone, because "days remaining" is a calendar question."""
    try:
        return ZoneInfo(str(cfg.get_settings().get("timezone") or "Asia/Shanghai"))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _keepalive_next_due(record: dict, now: int) -> int:
    """When the next run is owed. Anchored on the last SUCCESSFUL run, not on the last
    attempt: a line that was offline (or whose send failed) must not have its schedule
    silently pushed a whole interval into the future."""
    if not record.get("enabled"):
        return 0
    interval = max(1, int(record.get("interval_days") or 30)) * 86400
    anchor = int(record.get("next_due_ts") or 0)
    if anchor:
        return anchor
    # Never run: first one is owed from the moment it was switched on, which the config save
    # records by seeding next_due_ts. Fall back to "now" for a record predating that.
    return now


def _keepalive_view(iid: str, record: dict, now: int) -> dict:
    out = {k: v for k, v in record.items() if k != "instance"}
    out["enabled"] = bool(record.get("enabled"))
    out["verify_charge"] = bool(record.get("verify_charge"))
    due = _keepalive_next_due(record, now)
    out["next_due_ts"] = due
    # The same instant as a local calendar date, so the date field round-trips exactly instead
    # of shifting a day whenever the browser's zone differs from the gateway's.
    out["next_run_date"] = (datetime.fromtimestamp(due, _local_tz()).date().isoformat()
                            if due else "")
    return out


def _clean_keepalive(body: dict) -> dict:
    """Validate a keepalive config. The action costs the user real money on a real SIM, so
    every field is checked here rather than trusted from the browser."""
    body = body or {}
    action = str(body.get("action") or "sms").lower()
    if action not in KEEPALIVE_ACTIONS:
        raise HTTPException(422, "action must be sms or balance_watch")
    raw_interval = body.get("interval_days")
    try:
        # `or 30` would turn an explicit 0 into the default and silently schedule a run the
        # user never asked for. Absent means default; present means it has to be valid.
        interval = 30 if raw_interval in (None, "") else int(raw_interval)
    except (TypeError, ValueError):
        raise HTTPException(422, "interval_days must be a number") from None
    if not 1 <= interval <= KEEPALIVE_MAX_INTERVAL_DAYS:
        raise HTTPException(
            422, f"interval_days must be between 1 and {KEEPALIVE_MAX_INTERVAL_DAYS}")
    enabled = 1 if body.get("enabled") else 0
    sms_to = str(body.get("sms_to") or "").strip()
    sms_body = str(body.get("sms_body") or "").strip()
    threshold = str(body.get("threshold") or "").strip()
    if enabled and action == "sms":
        if not re.fullmatch(r"\+?[0-9 ()-]{3,32}", sms_to or ""):
            raise HTTPException(422, "a chargeable SMS needs a valid recipient number")
        if not sms_body:
            raise HTTPException(422, "a chargeable SMS needs a body")
    if len(sms_body) > 160:
        raise HTTPException(422, "keepalive SMS body must be 160 characters or fewer")
    clean = {"enabled": enabled, "action": action, "sms_to": sms_to, "sms_body": sms_body,
             "verify_charge": 1 if body.get("verify_charge", True) else 0,
             "threshold": threshold, "interval_days": interval}
    # "When does it first run" and "how often after that" are two different questions, so the
    # first run is a date the user picks rather than something inferred from the interval.
    raw_date = str(body.get("next_run_date") or "").strip()
    if raw_date:
        try:
            day = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(422, "next_run_date must be YYYY-MM-DD") from None
        # Anchor at the start of the execution window on that local date: the run still waits
        # for the window, and this way the stored time is the one the user will see back.
        clean["next_due_ts"] = int(datetime(
            day.year, day.month, day.day, KEEPALIVE_WINDOW[0], 0,
            tzinfo=_local_tz()).timestamp())
    return clean


KEEPALIVE_WINDOW = (10, 22)          # local hours; never message a carrier at 3am
KEEPALIVE_BALANCE_REPEAT_SECONDS = 3 * 86400
KEEPALIVE_FAILURE_RETRY_SECONDS = 3600
KEEPALIVE_RECONCILE_ATTEMPTS = 6     # ~2 minutes, matching allowance.QUERY_WINDOW_SECONDS
KEEPALIVE_RECONCILE_INTERVAL = 20


def _parse_money(value: object) -> float | None:
    """Pull a comparable number out of a carrier's own wording ("£4.20", "4.20 GBP", "$12").

    Balances are stored as display strings on purpose, so this is best-effort: when it cannot
    be read the balance is shown and never judged, rather than guessed at.
    """
    text = str(value or "").strip()
    if not text:
        return None
    match = re.search(r"-?\d+(?:[.,]\d+)?", text.replace(",", ""))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _keepalive_in_window(now_local: datetime) -> bool:
    return KEEPALIVE_WINDOW[0] <= now_local.hour < KEEPALIVE_WINDOW[1]


def _keepalive_slot(due_ts: int) -> str:
    """Identity of one scheduled run: its due timestamp.

    Not the due DATE. The claim has to survive a restart mid-run — that is the double-charge
    it exists to prevent — while still letting a failed run be retried by the backoff, which
    lands on the same day. Keying on the timestamp gives both: a retry has a new due time and
    therefore a new slot, whereas a restart re-reads the same one and is refused.
    """
    return str(int(due_ts))


async def _keepalive_reconcile_reply(iid: str) -> dict:
    """Harvest the carrier's reply to a query WE started.

    allowance.reconcile() is pull-only — the browser polling GET /allowance is what normally
    drives it. A scheduled run has no browser, so without this the reply would sit in the
    message log until it fell outside the two-minute window and the query expired unread.
    """
    snapshot = await asyncio.to_thread(allowance.reconcile, iid)
    for _ in range(KEEPALIVE_RECONCILE_ATTEMPTS):
        query = await asyncio.to_thread(store.latest_allowance_query, iid)
        if (query or {}).get("status") == "parsed":
            break
        await asyncio.sleep(KEEPALIVE_RECONCILE_INTERVAL)
        snapshot = await asyncio.to_thread(allowance.reconcile, iid)
    return snapshot


async def _keepalive_send_sms(iid: str, inst: dict, record: dict) -> tuple[str, str]:
    """Produce one chargeable event on the SIM. Returns (status, detail)."""
    to, text = record.get("sms_to") or "", record.get("sms_body") or ""
    if not to or not text:
        return "failed", "保号短信未配置收件号码或内容"
    result = await send_sms_on_line(iid, to, text, "auto")
    if result.get("unavailable") or not result.get("ok"):
        error = result.get("error") or "发送失败"
        if result.get("uncertain"):
            # Submitted but unacknowledged: the charge may well have happened, so this is not
            # reported as a failure the user should act on.
            return "sent_unconfirmed", f"已提交但未收到确认：{error}"
        return "failed", str(error)
    detail = f"计费短信已发往 {to}"
    if record.get("verify_charge"):
        before = _parse_money((await asyncio.to_thread(store.get_allowance, iid)).get("balance"))
        rule = allowance.query_rule(inst, carrier_id.lookup(inst))
        effective = (rule or {}).get("effective")
        if effective:
            try:
                query = await asyncio.to_thread(
                    store.start_allowance_query, iid, effective["recipient"],
                    effective["body"], rule.get("carrier_key") or "", "auto")
                probe = await send_sms_on_line(iid, effective["recipient"],
                                               effective["body"], "auto")
                await asyncio.to_thread(
                    store.set_allowance_query_status, query["id"],
                    "sent" if probe.get("ok") else "failed")
                if probe.get("ok"):
                    after = _parse_money((await _keepalive_reconcile_reply(iid)).get("balance"))
                    if before is not None and after is not None and after < before:
                        detail += f"，余额 {before:g}→{after:g}"
                    elif after is not None:
                        # An unchanged balance is NOT a failure: a plan with bundled texts
                        # bills the usage without moving the wallet.
                        detail += "，余额未变（套餐内短信）"
            except Exception as exc:  # noqa
                log.debug("keepalive charge verification failed instance=%s: %r", iid, exc)
    return "ok", detail


async def _keepalive_watch_balance(iid: str, inst: dict, record: dict) -> tuple[str, str]:
    """A plan SIM renews itself; what needs watching is whether it can pay the next cycle."""
    rule = allowance.query_rule(inst, carrier_id.lookup(inst))
    effective = (rule or {}).get("effective")
    if not effective:
        return "failed", "该线路没有余额查询规则"
    query = await asyncio.to_thread(
        store.start_allowance_query, iid, effective["recipient"], effective["body"],
        rule.get("carrier_key") or "", "auto")
    result = await send_sms_on_line(iid, effective["recipient"], effective["body"], "auto")
    await asyncio.to_thread(store.set_allowance_query_status, query["id"],
                            "sent" if result.get("ok") else "failed")
    if not result.get("ok"):
        return "failed", str(result.get("error") or "余额查询发送失败")
    snapshot = await _keepalive_reconcile_reply(iid)
    balance_text = snapshot.get("balance") or ""
    balance = _parse_money(balance_text)
    threshold = _parse_money(record.get("threshold"))
    if balance is None or threshold is None:
        # Shown, never judged: guessing at an unparseable balance would raise false alarms.
        return "ok", (f"余额 {balance_text}（未设阈值或无法解析，仅展示）" if balance_text
                      else "已查询，但未能解析余额")
    if balance < threshold:
        return "balance_low", f"余额 {balance_text} 低于阈值 {record.get('threshold')}"
    return "ok", f"余额 {balance_text} 高于阈值 {record.get('threshold')}"


async def _run_keepalive(iid: str, inst: dict, record: dict, *, manual: bool = False) -> dict:
    """Execute one scheduled action. Never raises: this runs from the status poller."""
    now = int(time.time())
    action = str(record.get("action") or "sms")
    try:
        if action == "balance_watch":
            status, detail = await _keepalive_watch_balance(iid, inst, record)
        else:
            status, detail = await _keepalive_send_sms(iid, inst, record)
    except Exception as exc:  # noqa
        log.warning("keepalive run failed instance=%s: %r", iid, exc)
        status, detail = "failed", f"执行异常：{exc}"

    state = {"last_run_ts": now, "last_status": status, "last_detail": detail}
    interval = max(1, int(record.get("interval_days") or 30)) * 86400
    if status in {"ok", "sent_unconfirmed", "balance_low"}:
        state["next_due_ts"] = now + interval
    else:
        # A failure did not produce the chargeable event the number needs, so it is retried
        # rather than left for another full interval. Backed off an hour: the poller runs
        # every few seconds and the failure is usually something slow to fix (no registration,
        # no route), not something the next poll will resolve.
        state["next_due_ts"] = now + KEEPALIVE_FAILURE_RETRY_SECONDS
    settings = cfg.get_settings()
    if status == "balance_low":
        low_since = int(record.get("balance_low_since") or 0) or now
        last_notified = int(record.get("balance_low_last_notified") or 0)
        state["balance_low_since"] = low_since
        if now - last_notified >= KEEPALIVE_BALANCE_REPEAT_SECONDS:
            state["balance_low_last_notified"] = now
            await asyncio.to_thread(
                notify_push.dispatch, settings, notify_push.EV_BALANCE_LOW, inst,
                inst.get("msisdn") or "", f"{detail}。请及时充值，否则套餐可能无法续费。")
    else:
        # Recovered: forget the episode so the next dip notifies immediately.
        state["balance_low_since"] = 0
        state["balance_low_last_notified"] = 0
    # A successful chargeable run is announced because it spent the user's money on their SIM.
    # A failure is announced when it STARTS failing: it now retries hourly, and repeating the
    # same bad news every hour is how a notification channel gets muted.
    announce = (status != "failed" and action == "sms") or (
        status == "failed" and str(record.get("last_status") or "") != "failed")
    if announce:
        verb = {"ok": "成功", "sent_unconfirmed": "已提交未确认"}.get(status, "失败")
        text = f"保号{verb}：{detail}"
        if state.get("next_due_ts"):
            text += f"。下次执行 {datetime.fromtimestamp(state['next_due_ts'], _local_tz()):%Y-%m-%d %H:%M}"
        await asyncio.to_thread(
            notify_push.dispatch, settings, notify_push.EV_KEEPALIVE_RESULT, inst,
            inst.get("msisdn") or "", text)
    updated = await asyncio.to_thread(store.save_keepalive_state, iid, state)
    log.info("keepalive %s instance=%s status=%s: %s",
             "manual run" if manual else "run", iid, status, detail)
    return updated


async def _maybe_run_keepalive(iid: str, inst: dict) -> None:
    """Called from the status poller when the line is registered.

    Parasitic on the poller rather than a task of its own, exactly like _verify_ims_msisdn:
    it inherits "only ever act on a line that is actually up" for free, and an offline line
    simply never reaches this point.
    """
    try:
        record = await asyncio.to_thread(store.get_keepalive, iid)
        if not record.get("enabled"):
            return
        now = int(time.time())
        due = int(record.get("next_due_ts") or 0)
        if not due or now < due:
            return
        if not _keepalive_in_window(datetime.now(_local_tz())):
            return
        if iid in hub._keepalive_running:
            return
        claimed = await asyncio.to_thread(store.claim_keepalive_run, iid,
                                          _keepalive_slot(due), now)
        if not claimed:
            return
        hub._keepalive_running.add(iid)
        try:
            await _run_keepalive(iid, inst, record)
        finally:
            hub._keepalive_running.discard(iid)
    except Exception as exc:  # noqa
        log.debug("keepalive scheduling failed instance=%s: %r", iid, exc)


@app.post("/api/instances/{iid}/keepalive/run")
async def api_keepalive_run(iid: str):
    """Run it now, ignoring the schedule but not the safety rules."""
    inst = _allowance_instance(iid)
    record = await asyncio.to_thread(store.get_keepalive, str(iid))
    if str(iid) in hub._keepalive_running:
        raise HTTPException(409, "a number-keeping run is already in progress")
    hub._keepalive_running.add(str(iid))
    try:
        updated = await _run_keepalive(str(iid), inst, record, manual=True)
    finally:
        hub._keepalive_running.discard(str(iid))
    return {"keepalive": _keepalive_view(str(iid), updated, int(time.time()))}


@app.get("/api/instances/{iid}/keepalive")
def api_keepalive(iid: str):
    _allowance_instance(iid)
    return {"keepalive": _keepalive_view(str(iid), store.get_keepalive(str(iid)),
                                         int(time.time()))}


@app.put("/api/instances/{iid}/keepalive")
def api_keepalive_save(iid: str, body: dict):
    """Deliberately NOT routed through POST /api/instances: that restarts a running engine on
    any save, and the engine has no use for this setting."""
    _allowance_instance(iid)
    values = _clean_keepalive(body)
    now = int(time.time())
    previous = store.get_keepalive(str(iid))
    chosen_due = values.pop("next_due_ts", None)
    if not values["enabled"]:
        store.save_keepalive_state(str(iid), {"next_due_ts": 0})
    elif chosen_due is not None:
        store.save_keepalive_state(str(iid), {"next_due_ts": chosen_due})
    elif not previous.get("enabled"):
        # Switched on without naming a date: run at the next opportunity rather than making
        # the user wait a whole interval to find out whether it works.
        store.save_keepalive_state(str(iid), {"next_due_ts": now})
    record = store.save_keepalive_config(str(iid), values)
    return {"keepalive": _keepalive_view(str(iid), record, now)}


@app.get("/api/keepalive/summary")
async def api_keepalive_summary():
    """One aggregate for the whole page: a bounded configured line set, so a per-line fan-out of four
    requests each would be pure overhead."""
    now = int(time.time())
    rows = []
    for inst in cfg.list_instances():
        iid = str(inst["id"])
        status = _cached_line_status(inst)
        record = await asyncio.to_thread(store.get_keepalive, iid)
        snapshot = await asyncio.to_thread(store.get_allowance, iid)
        recorded_since = await asyncio.to_thread(store.line_state_recorded_since, iid)
        span = _availability_window(now, recorded_since)
        segments = await asyncio.to_thread(store.line_state_timeline, iid, now - span, now)
        summary = store.line_state_summary(segments)
        rule = allowance.query_rule(inst, carrier_id.lookup(inst))
        expiry = allowance.parse_expiry_date(snapshot.get("valid_until"))
        carrier = carrier_id.lookup(inst) or {}
        # Whether this SIM is physically in the gateway right now. There are always more
        # configured lines than card slots, and a SIM that is out of the box cannot be sent
        # anything — offering it a keepalive switch would promise something undeliverable.
        # Its expiry still matters, though: an unused SIM is the one a carrier reclaims.
        # A running engine is holding the SIM by definition, and unlike the card table it
        # survives a control-plane restart: hub.cards is rebuilt by the PC/SC monitor, so for
        # the first seconds after a restart it is empty and every line would otherwise report
        # itself as out of the gateway.
        in_gateway = bool(await asyncio.to_thread(engine.is_running, iid)) or any(
            card.get("present") and (
                str(card.get("matched") or "") == iid
                or (inst.get("iccid") and str(card.get("iccid") or "") == str(inst["iccid"])))
            for card in hub.cards_list())
        rows.append({
            "instance": iid,
            "name": inst.get("name") or iid,
            "msisdn": inst.get("msisdn") or "",
            "country": inst.get("country") or "",
            "carrier": carrier.get("carrier_label") or carrier.get("name") or "",
            "enabled": bool(inst.get("enabled", True)),
            "in_gateway": in_gateway,
            "state": status.get("state"),
            "label": status.get("label"),
            "reason_code": status.get("reason_code"),
            "last_registered_ts": int(record.get("last_registered_ts") or 0),
            "uptime_ratio": summary.get("uptime_ratio"),
            "uptime_span_seconds": span,
            "allowance": snapshot,
            "days_to_expiry": ((expiry - datetime.now(_local_tz()).date()).days
                               if expiry else None),
            "has_query_rule": bool((rule or {}).get("effective")),
            "keepalive": _keepalive_view(iid, record, now),
        })
    return {"lines": rows, "now": now}


# ----------------------------- Voicemail -----------------------------
def _voicemail_dir(iid: str) -> str:
    return os.path.join(cfg.DATA_DIR, "instances", str(iid), "logs", "voicemail")


def _voicemail_file(iid: str, relative: str) -> str | None:
    """Resolve a stored path, refusing anything that escapes this line's own directory.

    The engine token proves an event came from *an* engine container, not that its arguments
    are sane. A recording path is a filename this process will later open and serve, so it is
    confined here rather than trusted.
    """
    root = os.path.realpath(os.path.join(cfg.DATA_DIR, "instances", str(iid), "logs"))
    full = os.path.realpath(os.path.join(root, str(relative or "")))
    if full != root and not full.startswith(root + os.sep):
        return None
    return full


def _voicemail_view(row: dict) -> dict:
    return {"id": row["id"], "instance": row["instance"], "peer": row["peer"],
            "ts": row["ts"], "duration_seconds": row["duration_seconds"],
            "size_bytes": row["size_bytes"], "listened": bool(row["listened"])}


def _remove_voicemail_files(iid: str, paths: list[str]) -> None:
    for relative in paths:
        full = _voicemail_file(iid, relative)
        if not full:
            continue
        try:
            os.remove(full)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.debug("could not remove voicemail %s: %r", relative, exc)


@app.get("/api/instances/{iid}/voicemails")
def api_voicemails(iid: str):
    _allowance_instance(iid)
    return {"voicemails": [_voicemail_view(r) for r in store.list_voicemails(str(iid))]}


@app.get("/api/instances/{iid}/voicemails/{vid}/audio")
def api_voicemail_audio(iid: str, vid: int):
    _allowance_instance(iid)
    row = store.get_voicemail(str(iid), int(vid))
    if not row:
        raise HTTPException(404, "no such voicemail")
    full = _voicemail_file(str(iid), row["path"])
    if not full or not os.path.isfile(full):
        raise HTTPException(404, "the recording is no longer on disk")
    # Inline, not an attachment: the point is to play it in the call log.
    return FileResponse(full, media_type="audio/wav",
                        headers={"Content-Disposition": "inline"})


@app.post("/api/instances/{iid}/voicemails/{vid}/listened")
async def api_voicemail_listened(iid: str, vid: int):
    _allowance_instance(iid)
    if not store.get_voicemail(str(iid), int(vid)):
        raise HTTPException(404, "no such voicemail")
    await asyncio.to_thread(store.set_voicemail_listened, str(iid), int(vid), True)
    await hub.broadcast({"type": "voicemail", "instance": str(iid), "listened": int(vid)})
    return {"ok": True}


@app.post("/api/instances/{iid}/voicemails/delete")
async def api_voicemails_delete(iid: str, body: dict):
    """Delete recordings: {ids:[...]} or {all:true}. The audio goes with the record."""
    _allowance_instance(iid)
    ids = None if (body or {}).get("all") else [int(i) for i in (body or {}).get("ids") or []]
    if ids is not None and not ids:
        raise HTTPException(422, "provide ids or all:true")
    paths = await asyncio.to_thread(store.delete_voicemails, str(iid), ids)
    await asyncio.to_thread(_remove_voicemail_files, str(iid), paths)
    await hub.broadcast({"type": "voicemail", "instance": str(iid), "deleted": len(paths)})
    return {"deleted": len(paths)}


# ----------------------------- Calls -----------------------------
@app.get("/api/instances/{iid}/calls")
def api_calls(iid: str):
    return {"calls": store.list_calls(iid)}


@app.post("/api/instances/{iid}/calls/delete")
async def api_calls_delete(iid: str, body: dict):
    """Delete call-log entries. Body: {ids:[...]} for specific calls or {all:true} to clear
    the whole log. Broadcasts a refresh so open Softphone views reload the list."""
    if body.get("all"):
        n = await asyncio.to_thread(store.clear_calls, iid)
    elif body.get("ids"):
        n = await asyncio.to_thread(store.delete_calls, iid, body["ids"])
    else:
        raise HTTPException(400, "provide ids or all")
    await hub.broadcast({"type": "call", "instance": str(iid), "deleted": n})
    return {"ok": True, "deleted": n}


async def place_call_on_line(iid: str, to: str, from_endpoint: str = "webrtc") -> dict:
    """Ring the browser endpoint and bridge it to `to` over IMS, logging the call."""
    ami = await hub.ami_for(iid)
    if not ami:
        return {"ok": False, "unavailable": True, "error": "instance not running"}
    res = await ami.originate(to, from_endpoint)
    store.add_call(iid, "out", to, status="ringing")
    return res


async def hangup_on_line(iid: str) -> dict:
    ami = await hub.ami_for(iid)
    if not ami:
        return {"ok": False, "unavailable": True, "error": "instance not running"}
    return await ami.hangup_all()


@app.post("/api/instances/{iid}/call")
async def api_call(iid: str, body: dict):
    result = await place_call_on_line(iid, body["to"], body.get("from_endpoint", "webrtc"))
    if result.pop("unavailable", False):
        raise HTTPException(409, result["error"])
    return result


@app.post("/api/instances/{iid}/hangup")
async def api_hangup(iid: str):
    result = await hangup_on_line(iid)
    if result.pop("unavailable", False):
        raise HTTPException(409, result["error"])
    return result


def _cellular_call_result_status(value: str) -> tuple[str, bool]:
    state = str(value or "").casefold()
    if state == "active":
        return "answered", False
    if state in {"dialing", "ringing-out"}:
        return "ringing", False
    if state in {"terminated", "ended", "idle"}:
        return "ended", True
    if state == "unknown":
        return "unknown", False
    return state or "unknown", False


def _sync_cellular_call_record(iid: str, state: str) -> dict | None:
    rec = store.get_open_call_for_transport(str(iid), "cellular")
    if not rec:
        return None
    status, ended = _cellular_call_result_status(state)
    store.update_call(rec["id"], status, ended=ended)
    rec["status"] = status
    if ended:
        rec["end_ts"] = int(time.time())
    return rec


@app.post("/api/instances/{iid}/cellular-call")
async def api_cellular_call(iid: str, body: dict):
    if not cfg.get_instance(str(iid)):
        raise HTTPException(404, "instance not found")
    number = str((body or {}).get("to") or "").strip()
    result = await asyncio.to_thread(
        cellular_call.dial, cfg.list_instances(), str(iid), number)
    if result.pop("unavailable", False):
        raise HTTPException(409, result.get("error") or "Cellular calling is unavailable")
    if result.get("ok") or result.get("uncertain"):
        rec = store.add_call(str(iid), "out", number,
                             status="unknown" if result.get("uncertain") else "ringing",
                             transport="cellular")
        result["record"] = rec
        await hub.broadcast({"type": "call", "instance": str(iid), "call": rec})
    return result


@app.get("/api/instances/{iid}/cellular-call/status")
async def api_cellular_call_status(iid: str):
    if not cfg.get_instance(str(iid)):
        raise HTTPException(404, "instance not found")
    result = await asyncio.to_thread(
        cellular_call.status, cfg.list_instances(), str(iid))
    if not result.get("unavailable"):
        rec = _sync_cellular_call_record(str(iid), result.get("status") or "")
        if rec:
            result["record"] = rec
    return result


@app.post("/api/instances/{iid}/cellular-call/hangup")
async def api_cellular_call_hangup(iid: str):
    if not cfg.get_instance(str(iid)):
        raise HTTPException(404, "instance not found")
    result = await asyncio.to_thread(
        cellular_call.hangup, cfg.list_instances(), str(iid))
    if result.pop("unavailable", False):
        raise HTTPException(409, result.get("error") or "Cellular calling is unavailable")
    if result.get("ok"):
        rec = _sync_cellular_call_record(str(iid), "ended")
        if rec:
            result["record"] = rec
            await hub.broadcast({"type": "call", "instance": str(iid), "call": rec})
    return result


@app.get("/api/instances/{iid}/softphone")
def api_softphone(iid: str, request: Request):
    """Provisioning for the browser softphone (JsSIP over the same-origin WebSocket relay)."""
    inst = cfg.get_instance(iid)
    if not inst:
        raise HTTPException(404, "no such instance")
    sip = inst.get("sip", {}) or {}
    wr = sip.get("webrtc", {}) or {}
    host = (request.headers.get("host") or "").split(":")[0] or request.url.hostname
    # Publish the same literal host address used for Asterisk ICE candidate rewriting.  The
    # browser uses it only to choose one of its already-gathered local RTP candidates, preventing
    # a Clash/Mihomo 198.18.0.0/15 adapter from becoming the SDP default media destination.
    media_host = cfg.ice_advertise_address(cfg.get_settings())
    return {
        "enabled": bool(wr.get("enable", True) and engine.is_running(iid)),
        "username": wr.get("username", "webrtc"),
        "password": wr.get("password", ""),
        # Same origin as the WebUI, so it works unchanged behind a reverse proxy.
        "ws_path": softphone_ws.path(iid),
        "host": host,
        "media_host": media_host,
        "realm": cfg.ims_realm(inst["mcc"], inst["mnc"]),
        "media_mode": "direct",
    }


@app.websocket("/api/instances/{iid}/softphone/ws")
async def ws_softphone(ws: WebSocket, iid: str):
    """The browser softphone's SIP-over-WebSocket, relayed to the line's engine.

    The session and the page's origin are checked by the gateway middleware before this runs
    (gate.py). Rejections close before accepting (the browser sees a failed handshake)."""
    inst = cfg.get_instance(iid)
    webrtc = ((inst or {}).get("sip") or {}).get("webrtc") or {}
    if not inst or not webrtc.get("enable", True) or \
            not softphone_ws.offers_sip(ws.headers.get("sec-websocket-protocol")):
        await ws.close(code=1008)
        return
    try:
        runtime = await asyncio.to_thread(engine.container_runtime, str(iid))
    except docker.errors.DockerException as exc:
        log.warning("softphone relay: cannot inspect engine %s: %s", iid, exc)
        await ws.close(code=1013)
        return
    if not runtime["running"] or not runtime["ip"]:
        await ws.close(code=1013)
        return
    await softphone_ws.relay(ws, softphone_ws.engine_url(runtime["ip"]))


# ----------------------------- engine event hook -----------------------------
# Q.850 causes that mean "the network would not act on this request" rather than "the call
# did not connect". Grouped rather than mapped one-to-one from SIP: Asterisk's SIP -> Q.850
# translation differs per response, but every cause here arrives from a 4xx/5xx saying the
# destination is unknown, malformed or unimplemented — which for a service code all mean the
# same thing to the operator, namely that this carrier will not serve the code.
SERVICE_CODE_UNSUPPORTED_CAUSES = {
    1,    # unallocated number          <- 404 Not Found: the carrier does not know this code
    28,   # invalid number format       <- 484 Address Incomplete
    58,   # bearer capability not available
    63,   # service or option not available
    79,   # service or option not implemented   <- 501 Not Implemented
    88,   # incompatible destination            <- 488 Not Acceptable Here
}


def _is_service_code(peer: str) -> bool:
    """A dialled string carrying '*' or '#' is supplementary-service or USSD signalling."""
    return any(ch in str(peer or "") for ch in "*#")


def _service_code_disposition(dialstatus: str, cause: int) -> str:
    """Score a service code (*21*<number>#, #225#) on its own scale rather than a call's.

    These are signalling, not conversation: there is no audio in either direction, so the
    call-shaped outcomes ('busy', 'no answer') would all misdescribe what happened. What is
    knowable here is only whether the carrier acted on the request. The response CONTENT — a
    balance, a divert status — rides in a USSD payload this gateway does not parse, so even an
    accepted code shows no text; see the USSI note in the changelog.
    """
    if dialstatus == "ANSWER":
        return "code accepted"
    if cause in SERVICE_CODE_UNSUPPORTED_CAUSES:
        return "code unsupported"
    if cause == 21:                     # 403/603 — the carrier got it and refused it
        return "code rejected"
    if dialstatus == "CANCEL":
        return "cancelled"
    # Everything else: the carrier reacted but said nothing decisive. Observed in the field are
    # cause 38 (network out of order, from SIP 503) and cause 127 (interworking, unspecified —
    # Asterisk's fallback when a response has no Q.850 mapping), plus cause 0 when nothing came
    # back at all. None of these distinguish "this carrier does not offer the code" from "it
    # could not serve it right now", so do NOT report them as unsupported — that would send the
    # operator chasing a permanent limitation that may just be a transient failure.
    return "code failed"


def _call_disposition(dialstatus: str, cause: int, direction: str = "out",
                      peer: str = "") -> str:
    """Map Asterisk DIALSTATUS + Q.850 hangupcause to a friendly outcome. No retry — a
    rejected/busy/no-answer call is simply recorded as such. Incoming and outgoing read the
    same DIALSTATUS differently: for an inbound call the Dial targets our local softphone, so
    BUSY/decline means WE declined and CANCEL/NOANSWER means we missed it. An outgoing service
    code is not a call and is scored separately."""
    if direction == "out" and _is_service_code(peer):
        return _service_code_disposition(dialstatus, cause)
    if dialstatus == "ANSWER":
        return "answered"
    if direction == "in":
        if dialstatus == "BUSY" or cause == 21:
            return "rejected"        # local softphone actively declined
        return "missed"              # remote hung up first, no answer, or rang out
    # outgoing
    if cause == 21:                     # 603 Decline — far end actively rejected
        return "rejected"
    if cause == 17 or dialstatus == "BUSY":
        return "busy"
    if dialstatus == "NOANSWER" or cause == 19:
        return "no answer"
    if dialstatus == "CANCEL":
        return "cancelled"
    if dialstatus in ("CONGESTION", "CHANUNAVAIL"):
        return "failed"
    # empty DIALSTATUS in the hangup handler => caller hung up before/while dialing.
    return (dialstatus.lower() if dialstatus else "cancelled")


@app.post("/api/engine/event")
async def api_engine_event(payload: dict):
    """Receives notify.py callbacks from engine containers."""
    iid = str(payload.get("instance", ""))
    event = payload.get("event", "")
    args = payload.get("args", [])
    if event == "sms_in" and len(args) >= 2:
        try:
            text = base64.b64decode(args[1]).decode(errors="replace")
        except Exception:
            text = args[1]
        sender = args[0] or ""
        # Drop inbound MESSAGEs that carry NO human-readable text (empty/whitespace body). Two
        # real sources produce these, and neither is a text the user should see:
        #   1. IMS-internal signalling: the carrier's IP-SM-GW / SMSC sends non-user MESSAGEs
        #      whose From is a bare private-IP SIP URI (e.g. <sip:10.183.150.10>).
        #   2. A non-text PDU whose user data happens to decode to nothing (seen from short-codes
        #      like 20023). Note this catches only the ones that decode to an EMPTY string —
        #      most binary payloads decode to a non-empty run of mojibake and are caught by the
        #      classifier below, which reads the PDU header instead of guessing from the body.
        # A genuine text always has a non-empty decoded body, so dropping on empty-body never
        # loses a real message. (An empty body with a normal sender is likewise nothing to show.)
        # A payload that was never meant to be read — 8-bit binary, message class 2 (addressed
        # to the SIM), TP-PID 0x7F — is filed away instead of becoming a message. Asterisk
        # unpacks 8-bit user data one byte per character, so without this check it reaches the
        # conversation view as a wall of mojibake (line 1 collected 16 from short-codes
        # 2942/2939 that way). This precedes the concatenation buffer on purpose: a binary
        # payload split across parts must not be text-joined, and its UDH — kept in the filed
        # row — still holds the triplet needed to piece the bytes back together later.
        # looks_binary() is the fallback for an engine image built before the header fields
        # existed, where args carries no TP-DCS to judge by.
        pdu = sms_pdu.parse_event_args(args)
        segment = _concat_triplet(args)
        sent_ts = sms_pdu.deliver_timestamp(pdu.tpdu_hex)
        if pdu.is_machine_payload or (not pdu.known and sms_pdu.looks_binary(text)):
            whole = sms_pdu.deliver_user_data(pdu.tpdu_hex)
            payload = whole.hex() if whole is not None else sms_pdu.body_to_hex(text)
            if segment and mms.is_wap_push_udh(pdu.udh_hex) and payload:
                # A WAP Push too long for one SMS: its parts are joined byte-for-byte before
                # anything can read it. The reaper files a group that never completes.
                ref, total, seq = segment
                group = await asyncio.to_thread(
                    store.add_sms_segment, iid, sender, ref, total, seq, payload,
                    sent_ts=sent_ts, with_meta=True, kind="wap")
                if group is None:
                    return {"ok": True, "buffered": f"{seq}/{total}"}
                payload, sent_ts, segment = "".join(group["bodies"]), group["sent_ts"], None
            result = await asyncio.to_thread(
                _ingest_binary_sms, iid, sender, bytes.fromhex(payload), transport="vowifi",
                sent_ts=sent_ts, pdu=pdu, segment=segment)
            # A filed payload only refreshes the page's count: the toast in the web UI keys on
            # a "message", and a payload nobody can read must not raise "SMS from …".
            if result:
                await _publish_binary_sms(result)
            if result and result.get("filed"):
                return {"ok": True, "stored": "binary", "id": result["filed"]["id"]}
            return {"ok": True, "stored": "mms"}
        # One part of a multi-part text: buffer it and wait for its siblings. The empty-body
        # rule below is deliberately NOT applied to a part — the sources it guards against
        # (IMS signalling, OTA payloads) never carry a concatenation header, whereas dropping
        # a part that decoded to nothing would leave the whole message forever incomplete.
        if segment:
            ref, total, seq = segment
            # A part can arrive long after its group was flushed incomplete (ten minutes
            # measured between segment 1 and segment 2 of one text crossing two networks).
            # Buffering it again would publish a second fragment of a message the thread
            # already shows, so it is folded back into that message first.
            late = await asyncio.to_thread(store.merge_late_sms_segment, iid, sender, ref,
                                           total, seq, text)
            if late is not None:
                if late["duplicate"]:
                    log.info("ignoring a repeat of part %d/%d from %s (ref %d) already in "
                             "message %d", seq, total, sender, ref, late["message_id"])
                    return {"ok": True, "merged": "duplicate"}
                rec = late["message"]
                log.info("late part %d/%d from %s (ref %d) merged into message %d — %s",
                         seq, total, sender, ref, late["message_id"],
                         "now complete" if late["complete"]
                         else f"{len(late['seqs'])}/{total} parts")
                if rec:
                    await hub.broadcast({"type": "sms", "instance": iid,
                                         "message": rec, "updated": True})
                    if late["complete"]:
                        await _publish_completed_sms(rec)
                return {"ok": True, "merged": f"{len(late['seqs'])}/{total}"}
            group = await asyncio.to_thread(store.add_sms_segment, iid, sender, ref, total,
                                            seq, text, sent_ts=sent_ts, with_meta=True)
            if group is None:
                log.info("buffered part %d/%d of a multi-part SMS from %s (ref %d)",
                         seq, total, sender, ref)
                return {"ok": True, "buffered": f"{seq}/{total}"}
            log.info("reassembled a %d-part SMS from %s (ref %d)", total, sender, ref)
            text, sent_ts = "".join(group["bodies"]), group["sent_ts"]
        elif not text.strip():
            log.info("dropping empty-body inbound SMS (internal signalling / binary/OTA "
                     "SIM message — no displayable text)")
            return {"ok": True, "dropped": "empty_body"}
        rec = await asyncio.to_thread(store.ingest_message, iid, "in", sender, text,
                                      transport="vowifi", sent_ts=sent_ts)
        if rec is None:
            # A carrier re-delivery, or the modem holding this SIM already imported its copy.
            log.info("inbound SMS from %s on line %s is already stored — not shown twice",
                     sender, iid)
            return {"ok": True, "duplicate": True}
        await _publish_incoming_sms(rec)
    elif event == "sms_out" and len(args) >= 2:
        pass  # already stored by the send path
    elif event == "call_in":
        # Log inbound calls even when the caller withholds/omits their number (peer "") so an
        # anonymous call still gets a record that the 'h' disposition can finalize. The IMS
        # delivers one INVITE several times (VoLTE preconditions / GRUU fork / retransmit),
        # firing call_in more than once per call — both while the record is still open AND as a
        # trailing retransmit a few seconds AFTER it was finalized. add_call_deduped coalesces
        # both into the single record so no ghost 'ringing' row is left behind.
        peer = args[0] if args else ""
        rec = store.add_call_deduped(iid, "in", peer, status="ringing")
        await hub.broadcast({"type": "call", "instance": iid, "call": rec})
        # Push-notify ONCE per real inbound call. IMS re-delivers call_in several times for
        # one call (VoLTE preconditions / GRUU fork / retransmit); add_call_deduped folds
        # them into a single record, so key the notification on that record id. An anonymous
        # first event ('') whose number arrives on a later duplicate would push before the
        # number is known — so only notify once we have the peer, or after ~4s if it stays
        # anonymous (caller genuinely withheld it).
        cid = rec.get("id")
        if cid is not None and cid not in hub._pushed_calls:
            if peer or int(time.time()) - int(rec.get("start_ts", 0)) >= 4:
                hub._pushed_calls.add(cid)
                if len(hub._pushed_calls) > 512:      # bound the dedupe set
                    hub._pushed_calls = set(list(hub._pushed_calls)[-256:])
                _dispatch_push(notify_push.EV_INCOMING_CALL, iid, rec.get("peer") or peer)
    elif event == "call_out" and args:
        rec = store.add_call(iid, "out", args[0], status="dialing")
        await hub.broadcast({"type": "call", "instance": iid, "call": rec})
    elif event == "call_result" and args:
        # New form: call_result <direction> <peer> <dialstatus> <cause> (fired from the 'h'
        # hangup handler for BOTH directions). Legacy form: call_result <peer> <dialstatus>
        # <cause> (outgoing only) — kept for engines running an older dialplan.
        if args[0] in ("in", "out"):
            direction = args[0]
            to = args[1] if len(args) > 1 else ""
            dialstatus = (args[2] if len(args) > 2 else "").upper()
            cause = int(args[3]) if len(args) > 3 and str(args[3]).isdigit() else 0
        else:
            direction = "out"
            to = args[0]
            dialstatus = (args[1] if len(args) > 1 else "").upper()
            cause = int(args[2]) if len(args) > 2 and str(args[2]).isdigit() else 0
        disp = _call_disposition(dialstatus, cause, direction, to)
        rec = store.update_last_call(iid, direction, to, disp)
        if not rec and to:
            # The dialplan fires call_out and call_result from separate backgrounded
            # notify.py processes ('&'), so nothing orders them. On a call that lasts under a
            # second — a dialled service code answered on the BYE does exactly that — the
            # result can land BEFORE the record it is meant to close, and used to be dropped
            # silently, stranding the call on 'dialing' forever. call_out is already on its
            # way, so wait for it.
            #
            # Match the EXACT peer while waiting. Falling back to "the latest open call" in
            # here would attach this verdict to a DIFFERENT call that merely happens to be
            # open — dialling two codes in quick succession made a #225# record carry a
            # *#21# outcome, because #225# was the only open record when *#21#'s result
            # overtook its own call_out.
            for _ in range(15):
                await asyncio.sleep(0.2)
                rec = store.update_last_call(iid, direction, to, disp)
                if rec:
                    log.info("call_result for %s arrived before its record; applied on retry",
                             to)
                    break
        if not rec and to:
            # Only now, with the ordering window spent: 'h' can lose the number to a
            # masquerade, so finalize the latest open call of this direction rather than
            # leaving it stuck on dialing forever.
            rec = store.update_last_call(iid, direction, None, disp)
        if rec:
            await hub.broadcast({"type": "call", "instance": iid, "call": rec})
            # A call nobody answered is worth a notification; one the user actively declined
            # is not — they were there and said no. Dedupe on the record id, not on the
            # event: the retry loop above and the peerless fallback can both re-enter with
            # the same verdict for one call.
            if direction == "in" and disp == "missed":
                cid = rec.get("id")
                if cid is not None and cid not in hub._pushed_missed:
                    hub._pushed_missed.add(cid)
                    if len(hub._pushed_missed) > 512:      # bound the dedupe set
                        hub._pushed_missed = set(list(hub._pushed_missed)[-256:])
                    asyncio.create_task(_push_missed_call(
                        iid, cid, rec.get("peer") or to))
    elif event == "voicemail_new" and args:
        # args: <peer> <absolute path inside the container> [seconds]
        peer = args[0] if args else ""
        raw = args[1] if len(args) > 1 else ""
        seconds = int(args[2]) if len(args) > 2 and str(args[2]).lstrip("-").isdigit() else 0
        # The container writes to /logs/voicemail/…; the manager sees the same bytes under
        # the instance's own logs directory. Keep only the part below /logs so the stored
        # path stays valid across container rebuilds and host data moves.
        relative = str(raw).split("/logs/", 1)[-1].lstrip("/")
        if not relative.startswith("voicemail/"):
            relative = os.path.join("voicemail", os.path.basename(relative))
        full = _voicemail_file(iid, relative)
        if not full or not os.path.isfile(full):
            log.warning("voicemail event for %s references an unusable path %r", iid, raw)
            return {"ok": False, "error": "recording not found"}
        size = os.path.getsize(full)
        if size <= 0:
            # Record() with the k option writes a header even when the caller hung up before
            # speaking; an empty file is not a message and should not raise a notification.
            os.remove(full)
            return {"ok": True, "dropped": "empty_recording"}
        rec, evicted = await asyncio.to_thread(
            store.add_voicemail, iid, peer, relative, max(0, seconds), size)
        if evicted:
            await asyncio.to_thread(_remove_voicemail_files, iid, evicted)
        call = await asyncio.to_thread(store.link_voicemail_to_call, iid, peer, rec["id"])
        await hub.broadcast({"type": "voicemail", "instance": iid,
                             "voicemail": _voicemail_view(rec)})
        if call:
            await hub.broadcast({"type": "call", "instance": iid, "call": call})
        minutes, secs = divmod(max(0, seconds), 60)
        # The number and the length, never the audio: a push channel is not a place to put a
        # recording of somebody's voice.
        _dispatch_push(notify_push.EV_VOICEMAIL, iid, peer,
                       f"来自 {peer or '未知号码'} 的语音留言，时长 {minutes}:{secs:02d}。"
                       "请在控制台收听。")
        return {"ok": True, "voicemail": rec["id"]}
    elif event == "ussd" and args:
        # A carrier answers a service code in signalling rather than audio (T-Mobile puts it
        # on the BYE), so this is reported by a hangup handler on the carrier's own leg —
        # the caller's leg, where call_result comes from, never sees the payload.
        peer = args[0] if args else ""
        reply = ussd.parse(args[1] if len(args) > 1 else "")
        if reply:
            rec = store.set_ussd_for_peer(iid, peer, reply["text"])
            if not rec:
                # Same race as call_result above: this is fired from the carrier leg's hangup
                # handler and can beat call_out to the manager.
                for _ in range(15):
                    await asyncio.sleep(0.2)
                    rec = store.set_ussd_for_peer(iid, peer, reply["text"])
                    if rec:
                        break
            if rec:
                await hub.broadcast({"type": "call", "instance": iid, "call": rec})
    elif event == "cp_mode_resolved" and args:
        # CP auto-discovery success: the engine found the address family (v6/v4/dual) that yields a
        # usable PDN on this carrier. Repin the line from 'auto' to the resolved family so it stops
        # re-walking the ladder on future starts (fast, deterministic), and record that it was
        # auto-detected. Only acts on an auto line; a pinned line ignores a stray report.
        resolved = (args[0] or "").strip().lower()
        if resolved in ("v6", "v4", "dual"):
            inst = cfg.get_instance(iid)
            if inst and cfg.normalize_cp_mode(inst.get("cp_mode", "")) == "auto":
                try:
                    cfg.upsert_instance({"id": iid, "cp_mode": resolved, "cp_mode_source": "auto"})
                    log.info("instance %s: CP auto-discovery resolved to %s (repinned)", iid, resolved)
                except Exception as e:  # noqa
                    log.warning("cp_mode_resolved persist failed for %s: %r", iid, e)
            await hub.broadcast({"type": "engine", "instance": iid, "event": event, "args": args})
    else:
        await hub.broadcast({"type": "engine", "instance": iid, "event": event, "args": args})
    # real-time: any tunnel/registration transition triggers an immediate status push
    if event in ("tunnel_up", "tunnel_down", "pcscf", "registered", "unregistered"):
        asyncio.create_task(push_status(iid))
    return {"ok": True}


async def push_status(iid: str):
    """Compute + broadcast status for a single instance immediately (event-driven)."""
    inst = cfg.get_instance(iid)
    if not inst:
        return
    try:
        runtime = await hub.runtime.get(iid)
        ami = await hub.ami_for(iid, runtime)
        st = await status_mod.compute(inst, ami, runtime)
        st = _with_status_activity(
            iid, apply_health(iid, inst, st, runtime.get("container_id")))
        hub.status_cache[str(iid)] = st
        hub.status_sampled_at[str(iid)] = time.monotonic()
        await hub.broadcast({"type": "status", "instance": str(iid), **st})
    except Exception as e:  # noqa
        log.debug("push_status error: %r", e)


MISSED_CALL_VOICEMAIL_GRACE_SECONDS = 4.0


def _voicemail_enabled(inst: dict) -> bool:
    """Resolve the same per-line-over-global order config.render_instance_json uses."""
    sip = (inst or {}).get("sip") or {}
    if "vm_enabled" in sip:
        return bool(sip["vm_enabled"])
    return bool(cfg.get_settings().get("vm_enabled", False))


async def _push_missed_call(iid: str, call_id: int, peer: str) -> None:
    """Announce a missed call — unless the caller left a message.

    "You have a 0:42 message from X" already says everything "you missed a call from X" says,
    so sending both makes one event buzz the user's phone twice. The dialplan starts
    voicemail_new before the 'h' handler starts call_result, but both are backgrounded
    processes and neither orders the other, so this waits briefly for the recording to be
    filed rather than assuming it already has been.
    """
    try:
        if _voicemail_enabled(cfg.get_instance(iid) or {}):
            deadline = time.monotonic() + MISSED_CALL_VOICEMAIL_GRACE_SECONDS
            while True:
                if await asyncio.to_thread(store.call_has_voicemail, iid, call_id):
                    return
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.3)
        _dispatch_push(notify_push.EV_MISSED_CALL, iid, peer)
    except Exception as exc:  # noqa
        log.debug("missed-call push failed instance=%s: %r", iid, exc)


def _harvest_allowance_reply(iid: str, sender: str) -> None:
    """Let an inbound SMS settle an allowance query that is still waiting for its answer.

    allowance.reconcile() is otherwise only reached from GET /allowance, i.e. it needs a
    browser polling the page. A query started with no page open — by the scheduler, or by a
    user who navigated away — would never be read, and would expire two minutes later as if
    the carrier had never replied.
    """
    try:
        query = store.latest_allowance_query(str(iid))
        if not query or query.get("status") not in {"pending", "sent", "unknown"}:
            return
        if str(query.get("recipient") or "") != str(sender or ""):
            return
        if int(time.time()) - int(query["started_ts"]) > allowance.QUERY_WINDOW_SECONDS:
            return
        allowance.reconcile(str(iid))
    except Exception as exc:  # noqa
        log.debug("allowance harvest failed instance=%s: %r", iid, exc)


def _dispatch_push(event: str, iid: str, source: str, text: str | None = None):
    """Fire outbound push notifications for an incoming event, off the
    event path so a slow endpoint can't stall engine-event handling. No-op unless a channel
    is enabled for this event."""
    inst = cfg.get_instance(iid)
    if not inst:
        return
    settings = cfg.get_settings()
    wh = settings.get("webhook") or {}
    tg = settings.get("telegram") or {}
    pp = settings.get("pushplus") or {}
    if not notify_push.has_enabled_channel(settings, event):
        return
    asyncio.create_task(
        asyncio.to_thread(notify_push.dispatch, settings, event, inst, source, text))




# ----------------------------- eSIM / LPA (lpac) -----------------------------
@app.get("/api/esim/status")
async def api_esim_status():
    """Whether lpac is installed and basic settings."""
    settings = cfg.get_settings().get("esim") or {}
    bin_path = lpa.lpac_bin()
    return {
        "available": lpa.lpac_available(),
        "lpac_bin": bin_path,
        "download_timeout": int(settings.get("download_timeout") or 300),
        "auto_process_notifications": bool(settings.get("auto_process_notifications", True)),
        "busy_readers": list(hub.lpa_busy.keys()),
    }


# ---------------------------------------------------------------- eSIM chip cache
# Last successful chip read per eUICC (keyed by EID), persisted in the data dir so every
# browser/session can show the profile list — and switch profiles — without stopping a
# running line for a fresh exclusive read. Entries are matched to the inserted card via the
# ICCIDs of their profiles (the card monitor reads the active ICCID without exclusivity).
_ESIM_CACHE_PATH = os.path.join(cfg.DATA_DIR, "esim-chip-cache.json")


def _esim_cache_load() -> dict:
    doc = _read_json_file(_ESIM_CACHE_PATH)
    if isinstance(doc, dict):
        for entry in doc.values():
            for se in entry.get("ses") or []:
                for profile in se.get("profiles") or []:
                    status = profile.get("notification_status") or {}
                    if (status.get("state") == "pending"
                            and status.get("reason_code") in {"flight_mode", "baseband_initialization"}):
                        continue
                    if (status.get("state") in {"pending", "processing"}
                            and time.time() - float(status.get("updated_at") or 0) > 180):
                        # A restarted Control cannot leave an old attempt spinning forever.
                        profile["notification_status"] = {
                            **status, "state": "failed", "reason_code": "notification_timeout"}
    return doc if isinstance(doc, dict) else {}


def _esim_cache_write(data: dict):
    tmp = _ESIM_CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, _ESIM_CACHE_PATH)


_esim_cache_lock = threading.RLock()


def _esim_cache_transaction(function):
    @wraps(function)
    def locked(*args, **kwargs):
        with _esim_cache_lock:
            return function(*args, **kwargs)
    return locked


@_esim_cache_transaction
def _esim_cache_store(ses: list, imei: str):
    eid = next((str(se.get("eid")) for se in ses if se.get("eid")), "")
    # Only a fully successful read may overwrite the cache — a partial/failed load would
    # replace a good profile list with an empty one.
    if not eid or any(se.get("error") for se in ses):
        return
    data = _esim_cache_load()
    checked_at = time.time()
    # A live profile-list read has no delivery status. Retain the independently
    # confirmed outcome for the same eUICC/SE/profile, including in this response.
    previous = {(str(se.get("id") or ""), str(p.get("iccid") or "").strip()): p.get("notification_status")
                for se in (data.get(eid) or {}).get("ses") or []
                for p in se.get("profiles") or []}
    previous_recovery = {
        (str(se.get("id") or ""), p.get("iccid")): p.get("recovery_status")
        for se in (data.get(eid) or {}).get("ses") or []
        for p in se.get("profiles") or []}
    previous_operation = {
        (str(se.get("id") or ""), p.get("iccid")): p.get("operation_status")
        for se in (data.get(eid) or {}).get("ses") or []
        for p in se.get("profiles") or []}
    previous_labels = {
        (str(se.get("eid") or ""), str(se.get("id") or ""), p.get("iccid")): p.get("local_label", "")
        for se in (data.get(eid) or {}).get("ses") or []
        for p in se.get("profiles") or []}
    for se in ses:
        notification_checked_at = float(se.get("notifications_checked_at") or 0)
        pending_iccids = None
        if se.get("notifications_loaded") is True and notification_checked_at > 0:
            notes = se.get("notifications") or []
            # One unattributed entry could belong to any profile on this SE.
            if all(isinstance(item, dict) and str(item.get("iccid") or "").strip() for item in notes):
                pending_iccids = {str(item["iccid"]).strip() for item in notes}
        for profile in se.get("profiles") or []:
            profile["local_label"] = previous_labels.get(
                (str(se.get("eid") or ""), str(se.get("id") or ""), profile.get("iccid")), "")
            iccid = str(profile.get("iccid") or "").strip()
            status = previous.get((str(se.get("id") or ""), iccid))
            if (pending_iccids is not None and iccid not in pending_iccids
                    and notification_checked_at >= float((status or {}).get("updated_at") or 0)):
                # Keep a timestamped empty result so late events cannot resurrect it.
                profile["notification_status"] = {
                    "state": "empty", "stage": "notification_list",
                    "updated_at": notification_checked_at,
                }
            elif status:
                profile["notification_status"] = status
            recovery = previous_recovery.get((str(se.get("id") or ""), profile.get("iccid")))
            if recovery:
                profile["recovery_status"] = recovery
            operation = previous_operation.get((str(se.get("id") or ""), profile.get("iccid")))
            if operation:
                # A fresh profile list is the card's authoritative outcome for an earlier
                # uncertain enable.  Keep the original diagnostic for audit, but stop
                # presenting it as a current error once the card confirms either state.
                profile["operation_status"] = _esim_resolve_enable_operation(
                    operation, profile.get("profileState"), checked_at)
    # Profiles/chip metadata remain useful while a line owns the reader, but the pending
    # notification list is transient: automatic delivery can remove it moments after this
    # snapshot. Persisting it made an already-sent installation result reappear after every
    # page load, so notifications are live-read/WS state only.
    cached_ses = [{**se, "notifications": [], "notifications_loaded": False} for se in ses]
    data[eid] = {"ses": cached_ses, "imei": imei or "", "ts": checked_at}
    _esim_cache_write(data)


def _esim_cache_for_iccid(iccid: str) -> dict | None:
    if not iccid:
        return None
    matches = [entry for entry in _esim_cache_load().values()
               if any(p.get("iccid") == iccid for se in entry.get("ses") or []
                      for p in se.get("profiles") or [])]
    # A duplicated identity across cached eUICCs is not evidence of which SE is present.
    return matches[0] if len(matches) == 1 else None


@_esim_cache_transaction
def _esim_set_local_label(eid: str, se_id: str, iccid: str, label: str):
    """Update only a previously read exact eUICC/SE/profile, without PC/SC access."""
    data = _esim_cache_load()
    matches = [profile for entry in data.values() for se in entry.get("ses") or []
               if str(se.get("eid") or "") == eid and str(se.get("id") or "") == se_id
               for profile in se.get("profiles") or [] if profile.get("iccid") == iccid]
    if len(matches) != 1:
        raise HTTPException(409, {"code": "profile_cache_unconfirmed",
                                 "message": "The cached eSIM profile could not be identified."})
    matches[0]["local_label"] = label
    # A local edit must not advance the timestamp of the last actual card read.
    _esim_cache_write(data)


@app.post("/api/esim/profiles/{iccid}/label")
async def api_esim_local_label(iccid: str, body: dict):
    label, eid, se_id = body.get("label"), body.get("eid"), body.get("se_id")
    if (not isinstance(label, str) or len(label) > 120
            or any(ord(char) < 32 or ord(char) == 127 for char in label)):
        raise HTTPException(400, "Local note must be at most 120 characters without control characters.")
    if not isinstance(eid, str) or not eid or not isinstance(se_id, str) or not se_id:
        raise HTTPException(400, "An eUICC and SE are required for a local note.")
    label = label.strip()
    await asyncio.to_thread(_esim_set_local_label, eid, se_id, iccid, label)
    return {"ok": True, "local_label": label}


@_esim_cache_transaction
def _esim_cache_update_profile(iccid: str, *, state: str | None = None,
                               nickname: str | None = None, remove: bool = False,
                               notification_status: dict | None = None,
                               recovery_status: dict | None = None,
                               operation_status: dict | None = None):
    """Mirror a successful enable/disable/delete/nickname onto the cached view."""
    data = _esim_cache_load()
    changed = False
    for entry in data.values():
        entry_changed = False
        for se in entry.get("ses") or []:
            profiles = se.get("profiles") or []
            hit = next((p for p in profiles if p.get("iccid") == iccid), None)
            if hit is None:
                continue
            if remove:
                se["profiles"] = [p for p in profiles if p.get("iccid") != iccid]
            else:
                if state == "enabled":
                    for p in profiles:
                        if str(p.get("profileState") or "").lower() == "enabled":
                            p["profileState"] = "disabled"
                if state is not None:
                    hit["profileState"] = state
                if nickname is not None:
                    hit["profileNickname"] = nickname
                if notification_status is not None:
                    hit["notification_status"] = notification_status
                if recovery_status is not None:
                    hit["recovery_status"] = recovery_status
                if operation_status is not None:
                    hit["operation_status"] = operation_status
            changed = True
            entry_changed = True
        if entry_changed and (operation_status is None or state is not None
                              or nickname is not None or remove
                              or notification_status is not None or recovery_status is not None):
            entry["ts"] = time.time()
    if changed:
        _esim_cache_write(data)


async def _esim_profile_operation_result(iccid: str, error: dict | None = None):
    """Retain our closed LPA result across a reader generation change or page reload."""
    status = {"state": "failed" if error else "success", "updated_at": time.time()}
    if error:
        status["error"] = error
    try:
        await asyncio.to_thread(_esim_cache_update_profile, iccid, operation_status=status)
    except OSError as exc:
        # Persistence failure must neither hide the card result nor replay its write.
        log.warning("could not persist eSIM operation result error=%s", type(exc).__name__)


def _esim_enable_operation_failed(status: dict | None) -> bool:
    if not isinstance(status, dict) or status.get("state") != "failed":
        return False
    error = status.get("error") or {}
    if not isinstance(error, dict):
        return False
    diagnostic = error.get("diagnostic") or {}
    return (error.get("code") == "profile_enable_unconfirmed"
            or (isinstance(diagnostic, dict)
                and diagnostic.get("step") == "es10c_enable_profile"))


def _esim_resolve_enable_operation(status: dict | None, profile_state, resolved_at: float | None = None):
    """Retain an enable diagnostic while hiding it after a fresh card-state proof."""
    if not _esim_enable_operation_failed(status):
        return status
    state = str(profile_state or "").lower()
    if state not in {"enabled", "disabled"}:
        return status
    now = float(resolved_at or time.time())
    return {
        **status,
        "state": "resolved",
        "resolved_at": now,
        "failed_at": status.get("updated_at"),
        "resolution": "enabled_profile_verified" if state == "enabled"
        else "profile_disabled_verified",
        "updated_at": now,
    }


async def _esim_profile_operation_resolved(iccid: str):
    """Keep the failed command for audit, but record a later verified enabled outcome."""
    entry = await asyncio.to_thread(_esim_cache_for_iccid, iccid)
    for se in (entry or {}).get("ses") or []:
        for profile in se.get("profiles") or []:
            status = profile.get("operation_status") or {}
            if profile.get("iccid") == iccid and _esim_enable_operation_failed(status):
                await asyncio.to_thread(_esim_cache_update_profile, iccid,
                    operation_status=_esim_resolve_enable_operation(status, "enabled"))


@_esim_cache_transaction
def _esim_cache_remove_notifications(
    iccid: str,
    se_id: str | None,
    seq: int | None = None,
) -> bool:
    """Mirror a confirmed eUICC notification removal onto the persisted cached view.

    The cache is located through a profile ICCID from the same physical eUICC.  ``seq=None``
    means lpac processed every pending notification for the selected SE; otherwise only the
    one sequence number is removed.  No notification address or subscriber identity is ever
    published in the live update.
    """
    if not iccid:
        return False
    data = _esim_cache_load()
    changed = False
    for entry in data.values():
        ses = entry.get("ses") or []
        if not any(
            profile.get("iccid") == iccid
            for se in ses
            for profile in (se.get("profiles") or [])
        ):
            continue
        touched = False
        for se in ses:
            if se_id and str(se.get("id") or "") != str(se_id):
                continue
            current = se.get("notifications") or []
            if seq is None:
                remaining = []
                for profile in se.get("profiles") or []:
                    profile.pop("notification_status", None)
            else:
                remaining = [
                    item for item in current
                    if str(item.get("seqNumber", item.get("seq", ""))) != str(seq)
                ]
            if remaining != current:
                se["notifications"] = remaining
                changed = True
            touched = True
        if touched:
            entry["ts"] = time.time()
            changed = True
    if changed:
        _esim_cache_write(data)
    return changed


async def _esim_notifications_changed(
    reader: str,
    cache_iccid: str,
    se_id: str | None,
    seq: int | None = None,
    *,
    event: str = "processed",
    generation: int | None = None,
) -> float:
    """Update the server cache and remove the same notification from open browser views."""
    if generation is None:
        generation = (hub.cards.get(reader) or {}).get("generation")
    await asyncio.to_thread(_esim_cache_remove_notifications, cache_iccid, se_id, seq)
    payload = {"type": "esim_notifications", "reader": reader,
               "se_id": str(se_id or ""), "event": event, "generation": generation,
               "updated_at": time.time()}
    if seq is not None:
        payload["seq"] = int(seq)
    await hub.broadcast(payload)
    return payload["updated_at"]


def _esim_notifications_processed_callback(
    reader: str,
    cache_iccid: str,
    se_id: str | None,
):
    """Return a callback lpac invokes only after send-and-autoremove succeeds."""
    generation = (hub.cards.get(reader) or {}).get("generation")
    async def processed():
        await _esim_notifications_changed(reader, cache_iccid, se_id, generation=generation)

    return processed


def _esim_notification_status_callback(reader: str, iccid: str):
    async def report(status: dict):
        # Publish only a closed summary, never lpac errors or notification endpoints.
        state = str(status.get("state") or "")
        if state not in {"pending", "processing", "processed", "failed", "disabled"}:
            return
        reason = str(status.get("reason_code") or "")
        if reason not in {"reader_busy", "card_unavailable", "notification_timeout",
                          "reader_unavailable", "process_error", "network_transport",
                          "remote_rejected", "interrupted", "unknown_error",
                          "flight_mode", "baseband_initialization"}:
            reason = ""
        value = {"state": state, "reason_code": reason,
                 "attempts": min(3, max(0, int(status.get("attempts") or 0))),
                 "stage": "notification_process",
                 "elapsed_ms": min(45_000, max(0, int(status.get("elapsed_ms") or 0))),
                 "updated_at": time.time()}
        try:
            await asyncio.to_thread(_esim_cache_update_profile, iccid, notification_status=value)
        except OSError as exc:
            log.warning("could not persist eSIM notification status error=%s", type(exc).__name__)
        # This belongs to the profile, not the old card-monitor generation at enable time.
        await hub.broadcast({"type": "esim_notification_status", "reader": reader,
                             "iccid": iccid, "notification_status": value})
        return value
    return report


@app.get("/api/esim/chip/cached")
async def api_esim_chip_cached(reader_index: int = 0, reader: str | None = None):
    """Cached chip view for the card in this reader — never touches the card, so it is safe
    while a VoWiFi line holds the reader."""
    name, idx = await asyncio.to_thread(_esim_resolve_reader, reader_index, reader)
    iccid = _current_reader_iccid(name)
    if not iccid:
        return {"ok": True, "cached": False, "reader": name, "reader_index": idx}
    entry = await asyncio.to_thread(_esim_cache_for_iccid, iccid)
    if not entry:
        return {"ok": True, "cached": False, "reader": name, "reader_index": idx}
    # Also sanitize caches written by an older release. Pending notifications cannot be
    # confirmed without touching the card and must never be presented as current cached state.
    # A saved profile list is not a fresh active-profile assertion. Only calibrate the
    # unique SE containing this directly verified ICCID; other SEs remain unknown.
    ses = entry.get("ses") or []
    matches = [se for se in ses if any(p.get("iccid") == iccid
                                     for p in se.get("profiles") or [])]
    unique = len(matches) == 1 and bool(matches[0].get("eid"))
    cache_read_at = float(entry.get("ts") or 0)
    cached_ses = []
    for se in ses:
        confirmed = unique and se is matches[0]
        profiles = []
        for p in se.get("profiles") or []:
            profile = {**p, "cachedProfileState": p.get("profileState"),
                       "profileState": ("enabled" if p.get("iccid") == iccid else "disabled")
                       if confirmed else "unknown"}
            operation = p.get("operation_status")
            if (cache_read_at > 0 and isinstance(operation, dict)
                    and float(operation.get("updated_at") or 0) <= cache_read_at):
                # Caches written by older releases may still carry a failed enable after a
                # later read proved the profile state. Normalize only the returned snapshot;
                # the stored diagnostic remains untouched for audit and future migration.
                profile["operation_status"] = _esim_resolve_enable_operation(
                    operation, p.get("profileState"), cache_read_at)
            profiles.append(profile)
        cached_ses.append({**se, "notifications": [], "notifications_loaded": False, "profiles": profiles,
                           "active_state_verified": confirmed})
    return {"ok": True, "cached": True, "reader": name, "reader_index": idx,
            "ses": cached_ses, "active_state_verified": unique,
            "generation": (hub.cards.get(name) or {}).get("generation"),
            "imei": entry.get("imei") or "",
            "ts": entry.get("ts") or 0}


async def _esim_with_maintenance(name, idx, body, operation):
    switch_key, hardware_id = _esim_switch_identity(name)
    lock = hub.esim_switch_lock(switch_key)
    if lock.locked():
        raise HTTPException(409, "an eSIM operation is already running on this device")
    async with lock:
        names = _esim_modem_reader_names(name, hardware_id) if hardware_id else [name]
        if any(hub.lpa_busy.get(reader) for reader in names):
            raise HTTPException(409, "an eSIM operation is already running on this device")
        maintenance = {}
        for reader in names:
            hub.lpa_busy[reader] = True
        cancelled = False
        error = None
        try:
            await _esim_await_owned(_esim_pause_for_operation(name, idx, names, body, maintenance))
            result = await operation(maintenance)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except HTTPException as exc:
            error = exc
        finally:
            recovery = await _esim_await_owned(
                _esim_finish_operation(maintenance, names, cancelled=cancelled))
        outcome = {"line_recovery": recovery,
                   "generation": (hub.cards.get(name) or {}).get("generation")}
        if error:
            detail = error.detail if isinstance(error.detail, dict) else {"message": error.detail}
            error.detail = {**detail, **outcome}
            raise error
        return {**result, **outcome}


async def _esim_server_owned(coro):
    task = asyncio.create_task(coro)
    esim_download_tasks.add(task)
    task.add_done_callback(esim_download_tasks.discard)
    # Retain both task ownership and exceptions when the HTTP client disconnects.
    task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
    return await asyncio.shield(task)


async def _esim_read_operation(body: dict):
    name, idx = await asyncio.to_thread(
        _esim_resolve_reader, body.get("reader_index", 0), body.get("reader"))

    async def read(maintenance):
        maintenance["mark_pending"] = True
        payload = await _esim_await_owned(
            _esim_run(name, idx, lpa.load_all_ses(name, idx), keep_busy=True))
        ses = payload.get("ses") or []
        await asyncio.to_thread(_esim_cache_store, ses, _esim_imei_for_reader(name))
        if not maintenance.get("stopped"):
            info = await _esim_await_owned(_esim_refresh_card(name, idx, auto_start=False))
            maintenance["identity_ready"] = info.get("identity_state") == "confirmed"
        return {"ok": True, "ses": ses}

    result = await _esim_with_maintenance(name, idx, body, read)
    return {**result, "imei": _esim_imei_for_reader(name)}


@app.post("/api/esim/chip/read")
async def api_esim_read(body: dict):
    return await _esim_server_owned(_esim_read_operation(body))


@app.get("/api/esim/chip")
async def api_esim_chip(reader_index: int = 0, reader: str | None = None):
    """Load chip info for every SE on the card (dual SE → two entries)."""
    name, idx = await asyncio.to_thread(_esim_resolve_reader, reader_index, reader)
    running = await asyncio.to_thread(_find_running_by_reader, name)
    payload = await _esim_run(name, idx, lpa.load_all_ses(name, idx))
    ses = payload.get("ses") or []
    await asyncio.to_thread(_esim_cache_store, ses, _esim_imei_for_reader(name))
    if await _reconcile_vpcd_card_identity(name, idx):
        await hub.broadcast({"type": "cards", "cards": _client_cards()})
    # Backward-compatible single-chip view = first SE that loaded successfully.
    primary = next((s for s in ses if s.get("chip")), ses[0] if ses else None)
    return {
        "ok": True,
        "reader": name,
        "reader_index": idx,
        "dual": bool(payload.get("dual")),
        "ses": ses,
        "chip": (primary or {}).get("chip"),
        "imei": _esim_imei_for_reader(name),
        "line_running": bool(running),
        "matched_instance": running["id"] if running else (hub.cards.get(name) or {}).get("matched"),
    }


@app.get("/api/esim/profiles")
async def api_esim_profiles(reader_index: int = 0, reader: str | None = None):
    """List profiles grouped per SE (same load as chip — prefer /api/esim/chip for full view)."""
    name, idx = await asyncio.to_thread(_esim_resolve_reader, reader_index, reader)
    running = await asyncio.to_thread(_find_running_by_reader, name)
    payload = await _esim_run(name, idx, lpa.load_all_ses(name, idx))
    ses = payload.get("ses") or []
    flat = []
    for se in ses:
        flat.extend(se.get("profiles") or [])
    return {
        "ok": True,
        "reader": name,
        "reader_index": idx,
        "dual": bool(payload.get("dual")),
        "ses": ses,
        "profiles": flat,
        "imei": _esim_imei_for_reader(name),
        "line_running": bool(running),
        "matched_instance": running["id"] if running else (hub.cards.get(name) or {}).get("matched"),
        "lpa_busy": bool(hub.lpa_busy.get(name)),
    }


@app.post("/api/esim/profiles/{iccid}/enable")
async def api_esim_enable(iccid: str, body: dict | None = None):
    if capability_lock.locked() or network_operations.busy():
        raise HTTPException(409, "Wait for the current cellular or eSIM operation to finish.")
    async with capability_lock:
        return await _enable_esim_profile(iccid, body)


async def _enable_esim_profile(iccid: str, body: dict | None = None):
    body = body or {}
    name, idx = await asyncio.to_thread(
        _esim_resolve_reader, body.get("reader_index", 0), body.get("reader"))
    switch_key, hardware_id = _esim_switch_identity(name)
    async with hub.esim_switch_lock(switch_key):
        requested_target = _match_instance_by_iccid(iccid)
        if requested_target:
            # Explicitly selecting this profile is new start intent; a later Stop still wins.
            hub.manual_stops.discard(str(requested_target["id"]))
        # Native readers have no host bridge to recycle and retain the established path.
        if not hardware_id:
            previous = await _esim_prepare_reader_profile_switch(name)
            try:
                await _esim_wait_for_confirmed_card(name)
                se = await _esim_resolve_se_owned(
                    name, idx, body.get("se_id") or body.get("seId"),
                    body.get("aid"), require=True, switch_locked=True,
                    require_card_identity=True)
                await _esim_profile_event(name, iccid, "switching")
                await _esim_run(
                    name, idx, _esim_enable_verified(
                        # Native PC/SC has no CAT terminal to execute REFRESH.
                        # The host-side refresh below still verifies the new identity.
                        name, iccid, aid=se.get("aid"), refresh=False,
                        on_notification_status=_esim_notification_status_callback(name, iccid),
                        on_notifications_processed=_esim_notifications_processed_callback(
                            name, iccid, se.get("id"))),
                    refresh=True, refresh_expect_iccid=iccid, switch_locked=True,
                    profile_iccid=iccid)
            except Exception as exc:
                uncertain = (isinstance(exc, HTTPException) and isinstance(exc.detail, dict)
                             and exc.detail.get("code") in (
                                 "profile_enable_unconfirmed", "card_unreadable"))
                # A failed post-write identity probe cannot restore old start intent.
                if not uncertain:
                    await _esim_restore_profile_switch(previous)
                await _esim_profile_event(name, iccid, "switch_failed")
                raise
            target = _match_instance_by_iccid(iccid)
            if target and str(target["id"]) not in hub.manual_stops:
                await asyncio.to_thread(cfg.upsert_instance, {"id": str(target["id"]), "enabled": True,
                                                            **_esim_automatic_selection()})
            await asyncio.to_thread(_esim_cache_update_profile, iccid, state="enabled")
            await _esim_profile_event(
                name, iccid, "enabled", profile_state="enabled")
            return {"ok": True, "iccid": iccid, "se_id": se["id"],
                    "card": hub.cards.get(name)}

        observed = (device_state.status().get("devices") or {}).get(hardware_id) or {}
        uim_reset = observed.get("uim_reset_supported") is True
        previous_recoveries = [task for task in await asyncio.to_thread(esim_recoveries.active)
                               if task.get("device_id") == hardware_id]
        recovery_task = await asyncio.to_thread(
            esim_recoveries.schedule, hardware_id, iccid, name,
            str(observed.get("usb_generation") or ""))
        for old_task in previous_recoveries:
            await _publish_esim_recovery(
                await asyncio.to_thread(esim_recoveries.update, str(old_task.get("id") or "")))
        recovery_task_id = str(recovery_task["id"])
        await _publish_esim_recovery(recovery_task)
        try:
            previous = await _esim_prepare_profile_switch(hardware_id)
        except Exception:
            await _update_esim_recovery(
                recovery_task_id, "cancelled", phase="prepare",
                error_code="profile_switch_prepare_failed")
            raise
        busy_readers = _esim_modem_reader_names(name, hardware_id)
        lpa_succeeded = False
        notification_status = None
        report_notification = _esim_notification_status_callback(name, iccid)
        try:
            # Drain any card probe before reserving the readers.  Reserving first would make
            # an in-flight probe publish reader_changed and let EnableProfile race the card.
            await _esim_wait_for_confirmed_card(name)
            await _esim_reserve_lpa_busy(name, hardware_id, busy_readers)
            await _esim_profile_event(name, iccid, "switching")
            if _esim_vowifi_requested(hardware_id):
                await asyncio.to_thread(_esim_prewarm_target_egress, iccid)
            se = await _esim_resolve_se_owned(
                name, idx, body.get("se_id") or body.get("seId"),
                body.get("aid"), require=True, switch_locked=True,
                require_card_identity=True)
            await _update_esim_recovery(
                recovery_task_id, None, se_id=str(se.get("id") or ""),
                se_aid=str(se.get("aid") or ""))
            async def enable_profile():
                source = (_modem_identity_for_reader(name) or {}) if uim_reset else {}
                await _esim_run(
                    name, idx, _esim_enable_verified(
                        name, iccid, aid=se.get("aid"), hardware_id=hardware_id,
                        refresh=not uim_reset, process_notifications=False),
                    keep_busy=True, profile_iccid=iccid)
                return str(source.get("bridge_generation") or "")

            try:
                source_generation = await enable_profile()
            except HTTPException as exc:
                if not uim_reset or not _esim_cat_busy_http_error(exc):
                    raise
                active_iccid = str((hub.cards.get(name) or {}).get("iccid") or "")
                if not active_iccid or active_iccid == iccid:
                    raise
                # ES10c result 5 means the eUICC CAT session is busy.  On this modem the
                # baseband leaves that session pending while flight mode is active; reset
                # only the verified UIM slot, keep RF disabled, rebuild the bridge, and retry
                # the same profile exactly once.
                log.warning("eSIM profile enable hit CAT busy; resetting the verified UIM slot")
                await _esim_restart_modem_bridge(
                    hardware_id, active_iccid, cellular_refresh=False, uim_reset=True)
                await _esim_wait_for_confirmed_card(name)
                source_generation = await enable_profile()
            lpa_succeeded = True
            await _update_esim_recovery(
                recovery_task_id, "profile_enabled", phase="profile_enabled",
                uim_reset=uim_reset, source_bridge_generation=source_generation)
            await asyncio.to_thread(_esim_cache_update_profile, iccid, state="enabled")
            notification_status = await report_notification({"state": "pending"})
            await _esim_profile_event(
                name, iccid, "enabled", profile_state="enabled")

            async def process_after_bridge():
                nonlocal notification_status
                await _esim_profile_event(name, iccid, "notifying", profile_state="enabled")

                async def status_changed(status):
                    nonlocal notification_status
                    notification_status = await report_notification(status)

                await _esim_run(name, idx, lpa.maybe_process_notifications(
                    name, aid=se.get("aid"), on_status=status_changed,
                    on_processed=_esim_notifications_processed_callback(name, iccid, se.get("id"))),
                    keep_busy=True)
                return notification_status

            try:
                recovery = await _esim_recover_profile_switch(
                    name, hardware_id, iccid, after_bridge=process_after_bridge,
                    recovery_task_id=recovery_task_id, uim_reset=uim_reset,
                    on_notification_deferred=report_notification)
            except Exception as exc:  # noqa
                deferred = await _defer_unreadable_subscription(recovery_task_id, exc)
                if not deferred:
                    await _update_esim_recovery(
                        recovery_task_id, "failed", phase="baseband_initialization",
                        error_code=_esim_recovery_failure_code(exc))
                if deferred:
                    egress.publish()
                    await _esim_profile_event(
                        name, iccid, "initialization_pending", profile_state="enabled")
                    return {"ok": True, "iccid": iccid, "se_id": se["id"],
                            "card": hub.cards.get(name), "notification_status": notification_status,
                            "subscription_pending": True, "cellular_recovery": esim_recoveries.public(
                                await asyncio.to_thread(esim_recoveries.update, recovery_task_id))}
                if (notification_status or {}).get("state") in {"pending", "processing"}:
                    notification_status = await report_notification({
                        "state": "failed", "reason_code": "reader_unavailable"})
                # The eUICC already switched — reporting plain failure here made the UI
                # keep the old profile marked active while the card ran the new one, the
                # exact "switched but nothing happened" report in issue #26. Lines stay
                # fail-closed (the new profile's keys are not the old line's), so answer
                # with the truth: switched, but recovery still needs attention.
                recovery_code = _esim_recovery_failure_code(exc)
                raw_detail = exc.detail if isinstance(exc, HTTPException) else None
                recovery_message = (str(raw_detail.get("message") or "")[:300]
                                    if isinstance(raw_detail, dict) else "")
                recovery_message = recovery_message or {
                    "slot_identity_unconfirmed": (
                        "The target eSIM identity was not confirmed on every SIM slot."),
                    "bridge_rebuild_failed": "The modem SIM bridge did not recover.",
                }.get(recovery_code, "The eSIM profile switched, but recovery did not complete.")
                log.warning("eSIM profile switched but line recovery failed "
                            "reader=%s hardware=%s code=%s error_type=%s",
                            name, hardware_id, recovery_code, type(exc).__name__)
                # Clear any transient prewarm preview. If recovery already enabled the target
                # line this republishes that durable state; otherwise every line stays stopped.
                try:
                    egress.publish()
                except Exception as publish_exc:  # noqa - retain the original recovery result
                    log.warning("could not clear eSIM egress prewarm (%s)",
                                type(publish_exc).__name__)
                await _esim_profile_event(
                    name, iccid, "recovery_error", profile_state="enabled",
                    reason_code=recovery_code)
                return {"ok": True, "iccid": iccid, "se_id": se["id"],
                        "card": hub.cards.get(name),
                        "notification_status": notification_status,
                        "recovery_error": recovery_message}
            start_allowed = recovery.get("start_allowed", True)
            if start_allowed:
                asyncio.create_task(_esim_start_profile_line(
                    name, switch_key, iccid, str(recovery["instance_id"]),
                    pin_preflight_proof=recovery.get("pin_preflight_proof")))
            else:
                await _esim_profile_event(name, iccid, "line_disabled", profile_state="enabled")
            return {"ok": True, "iccid": iccid, "se_id": se["id"],
                    "notification_status": recovery.get("notification_status") or notification_status,
                    "card": recovery["card"], "recovery": {
                        "instance_id": recovery["instance_id"],
                        "readers": recovery["readers"],
                        "bridge_state": recovery["bridge"].get("state"),
                        "cellular": recovery.get("cellular_recovery") or {},
                    }, "recovery_pending": start_allowed,
                    "cellular_recovery": esim_recoveries.public(
                        await asyncio.to_thread(esim_recoveries.update, recovery_task_id)),
                    "recovery_skipped": "" if start_allowed else "vowifi_disabled"}
        except Exception as exc:
            if not lpa_succeeded:
                uncertain = (isinstance(exc, HTTPException) and isinstance(exc.detail, dict)
                             and exc.detail.get("code") == "profile_enable_unconfirmed")
                await _update_esim_recovery(
                    recovery_task_id, "failed" if uncertain else "cancelled",
                    phase="profile_enable", error_code="profile_enable_unconfirmed" if uncertain else "profile_enable_failed")
                if not uncertain:
                    await _esim_restore_profile_switch(previous)
                await _esim_profile_event(name, iccid, "switch_failed")
            raise
        finally:
            confirmed = False
            for reader in set(busy_readers) | set(_esim_modem_reader_names(name, hardware_id)):
                hub.lpa_busy.pop(reader, None)
                info = hub.cards.get(reader) or {}
                if info and not lpa_succeeded:
                    _identity_pending(info, "enable_result_recheck")
                if _esim_verified_reader_current(reader, info, _pcsc_maintenance_epoch()):
                    # The monitor may have marked a verified slot pending while lpac owned
                    # the reader. Restore only proof produced by this completed switch.
                    info.update(identity_state="confirmed", identity_reason="",
                                identity_attempts=0, identity_retry_at=0)
                    confirmed = True
            if confirmed:
                await hub.broadcast({"type": "cards", "cards": _client_cards()})


@app.post("/api/esim/profiles/{iccid}/disable")
async def api_esim_disable(iccid: str, body: dict | None = None):
    body = body or {}
    name, idx = await asyncio.to_thread(
        _esim_resolve_reader, body.get("reader_index", 0), body.get("reader"))
    se = await _esim_resolve_se_owned(
        name, idx, body.get("se_id") or body.get("seId"), body.get("aid"),
        require=True)
    await _esim_run(
        name, idx, lpa.profile_disable(
            name, iccid, aid=se.get("aid"),
            on_notifications_processed=_esim_notifications_processed_callback(
                name, iccid, se.get("id"))),
        refresh=True, profile_iccid=iccid)
    await asyncio.to_thread(_esim_cache_update_profile, iccid, state="disabled")
    return {"ok": True, "iccid": iccid, "se_id": se["id"], "card": hub.cards.get(name)}


@app.delete("/api/esim/profiles/{iccid}")
async def api_esim_delete(
    iccid: str, reader_index: int = 0, reader: str | None = None,
    se_id: str | None = None, aid: str | None = None,
):
    name, idx = await asyncio.to_thread(_esim_resolve_reader, reader_index, reader)
    se = await _esim_resolve_se_owned(
        name, idx, se_id, aid, require=True)
    await _esim_run(
        name, idx, lpa.profile_delete(
            name, iccid, aid=se.get("aid"),
            on_notifications_processed=_esim_notifications_processed_callback(
                name, iccid, se.get("id"))),
        refresh=True, profile_iccid=iccid)
    await asyncio.to_thread(_esim_cache_update_profile, iccid, remove=True)
    return {"ok": True, "iccid": iccid, "se_id": se["id"]}


@app.post("/api/esim/profiles/{iccid}/nickname")
async def api_esim_nickname(iccid: str, body: dict):
    name, idx = await asyncio.to_thread(
        _esim_resolve_reader, body.get("reader_index", 0), body.get("reader"))
    nick = body.get("nickname", "")
    if not isinstance(nick, str):
        raise HTTPException(400, "nickname must be a string")
    switch_key, hardware_id = _esim_switch_identity(name)
    async with hub.esim_switch_lock(switch_key):
        readers = await asyncio.to_thread(_esim_modem_reader_names, name, hardware_id)
        if any(hub.lpa_busy.get(reader) for reader in readers):
            raise HTTPException(409, "an eSIM operation is already running on this reader")
        # An LPA on any modem slot affects the shared physical UICC. Guard every sibling,
        # including a line whose PIN reader differs from the selected eSIM reader.
        for reader in readers:
            await asyncio.to_thread(_esim_guard_engine, reader)
        for reader in readers:
            hub.lpa_busy[reader] = True
        try:
            return await _esim_run(
                name, idx, _esim_nickname_and_recover(name, idx, hardware_id, iccid, nick, body),
                keep_busy=True)
        finally:
            for reader in readers:
                hub.lpa_busy.pop(reader, None)


async def _esim_nickname_and_recover(name, idx, hardware_id, iccid, nick, body):
    """Restore the modem's USIM channels before the caller may restart its original line.

    lpac can leave ISD-R selected despite the bridge's best-effort SELECT MF. Restarting
    only the Engine then leaves pin_keeper reporting ADF.USIM select failed indefinitely.
    Renaming an inactive profile must restore the *inserted* identity, not enable that
    profile or change which saved line is enabled.
    """
    active_iccid = ""
    if hardware_id:
        active_iccid = str(await asyncio.to_thread(
            sim.read_iccid_bounded, idx, CARD_ICCID_HARD_TIMEOUT_SECONDS) or "")
        if not active_iccid:
            raise HTTPException(409, "the active SIM identity could not be verified before renaming")
    saved = False
    operation_error = recovery_error = None
    se = {}
    try:
        se = await asyncio.to_thread(
            _esim_resolve_se, name, idx, body.get("se_id") or body.get("seId"),
            body.get("aid"), require=True)
        await lpa.profile_nickname(name, iccid, nick, aid=se.get("aid"))
        saved = True
        await asyncio.to_thread(_esim_cache_update_profile, iccid, nickname=nick)
    except Exception as exc:
        operation_error = exc
    finally:
        if hardware_id:
            recovery_started = time.monotonic()
            stage = "bridge"
            try:
                await _esim_restart_modem_bridge(
                    hardware_id, active_iccid, cellular_refresh=False)
                stage = "verify_slots"
                await _esim_refresh_modem_readers(name, hardware_id, active_iccid)
                log.info("eSIM nickname modem recovery complete elapsed_ms=%d",
                         round((time.monotonic() - recovery_started) * 1000))
            except Exception as exc:
                # Never forward generated bridge configuration or card identities in errors.
                log.warning("eSIM nickname modem recovery failed stage=%s error_type=%s",
                            stage, type(exc).__name__)
                recovery_error = "The modem SIM channels could not recover. Keep the line stopped and retry recovery."
    if recovery_error:
        if not saved:
            raise HTTPException(503, {"message": recovery_error, "reader_recovery_failed": True})
        return {"ok": True, "iccid": iccid, "nickname": nick, "se_id": se["id"],
                "recovery_error": recovery_error, "reader_ready": False}
    if operation_error:
        raise operation_error
    return {"ok": True, "iccid": iccid, "nickname": nick, "se_id": se["id"],
            "reader_ready": True}


@app.get("/api/esim/download/operation")
async def api_esim_download_operation(reader_index: int = 0, reader: str | None = None):
    name, _idx = await asyncio.to_thread(_esim_resolve_reader, reader_index, reader)
    current_iccid = _current_reader_iccid(name)
    process_owned = bool(hub.lpa_busy.get(name))
    operation = await asyncio.to_thread(
        esim_download_operations.latest, name, current_iccid, not process_owned)
    if operation and current_iccid:
        # Generation is process-local. The private card digest proved continuity across a
        # Control restart; publish the current generation so the browser's live fence agrees.
        operation["generation"] = (hub.cards.get(name) or {}).get("generation")
    return {"operation": operation}


@app.post("/api/esim/download")
async def api_esim_download(body: dict):
    """Start a profile download as a background task; progress via WS type=esim_download."""
    name, idx = await asyncio.to_thread(
        _esim_resolve_reader, body.get("reader_index", 0), body.get("reader"))
    switch_key, hardware_id = _esim_switch_identity(name)
    names = _esim_modem_reader_names(name, hardware_id) if hardware_id else [name]
    if (hub.esim_switch_lock(switch_key).locked()
            or any(hub.lpa_busy.get(reader) for reader in names)):
        raise HTTPException(409, "an eSIM operation is already running on this device")
    switch_lock = hub.esim_switch_lock(switch_key)
    await switch_lock.acquire()
    maintenance = {}
    # No await between admission and reservation, including sibling virtual slots.
    for reader in names:
        hub.lpa_busy[reader] = True
    try:
        await _esim_await_owned(_esim_pause_for_operation(name, idx, names, body, maintenance))
        se = await _esim_resolve_se_owned(
            name, idx, body.get("se_id") or body.get("seId"), body.get("aid"), require=True, switch_locked=True)
        imei = _esim_imei_for_reader(name, body.get("imei"))
        notification_cache_iccid = str((hub.cards.get(name) or {}).get("iccid") or "")
        se_id, aid = se["id"], se.get("aid")
        generation = (hub.cards.get(name) or {}).get("generation")
        operation = await asyncio.to_thread(
            esim_download_operations.start, name, generation, notification_cache_iccid)
        if maintenance.get("stopped"):
            operation = await asyncio.to_thread(esim_download_operations.update,
                operation["operation_id"], "recovery", line_recovery="recovering")
    except BaseException as exc:
        recovery = await _esim_await_owned(_esim_finish_operation(
            maintenance, names, cancelled=isinstance(exc, asyncio.CancelledError)))
        switch_lock.release()
        for reader in names:
            hub.lpa_busy.pop(reader, None)
        if isinstance(exc, esim_operations.DownloadBusy):
            raise HTTPException(409, str(exc)) from exc
        if isinstance(exc, OSError):
            raise HTTPException(503, "could not record the eSIM download request") from exc
        if isinstance(exc, HTTPException):
            detail = exc.detail if isinstance(exc.detail, dict) else {"message": exc.detail}
            exc.detail = {**detail, "line_recovery": recovery}
        raise
    operation_id = operation["operation_id"]

    async def _job():
        cancelled = False
        try:
            async with hub.reader_lock(name):
                try:
                    for reader in names:
                        await asyncio.to_thread(_esim_guard_engine, reader)
                    await asyncio.to_thread(esim_download_operations.update,
                                            operation_id, "started", step="started")
                    await hub.broadcast({
                        "type": "esim_download", "reader": name, "generation": generation, "reader_index": idx,
                        "se_id": se_id, "event": "started", "step": "started", "imei": imei,
                        "operation_id": operation_id,
                    })

                    async def on_progress(event):
                        # lpa.run_lpac passes {"step", "data", "code"}
                        step = (event or {}).get("step") or ""
                        data = (event or {}).get("data")
                        msg = {
                            "type": "esim_download", "reader": name, "generation": generation, "reader_index": idx,
                            "se_id": se_id, "event": "progress", "step": step,
                            "operation_id": operation_id,
                        }
                        await asyncio.to_thread(esim_download_operations.update,
                                                operation_id, "progress", step=step)
                        if isinstance(data, dict):
                            msg["metadata"] = data
                            msg["data"] = data
                        elif data is not None:
                            msg["data"] = data
                        if step == "es8p_metadata_parse" and isinstance(data, dict):
                            msg["event"] = "preview"
                        await hub.broadcast(msg)

                    result = await lpa.download(
                        name,
                        activation_code=body.get("activation_code"),
                        smdp=body.get("smdp"),
                        matching_id=body.get("matching_id"),
                        confirmation_code=body.get("confirmation_code"),
                        imei=imei or None,
                        aid=aid,
                        on_progress=on_progress,
                        on_notifications_processed=_esim_notifications_processed_callback(
                            name, notification_cache_iccid, se_id),
                    )
                    before_generation = (hub.cards.get(name) or {}).get("generation")
                    await _esim_await_owned(_esim_refresh_card(name, idx, auto_start=False))
                    if maintenance.get("stopped") and before_generation == maintenance.get("generation"):
                        # Advance only our own verified refresh, never an intervening card event.
                        maintenance["generation"] = (hub.cards.get(name) or {}).get("generation")
                    refreshed_generation = (hub.cards.get(name) or {}).get("generation")
                    await asyncio.to_thread(esim_download_operations.update,
                                            operation_id, "completed",
                                            generation=refreshed_generation)
                    await hub.broadcast({
                        "type": "esim_download", "reader": name, "generation": generation, "reader_index": idx,
                        "se_id": se_id, "event": "completed", "step": "completed",
                        "result": result, "card": hub.cards.get(name),
                        "operation_id": operation_id,
                    })
                except lpa.LpaError as e:
                    # lpac puts the failing function name in message (e.g. es9p_authenticate_client).
                    await asyncio.to_thread(
                        esim_download_operations.update, operation_id, "error",
                        step=e.message, error_code=esim_operations.error_code(e, lpa.classify_lpa_error(e)))
                    err = {
                        "type": "esim_download", "reader": name, "generation": generation, "reader_index": idx,
                        "se_id": se_id, "event": "error",
                        "step": (e.message or "").strip() or None,
                        "error": e.user_message(),
                        "operation_id": operation_id,
                    }
                    await hub.broadcast(err)
                except Exception as e:  # noqa
                    log.exception("esim download failed")
                    await asyncio.to_thread(esim_download_operations.update,
                                            operation_id, "error", error_code="unknown_error")
                    await hub.broadcast({
                        "type": "esim_download", "reader": name, "generation": generation, "reader_index": idx,
                        "se_id": se_id, "event": "error", "error": str(e),
                        "operation_id": operation_id,
                    })
        except asyncio.CancelledError:
            cancelled = True
            await asyncio.to_thread(esim_download_operations.update,
                                    operation_id, "error", error_code="interrupted")
            raise
        finally:
            try:
                recovery = await _esim_await_owned(
                    _esim_finish_operation(maintenance, names, cancelled=cancelled))
                await asyncio.to_thread(esim_download_operations.update,
                                        operation_id, "recovery", line_recovery=recovery,
                                        generation=(hub.cards.get(name) or {}).get("generation"))
            finally:
                switch_lock.release()
                for reader in names:
                    hub.lpa_busy.pop(reader, None)

    task = asyncio.create_task(_job())
    esim_download_tasks.add(task)
    task.add_done_callback(esim_download_tasks.discard)
    return {
        "ok": True, "started": True, "reader": name, "reader_index": idx,
        "se_id": se_id, "imei": imei,
        "operation_id": operation_id, "operation": operation,
    }


@app.post("/api/esim/download/cancel")
async def api_esim_download_cancel(body: dict | None = None):
    body = body or {}
    name, _idx = await asyncio.to_thread(
        _esim_resolve_reader, body.get("reader_index", 0), body.get("reader"))
    operation = await asyncio.to_thread(esim_download_operations.latest, name)
    operation_id = (operation or {}).get("operation_id")
    cancelled = await lpa.cancel_download(name)
    if cancelled:
        if operation_id:
            await asyncio.to_thread(esim_download_operations.update,
                                    operation_id, "cancelling")
        await hub.broadcast({
            "type": "esim_download", "reader": name,
            "event": "cancelling", "step": "cancelling",
            "operation_id": operation_id,
        })
    return {"ok": True, "cancelled": cancelled}


@app.post("/api/esim/discovery")
async def api_esim_discovery(body: dict | None = None):
    body = body or {}
    name, idx = await asyncio.to_thread(
        _esim_resolve_reader, body.get("reader_index", 0), body.get("reader"))
    se = await _esim_resolve_se_owned(
        name, idx, body.get("se_id") or body.get("seId"), body.get("aid"),
        require=True)
    imei = _esim_imei_for_reader(name, body.get("imei"))
    entries = await _esim_run(
        name, idx,
        lpa.discovery(name, imei=imei or None, smds=body.get("smds"), aid=se.get("aid")))
    return {
        "ok": True, "reader": name, "se_id": se["id"],
        "entries": entries or [], "imei": imei,
    }


@app.get("/api/esim/notifications")
async def api_esim_notifications(reader_index: int = 0, reader: str | None = None):
    name, idx = await asyncio.to_thread(_esim_resolve_reader, reader_index, reader)
    payload = await _esim_run(name, idx, lpa.load_all_ses(name, idx))
    ses = payload.get("ses") or []
    flat = []
    for se in ses:
        flat.extend(se.get("notifications") or [])
    return {
        "ok": True, "reader": name, "dual": bool(payload.get("dual")),
        "ses": ses, "notifications": flat,
    }


async def _esim_notification_operation(body, *, remove_only=False):
    name, idx = await asyncio.to_thread(
        _esim_resolve_reader, body.get("reader_index", 0), body.get("reader"))
    seq = int(body["seq"]) if body.get("seq") is not None else None
    remove = remove_only or bool(body.get("remove", True))
    expected_iccid = body.get("expected_iccid") if body.get("resume_line_id") else None
    notification_cache_iccid = str(expected_iccid or (hub.cards.get(name) or {}).get("iccid") or "")

    async def run(maintenance=None):
        reserved = maintenance is not None
        se = await _esim_resolve_se_owned(
            name, idx, body.get("se_id") or body.get("seId"), body.get("aid"),
            require=True, switch_locked=reserved)
        if reserved:
            maintenance["mark_pending"] = True
        if remove_only:
            coro = lpa.notification_remove(name, seq, aid=se.get("aid"))
        elif seq is None:
            coro = lpa.notification_process(
                name, all_notifications=True, autoremove=remove, aid=se.get("aid"))
        else:
            coro = lpa.notification_process(name, seq, autoremove=remove, aid=se.get("aid"))
        await _esim_await_owned(_esim_run(name, idx, coro, keep_busy=reserved))
        return {"ok": True, "se_id": se["id"]}

    if body.get("resume_line_id"):
        result = await _esim_with_maintenance(name, idx, body, run)
    else:
        result = await run()
        result.update(line_recovery="not_needed", generation=(hub.cards.get(name) or {}).get("generation"))
    if seq is not None:
        result["seq"] = seq
    if remove:
        result["updated_at"] = await _esim_notifications_changed(
            name, notification_cache_iccid, result["se_id"], seq,
            event="removed" if remove_only else "processed", generation=result["generation"])
    return result


@app.post("/api/esim/notifications/process")
async def api_esim_notifications_process(body: dict | None = None):
    return await _esim_server_owned(_esim_notification_operation(body or {}))


@app.delete("/api/esim/notifications/{seq}")
async def api_esim_notification_remove(
    seq: int, reader_index: int = 0, reader: str | None = None,
    se_id: str | None = None, aid: str | None = None,
    resume_line_id: str | None = None, expected_iccid: str | None = None,
    expected_generation: int | None = None,
):
    return await _esim_server_owned(_esim_notification_operation({
        "seq": seq, "reader": reader, "reader_index": reader_index, "se_id": se_id, "aid": aid,
        "resume_line_id": resume_line_id, "expected_iccid": expected_iccid,
        "expected_generation": expected_generation,
    }, remove_only=True))


# ----------------------------- WebSocket -----------------------------
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    # Signed-out browsers are closed with 4401 by the gateway middleware (gate.py).
    await ws.accept()
    hub.clients.add(ws)
    try:
        while True:
            await ws.receive_text()  # keepalive / ignore inbound
    except WebSocketDisconnect:
        hub.clients.discard(ws)
    except Exception:
        hub.clients.discard(ws)


# ----------------------------- static WebUI -----------------------------
# The page that names which build to load must be revalidated every time; the files it names
# never change, because their names contain a hash of their contents.
#
# Without this the upgrade does not arrive. The answers carry an ETag but no Cache-Control, so a
# client is free to guess how long they stay fresh -- and a WebView, which has no reload button,
# can keep showing the previous build until its cache is evicted. That looks exactly like an
# upgrade that did not apply.
INDEX_CACHE_CONTROL = "no-cache"
ASSET_CACHE_CONTROL = "public, max-age=31536000, immutable"


class _HashedAssets(StaticFiles):
    """Static files whose names carry a content hash, so a name maps to one immutable body."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = ASSET_CACHE_CONTROL
        return response


def _webui_file(webui_dir: str, full_path: str) -> str | None:
    """The regular file under the WebUI build that `full_path` names, or None.

    The request path is decoded before it gets here and may contain "..", a leading "/" or
    other odd input; whatever it is, only a file that really lies inside the build directory
    (after resolving symlinks) is ever returned.
    """
    if not full_path or "\x00" in full_path:
        return None
    try:
        root = os.path.realpath(webui_dir)
        candidate = os.path.realpath(os.path.join(root, full_path.lstrip("/\\")))
    except (OSError, ValueError):
        return None
    if not candidate.startswith(root + os.sep):
        return None
    try:
        return candidate if os.path.isfile(candidate) else None
    except (OSError, ValueError):
        return None


def spa(full_path: str):
    # Unknown API paths must stay real 404s. Returning index.html here makes clients parse a
    # missing endpoint as a successful empty feature (and hid the removed stack API).
    if full_path == "api" or full_path.startswith("api/"):
        return JSONResponse({"detail": "API endpoint not found"}, status_code=404)
    candidate = _webui_file(WEBUI_DIR, full_path)
    if candidate:
        # Everything else at the root -- the logo, the icons -- is small, rarely changed and
        # not hashed, so it revalidates like the page itself.
        return FileResponse(candidate, headers={"Cache-Control": INDEX_CACHE_CONTROL})
    index = _webui_file(WEBUI_DIR, "index.html")
    if index:
        return FileResponse(index, headers={"Cache-Control": INDEX_CACHE_CONTROL})
    return JSONResponse({"error": "webui not built"}, status_code=404)


if os.path.isdir(WEBUI_DIR):
    app.mount("/assets", _HashedAssets(directory=os.path.join(WEBUI_DIR, "assets")),
              name="assets")
    app.get("/{full_path:path}")(spa)
