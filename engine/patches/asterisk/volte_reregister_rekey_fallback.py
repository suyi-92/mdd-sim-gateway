# SPDX-License-Identifier: GPL-2.0-only
#
# LICENSE EXCEPTION TO THE REPOSITORY DEFAULT. The replacement hunks below modify sysmocom
# Asterisk's VoLTE registration and PJSIP transport-monitoring sources, so this patcher and the
# Asterisk source it produces remain GPL-2.0-only. See THIRD_PARTY_LICENSES.md.
"""Fall back to a fresh initial REGISTER when an in-SA VoLTE re-REGISTER gets 401 + Security-Server.

Some IMS cores — observed on Vodafone DE (MCC 262 MNC 02) every ~4.3-5.5 hours (every 2-3
refreshes) — challenge a periodic in-SA re-registration (`VOLTE_STATE_REREGISTER`) with
`401 Unauthorized` carrying a `Security-Server` header to re-establish sec-agree IPsec SAs.

The sysmocom VoLTE code cannot safely complete SA renegotiation in place on that path for two
compounding reasons:

1. `VOLTE_STATE_REREGISTER` reuses `client_state->last_tdata`, so it does NOT rotate
   `local_port_c`, `local_port_s`, or SPIs. When `handle_volte_unauthorized()` later calls
   `volte_set_transport()`, `tcp_connect_new_sock()` closes the active protected TCP socket
   (`local_ip:local_port_c -> pcscf:port_s`) and microseconds later calls `connect()` on the
   exact same 4-tuple while the old socket is in `FIN_WAIT`/`TIME_WAIT`. Linux returns
   `EADDRNOTAVAIL` (`errno=99`: "Failed to change client connection addresses (errno=99)").
2. Before that `connect()` fails, `volte_set_transport()` unconditionally overwrites
   `local_addr_orig` and `remote_addr_orig` with the ALREADY-PROTECTED listener/peer ports
   (e.g. `:6000` instead of `:5060`), ignores `volte_set_xfrm()` failures, and leaves partial
   XFRM/listener state installed on error. Subsequent 30 s retries call `volte_reset_transport()`,
   tear down XFRM, and try to send an unprotected REGISTER to `:6000`, which the P-CSCF silently
   drops until the control plane freezes and rebuilds the entire container (~4-5 min downtime).

Meanwhile, a clean initial registration (`VOLTE_STATE_REGISTER`) over the preserved unprotected
`:5060` port allocates fresh `local_port_c`/`local_port_s`/SPIs, negotiates new SAs via `401`
and finishes with `200 OK` in ~3 seconds without disturbing the underlying ePDG SWu tunnel.

Changes applied:

* `res/res_pjsip_outbound_registration.c`:
  - When `VOLTE_STATE_REREGISTER` on an established SA (`transport_state->volte.registered`)
    receives `401`/`407` WITH a `Security-Server` header, return `1` from
    `handle_volte_unauthorized()` without calling the SIM or `volte_set_transport()`.
  - `handle_registration_response()` jumps to `volte_failed:` (resetting `volte_state` to
    `VOLTE_STATE_UNREGISTERED` and `registered` to `PJ_FALSE`) and, when `!destroy`, logs the
    fallback NOTICE and schedules a one-shot fresh initial REGISTER in 1 s.
  - 401 re-challenges WITHOUT `Security-Server` (T-Mobile US) stay untouched on the in-SA
    `reauth_missing_security_server.py` path; initial `VOLTE_STATE_REGISTER` is untouched.
  - Track queued/SIM-pending responses (`volte_pending_responses`) across the response object
    lifetime so competing fallback-timer and transport-shutdown tasks coalesce cleanly on the
    serializer without rotating ports/SPIs while an attempt or queued response is in flight.
  - Distinguish callback entry (`1`) from successful serializer enqueue (`2`) in
    `register_callback_invoked`; handle synchronous `pjsip_regc_register`,
    `registration_client_send`, and timer-scheduling failures by transitioning out of
    `Registered` and scheduling retry backoff; defer `pjsip_tx_data_add_ref(tdata)` until
    after `volte_registration_client()` substitution so neither swaps nor failures leak `tdata`.
  - Move VoLTE transport-shutdown cleanup from `registration_transport_shutdown_cb()` (which
    runs under PJPROJECT's `tpmgr` lock) onto `reregister_immediately_cb()` on the registration
    serializer, eliminating AB-BA lock inversion with `volte_reset_transport()`. Tag transport
    monitors with a monotonic `volte_monitor_gen`, defer cleanup via
    `volte_transport_shutdown_pending` whenever a transaction or response is active (so
    `pjsip_regc_release_transport()` never races unlocked PJPROJECT registration state), and
    detect dead transports on `200 OK` (`AST_TRANSPORT_MONITOR_REG_NOT_FOUND` / `is_shutdown`)
    so a line can never remain falsely Registered after a concurrent transport drop.
* `res/res_pjsip_outbound_registration/volte.c`:
  - Restore any retained `volte.tp_factory` listener independently of `volte.transport`,
    propagate `volte_reset_transport_factory()` errors (preserving `tp_factory` on failure),
    skip socket reuse on already-shutdown transports, and pass a stack copy of `local_addr_orig`
    to `connect_new_sock()` inside `volte_reset_transport()`.
  - Validate `tdata`, `tdata->tp_info.transport`, and `factory` at the top of
    `volte_set_transport()`; preserve `local_addr_orig`/`remote_addr_orig` once protected;
    check `volte_set_xfrm()` return status; transactionally roll back XFRM, original `:5060`
    listener (even when `pjsip_tcp_transport_restart()` fails after closing the old listener),
    and factory client overrides on error.
* `res/res_pjsip/pjsip_transport_management.c` & `res/res_pjsip/pjsip_transport_events.c`:
  - Deduplicate `monitored_transports` on `PJSIP_TP_STATE_CONNECTED`, reindex any existing
    `transport_monitor` in `active_transports` under the container lock (preserving registered
    shutdown callbacks and a single `pjsip_transport_add_ref`) across VoLTE socket reconnects,
    and require exact `pjsip_transport *` pointer identity across
    `transport_state_do_reg_callbacks()`, `ast_sip_transport_monitor_register_replace()`, and
    `ast_sip_transport_monitor_unregister()` so neither changed `remote_name` nor multiple
    transports sharing a remote `ip:port` can mis-target a monitor.
"""

import os
import sys
from pathlib import Path


AST_SRC = Path(os.environ.get("AST_SRC", "/home/asterisk-build/asterisk"))
REG_SOURCE = AST_SRC / "res/res_pjsip_outbound_registration.c"
VOLTE_SOURCE = AST_SRC / "res/res_pjsip_outbound_registration/volte.c"
TP_MGMT_SOURCE = AST_SRC / "res/res_pjsip/pjsip_transport_management.c"
TP_EVENTS_SOURCE = AST_SRC / "res/res_pjsip/pjsip_transport_events.c"

MARKER = "PATCH volte_reregister_rekey_fallback"

# --- res/res_pjsip_outbound_registration.c anchors ---

CLIENT_STATE_FIELD_ANCHOR = (
    "\t/*! \\brief Non-zero if we have attempted sending a REGISTER with resync */\n"
    "\tunsigned int resync_attempted:1;\n"
    "};\n"
)

CLIENT_STATE_FIELD_REPLACEMENT = (
    "\t/*! \\brief Non-zero if we have attempted sending a REGISTER with resync */\n"
    "\tunsigned int resync_attempted:1;\n"
    "\t/* " + MARKER + ": count of queued or SIM-pending registration responses\n"
    "\t * guarding against duplicate serializer attempts before handle_registration_response runs,\n"
    "\t * plus a monotonic monitor generation and deferred shutdown flag. */\n"
    "\tunsigned int volte_pending_responses;\n"
    "\tuint64_t volte_monitor_gen;\n"
    "\tunsigned int volte_transport_shutdown_pending:1;\n"
    "\tunsigned int volte_unregistering:1;\n"
    "};\n"
)

RESP_STRUCT_FIELD_ANCHOR = (
    "\t/*! \\brief Retry-After value */\n"
    "\tint retry_after;\n"
)

RESP_STRUCT_FIELD_REPLACEMENT = (
    "\t/*! \\brief Retry-After value */\n"
    "\tint retry_after;\n"
    "\t/* " + MARKER + ": preserve PJPROJECT's param->is_unreg across async SIM re-entry. */\n"
    "\tpj_bool_t is_unreg;\n"
)

VOLTE_REG_CLIENT_DECL_ANCHOR = (
    "\tstruct ast_sip_auth *auth;\n"
    "\tint ret = -1;\n"
)

VOLTE_REG_CLIENT_DECL_REPLACEMENT = (
    "\tstruct ast_sip_auth *auth;\n"
    "\tint ret = -1;\n"
    "\tint release_dead_client_tp = 0;\n"
)

VOLTE_RESET_CALL_ANCHOR = (
    "\t\tif (volte_reset_transport(transport_state)) {\n"
    '\t\t\tast_log(LOG_ERROR, "Failed to reset transport. Ignoring!\\n");\n'
    "\t\t\tgoto out;\n"
    "\t\t}\n"
)

VOLTE_RESET_CALL_REPLACEMENT = (
    "\t\t/* " + MARKER + ": if the previous protected transport already entered\n"
    "\t\t * shutdown (e.g. an async connect_new_sock() failure), defer releasing\n"
    "\t\t * client_state's transport references until after ao2_unlock(transport_state)\n"
    "\t\t * so pjsip_regc_send() creates a clean TCP transport with zero nested locks. */\n"
    "\t\t{\n"
    "\t\t\tint prev_tp_shutdown = (transport_state->volte.transport\n"
    "\t\t\t\t&& (transport_state->volte.transport->is_shutdown\n"
    "\t\t\t\t    || transport_state->volte.transport->is_destroying));\n"
    "\n"
    "\t\t\tif (volte_reset_transport(transport_state)) {\n"
    '\t\t\t\tast_log(LOG_ERROR, "Failed to reset transport. Ignoring!\\n");\n'
    "\t\t\t\tgoto out;\n"
    "\t\t\t}\n"
    "\t\t\tif (prev_tp_shutdown) {\n"
    "\t\t\t\trelease_dead_client_tp = 1;\n"
    "\t\t\t}\n"
    "\t\t}\n"
)

VOLTE_REG_CLIENT_OUT_ANCHOR = (
    "out:\n"
    "\tao2_cleanup(endpt);\n"
    "\tao2_cleanup(transp);\n"
    "\tif (transport_state)\n"
    "\t\tao2_unlock(transport_state);\n"
    "\tao2_cleanup(transport_state);\n"
    "\treturn ret;\n"
)

VOLTE_REG_CLIENT_OUT_REPLACEMENT = (
    "out:\n"
    "\tao2_cleanup(endpt);\n"
    "\tao2_cleanup(transp);\n"
    "\tif (transport_state)\n"
    "\t\tao2_unlock(transport_state);\n"
    "\tao2_cleanup(transport_state);\n"
    "\tif (release_dead_client_tp) {\n"
    "\t\tif (client_state->challenge && client_state->challenge->tp_info.transport) {\n"
    "\t\t\tpjsip_transport_dec_ref(client_state->challenge->tp_info.transport);\n"
    "\t\t\tclient_state->challenge->tp_info.transport = NULL;\n"
    "\t\t}\n"
    "\t\tif (client_state->last_tdata && client_state->last_tdata->tp_info.transport) {\n"
    "\t\t\tclient_state->last_tdata->tp_info.transport = NULL;\n"
    "\t\t}\n"
    "\t\tif (client_state->client) {\n"
    "\t\t\tpjsip_regc_info regc_info;\n"
    "\n"
    "\t\t\tpjsip_regc_get_info(client_state->client, &regc_info);\n"
    "\t\t\tif (regc_info.is_busy != PJ_TRUE) {\n"
    "\t\t\t\tpjsip_regc_release_transport(client_state->client);\n"
    "\t\t\t} else {\n"
    "\t\t\t\tclient_state->volte_transport_shutdown_pending = 1;\n"
    "\t\t\t}\n"
    "\t\t}\n"
    "\t}\n"
    "\treturn ret;\n"
)

REREG_SWAP_ANCHOR = (
    "\t\t/* We drop the old message and hold the reference for the new message. */\n"
    "\t\tpjsip_tx_data_dec_ref(*tdata_p);\n"
    "\t\tpjsip_tx_data_add_ref(tdata);\n"
    "\t\t*tdata_p = tdata;\n"
)

REREG_SWAP_REPLACEMENT = (
    "\t\t/* " + MARKER + ": registration_client_send() now adds the last_tdata\n"
    "\t\t * reference AFTER volte_registration_client(), so drop the discarded\n"
    "\t\t * initial tdata once and hand back the single caller reference on tdata. */\n"
    "\t\tpjsip_tx_data_dec_ref(*tdata_p);\n"
    "\t\t*tdata_p = tdata;\n"
)

