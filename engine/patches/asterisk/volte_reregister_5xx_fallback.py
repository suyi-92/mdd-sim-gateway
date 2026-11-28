"""Fall back to a fresh initial REGISTER when an in-SA VoLTE re-REGISTER gets 500/503/504.

Some IMS cores — notably Telefónica Germany (MCC 262 MNC 03) and Telefónica UK (MCC 234
MNC 10, issue #8) running Mavenir P-CSCFs — reject every in-session VoLTE re-registration
(`VOLTE_STATE_REREGISTER`) over the established sec-agree IPsec SA with `503 Service
Unavailable` (`P-Debug-Info: "RegSessCtx.cpp,740,...,RegSessCtx reject it."`) and a random
`Retry-After` of ~100-600 seconds. Other cores answer periodic refreshes with `500 Server
Internal Error`.

Meanwhile a clean initial registration (`VOLTE_STATE_REGISTER`) over the unprotected port
with fresh SPIs/ports negotiates new SAs via `401 Unauthorized` and completes with `200 OK`
in ~3 seconds without disturbing the underlying ePDG SWu tunnel. Without this fallback,
Asterisk drops `volte_state` to `VOLTE_STATE_UNREGISTERED`, flips registration status to
`Rejected` and sleeps for the entire `Retry-After` window (up to 10 minutes), which trips
the control-plane health freeze at 90 seconds and tears down the whole engine container on
every 50-minute refresh cycle.

Per 3GPP TS 24.229 clause 5.1.1.4.1 / 5.1.1.5, when an in-SA re-registration fails with a
5xx server rejection (500/503/504), immediately fall back once to a fresh initial
registration (1 s delay) instead of idling through `Retry-After`:

* Healthy carriers whose re-REGISTER returns `200 OK` or `401` never enter the failure path.
* The fallback is strictly one-shot: `volte_state` is reset to `VOLTE_STATE_UNREGISTERED`
  before scheduling the 1 s retry, so the retry runs `VOLTE_STATE_REGISTER`. If the carrier
  is genuinely overloaded and rejects that fresh initial REGISTER too, `volte_state` is no
  longer `VOLTE_STATE_REREGISTER`, so normal `Retry-After` / `retry_interval` backoff runs.
* Pending destruction (`client_state->destroy`) still takes precedence so shutdown never
  reschedules registration.
"""

import os
import sys
from pathlib import Path


SOURCE = Path(os.environ.get("AST_SRC", "/home/asterisk-build/asterisk")) \
    / "res/res_pjsip_outbound_registration.c"

MARKER = "PATCH volte_reregister_5xx_fallback"

DECL_ANCHOR = (
    "static int handle_registration_response(void *data)\n"
    "{\n"
    "\tstruct registration_response *response = data;\n"
    "\tpjsip_regc_info info;\n"
    "\tchar server_uri[PJSIP_MAX_URL_SIZE];\n"
    "\tchar client_uri[PJSIP_MAX_URL_SIZE];\n"
    "\tuint8_t auts[14];\n"
)

DECL_REPLACEMENT = DECL_ANCHOR + "\tint volte_reregister_5xx_fallback = 0;\n"

FAILED_ANCHOR = (
    "volte_failed:\n"
    "\n"
    "\tif (!PJSIP_IS_STATUS_IN_CLASS(response->code, 200)) {\n"
    "\t\tif (response->client_state->volte) {\n"
    "\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\t\tvolte_set_transport_state(response->client_state, PJ_FALSE);\n"
    "\t\t}\n"
    "\t}\n"
)

FAILED_REPLACEMENT = (
    "volte_failed:\n"
    "\n"
    "\tif (!PJSIP_IS_STATUS_IN_CLASS(response->code, 200)) {\n"
    "\t\tif (response->client_state->volte) {\n"
    "\t\t\t/* " + MARKER + ": remember when an in-SA VoLTE re-REGISTER was\n"
    "\t\t\t * rejected with 500/503/504 before clearing volte_state, so we can\n"
    "\t\t\t * fall back once to a fresh initial REGISTER (TS 24.229 5.1.1.4.1). */\n"
    "\t\t\tif (response->client_state->volte_state == VOLTE_STATE_REREGISTER\n"
    "\t\t\t\t&& (response->code == 500 || response->code == 503 || response->code == 504)) {\n"
    "\t\t\t\tvolte_reregister_5xx_fallback = 1;\n"
    "\t\t\t}\n"
    "\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\t\tvolte_set_transport_state(response->client_state, PJ_FALSE);\n"
    "\t\t}\n"
    "\t}\n"
)

RETRY_ANCHOR = (
    "\t} else if (response->client_state->destroy) {\n"
    "\t\t/* We need to deal with the pending destruction instead. */\n"
    "\t} else if (response->retry_after) {\n"
)

RETRY_REPLACEMENT = (
    "\t} else if (response->client_state->destroy) {\n"
    "\t\t/* We need to deal with the pending destruction instead. */\n"
    "\t} else if (volte_reregister_5xx_fallback) {\n"
    "\t\t/* " + MARKER + ": fall back once to a clean initial REGISTER in 1s\n"
    "\t\t * over the unprotected transport with fresh SPIs/ports. Because\n"
    "\t\t * volte_state is now VOLTE_STATE_UNREGISTERED, the fallback runs\n"
    "\t\t * VOLTE_STATE_REGISTER; if the carrier rejects that too, this guard\n"
    "\t\t * stays 0 and normal Retry-After / retry_interval backoff applies. */\n"
    "\t\tast_log(LOG_NOTICE,\n"
    "\t\t\t\"VoLTE re-registration rejected with '%d' (Retry-After: %us); \"\n"
    "\t\t\t\"falling back to fresh initial registration in 1s\\n\",\n"
    "\t\t\tresponse->code, response->retry_after);\n"
    "\t\tschedule_registration(response->client_state, 1);\n"
    "\t} else if (response->retry_after) {\n"
)


def _replace_once(source: str, old: str, new: str, what: str) -> str:
    at = source.find(old)
    if at < 0:
        raise ValueError(f"{what} not found")
    if source.find(old, at + 1) >= 0:
        raise ValueError(f"{what} is not unique")
    return source[:at] + new + source[at + len(old):]


def patch(source: str) -> str:
    if MARKER in source:
        return source
    source = _replace_once(source, DECL_ANCHOR, DECL_REPLACEMENT,
                           "handle_registration_response prologue")
    source = _replace_once(source, FAILED_ANCHOR, FAILED_REPLACEMENT,
                           "volte_failed state reset")
    source = _replace_once(source, RETRY_ANCHOR, RETRY_REPLACEMENT,
                           "retry_after branch in handle_registration_response")
    return source


try:
    original = SOURCE.read_text()
    updated = patch(original)
except (OSError, ValueError) as exc:
    print(f"VoLTE re-register 5xx fallback patch failed: {exc}", file=sys.stderr)
    raise SystemExit(1) from exc

if updated == original:
    print("VoLTE re-register 5xx fallback already patched")
else:
    SOURCE.write_text(updated)
    print("patched handle_registration_response to fall back once to fresh initial "
          "registration when an in-SA VoLTE re-REGISTER receives 500/503/504")