SEND_REF_AND_VOLTE_ANCHOR = (
    "\t/*\n"
    "\t * We also bump tdata in expectation of saving it to client_state->last_tdata.\n"
    "\t * We have to do it BEFORE pjsip_regc_send because if it succeeds, it decrements\n"
    "\t * the ref count on its own.\n"
    "\t */\n"
    "\tpjsip_tx_data_add_ref(tdata);\n"
    "\n"
    "\t/* Add Security-Verify or Security-Client headers */\n"
    "\tadd_security_headers(client_state, tdata);\n"
    "\n"
    "\t/*\n"
    "\t * Set the transport in case transports were reloaded.\n"
    "\t * When pjproject removes the extraneous error messages produced,\n"
    "\t * we can check status and only set the transport and resend if there was an error\n"
    "\t */\n"
    "\tast_sip_set_tpselector_from_transport_name(client_state->transport_name, &selector);\n"
    "\tpjsip_regc_set_transport(client_state->client, &selector);\n"
    "\tast_sip_tpselector_unref(&selector);\n"
    "\n"
    "\t/* Create / update IMS headers and reset transport. */\n"
    "\tif (client_state->volte && (client_state->volte_state == VOLTE_STATE_REGISTER ||\n"
    "\t\t\t\t    client_state->volte_state == VOLTE_STATE_REREGISTER ||\n"
    "\t\t\t\t    client_state->volte_state == VOLTE_STATE_UNREGISTER ||\n"
    "\t\t\t\t    client_state->volte_state == VOLTE_STATE_RESYNC)) {\n"
    "\t\tif (volte_registration_client(client_state, &tdata)) {\n"
    "\t\t\tpjsip_tx_data_dec_ref(tdata);\n"
    "\t\t\tao2_ref(client_state, -1);\n"
    "\t\t\treturn -1;\n"
    "\t\t}\n"
    "\t}\n"
    "\n"
    "\tstatus = pjsip_regc_send(client_state->client, tdata);\n"
)

SEND_REF_AND_VOLTE_REPLACEMENT = (
    "\t/* Add Security-Verify or Security-Client headers */\n"
    "\tadd_security_headers(client_state, tdata);\n"
    "\n"
    "\t/*\n"
    "\t * Set the transport in case transports were reloaded.\n"
    "\t * When pjproject removes the extraneous error messages produced,\n"
    "\t * we can check status and only set the transport and resend if there was an error\n"
    "\t */\n"
    "\tast_sip_set_tpselector_from_transport_name(client_state->transport_name, &selector);\n"
    "\tpjsip_regc_set_transport(client_state->client, &selector);\n"
    "\tast_sip_tpselector_unref(&selector);\n"
    "\n"
    "\t/* Create / update IMS headers and reset transport. */\n"
    "\tif (client_state->volte && (client_state->volte_state == VOLTE_STATE_REGISTER ||\n"
    "\t\t\t\t    client_state->volte_state == VOLTE_STATE_REREGISTER ||\n"
    "\t\t\t\t    client_state->volte_state == VOLTE_STATE_UNREGISTER ||\n"
    "\t\t\t\t    client_state->volte_state == VOLTE_STATE_RESYNC)) {\n"
    "\t\tif (volte_registration_client(client_state, &tdata)) {\n"
    "\t\t\t/* " + MARKER + ": tdata still holds only the caller reference here. */\n"
    "\t\t\tpjsip_tx_data_dec_ref(tdata);\n"
    "\t\t\tao2_ref(client_state, -1);\n"
    "\t\t\treturn -1;\n"
    "\t\t}\n"
    "\t}\n"
    "\n"
    "\t/* Bump tdata for client_state->last_tdata AFTER any VoLTE request substitution. */\n"
    "\tpjsip_tx_data_add_ref(tdata);\n"
    "\n"
    "\tstatus = pjsip_regc_send(client_state->client, tdata);\n"
)

SEND_RETURN_ANCHOR = (
    "\tclient_state->last_tdata = tdata;\n"
    "\n"
    "\treturn status;\n"
)

SEND_RETURN_REPLACEMENT = (
    "\tclient_state->last_tdata = tdata;\n"
    "\n"
    "\t/* " + MARKER + ": callback_invoked==2 means a response task was accepted\n"
    "\t * by the serializer and owns recovery; callback_invoked==1 means the callback\n"
    "\t * ran (balancing refs) but failed to enqueue recovery, so return an error. */\n"
    "\treturn (*callback_invoked == 1) ? -1 : ((*callback_invoked == 2) ? PJ_SUCCESS : status);\n"
)

VOLTE_SET_STATE_ANCHOR = (
    "static void volte_set_state(struct sip_outbound_registration_client_state *client_state, enum volte_state state)\n"
    "{\n"
    '\tast_debug(1, "Change VoLTE state to %s\\n", volte_state_names[state]);\n'
    "\tclient_state->volte_state = state;\n"
    "}\n"
)

VOLTE_SET_STATE_REPLACEMENT = (
    "static void volte_set_state(struct sip_outbound_registration_client_state *client_state, enum volte_state state)\n"
    "{\n"
    '\tast_debug(1, "Change VoLTE state to %s\\n", volte_state_names[state]);\n'
    "\tclient_state->volte_state = state;\n"
    "\t/* " + MARKER + ": persist unregister intent across async SIM auth and\n"
    "\t * authenticated resubmission (VOLTE_STATE_SIM_REQUEST -> VOLTE_STATE_RESPONSE). */\n"
    "\tif (state == VOLTE_STATE_UNREGISTER) {\n"
    "\t\tclient_state->volte_unregistering = 1;\n"
    "\t} else if (state == VOLTE_STATE_REGISTER || state == VOLTE_STATE_REREGISTER) {\n"
    "\t\tclient_state->volte_unregistering = 0;\n"
    "\t}\n"
    "}\n"
)

CLIENT_REG_PROLOGUE_ANCHOR = (
    "/*! \\brief Callback function for registering */\n"
    "static int handle_client_registration(void *data)\n"
)

CLIENT_REG_PROLOGUE_REPLACEMENT = (
    "/* " + MARKER + ": forward declarations for synchronous failure recovery. */\n"
    "static void schedule_registration(struct sip_outbound_registration_client_state *client_state, unsigned int seconds);\n"
    "static void update_client_state_status(struct sip_outbound_registration_client_state *client_state, enum sip_outbound_registration_status status);\n"
    "static int volte_set_transport_state(struct sip_outbound_registration_client_state *client_state, pj_bool_t registered);\n"
    "static void volte_cleanup_shutdown_transport(struct sip_outbound_registration_client_state *client_state);\n"
    "\n"
    + CLIENT_REG_PROLOGUE_ANCHOR
)

CLIENT_REG_HEAD_ANCHOR = (
    "\tif (client_state->status == SIP_REGISTRATION_STOPPED\n"
    "\t\t|| pjsip_regc_register(client_state->client, PJ_FALSE, &tdata) != PJ_SUCCESS) {\n"
    "\t\treturn 0;\n"
    "\t}\n"
)

CLIENT_REG_HEAD_REPLACEMENT = (
    "\tif (client_state->status == SIP_REGISTRATION_STOPPED) {\n"
    "\t\treturn 0;\n"
    "\t}\n"
    "\t/* " + MARKER + ": coalesce competing VoLTE triggers (fallback timer vs\n"
    "\t * transport-shutdown recovery) while a transaction, queued response, or SIM\n"
    "\t * request is already active, before rotating ports/SPIs. */\n"
    "\tif (client_state->volte && client_state->client) {\n"
    "\t\tpjsip_regc_info regc_info;\n"
    "\t\tint response_pending;\n"
    "\n"
    "\t\tpjsip_regc_get_info(client_state->client, &regc_info);\n"
    "\t\tao2_lock(client_state);\n"
    "\t\tresponse_pending = client_state->volte_response != NULL\n"
    "\t\t\t|| client_state->volte_pending_responses > 0;\n"
    "\t\tao2_unlock(client_state);\n"
    "\t\tif (regc_info.is_busy == PJ_TRUE || response_pending) {\n"
    '\t\t\tast_debug(1, "VoLTE registration already in progress; skipping duplicate attempt\\n");\n'
    "\t\t\t/* PJPROJECT keeps regc->busy_ctr > 0 until regc_tsx_callback() returns,\n"
    "\t\t\t * which can briefly outlive handle_registration_response(). Re-arm a 1s\n"
    "\t\t\t * retry when no response is pending and recovery/shutdown cleanup is due. */\n"
    "\t\t\tif (regc_info.is_busy == PJ_TRUE && !response_pending && !client_state->destroy\n"
    "\t\t\t    && !client_state->volte_unregistering\n"
    "\t\t\t    && client_state->status != SIP_REGISTRATION_STOPPING\n"
    "\t\t\t    && client_state->status != SIP_REGISTRATION_REJECTED_PERMANENT\n"
    "\t\t\t    && (client_state->volte_transport_shutdown_pending\n"
    "\t\t\t\t|| client_state->volte_state == VOLTE_STATE_UNREGISTERED)) {\n"
    "\t\t\t\tschedule_registration(client_state, 1);\n"
    "\t\t\t}\n"
    "\t\t\treturn 0;\n"
    "\t\t}\n"
    "\t\tif (client_state->volte_transport_shutdown_pending) {\n"
    "\t\t\tclient_state->volte_monitor_gen++;\n"
    "\t\t\tvolte_cleanup_shutdown_transport(client_state);\n"
    "\t\t}\n"
    "\t}\n"
    "\tif (pjsip_regc_register(client_state->client, PJ_FALSE, &tdata) != PJ_SUCCESS) {\n"
    "\t\tif (client_state->volte && !client_state->destroy) {\n"
    "\t\t\tunsigned int retry = client_state->retry_interval ? client_state->retry_interval : 30;\n"
    "\n"
    "\t\t\tvolte_set_state(client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\t\tvolte_set_transport_state(client_state, PJ_FALSE);\n"
    "\t\t\tupdate_client_state_status(client_state, SIP_REGISTRATION_REJECTED_TEMPORARY);\n"
    '\t\t\tast_log(LOG_WARNING, "VoLTE registration send failed; retrying in \'%u\' seconds\\n", retry);\n'
    "\t\t\tschedule_registration(client_state, retry);\n"
    "\t\t}\n"
    "\t\treturn 0;\n"
    "\t}\n"
)

CLIENT_REG_SEND_ANCHOR = (
    "\t/* If we are already registered, we use re-register process (keep TCP transport) */\n"
    "\tif (client_state->volte) {\n"
    "\t\tif (client_state->volte_state == VOLTE_STATE_REGISTERED) {\n"
    "\t\t\tvolte_set_state(client_state, VOLTE_STATE_REREGISTER);\n"
    "\t\t} else {\n"
    "\t\t\tvolte_set_state(client_state, VOLTE_STATE_REGISTER);\n"
    "\t\t}\n"
    "\t}\n"
    "\n"
    "\tregistration_client_send(client_state, tdata);\n"
    "\n"
    "\treturn 0;\n"
    "}\n"
)

CLIENT_REG_SEND_REPLACEMENT = (
    "\t/* If we are already registered, we use re-register process (keep TCP transport) */\n"
    "\tif (client_state->volte) {\n"
    "\t\tif (client_state->volte_state == VOLTE_STATE_REGISTERED) {\n"
    "\t\t\tvolte_set_state(client_state, VOLTE_STATE_REREGISTER);\n"
    "\t\t} else {\n"
    "\t\t\tclient_state->volte_monitor_gen++;\n"
    "\t\t\tvolte_set_state(client_state, VOLTE_STATE_REGISTER);\n"
    "\t\t}\n"
    "\t}\n"
    "\n"
    "\t/* " + MARKER + ": if synchronous send/reset fails with no queued response\n"
    "\t * task, leave SIP_REGISTRATION_REGISTERED and arm retry backoff so the line\n"
    "\t * cannot strand forever without retrying. */\n"
    "\tif (registration_client_send(client_state, tdata) != PJ_SUCCESS) {\n"
    "\t\tif (client_state->volte && !client_state->destroy\n"
    "\t\t    && client_state->status != SIP_REGISTRATION_STOPPED) {\n"
    "\t\t\tunsigned int retry = client_state->retry_interval ? client_state->retry_interval : 30;\n"
    "\n"
    "\t\t\tvolte_set_state(client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\t\tvolte_set_transport_state(client_state, PJ_FALSE);\n"
    "\t\t\tupdate_client_state_status(client_state, SIP_REGISTRATION_REJECTED_TEMPORARY);\n"
    '\t\t\tast_log(LOG_WARNING, "VoLTE registration send failed; retrying in \'%u\' seconds\\n", retry);\n'
    "\t\t\tschedule_registration(client_state, retry);\n"
    "\t\t}\n"
    "\t}\n"
    "\n"
    "\treturn 0;\n"
    "}\n"
)

SCHEDULE_TIMER_FAIL_ANCHOR = (
    "\tif (pjsip_endpt_schedule_timer(ast_sip_get_pjsip_endpoint(), &client_state->timer, &delay) != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_WARNING, "Failed to schedule registration to server \'%.*s\' from client \'%.*s\'\\n",\n'
    "\t\t\t\t(int) info.server_uri.slen, info.server_uri.ptr,\n"
    "\t\t\t\t(int) info.client_uri.slen, info.client_uri.ptr);\n"
    "\t\tao2_ref(client_state, -1);\n"
    "\t}\n"
)

SCHEDULE_TIMER_FAIL_REPLACEMENT = (
    "\tif (pjsip_endpt_schedule_timer(ast_sip_get_pjsip_endpoint(), &client_state->timer, &delay) != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_WARNING, "Failed to schedule registration to server \'%.*s\' from client \'%.*s\'\\n",\n'
    "\t\t\t\t(int) info.server_uri.slen, info.server_uri.ptr,\n"
    "\t\t\t\t(int) info.client_uri.slen, info.client_uri.ptr);\n"
    "\t\tif (client_state->volte && client_state->status == SIP_REGISTRATION_REGISTERED) {\n"
    "\t\t\tupdate_client_state_status(client_state, SIP_REGISTRATION_REJECTED_TEMPORARY);\n"
    "\t\t}\n"
    "\t\tao2_ref(client_state, -1);\n"
    "\t}\n"
)

RESP_DESTROY_ANCHOR = (
    "\tcancel_sim_timer(response);\n"
    "\n"
    "\tao2_cleanup(response->client_state);\n"
)

RESP_DESTROY_REPLACEMENT = (
    "\tcancel_sim_timer(response);\n"
    "\n"
    "\tif (response->client_state) {\n"
    "\t\tao2_lock(response->client_state);\n"
    "\t\tif (response->client_state->volte_pending_responses > 0) {\n"
    "\t\t\tresponse->client_state->volte_pending_responses--;\n"
    "\t\t}\n"
    "\t\tao2_unlock(response->client_state);\n"
    "\t}\n"
    "\tao2_cleanup(response->client_state);\n"
)

REREG_IMMEDIATELY_ANCHOR = (
    "static int reregister_immediately_cb(void *obj)\n"
    "{\n"
    "\tstruct sip_outbound_registration_state *state = obj;\n"
    "\n"
    "\tif (state->client_state->status != SIP_REGISTRATION_REGISTERED) {\n"
    "\t\tao2_ref(state, -1);\n"
    "\t\treturn 0;\n"
    "\t}\n"
    "\n"
    "\tif (DEBUG_ATLEAST(1)) {\n"
    "\t\tpjsip_regc_info info;\n"
    "\n"
    "\t\tpjsip_regc_get_info(state->client_state->client, &info);\n"
    "\t\tast_log(LOG_DEBUG,\n"
    '\t\t\t"Outbound registration transport to server \'%.*s\' from client \'%.*s\' shutdown\\n",\n'
    "\t\t\t(int) info.server_uri.slen, info.server_uri.ptr,\n"
    "\t\t\t(int) info.client_uri.slen, info.client_uri.ptr);\n"
    "\t}\n"
    "\n"
    "\tcancel_registration(state->client_state);\n"
    "\n"
    "\tao2_ref(state->client_state, +1);\n"
    "\thandle_client_registration(state->client_state);\n"
    "\n"
    "\tao2_ref(state, -1);\n"
    "\treturn 0;\n"
    "}\n"
)

REREG_IMMEDIATELY_REPLACEMENT = (
    "/* " + MARKER + ": generation-tagged transport monitor payload and serializer\n"
    " * task so stale shutdown callbacks are ignored without ever dereferencing raw\n"
    " * pjsip_transport pointers or acquiring locks under PJPROJECT's tpmgr lock. */\n"
    "struct registration_transport_monitor {\n"
    "\tuint64_t generation;\n"
    "\tchar registration_name[0];\n"
    "};\n"
    "\n"
    "struct reregister_immediately_task {\n"
    "\tstruct sip_outbound_registration_state *state;\n"
    "\tuint64_t generation;\n"
    "};\n"
    "\n"
    "static void reregister_immediately_task_destroy(void *obj)\n"
    "{\n"
    "\tstruct reregister_immediately_task *task = obj;\n"
    "\n"
    "\tao2_cleanup(task->state);\n"
    "}\n"
    "\n"
    "/* Release shutdown VoLTE transport state strictly on client_state->serializer\n"
    " * after confirming no PJSIP registration transaction is busy. */\n"
    "static void volte_cleanup_shutdown_transport(\n"
    "\tstruct sip_outbound_registration_client_state *client_state)\n"
    "{\n"
    "\tstruct ast_sip_transport_state *transport_state = NULL;\n"
    "\tint regc_busy = 0;\n"
    "\n"
    "\t/* Release TCP transport from previous challenge message (holds transport ref). */\n"
    "\tif (client_state->challenge && client_state->challenge->tp_info.transport) {\n"
    "\t\tpjsip_transport_dec_ref(client_state->challenge->tp_info.transport);\n"
    "\t\tclient_state->challenge->tp_info.transport = NULL;\n"
    "\t}\n"
    "\t/* Clear unreferenced transport pointer on last transmitted message without dereferencing. */\n"
    "\tif (client_state->last_tdata && client_state->last_tdata->tp_info.transport) {\n"
    "\t\tclient_state->last_tdata->tp_info.transport = NULL;\n"
    "\t}\n"
    "\tif (client_state->client) {\n"
    "\t\tpjsip_regc_info regc_info;\n"
    "\n"
    "\t\tpjsip_regc_get_info(client_state->client, &regc_info);\n"
    "\t\tif (regc_info.is_busy != PJ_TRUE) {\n"
    "\t\t\tpjsip_regc_release_transport(client_state->client);\n"
    "\t\t} else {\n"
    "\t\t\t/* regc_tsx_callback() has not dropped busy_ctr yet; retain the pending\n"
    "\t\t\t * flag so the next idle serializer pass releases regc->last_transport. */\n"
    "\t\t\tregc_busy = 1;\n"
    "\t\t}\n"
    "\t}\n"
    "\tclient_state->volte_transport_shutdown_pending = regc_busy ? 1 : 0;\n"
    "\tif (!get_endpoint_transport_transport_state(client_state, NULL, NULL, &transport_state)) {\n"
    "\t\tao2_lock(transport_state);\n"
    "\t\tvolte_reset_transport_factory(transport_state);\n"
    "\t\ttransport_state->volte.transport = NULL;\n"
    "\t\ttransport_state->volte.registered = PJ_FALSE;\n"
    "\t\tao2_unlock(transport_state);\n"
    "\t\tao2_cleanup(transport_state);\n"
    "\t}\n"
    "\tvolte_set_state(client_state, VOLTE_STATE_UNREGISTERED);\n"
    "}\n"
    "\n"
    "static int reregister_immediately_cb(void *obj)\n"
    "{\n"
    "\tstruct reregister_immediately_task *task = obj;\n"
    "\tstruct sip_outbound_registration_state *state = task->state;\n"
    "\n"
    "\tif (state->client_state->volte) {\n"
    "\t\tint regc_busy = 0;\n"
    "\t\tint response_pending = 0;\n"
    "\t\tint was_unregistering = (state->client_state->volte_unregistering\n"
    "\t\t\t|| state->client_state->volte_state == VOLTE_STATE_UNREGISTER);\n"
    "\n"
    "\t\tif (task->generation != state->client_state->volte_monitor_gen) {\n"
    "\t\t\tao2_ref(task, -1);\n"
    "\t\t\treturn 0;\n"
    "\t\t}\n"
    "\t\tif (state->client_state->client) {\n"
    "\t\t\tpjsip_regc_info regc_info;\n"
    "\n"
    "\t\t\tpjsip_regc_get_info(state->client_state->client, &regc_info);\n"
    "\t\t\tregc_busy = (regc_info.is_busy == PJ_TRUE);\n"
    "\t\t}\n"
    "\t\tao2_lock(state->client_state);\n"
    "\t\tif (state->client_state->volte_response != NULL) {\n"
    "\t\t\tresponse_pending = 1;\n"
    "\t\t\tif (state->client_state->volte_response->is_unreg) {\n"
    "\t\t\t\twas_unregistering = 1;\n"
    "\t\t\t}\n"
    "\t\t}\n"
    "\t\tif (state->client_state->volte_pending_responses > 0) {\n"
    "\t\t\tresponse_pending = 1;\n"
    "\t\t}\n"
    "\t\tao2_unlock(state->client_state);\n"
    "\t\tif (regc_busy || response_pending) {\n"
    "\t\t\t/* Defer cleanup until the active transaction/response settles on\n"
    "\t\t\t * the serializer so pjsip_regc_release_transport() never races\n"
    "\t\t\t * PJPROJECT's unlocked regc->last_transport state. When no response\n"
    "\t\t\t * is pending, regc_busy may be the tail of regc_tsx_callback()'s\n"
    "\t\t\t * busy_ctr after the response was already consumed; arm a 1s retry\n"
    "\t\t\t * only when the line is actively registered and not unregistering. */\n"
    "\t\t\tstate->client_state->volte_transport_shutdown_pending = 1;\n"
    "\t\t\tif (regc_busy && !response_pending && !state->client_state->destroy\n"
    "\t\t\t    && !was_unregistering\n"
    "\t\t\t    && state->client_state->status == SIP_REGISTRATION_REGISTERED) {\n"
    "\t\t\t\tschedule_registration(state->client_state, 1);\n"
    "\t\t\t}\n"
    "\t\t\tao2_ref(task, -1);\n"
    "\t\t\treturn 0;\n"
    "\t\t}\n"
    "\t\tstate->client_state->volte_monitor_gen++;\n"
    "\t\tvolte_cleanup_shutdown_transport(state->client_state);\n"
    "\t\tif (was_unregistering) {\n"
    "\t\t\tstate->client_state->volte_unregistering = 0;\n"
    "\t\t\tupdate_client_state_status(state->client_state, SIP_REGISTRATION_UNREGISTERED);\n"
    "\t\t\tcancel_registration(state->client_state);\n"
    "\t\t\tao2_ref(task, -1);\n"
    "\t\t\treturn 0;\n"
    "\t\t}\n"
    "\t}\n"
    "\n"
    "\tif (state->client_state->status != SIP_REGISTRATION_REGISTERED) {\n"
    "\t\tao2_ref(task, -1);\n"
    "\t\treturn 0;\n"
    "\t}\n"
    "\n"
    "\tif (DEBUG_ATLEAST(1)) {\n"
    "\t\tpjsip_regc_info info;\n"
    "\n"
    "\t\tpjsip_regc_get_info(state->client_state->client, &info);\n"
    "\t\tast_log(LOG_DEBUG,\n"
    '\t\t\t"Outbound registration transport to server \'%.*s\' from client \'%.*s\' shutdown\\n",\n'
    "\t\t\t(int) info.server_uri.slen, info.server_uri.ptr,\n"
    "\t\t\t(int) info.client_uri.slen, info.client_uri.ptr);\n"
    "\t}\n"
    "\n"
    "\tcancel_registration(state->client_state);\n"
    "\n"
    "\tao2_ref(state->client_state, +1);\n"
    "\thandle_client_registration(state->client_state);\n"
    "\n"
    "\tao2_ref(task, -1);\n"
    "\treturn 0;\n"
    "}\n"
)

SHUTDOWN_CB_MONITOR_ANCHOR = (
    "static void registration_transport_shutdown_cb(void *obj)\n"
    "{\n"
    "\tconst char *registration_name = obj;\n"
    "\tstruct sip_outbound_registration_state *state;\n"
    "\n"
    '\tast_log(LOG_WARNING, "PJSIP transport \'%s\' failed.\\n", registration_name);\n'
    "\n"
    "\tstate = get_state(registration_name);\n"
    "\tif (!state) {\n"
    "\t\t/* Registration no longer exists or shutting down. */\n"
    "\t\treturn;\n"
    "\t}\n"
    "\n"
    "\t/* VoLTE keeps TCP connection closed until next SIP message (REGISTER/INVITE).\n"
    "\t *\n"
    "\t * In order remove the TCP transport and close its socket, the all references to that transport must be\n"
    "\t * removed. It is important to close the socket, so that it can be opened with the same local and remote\n"
    "\t * address (IP+port).\n"
    "\t *\n"
    "\t * To verify that the transport is removed, add ref counter print to pjsip_transport_add_ref() and\n"
    "\t * pjsip_transport_dec_ref() of PJSIP.\n"
    "\t */\n"
    "\tif (state->client_state->volte) {\n"
    "\t\tstruct ast_sip_transport_state *transport_state = NULL;\n"
    "\n"
    "\t\t/* Relese TCP transport from previous challenge message. */\n"
    "\t\tif (state->client_state->challenge && state->client_state->challenge->tp_info.transport) {\n"
    "\t\t\tpjsip_transport_dec_ref(state->client_state->challenge->tp_info.transport);\n"
    "\t\t\tstate->client_state->challenge->tp_info.transport = NULL;\n"
    "\t\t}\n"
    "\t\t/* Relese TCP transport from last transmitted message. */\n"
    "\t\tif (state->client_state->last_tdata && state->client_state->last_tdata->tp_info.transport) {\n"
    "\t\t\t/* There is no ref incremented on the transport.\n"
    "\t\t\t * We just remove the transport, to prevent use-after-free.\n"
    "\t\t\t * There shouldn't be any use of the transport, because the\n"
    "\t\t\t * last_tdata is used only for obtaining data from the last\n"
    "\t\t\t * transmitted REGISTER message.\n"
    "\t\t\t */\n"
    "\t\t\tstate->client_state->last_tdata->tp_info.transport = NULL;\n"
    "\t\t}\n"
    "\t\t/* Relese transport from registration process, so reference to TCP transport is dropped. */\n"
    "\t\tif (state->client_state->client) {\n"
    "\t\t\tpjsip_regc_release_transport(state->client_state->client);\n"
    "\t\t}\n"
    "\t\t/* Remove transport reference from volte process. */\n"
    "\t\tif (!get_endpoint_transport_transport_state(state->client_state, NULL, NULL, &transport_state)) {\n"
    "\t\t\tvolte_reset_transport_factory(transport_state);\n"
    "\t\t\ttransport_state->volte.transport = NULL;\n"
    "\t\t\tao2_cleanup(transport_state);\n"
    "\t\t}\n"
    "\t\tvolte_set_state(state->client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\tvolte_set_transport_state(state->client_state, PJ_FALSE);\n"
    "\t\tif (ast_sip_push_task(state->client_state->serializer, reregister_immediately_cb, state)) {\n"
    "\t\t\tao2_ref(state, -1);\n"
    "\t\t}\n"
    "\t} else {\n"
    "\t\tif (ast_sip_push_task(state->client_state->serializer, reregister_immediately_cb, state)) {\n"
    "\t\t\tao2_ref(state, -1);\n"
    "\t\t}\n"
    "\t}\n"
    "}\n"
    "\n"
    "static int monitor_matcher(void *a, void *b)\n"
    "{\n"
    "\tchar *ma = a;\n"
    "\tchar *mb = b;\n"
    "\n"
    "\treturn strcmp(ma, mb) == 0;\n"
    "}\n"
    "\n"
    "static void registration_transport_monitor_setup(const char *transport_key, const char *registration_name)\n"
    "{\n"
    "\tchar *monitor;\n"
    "\n"
    "\tmonitor = ao2_alloc_options(strlen(registration_name) + 1, NULL,\n"
    "\t\tAO2_ALLOC_OPT_LOCK_NOLOCK);\n"
    "\tif (!monitor) {\n"
    "\t\treturn;\n"
    "\t}\n"
    "\tstrcpy(monitor, registration_name);/* Safe */\n"
    "\n"
    "\t/*\n"
    "\t * We'll ignore if the transport has already been shutdown before we\n"
    "\t * register the monitor.  We might get into a message spamming infinite\n"
    "\t * loop of registration, shutdown, reregistration...\n"
    "\t */\n"
    "\tast_sip_transport_monitor_register_replace_key(transport_key, registration_transport_shutdown_cb,\n"
    "\t\tmonitor, monitor_matcher);\n"
    "\tao2_ref(monitor, -1);\n"
    "}\n"
)

SHUTDOWN_CB_MONITOR_REPLACEMENT = (
    "static void registration_transport_shutdown_cb(void *obj)\n"
    "{\n"
    "\tconst struct registration_transport_monitor *monitor = obj;\n"
    "\tconst char *registration_name = monitor->registration_name;\n"
    "\tstruct sip_outbound_registration_state *state;\n"
    "\tstruct reregister_immediately_task *task;\n"
    "\n"
    '\tast_log(LOG_WARNING, "PJSIP transport \'%s\' failed.\\n", registration_name);\n'
    "\n"
    "\tstate = get_state(registration_name);\n"
    "\tif (!state) {\n"
    "\t\t/* Registration no longer exists or shutting down. */\n"
    "\t\treturn;\n"
    "\t}\n"
    "\n"
    "\t/* " + MARKER + ": never acquire transport_state or mutate serializer-owned\n"
    "\t * state while PJPROJECT holds tpmgr/transport locks; hand off generation-tagged\n"
    "\t * cleanup to reregister_immediately_cb() on state->client_state->serializer. */\n"
    "\ttask = ao2_alloc_options(sizeof(*task), reregister_immediately_task_destroy,\n"
    "\t\tAO2_ALLOC_OPT_LOCK_NOLOCK);\n"
    "\tif (!task) {\n"
    "\t\tao2_ref(state, -1);\n"
    "\t\treturn;\n"
    "\t}\n"
    "\ttask->state = state;\n"
    "\ttask->generation = monitor->generation;\n"
    "\tif (ast_sip_push_task(state->client_state->serializer, reregister_immediately_cb, task)) {\n"
    "\t\tao2_ref(task, -1);\n"
    "\t}\n"
    "}\n"
    "\n"
    "static int monitor_matcher(void *a, void *b)\n"
    "{\n"
    "\tconst struct registration_transport_monitor *ma = a;\n"
    "\tconst struct registration_transport_monitor *mb = b;\n"
    "\n"
    "\treturn strcmp(ma->registration_name, mb->registration_name) == 0;\n"
    "}\n"
    "\n"
    "static int monitor_name_matcher(void *a, void *b)\n"
    "{\n"
    "\tconst char *ma = a;\n"
    "\tconst struct registration_transport_monitor *mb = b;\n"
    "\n"
    "\treturn strcmp(ma, mb->registration_name) == 0;\n"
    "}\n"
    "\n"
    "static enum ast_transport_monitor_reg registration_transport_monitor_setup(\n"
    "\tpjsip_transport *transport, const char *registration_name, uint64_t generation)\n"
    "{\n"
    "\tstruct registration_transport_monitor *monitor;\n"
    "\tenum ast_transport_monitor_reg res;\n"
    "\n"
    "\tmonitor = ao2_alloc_options(sizeof(*monitor) + strlen(registration_name) + 1, NULL,\n"
    "\t\tAO2_ALLOC_OPT_LOCK_NOLOCK);\n"
    "\tif (!monitor) {\n"
    "\t\treturn AST_TRANSPORT_MONITOR_REG_FAILED;\n"
    "\t}\n"
    "\tmonitor->generation = generation;\n"
    "\tstrcpy(monitor->registration_name, registration_name);/* Safe */\n"
    "\n"
    "\t/* Match by exact pjsip_transport pointer so concurrent connections to the same\n"
    "\t * remote ip:port can never cross-wire or mask a dead transport on 200 OK. */\n"
    "\tres = ast_sip_transport_monitor_register_replace(transport, registration_transport_shutdown_cb,\n"
    "\t\tmonitor, monitor_matcher);\n"
    "\tao2_ref(monitor, -1);\n"
    "\treturn res;\n"
    "}\n"
)

MONITOR_SETUP_CALL_ANCHOR = (
    "\t\t\tif (PJSIP_TRANSPORT_IS_RELIABLE(response->rdata->tp_info.transport)) {\n"
    "\t\t\t\tregistration_transport_monitor_setup(response->transport_key,\n"
    "\t\t\t\t\tresponse->client_state->registration_name);\n"
    "\t\t\t}\n"
    "\n"
    "\t\t\tif (response->client_state->volte) {\n"
    "\t\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_REGISTERED);\n"
    "\t\t\t\tvolte_set_transport_state(response->client_state, PJ_TRUE);\n"
    "\t\t\t}\n"
)

MONITOR_SETUP_CALL_REPLACEMENT = (
    "\t\t\tif (PJSIP_TRANSPORT_IS_RELIABLE(response->rdata->tp_info.transport)) {\n"
    "\t\t\t\tuint64_t next_gen = response->client_state->volte_monitor_gen + 1;\n"
    "\t\t\t\tenum ast_transport_monitor_reg mon_res = registration_transport_monitor_setup(\n"
    "\t\t\t\t\tresponse->rdata->tp_info.transport, response->client_state->registration_name, next_gen);\n"
    "\n"
    "\t\t\t\tif (mon_res == AST_TRANSPORT_MONITOR_REG_SUCCESS) {\n"
    "\t\t\t\t\tresponse->client_state->volte_monitor_gen = next_gen;\n"
    "\t\t\t\t}\n"
    "\t\t\t\tif (response->client_state->volte\n"
    "\t\t\t\t    && (mon_res != AST_TRANSPORT_MONITOR_REG_SUCCESS\n"
    "\t\t\t\t\t|| response->rdata->tp_info.transport->is_shutdown\n"
    "\t\t\t\t\t|| response->rdata->tp_info.transport->is_destroying\n"
    "\t\t\t\t\t|| response->client_state->volte_transport_shutdown_pending)) {\n"
    "\t\t\t\t\t/* Transport already shut down or monitor setup failed concurrently with\n"
    "\t\t\t\t\t * 200 OK: clean up, log a distinct fallback notice (invalidating any\n"
    "\t\t\t\t\t * older timeout line), and schedule immediate re-registration instead of\n"
    "\t\t\t\t\t * remaining falsely Registered or unmonitored. */\n"
    "\t\t\t\t\tvolte_200_transport_dead = 1;\n"
    "\t\t\t\t\tresponse->client_state->volte_monitor_gen++;\n"
    "\t\t\t\t\tvolte_cleanup_shutdown_transport(response->client_state);\n"
    "\t\t\t\t\tif (!response->client_state->destroy\n"
    "\t\t\t\t\t    && response->client_state->status != SIP_REGISTRATION_STOPPED) {\n"
    '\t\t\t\t\t\tast_log(LOG_NOTICE,\n'
    '\t\t\t\t\t\t\t"VoLTE transport shut down or unmonitored during \'%d\' response; "\n'
    '\t\t\t\t\t\t\t"falling back to fresh initial registration in 1s\\n",\n'
    "\t\t\t\t\t\t\tresponse->code);\n"
    "\t\t\t\t\t\tupdate_client_state_status(response->client_state,\n"
    "\t\t\t\t\t\t\tSIP_REGISTRATION_REJECTED_TEMPORARY);\n"
    "\t\t\t\t\t\tschedule_registration(response->client_state, 1);\n"
    "\t\t\t\t\t}\n"
    "\t\t\t\t}\n"
    "\t\t\t}\n"
    "\n"
    "\t\t\tif (response->client_state->volte && !volte_200_transport_dead) {\n"
    "\t\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_REGISTERED);\n"
    "\t\t\t\tvolte_set_transport_state(response->client_state, PJ_TRUE);\n"
    "\t\t\t}\n"
)

MONITOR_UNREG_CALL_ANCHOR = (
    "\t\t\tif (PJSIP_TRANSPORT_IS_RELIABLE(response->rdata->tp_info.transport)) {\n"
    "\t\t\t\tast_sip_transport_monitor_unregister_key(response->transport_key,\n"
    "\t\t\t\t\tregistration_transport_shutdown_cb, response->client_state->registration_name,\n"
    "\t\t\t\t\tmonitor_matcher);\n"
    "\t\t\t}\n"
)

MONITOR_UNREG_CALL_REPLACEMENT = (
    "\t\t\tif (PJSIP_TRANSPORT_IS_RELIABLE(response->rdata->tp_info.transport)) {\n"
    "\t\t\t\tast_sip_transport_monitor_unregister(response->rdata->tp_info.transport,\n"
    "\t\t\t\t\tregistration_transport_shutdown_cb, response->client_state->registration_name,\n"
    "\t\t\t\t\tmonitor_name_matcher);\n"
    "\t\t\t}\n"
    "\t\t\t/* Invalidate any queued shutdown task or pending recovery timer after unregister. */\n"
    "\t\t\tresponse->client_state->volte_unregistering = 0;\n"
    "\t\t\tresponse->client_state->volte_monitor_gen++;\n"
    "\t\t\tresponse->client_state->volte_transport_shutdown_pending = 0;\n"
    "\t\t\tcancel_registration(response->client_state);\n"
)

SAVE_FIELDS_ANCHOR = (
    "\t\tsave_response_fields_to_transport(response);\n"
    "\t\tif (response->client_state->volte)\n"
    "\t\t\tstore_volte_p_associated_uri(response);\n"
)

SAVE_FIELDS_REPLACEMENT = (
    "\t\tif (!volte_200_transport_dead) {\n"
    "\t\t\tsave_response_fields_to_transport(response);\n"
    "\t\t\tif (response->client_state->volte)\n"
    "\t\t\t\tstore_volte_p_associated_uri(response);\n"
    "\t\t}\n"
)

UNAUTH_ANCHOR = (
    "\tdefault:\n"
    '\t\tast_debug(1, "Processing REGISTER response from IMS\\n");\n'
    "\t\t/* Remove existing autorization header. */\n"
)

UNAUTH_REPLACEMENT = (
    "\tdefault:\n"
    '\t\tast_debug(1, "Processing REGISTER response from IMS\\n");\n'
    "\t\t/* " + MARKER + ": an in-SA VoLTE re-REGISTER reuses the active\n"
    "\t\t * local_port_c/local_port_s and SPIs. When the carrier answers 401/407 WITH\n"
    "\t\t * Security-Server to renegotiate SAs (e.g. Vodafone DE), calling\n"
    "\t\t * volte_set_transport() reconnects the same TCP 4-tuple (TIME_WAIT ->\n"
    "\t\t * EADDRNOTAVAIL / errno=99) and corrupts remote_addr_orig. Challenges WITHOUT\n"
    "\t\t * Security-Server stay untouched for reauth_missing_security_server. Return 1\n"
    "\t\t * so handle_registration_response() falls back once (1s) to a fresh initial\n"
    "\t\t * REGISTER over :5060 with rotated ports and fresh SPIs. */\n"
    "\t\t{\n"
    '\t\t\tstatic const pj_str_t str_security_server = { "Security-Server", 15 };\n'
    "\n"
    "\t\t\tif (response->client_state->volte_state == VOLTE_STATE_REREGISTER\n"
    "\t\t\t    && transport_state->volte.registered\n"
    "\t\t\t    && response->rdata\n"
    "\t\t\t    && response->rdata->msg_info.msg\n"
    "\t\t\t    && pjsip_msg_find_hdr_by_name(response->rdata->msg_info.msg,\n"
    "\t\t\t\t\t&str_security_server, NULL)) {\n"
    "\t\t\t\tret = 1;\n"
    "\t\t\t\tgoto out;\n"
    "\t\t\t}\n"
    "\t\t}\n"
    "\t\t/* Remove existing autorization header. */\n"
)

DECL_ANCHOR = "\tuint8_t auts[14];\n"
DECL_REPLACEMENT = (
    DECL_ANCHOR
    + "\tint volte_reregister_rekey_fallback = 0;\n"
    + "\tint volte_dead_transport_fallback = 0;\n"
    + "\tint volte_is_unregister = (response->is_unreg\n"
    + "\t\t|| response->client_state->volte_unregistering\n"
    + "\t\t|| response->client_state->volte_state == VOLTE_STATE_UNREGISTER);\n"
    + "\tint volte_200_transport_dead = 0;\n"
)

CALL_ANCHOR = (
    "\tif ((response->code == 401 || response->code == 407) && response->client_state->volte) {\n"
    "\t\tif (handle_volte_unauthorized(response, auts)) {\n"
    "\t\t\tgoto volte_failed;\n"
    "\t\t}\n"
)

CALL_REPLACEMENT = (
    "\tif ((response->code == 401 || response->code == 407) && response->client_state->volte) {\n"
    "\t\tint volte_unauth_rc;\n"
    "\n"
    "\t\tif (response->client_state->volte_transport_shutdown_pending\n"
    "\t\t    || (response->rdata && response->rdata->tp_info.transport\n"
    "\t\t\t&& (response->rdata->tp_info.transport->is_shutdown\n"
    "\t\t\t    || response->rdata->tp_info.transport->is_destroying))) {\n"
    "\t\t\tresponse->client_state->volte_transport_shutdown_pending = 1;\n"
    "\t\t\tvolte_dead_transport_fallback = 1;\n"
    "\t\t\tgoto volte_failed;\n"
    "\t\t}\n"
    "\t\tvolte_unauth_rc = handle_volte_unauthorized(response, auts);\n"
    "\t\tif (volte_unauth_rc) {\n"
    "\t\t\t/* " + MARKER + ": 1 signals an in-SA 401/407 with Security-Server\n"
    "\t\t\t * requiring a clean initial REGISTER with rotated ports/SPIs. */\n"
    "\t\t\tif (volte_unauth_rc == 1) {\n"
    "\t\t\t\tvolte_reregister_rekey_fallback = 1;\n"
    "\t\t\t}\n"
    "\t\t\tgoto volte_failed;\n"
    "\t\t}\n"
)

UNREG_EARLY_GUARD_ANCHOR = (
    "\tif (response->code == 408 || response->code == 503) {\n"
)

UNREG_EARLY_GUARD_REPLACEMENT = (
    "\t/* " + MARKER + ": route non-2xx/non-401/non-407 unregister responses straight\n"
    "\t * to volte_failed: before 408/503 failover or 494 schedule_registration(0). */\n"
    "\tif (response->client_state->volte && volte_is_unregister\n"
    "\t    && !PJSIP_IS_STATUS_IN_CLASS(response->code, 200)\n"
    "\t    && response->code != 401 && response->code != 407) {\n"
    "\t\tgoto volte_failed;\n"
    "\t}\n"
    "\n"
    "\tif (response->code == 408 || response->code == 503) {\n"
)

VOLTE_FAILED_CLEANUP_ANCHOR = (
    "\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\t\tvolte_set_transport_state(response->client_state, PJ_FALSE);\n"
    "\t\t}\n"
    "\t}\n"
    "\tresponse->client_state->auth_attempted = 0;\n"
)

VOLTE_FAILED_CLEANUP_REPLACEMENT = (
    "\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\t\tvolte_set_transport_state(response->client_state, PJ_FALSE);\n"
    "\t\t\tif (response->client_state->volte_transport_shutdown_pending) {\n"
    "\t\t\t\tresponse->client_state->volte_monitor_gen++;\n"
    "\t\t\t\tvolte_cleanup_shutdown_transport(response->client_state);\n"
    "\t\t\t}\n"
    "\t\t}\n"
    "\t}\n"
    "\tresponse->client_state->auth_attempted = 0;\n"
)

DESTROY_ANCHOR = (
    "\t} else if (response->client_state->destroy) {\n"
    "\t\t/* We need to deal with the pending destruction instead. */\n"
)

DESTROY_REPLACEMENT = (
    DESTROY_ANCHOR
    + "\t} else if (response->client_state->volte && volte_is_unregister) {\n"
    + "\t\t/* Preserve unregister intent across all non-200 failure paths (dead-transport\n"
    + "\t\t * 401/407, 503 disconnect during authenticated resubmission, or SIM failure):\n"
    + "\t\t * finalize as Unregistered without scheduling a fresh REGISTER or retry backoff. */\n"
    + "\t\tresponse->client_state->volte_unregistering = 0;\n"
    + "\t\tupdate_client_state_status(response->client_state, SIP_REGISTRATION_UNREGISTERED);\n"
    + "\t\tcancel_registration(response->client_state);\n"
    + "\t} else if (volte_dead_transport_fallback) {\n"
    + '\t\tast_log(LOG_NOTICE,\n'
    + '\t\t\t"VoLTE transport shut down during \'%d\' challenge; "\n'
    + '\t\t\t"falling back to fresh initial registration in 1s\\n",\n'
    + "\t\t\tresponse->code);\n"
    + "\t\tupdate_client_state_status(response->client_state, SIP_REGISTRATION_REJECTED_TEMPORARY);\n"
    + "\t\tschedule_registration(response->client_state, 1);\n"
    + "\t} else if (volte_reregister_rekey_fallback) {\n"
    + "\t\t/* " + MARKER + ": one-shot fallback to a clean initial REGISTER in 1s\n"
    + "\t\t * over the preserved unprotected port with fresh ports/SPIs. Emit the\n"
    + "\t\t * notice here (after the destroy check) so shutdown never logs a skipped\n"
    + "\t\t * fallback. volte_failed: already reset volte_state and registered. */\n"
    + '\t\tast_log(LOG_NOTICE,\n'
    + '\t\t\t"VoLTE re-registration challenged with \'%d\' and \'Security-Server\'; "\n'
    + '\t\t\t"falling back to fresh initial registration in 1s\\n",\n'
    + "\t\t\tresponse->code);\n"
    + "\t\tschedule_registration(response->client_state, 1);\n"
)

RESP_CB_ASSIGN_ANCHOR = (
    "\tresponse->client_state = client_state;\n"
    "\tpj_timer_entry_init(&response->sim_timer, 0, response, sim_timeout_cb);\n"
)

RESP_CB_ASSIGN_REPLACEMENT = (
    "\tresponse->is_unreg = param->is_unreg;\n"
    "\tresponse->client_state = client_state;\n"
    "\tao2_lock(client_state);\n"
    "\tclient_state->volte_pending_responses++;\n"
    "\tao2_unlock(client_state);\n"
    "\tpj_timer_entry_init(&response->sim_timer, 0, response, sim_timeout_cb);\n"
)

RESP_CB_PUSH_ANCHOR = (
    "\tif (ast_sip_push_task(client_state->serializer, handle_registration_response, response)) {\n"
    '\t\tast_log(LOG_WARNING, "Failed to pass incoming registration response to threadpool\\n");\n'
    "\t\tao2_cleanup(response);\n"
    "\t}\n"
)

RESP_CB_PUSH_REPLACEMENT = (
    "\tif (ast_sip_push_task(client_state->serializer, handle_registration_response, response)) {\n"
    '\t\tast_log(LOG_WARNING, "Failed to pass incoming registration response to threadpool\\n");\n'
    "\t\tao2_cleanup(response);\n"
    "\t} else {\n"
    "\t\t*callback_invoked = 2;\n"
    "\t}\n"
)

# --- res/res_pjsip_outbound_registration/volte.c anchors ---

RESET_TRANSPORT_ANCHOR = (
    "\t/* Cleanup old transport. */\n"
    "\tif (transport_state->volte.transport) {\n"
    "\t\tint old_port_c, old_port_s;\n"
    "\n"
    "\t\told_port_s = pj_sockaddr_get_port(&transport_state->volte.local_addr_s);\n"
    "\t\tif (old_port_s > 0 && old_port_s < 65535) {\n"
    "\t\t\t/* Create factory with original transport port. */\n"
    "\t\t\tvolte_reset_transport_factory(transport_state);\n"
    "\t\t}\n"
    "\t\told_port_c = pj_sockaddr_get_port(&transport_state->volte.local_addr_c);\n"
    "\t\tif (old_port_c > 0 && old_port_c < 65535) {\n"
    "\t\t\t/* Create outgoing socket with original transport port. */\n"
    "\t\t\tstatus = transport_state->volte.transport->create_new_sock(transport_state->volte.transport, NULL);\n"
    "\t\t\tif (status != PJ_SUCCESS) {\n"
    '\t\t\t\tast_log(LOG_ERROR, "Failed to get connection addresses (errno=%d).\\n", errno);\n'
    "\t\t\t\treturn status;\n"
    "\t\t\t}\n"
    "\t\t\tstatus = transport_state->volte.transport->connect_new_sock(transport_state->volte.transport,\n"
    "\t\t\t\t\t\t\t\t\t\t    &transport_state->volte.local_addr_orig, &transport_state->volte.remote_addr_orig);\n"
    "\t\t\tif (status != PJ_SUCCESS) {\n"
    '\t\t\t\tast_log(LOG_ERROR, "Failed to change connection addresses (errno=%d).\\n", errno);\n'
    "\t\t\t\treturn status;\n"
    "\t\t\t}\n"
    "\t\t}\n"
    "\t\ttransport_state->volte.transport = NULL;\n"
    "\t}\n"
)

RESET_TRANSPORT_REPLACEMENT = (
    "\t/* Cleanup old transport. */\n"
    "\t/* " + MARKER + ": restore any retained server listener independently of\n"
    "\t * volte.transport, propagate listener-reset failures, skip socket reuse on\n"
    "\t * already-shutdown transports, and pass a stack copy of local_addr_orig. */\n"
    "\tif (transport_state->volte.tp_factory) {\n"
    "\t\t/* Create factory with original transport port. */\n"
    "\t\tstatus = volte_reset_transport_factory(transport_state);\n"
    "\t\tif (status != PJ_SUCCESS) {\n"
    '\t\t\tast_log(LOG_ERROR, "Failed to reset server connection addresses (errno=%d).\\n", errno);\n'
    "\t\t\treturn status;\n"
    "\t\t}\n"
    "\t}\n"
    "\tif (transport_state->volte.transport) {\n"
    "\t\tstruct pjsip_transport *tp = transport_state->volte.transport;\n"
    "\t\tint old_port_c;\n"
    "\n"
    "\t\told_port_c = pj_sockaddr_get_port(&transport_state->volte.local_addr_c);\n"
    "\t\tif (old_port_c > 0 && old_port_c < 65535 && !tp->is_shutdown && !tp->is_destroying) {\n"
    "\t\t\tpj_sockaddr local_addr_tmp = transport_state->volte.local_addr_orig;\n"
    "\n"
    "\t\t\t/* Create outgoing socket with original transport port. */\n"
    "\t\t\tstatus = tp->create_new_sock(tp, NULL);\n"
    "\t\t\tif (status != PJ_SUCCESS) {\n"
    '\t\t\t\tast_log(LOG_ERROR, "Failed to get connection addresses (errno=%d).\\n", errno);\n'
    "\t\t\t\treturn status;\n"
    "\t\t\t}\n"
    "\t\t\tstatus = tp->connect_new_sock(tp, &local_addr_tmp, &transport_state->volte.remote_addr_orig);\n"
    "\t\t\tif (status != PJ_SUCCESS) {\n"
    '\t\t\t\tast_log(LOG_ERROR, "Failed to change connection addresses (errno=%d).\\n", errno);\n'
    "\t\t\t\treturn status;\n"
    "\t\t\t}\n"
    "\t\t}\n"
    "\t\ttransport_state->volte.transport = NULL;\n"
    "\t}\n"
)

RESET_FACTORY_ANCHOR = (
    "\tif (transport_state->volte.tp_factory) {\n"
    "\t\t/* Create factory with original transport port. */\n"
    "\t\tstatus = pjsip_tcp_transport_restart(transport_state->volte.tp_factory,\n"
    "\t\t\t\t\t\t     &transport_state->volte.local_addr_orig, NULL);\n"
    "\n"
    "\t\tmemset(&transport_state->volte.tp_factory->c_local_addr, 0, sizeof(transport_state->volte.tp_factory->c_local_addr));\n"
    "\t\tmemset(&transport_state->volte.tp_factory->c_remote_addr, 0, sizeof(transport_state->volte.tp_factory->c_remote_addr));\n"
    "\t\ttransport_state->volte.tp_factory = NULL;\n"
    "\n"
    "\t\treturn status;\n"
    "\t}\n"
)

RESET_FACTORY_REPLACEMENT = (
    "\tif (transport_state->volte.tp_factory) {\n"
    "\t\t/* Create factory with original transport port. */\n"
    "\t\tstatus = pjsip_tcp_transport_restart(transport_state->volte.tp_factory,\n"
    "\t\t\t\t\t\t     &transport_state->volte.local_addr_orig, NULL);\n"
    "\n"
    "\t\tmemset(&transport_state->volte.tp_factory->c_local_addr, 0, sizeof(transport_state->volte.tp_factory->c_local_addr));\n"
    "\t\tmemset(&transport_state->volte.tp_factory->c_remote_addr, 0, sizeof(transport_state->volte.tp_factory->c_remote_addr));\n"
    "\t\t/* Retain tp_factory on restart failure so the next retry can restore :5060. */\n"
    "\t\tif (status == PJ_SUCCESS) {\n"
    "\t\t\ttransport_state->volte.tp_factory = NULL;\n"
    "\t\t}\n"
    "\n"
    "\t\treturn status;\n"
    "\t}\n"
)

SET_TRANSPORT_ANCHOR = (
    "pj_status_t volte_set_transport(struct ast_sip_transport_state *transport_state, pjsip_tx_data *tdata,\n"
    "\t\t\t\tconst pj_str_t *alg, const pj_str_t *ealg, uint8_t *ik, uint8_t *ck, uint32_t remote_spi_c,\n"
    "\t\t\t\tuint32_t remote_spi_s, uint16_t remote_port_c, uint16_t remote_port_s)\n"
    "{\n"
    "\tint local_port_c, local_port_s;\n"
    "\tpj_status_t status;\n"
    "\n"
    "\t/* Cleanup IPSec transform. */\n"
    "\tvolte_cleanup_xfrm(transport_state);\n"
    "\n"
    "\t/* Get addresses from current transport and replace the local ports. */\n"
    "\tlocal_port_c = pj_sockaddr_get_port(&transport_state->volte.local_addr_c);\n"
    "\tlocal_port_s = pj_sockaddr_get_port(&transport_state->volte.local_addr_s);\n"
    "\tmemcpy(&transport_state->volte.local_addr_c, &tdata->tp_info.transport->local_addr, sizeof(pj_sockaddr));\n"
    "\tmemcpy(&transport_state->volte.local_addr_s, &tdata->tp_info.transport->local_addr, sizeof(pj_sockaddr));\n"
    "\tmemcpy(&transport_state->volte.local_addr_orig, &tdata->tp_info.transport->factory->local_addr, sizeof(pj_sockaddr));\n"
    "\tif (transport_state->volte.local_addr_orig.addr.sa_family == PJ_AF_INET6) {\n"
    "\t\tmemset(&transport_state->volte.local_addr_orig.ipv6.sin6_addr, 0,\n"
    "\t\t       sizeof(transport_state->volte.local_addr_orig.ipv6.sin6_addr));\n"
    "\t} else {\n"
    "\t\tmemset(&transport_state->volte.local_addr_orig.ipv4.sin_addr, 0,\n"
    "\t\t       sizeof(transport_state->volte.local_addr_orig.ipv4.sin_addr));\n"
    "\t}\n"
    "\n"
    "\tmemcpy(&transport_state->volte.remote_addr_c, &tdata->tp_info.dst_addr, sizeof(pj_sockaddr));\n"
    "\tmemcpy(&transport_state->volte.remote_addr_s, &tdata->tp_info.dst_addr, sizeof(pj_sockaddr));\n"
    "\tmemcpy(&transport_state->volte.remote_addr_orig, &tdata->tp_info.dst_addr, sizeof(pj_sockaddr));\n"
    "\tpj_sockaddr_set_port(&transport_state->volte.local_addr_c, local_port_c);\n"
    "\tpj_sockaddr_set_port(&transport_state->volte.local_addr_s, local_port_s);\n"
    "\tpj_sockaddr_set_port(&transport_state->volte.remote_addr_c, remote_port_c);\n"
    "\tpj_sockaddr_set_port(&transport_state->volte.remote_addr_s, remote_port_s);\n"
    "\n"
    "\t/* Set IPSec transform. */\n"
    "\ttransport_state->volte.remote_spi_c = remote_spi_c;\n"
    "\ttransport_state->volte.remote_spi_s = remote_spi_s;\n"
    "\tvolte_set_xfrm(transport_state, alg, ealg, ik, ck);\n"
    "\n"
    "\t/* Create sockets (listening and outgoing) with new transport ports. */\n"
    "\tif (!tdata->tp_info.transport || !tdata->tp_info.transport->factory) {\n"
    '\t\tast_log(LOG_ERROR, "The Message has no transport or no transport factory. Please fix!\\n");\n'
    "\t\treturn -EINVAL;\n"
    "\t}\n"
    "\tstatus = pjsip_tcp_transport_restart(tdata->tp_info.transport->factory, &transport_state->volte.local_addr_s,\n"
    "\t\t\t\t\t     NULL);\n"
    "\tif (status != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_ERROR, "Failed to change server connection addresses (errno=%d).\\n", errno);\n'
    "\t\treturn status;\n"
    "\t}\n"
    "\tif (!tdata->tp_info.transport->create_new_sock || !tdata->tp_info.transport->connect_new_sock) {\n"
    '\t\tast_log(LOG_ERROR, "The transport protocol does not support socket change. Please fix!\\n");\n'
    "\t\treturn -ENOTSUP;\n"
    "\t}\n"
    "\tstatus = tdata->tp_info.transport->create_new_sock(tdata->tp_info.transport,\n"
    "\t\t\t\t\t\t\t\t &transport_state->volte.local_addr_c);\n"
    "\tif (status != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_ERROR, "Failed to get client connection addresses (errno=%d).\\n", errno);\n'
    "\t\treturn status;\n"
    "\t}\n"
    "\tstatus = tdata->tp_info.transport->connect_new_sock(tdata->tp_info.transport,\n"
    "\t\t\t\t\t\t\t\t  &transport_state->volte.local_addr_c,\n"
    "\t\t\t\t\t\t\t\t  &transport_state->volte.remote_addr_s);\n"
    "\tif (status != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_ERROR, "Failed to change client connection addresses (errno=%d).\\n", errno);\n'
    "\t\treturn status;\n"
    "\t}\n"
    "\ttransport_state->volte.transport = tdata->tp_info.transport;\n"
    "\ttransport_state->volte.tp_factory = tdata->tp_info.transport->factory;\n"
    "\n"
    "\t/* Update current transaction address. */\n"
    "\tmemcpy(&tdata->dest_info.addr.entry[tdata->dest_info.cur_addr].addr,\n"
    "\t       &transport_state->volte.remote_addr_s,\n"
    "\t       tdata->dest_info.addr.entry[tdata->dest_info.cur_addr].addr_len);\n"
    "\n"
    "\treturn PJ_SUCCESS;\n"
    "}\n"
)

SET_TRANSPORT_REPLACEMENT = (
    "pj_status_t volte_set_transport(struct ast_sip_transport_state *transport_state, pjsip_tx_data *tdata,\n"
    "\t\t\t\tconst pj_str_t *alg, const pj_str_t *ealg, uint8_t *ik, uint8_t *ck, uint32_t remote_spi_c,\n"
    "\t\t\t\tuint32_t remote_spi_s, uint16_t remote_port_c, uint16_t remote_port_s)\n"
    "{\n"
    "\tint local_port_c, local_port_s;\n"
    "\tpj_status_t status;\n"
    "\tpj_bool_t factory_restart_attempted = PJ_FALSE;\n"
    "\tpj_bool_t connect_attempted = PJ_FALSE;\n"
    "\n"
    "\t/* " + MARKER + ": validate transport/factory BEFORE reading addresses or\n"
    "\t * mutating XFRM. */\n"
    "\tif (!tdata || !tdata->tp_info.transport || !tdata->tp_info.transport->factory) {\n"
    '\t\tast_log(LOG_ERROR, "The Message has no transport or no transport factory. Please fix!\\n");\n'
    "\t\treturn -EINVAL;\n"
    "\t}\n"
    "\n"
    "\t/* Cleanup IPSec transform. */\n"
    "\tvolte_cleanup_xfrm(transport_state);\n"
    "\n"
    "\t/* Get addresses from current transport and replace the local ports. */\n"
    "\tlocal_port_c = pj_sockaddr_get_port(&transport_state->volte.local_addr_c);\n"
    "\tlocal_port_s = pj_sockaddr_get_port(&transport_state->volte.local_addr_s);\n"
    "\tmemcpy(&transport_state->volte.local_addr_c, &tdata->tp_info.transport->local_addr, sizeof(pj_sockaddr));\n"
    "\tmemcpy(&transport_state->volte.local_addr_s, &tdata->tp_info.transport->local_addr, sizeof(pj_sockaddr));\n"
    "\t/* Capture unprotected :5060 endpoints only when transitioning out of unprotected mode. */\n"
    "\tif (!transport_state->volte.transport && !transport_state->volte.tp_factory) {\n"
    "\t\tmemcpy(&transport_state->volte.local_addr_orig, &tdata->tp_info.transport->factory->local_addr, sizeof(pj_sockaddr));\n"
    "\t\tif (transport_state->volte.local_addr_orig.addr.sa_family == PJ_AF_INET6) {\n"
    "\t\t\tmemset(&transport_state->volte.local_addr_orig.ipv6.sin6_addr, 0,\n"
    "\t\t\t       sizeof(transport_state->volte.local_addr_orig.ipv6.sin6_addr));\n"
    "\t\t} else {\n"
    "\t\t\tmemset(&transport_state->volte.local_addr_orig.ipv4.sin_addr, 0,\n"
    "\t\t\t       sizeof(transport_state->volte.local_addr_orig.ipv4.sin_addr));\n"
    "\t\t}\n"
    "\t\tmemcpy(&transport_state->volte.remote_addr_orig, &tdata->tp_info.dst_addr, sizeof(pj_sockaddr));\n"
    "\t}\n"
    "\n"
    "\tmemcpy(&transport_state->volte.remote_addr_c, &tdata->tp_info.dst_addr, sizeof(pj_sockaddr));\n"
    "\tmemcpy(&transport_state->volte.remote_addr_s, &tdata->tp_info.dst_addr, sizeof(pj_sockaddr));\n"
    "\tpj_sockaddr_set_port(&transport_state->volte.local_addr_c, local_port_c);\n"
    "\tpj_sockaddr_set_port(&transport_state->volte.local_addr_s, local_port_s);\n"
    "\tpj_sockaddr_set_port(&transport_state->volte.remote_addr_c, remote_port_c);\n"
    "\tpj_sockaddr_set_port(&transport_state->volte.remote_addr_s, remote_port_s);\n"
    "\n"
    "\t/* Set IPSec transform and fail closed with cleanup on partial installation. */\n"
    "\ttransport_state->volte.remote_spi_c = remote_spi_c;\n"
    "\ttransport_state->volte.remote_spi_s = remote_spi_s;\n"
    "\tstatus = volte_set_xfrm(transport_state, alg, ealg, ik, ck);\n"
    "\tif (status != PJ_SUCCESS) {\n"
    "\t\tvolte_cleanup_xfrm(transport_state);\n"
    "\t\treturn status;\n"
    "\t}\n"
    "\n"
    "\t/* Create sockets (listening and outgoing) with new transport ports.\n"
    "\t * pjsip_tcp_transport_restart() closes the old listener BEFORE attempting the\n"
    "\t * new bind, so mark factory_restart_attempted first to guarantee rollback. */\n"
    "\tfactory_restart_attempted = PJ_TRUE;\n"
    "\tstatus = pjsip_tcp_transport_restart(tdata->tp_info.transport->factory, &transport_state->volte.local_addr_s,\n"
    "\t\t\t\t\t     NULL);\n"
    "\tif (status != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_ERROR, "Failed to change server connection addresses (errno=%d).\\n", errno);\n'
    "\t\tgoto set_transport_err;\n"
    "\t}\n"
    "\tif (!tdata->tp_info.transport->create_new_sock || !tdata->tp_info.transport->connect_new_sock) {\n"
    '\t\tast_log(LOG_ERROR, "The transport protocol does not support socket change. Please fix!\\n");\n'
    "\t\tstatus = -ENOTSUP;\n"
    "\t\tgoto set_transport_err;\n"
    "\t}\n"
    "\tstatus = tdata->tp_info.transport->create_new_sock(tdata->tp_info.transport,\n"
    "\t\t\t\t\t\t\t\t &transport_state->volte.local_addr_c);\n"
    "\tif (status != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_ERROR, "Failed to get client connection addresses (errno=%d).\\n", errno);\n'
    "\t\tgoto set_transport_err;\n"
    "\t}\n"
    "\tconnect_attempted = PJ_TRUE;\n"
    "\tstatus = tdata->tp_info.transport->connect_new_sock(tdata->tp_info.transport,\n"
    "\t\t\t\t\t\t\t\t  &transport_state->volte.local_addr_c,\n"
    "\t\t\t\t\t\t\t\t  &transport_state->volte.remote_addr_s);\n"
    "\tif (status != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_ERROR, "Failed to change client connection addresses (errno=%d).\\n", errno);\n'
    "\t\tgoto set_transport_err;\n"
    "\t}\n"
    "\ttransport_state->volte.transport = tdata->tp_info.transport;\n"
    "\ttransport_state->volte.tp_factory = tdata->tp_info.transport->factory;\n"
    "\n"
    "\t/* Update current transaction address. */\n"
    "\tmemcpy(&tdata->dest_info.addr.entry[tdata->dest_info.cur_addr].addr,\n"
    "\t       &transport_state->volte.remote_addr_s,\n"
    "\t       tdata->dest_info.addr.entry[tdata->dest_info.cur_addr].addr_len);\n"
    "\n"
    "\treturn PJ_SUCCESS;\n"
    "\n"
    "set_transport_err:\n"
    "\t/* Roll back XFRM and listener mutations so the next retry starts cleanly on :5060. */\n"
    "\tvolte_cleanup_xfrm(transport_state);\n"
    "\tif (factory_restart_attempted) {\n"
    "\t\tpjsip_tpfactory *factory = tdata->tp_info.transport->factory;\n"
    "\t\tpj_status_t restore_status = pjsip_tcp_transport_restart(factory,\n"
    "\t\t\t&transport_state->volte.local_addr_orig, NULL);\n"
    "\t\tmemset(&factory->c_local_addr, 0, sizeof(factory->c_local_addr));\n"
    "\t\tmemset(&factory->c_remote_addr, 0, sizeof(factory->c_remote_addr));\n"
    "\t\tif (restore_status != PJ_SUCCESS) {\n"
    '\t\t\tast_log(LOG_ERROR, "Failed to restore original server listener (errno=%d).\\n", errno);\n'
    "\t\t\ttransport_state->volte.tp_factory = factory;\n"
    "\t\t\ttransport_state->volte.transport = tdata->tp_info.transport;\n"
    "\t\t} else {\n"
    "\t\t\ttransport_state->volte.tp_factory = NULL;\n"
    "\t\t}\n"
    "\t}\n"
    "\tif (connect_attempted) {\n"
    "\t\t/* connect_new_sock() closed the prior asock before failing; keep volte.transport\n"
    "\t\t * set so volte_reset_transport() opens a fresh unprotected socket on retry. */\n"
    "\t\ttransport_state->volte.transport = tdata->tp_info.transport;\n"
    "\t}\n"
    "\treturn status;\n"
    "}\n"
)

# --- res/res_pjsip/pjsip_transport_management.c anchor ---

TP_MGMT_ANCHOR = (
    "\t\tcase PJSIP_TP_STATE_CONNECTED:\n"
    "\t\t\tmonitored = ao2_alloc_options(sizeof(*monitored),\n"
)

TP_MGMT_REPLACEMENT = (
    "\t\tcase PJSIP_TP_STATE_CONNECTED:\n"
    "\t\t\t/* " + MARKER + ": VoLTE socket reconnects reuse the same pjsip_transport\n"
    "\t\t\t * without emitting DISCONNECTED; drop any prior monitor entry before linking\n"
    "\t\t\t * so keepalive senders and transport refs never accumulate. */\n"
    "\t\t\tao2_find(transports, transport->obj_name, OBJ_SEARCH_KEY | OBJ_NODATA | OBJ_UNLINK);\n"
    "\t\t\tmonitored = ao2_alloc_options(sizeof(*monitored),\n"
)

# --- res/res_pjsip/pjsip_transport_events.c anchors ---

TP_EVENTS_DO_REG_ANCHOR = (
    "static void transport_state_do_reg_callbacks(struct ao2_container *transports, pjsip_transport *transport)\n"
    "{\n"
    "\tstruct transport_monitor *monitored;\n"
    "\tchar key[IP6ADDR_COLON_PORT_BUFLEN];\n"
    "\n"
    "\tAST_SIP_MAKE_REMOTE_IPADDR_PORT_STR(transport, key);\n"
    "\n"
    "\tmonitored = ao2_find(transports, key, OBJ_SEARCH_KEY | OBJ_UNLINK);\n"
)

TP_EVENTS_DO_REG_REPLACEMENT = (
    "/* " + MARKER + ": match an existing transport_monitor by exact transport\n"
    " * pointer so VoLTE socket reconnects reindex it in place (preserving shutdown\n"
    " * callbacks), failed async reconnects still unlink it after remote_name changes,\n"
    " * and a late DESTROY for an old transport never removes a newer transport's monitor. */\n"
    "static int transport_monitor_match_transport(void *obj, void *arg, int flags)\n"
    "{\n"
    "\tstruct transport_monitor *monitored = obj;\n"
    "\t(void)flags;\n"
    "\treturn (monitored->transport == arg) ? (CMP_MATCH | CMP_STOP) : 0;\n"
    "}\n"
    "\n"
    "static void transport_state_do_reg_callbacks(struct ao2_container *transports, pjsip_transport *transport)\n"
    "{\n"
    "\tstruct transport_monitor *monitored;\n"
    "\n"
    "\tmonitored = ao2_callback(transports, OBJ_UNLINK,\n"
    "\t\ttransport_monitor_match_transport, transport);\n"
)

TP_EVENTS_CONNECTED_ANCHOR = (
    "\t\tcase PJSIP_TP_STATE_CONNECTED:\n"
    "\t\t\tif (PJSIP_TRANSPORT_IS_SECURE(transport) &&\n"
    "\t\t\t\t!transport_tls_verify(transport, info->ext_info)) {\n"
    "\t\t\t\tpjsip_transport_shutdown(transport);\n"
    "\t\t\t\treturn;\n"
    "\t\t\t}\n"
    "\n"
    "\t\t\tmonitored = ao2_alloc_options(sizeof(*monitored),\n"
)

TP_EVENTS_CONNECTED_REPLACEMENT = (
    "\t\tcase PJSIP_TP_STATE_CONNECTED:\n"
    "\t\t\tif (PJSIP_TRANSPORT_IS_SECURE(transport) &&\n"
    "\t\t\t\t!transport_tls_verify(transport, info->ext_info)) {\n"
    "\t\t\t\tpjsip_transport_shutdown(transport);\n"
    "\t\t\t\treturn;\n"
    "\t\t\t}\n"
    "\n"
    "\t\t\tao2_lock(transports);\n"
    "\t\t\tmonitored = ao2_callback(transports, OBJ_NOLOCK | OBJ_UNLINK,\n"
    "\t\t\t\ttransport_monitor_match_transport, transport);\n"
    "\t\t\tif (monitored) {\n"
    "\t\t\t\tAST_SIP_MAKE_REMOTE_IPADDR_PORT_STR(transport, monitored->key);\n"
    "\t\t\t\tao2_link_flags(transports, monitored, OBJ_NOLOCK);\n"
    "\t\t\t\tao2_unlock(transports);\n"
    "\t\t\t\tao2_ref(monitored, -1);\n"
    "\t\t\t\tbreak;\n"
    "\t\t\t}\n"
    "\t\t\tao2_unlock(transports);\n"
    "\n"
    "\t\t\tmonitored = ao2_alloc_options(sizeof(*monitored),\n"
)


TP_EVENTS_UNREG_PTR_ANCHOR = (
    "void ast_sip_transport_monitor_unregister(pjsip_transport *transport,\n"
    "\tast_transport_monitor_shutdown_cb cb, void *data, ast_transport_monitor_data_matcher matches)\n"
    "{\n"
    "\tchar key[IP6ADDR_COLON_PORT_BUFLEN];\n"
    "\tAST_SIP_MAKE_REMOTE_IPADDR_PORT_STR(transport, key);\n"
    "\tast_sip_transport_monitor_unregister_key(key, cb, data, matches);\n"
    "}\n"
)

TP_EVENTS_UNREG_PTR_REPLACEMENT = (
    "void ast_sip_transport_monitor_unregister(pjsip_transport *transport,\n"
    "\tast_transport_monitor_shutdown_cb cb, void *data, ast_transport_monitor_data_matcher matches)\n"
    "{\n"
    "\tstruct ao2_container *transports;\n"
    "\tstruct transport_monitor *monitored;\n"
    "\n"
    "\tast_assert(transport != NULL && cb != NULL);\n"
    "\n"
    "\ttransports = ao2_global_obj_ref(active_transports);\n"
    "\tif (!transports) {\n"
    "\t\treturn;\n"
    "\t}\n"
    "\n"
    "\tao2_lock(transports);\n"
    "\tmonitored = ao2_callback(transports, OBJ_NOLOCK,\n"
    "\t\ttransport_monitor_match_transport, transport);\n"
    "\tif (monitored) {\n"
    "\t\tstruct callback_data cb_data = {\n"
    "\t\t\t.cb = cb,\n"
    "\t\t\t.data = data,\n"
    "\t\t\t.matches = matches ?: ptr_matcher,\n"
    "\t\t};\n"
    "\n"
    "\t\ttransport_monitor_unregister_cb(monitored, &cb_data, 0);\n"
    "\t\tao2_ref(monitored, -1);\n"
    "\t}\n"
    "\tao2_unlock(transports);\n"
    "\tao2_ref(transports, -1);\n"
    "}\n"
)

TP_EVENTS_REG_REPLACE_PTR_ANCHOR = (
    "enum ast_transport_monitor_reg ast_sip_transport_monitor_register_replace(pjsip_transport *transport,\n"
    "\tast_transport_monitor_shutdown_cb cb, void *ao2_data, ast_transport_monitor_data_matcher matches)\n"
    "{\n"
    "\tchar key[IP6ADDR_COLON_PORT_BUFLEN];\n"
    "\n"
    "\tAST_SIP_MAKE_REMOTE_IPADDR_PORT_STR(transport, key);\n"
    "\treturn ast_sip_transport_monitor_register_replace_key(key, cb, ao2_data, NULL);\n"
    "}\n"
)

TP_EVENTS_REG_REPLACE_PTR_REPLACEMENT = (
    "enum ast_transport_monitor_reg ast_sip_transport_monitor_register_replace(pjsip_transport *transport,\n"
    "\tast_transport_monitor_shutdown_cb cb, void *ao2_data, ast_transport_monitor_data_matcher matches)\n"
    "{\n"
    "\tstruct ao2_container *transports;\n"
    "\tstruct transport_monitor *monitored;\n"
    "\tenum ast_transport_monitor_reg res = AST_TRANSPORT_MONITOR_REG_NOT_FOUND;\n"
    "\n"
    "\tast_assert(transport != NULL && cb != NULL);\n"
    "\n"
    "\ttransports = ao2_global_obj_ref(active_transports);\n"
    "\tif (!transports) {\n"
    "\t\treturn res;\n"
    "\t}\n"
    "\n"
    "\tao2_lock(transports);\n"
    "\tmonitored = ao2_callback(transports, OBJ_NOLOCK,\n"
    "\t\ttransport_monitor_match_transport, transport);\n"
    "\tif (monitored && !transport->is_shutdown && !transport->is_destroying) {\n"
    "\t\tstruct transport_monitor_notifier new_monitor;\n"
    "\t\tstruct callback_data cb_data = {\n"
    "\t\t\t.cb = cb,\n"
    "\t\t\t.data = ao2_data,\n"
    "\t\t\t.matches = matches ?: ptr_matcher,\n"
    "\t\t};\n"
    "\n"
    "\t\ttransport_monitor_unregister_cb(monitored, &cb_data, 0);\n"
    "\n"
    "\t\tnew_monitor.cb = cb;\n"
    "\t\tnew_monitor.data = ao2_bump(ao2_data);\n"
    "\t\tif (AST_VECTOR_APPEND(&monitored->monitors, new_monitor)) {\n"
    "\t\t\tao2_cleanup(ao2_data);\n"
    "\t\t\tres = AST_TRANSPORT_MONITOR_REG_FAILED;\n"
    "\t\t} else {\n"
    "\t\t\tres = AST_TRANSPORT_MONITOR_REG_SUCCESS;\n"
    "\t\t}\n"
    "\t}\n"
    "\tao2_cleanup(monitored);\n"
    "\tao2_unlock(transports);\n"
    "\tao2_ref(transports, -1);\n"
    "\treturn res;\n"
    "}\n"
)


def _replace_once(source: str, old: str, new: str, what: str, start: int = 0) -> str:
    at = source.find(old, start)
    if at < 0:
        raise ValueError(f"{what} not found")
    if source.find(old, at + 1) >= 0:
        raise ValueError(f"{what} is not unique")
    return source[:at] + new + source[at + len(old):]


def patch_registration(source: str) -> str:
    if MARKER in source:
        return source

    source = _replace_once(source, CLIENT_STATE_FIELD_ANCHOR, CLIENT_STATE_FIELD_REPLACEMENT,
                           "client_state volte_pending_responses field")
    resp_struct_start = source.find("struct registration_response {")
    if resp_struct_start < 0:
        raise ValueError("struct registration_response not found")
    source = _replace_once(source, RESP_STRUCT_FIELD_ANCHOR, RESP_STRUCT_FIELD_REPLACEMENT,
                           "struct registration_response is_unreg field", start=resp_struct_start)

    vrc_start = source.find("static pj_status_t volte_registration_client(")
    if vrc_start < 0:
        raise ValueError("volte_registration_client not found")
    source = _replace_once(source, VOLTE_REG_CLIENT_DECL_ANCHOR, VOLTE_REG_CLIENT_DECL_REPLACEMENT,
                           "volte_registration_client locals", start=vrc_start)

    reg_case_start = source.find("case VOLTE_STATE_REGISTER:", vrc_start)
    if reg_case_start < 0:
        raise ValueError("VOLTE_STATE_REGISTER case not found")
    source = _replace_once(source, VOLTE_RESET_CALL_ANCHOR, VOLTE_RESET_CALL_REPLACEMENT,
                           "VOLTE_STATE_REGISTER volte_reset_transport call", start=reg_case_start)

    rereg_start = source.find("case VOLTE_STATE_REREGISTER:", reg_case_start)
    if rereg_start < 0:
        raise ValueError("VOLTE_STATE_REREGISTER case not found")
    source = _replace_once(source, REREG_SWAP_ANCHOR, REREG_SWAP_REPLACEMENT,
                           "VOLTE_STATE_REREGISTER tdata swap", start=rereg_start)
    source = _replace_once(source, VOLTE_REG_CLIENT_OUT_ANCHOR, VOLTE_REG_CLIENT_OUT_REPLACEMENT,
                           "volte_registration_client out cleanup", start=rereg_start)

    send_start = source.find("static pj_status_t registration_client_send(")
    if send_start < 0:
        raise ValueError("registration_client_send not found")
    source = _replace_once(source, SEND_REF_AND_VOLTE_ANCHOR, SEND_REF_AND_VOLTE_REPLACEMENT,
                           "registration_client_send refcount and volte hook", start=send_start)
    source = _replace_once(source, SEND_RETURN_ANCHOR, SEND_RETURN_REPLACEMENT,
                           "registration_client_send return", start=send_start)

    source = _replace_once(source, VOLTE_SET_STATE_ANCHOR, VOLTE_SET_STATE_REPLACEMENT,
                           "volte_set_state unregister persistence")
    source = _replace_once(source, CLIENT_REG_PROLOGUE_ANCHOR, CLIENT_REG_PROLOGUE_REPLACEMENT,
                           "handle_client_registration forward declarations")
    client_reg_start = source.find("static int handle_client_registration(")
    source = _replace_once(source, CLIENT_REG_HEAD_ANCHOR, CLIENT_REG_HEAD_REPLACEMENT,
                           "handle_client_registration guard", start=client_reg_start)
    source = _replace_once(source, CLIENT_REG_SEND_ANCHOR, CLIENT_REG_SEND_REPLACEMENT,
                           "handle_client_registration send call", start=client_reg_start)

    sched_start = source.find("static void schedule_registration(")
    if sched_start < 0:
        raise ValueError("schedule_registration not found")
    source = _replace_once(source, SCHEDULE_TIMER_FAIL_ANCHOR, SCHEDULE_TIMER_FAIL_REPLACEMENT,
                           "schedule_registration timer failure branch", start=sched_start)

    destroy_start = source.find("static void registration_response_destroy(")
    if destroy_start < 0:
        raise ValueError("registration_response_destroy not found")
    source = _replace_once(source, RESP_DESTROY_ANCHOR, RESP_DESTROY_REPLACEMENT,
                           "registration_response_destroy pending counter", start=destroy_start)

    rereg_cb_start = source.find("static int reregister_immediately_cb(")
    if rereg_cb_start < 0:
        raise ValueError("reregister_immediately_cb not found")
    source = _replace_once(source, REREG_IMMEDIATELY_ANCHOR, REREG_IMMEDIATELY_REPLACEMENT,
                           "reregister_immediately_cb serializer cleanup", start=rereg_cb_start)

    shutdown_start = source.find("static void registration_transport_shutdown_cb(")
    if shutdown_start < 0:
        raise ValueError("registration_transport_shutdown_cb not found")
    source = _replace_once(source, SHUTDOWN_CB_MONITOR_ANCHOR, SHUTDOWN_CB_MONITOR_REPLACEMENT,
                           "registration_transport_shutdown_cb and monitor setup",
                           start=shutdown_start)

    unauth_start = source.find("static int handle_volte_unauthorized(")
    if unauth_start < 0:
        raise ValueError("handle_volte_unauthorized not found")
    source = _replace_once(source, UNAUTH_ANCHOR, UNAUTH_REPLACEMENT,
                           "handle_volte_unauthorized default branch", start=unauth_start)

    handler_start = source.find("static int handle_registration_response(")
    if handler_start < 0:
        raise ValueError("handle_registration_response not found")
    source = _replace_once(source, DECL_ANCHOR, DECL_REPLACEMENT,
                           "handle_registration_response auts declaration", start=handler_start)
    source = _replace_once(source, CALL_ANCHOR, CALL_REPLACEMENT,
                           "handle_volte_unauthorized call site", start=handler_start)
    source = _replace_once(source, UNREG_EARLY_GUARD_ANCHOR, UNREG_EARLY_GUARD_REPLACEMENT,
                           "handle_registration_response unregister early guard",
                           start=handler_start)
    source = _replace_once(source, VOLTE_FAILED_CLEANUP_ANCHOR, VOLTE_FAILED_CLEANUP_REPLACEMENT,
                           "handle_registration_response volte_failed deferred cleanup",
                           start=handler_start)
    source = _replace_once(source, MONITOR_SETUP_CALL_ANCHOR, MONITOR_SETUP_CALL_REPLACEMENT,
                           "handle_registration_response monitor setup call", start=handler_start)
    source = _replace_once(source, MONITOR_UNREG_CALL_ANCHOR, MONITOR_UNREG_CALL_REPLACEMENT,
                           "handle_registration_response monitor unregister call", start=handler_start)
    source = _replace_once(source, SAVE_FIELDS_ANCHOR, SAVE_FIELDS_REPLACEMENT,
                           "handle_registration_response save_response_fields guard",
                           start=handler_start)
    source = _replace_once(source, DESTROY_ANCHOR, DESTROY_REPLACEMENT,
                           "handle_registration_response destroy branch", start=handler_start)

    resp_cb_start = source.find("static void sip_outbound_registration_response_cb(")
    if resp_cb_start < 0:
        raise ValueError("sip_outbound_registration_response_cb not found")
    source = _replace_once(source, RESP_CB_ASSIGN_ANCHOR, RESP_CB_ASSIGN_REPLACEMENT,
                           "sip_outbound_registration_response_cb pending counter", start=resp_cb_start)
    source = _replace_once(source, RESP_CB_PUSH_ANCHOR, RESP_CB_PUSH_REPLACEMENT,
                           "sip_outbound_registration_response_cb enqueue status", start=resp_cb_start)
    return source


def patch_volte(source: str) -> str:
    if MARKER in source:
        return source

    reset_start = source.find("pj_status_t volte_reset_transport(")
    if reset_start < 0:
        raise ValueError("volte_reset_transport not found")
    source = _replace_once(source, RESET_TRANSPORT_ANCHOR, RESET_TRANSPORT_REPLACEMENT,
                           "volte_reset_transport cleanup block", start=reset_start)

    factory_start = source.find("pj_status_t volte_reset_transport_factory(")
    if factory_start < 0:
        raise ValueError("volte_reset_transport_factory not found")
    source = _replace_once(source, RESET_FACTORY_ANCHOR, RESET_FACTORY_REPLACEMENT,
                           "volte_reset_transport_factory retain on failure", start=factory_start)

    set_start = source.find("pj_status_t volte_set_transport(")
    if set_start < 0:
        raise ValueError("volte_set_transport not found")
    source = _replace_once(source, SET_TRANSPORT_ANCHOR, SET_TRANSPORT_REPLACEMENT,
                           "volte_set_transport body", start=set_start)
    return source


def patch_transport_management(source: str) -> str:
    if MARKER in source:
        return source

    fn_start = source.find("static void monitored_transport_state_callback(")
    if fn_start < 0:
        raise ValueError("monitored_transport_state_callback not found")
    return _replace_once(source, TP_MGMT_ANCHOR, TP_MGMT_REPLACEMENT,
                         "monitored_transport_state_callback CONNECTED branch", start=fn_start)


def patch_transport_events(source: str) -> str:
    if MARKER in source:
        return source

    do_reg_start = source.find("static void transport_state_do_reg_callbacks(")
    if do_reg_start < 0:
        raise ValueError("transport_state_do_reg_callbacks not found")
    source = _replace_once(source, TP_EVENTS_DO_REG_ANCHOR, TP_EVENTS_DO_REG_REPLACEMENT,
                           "transport_state_do_reg_callbacks pointer lookup", start=do_reg_start)
    fn_start = source.find("static void transport_state_callback(")
    if fn_start < 0:
        raise ValueError("transport_state_callback not found")
    source = _replace_once(source, TP_EVENTS_CONNECTED_ANCHOR, TP_EVENTS_CONNECTED_REPLACEMENT,
                           "transport_state_callback CONNECTED branch", start=fn_start)
    source = _replace_once(source, TP_EVENTS_UNREG_PTR_ANCHOR, TP_EVENTS_UNREG_PTR_REPLACEMENT,
                           "ast_sip_transport_monitor_unregister pointer lookup", start=fn_start)
    return _replace_once(source, TP_EVENTS_REG_REPLACE_PTR_ANCHOR, TP_EVENTS_REG_REPLACE_PTR_REPLACEMENT,
                         "ast_sip_transport_monitor_register_replace pointer lookup", start=fn_start)


def main() -> int:
    targets = (
        (REG_SOURCE, patch_registration),
        (VOLTE_SOURCE, patch_volte),
        (TP_MGMT_SOURCE, patch_transport_management),
        (TP_EVENTS_SOURCE, patch_transport_events),
    )
    updated_pairs = []
    try:
        for path, fn in targets:
            original = path.read_text()
            updated_pairs.append((path, original, fn(original)))
    except (OSError, ValueError) as exc:
        print(f"VoLTE re-register rekey fallback patch failed: {exc}", file=sys.stderr)
        return 1

    changed = False
    for path, original, updated in updated_pairs:
        if updated != original:
            path.write_text(updated)
            changed = True
    if not changed:
        print("VoLTE re-register rekey fallback already patched")
    else:
        print("patched VoLTE in-SA 401/Security-Server re-auth fallback, volte.c rollback, "
              "and transport monitor reindexing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
