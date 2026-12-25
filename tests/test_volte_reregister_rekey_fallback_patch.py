"""An in-SA VoLTE re-REGISTER challenged with 401 + Security-Server must fall back cleanly.

Vodafone DE (MCC 262 MNC 02) challenges periodic in-SA re-registrations with 401 Unauthorized
carrying a Security-Server header to rotate sec-agree SAs. Reusing the existing client port
inside volte_set_transport() hits Linux TCP TIME_WAIT (EADDRNOTAVAIL / errno=99) and overwrites
local_addr_orig/remote_addr_orig with the protected port (:6000), stranding subsequent retries
until the control plane rebuilds the container.

This test verifies:
- Positive (non-negated) Security-Server guard on VOLTE_STATE_REREGISTER + registered SA.
- Static forward declarations precede handle_client_registration() (GCC/Clang C99+ clean).
- Notice emission only after the shutdown destroy check, one-shot 1 s scheduling, synchronous
  send/timer failure recovery, queued/SIM-pending duplicate coalescing, 3-state callback
  enqueue handoff, balanced tdata refcounting across swaps/failures, and serializer-serialized
  transport shutdown cleanup (no AB-BA lock inversion with tpmgr).
- Transactional volte.c setup (early NULL guard, XFRM failure rollback, listener/factory
  rollback even on bind failure, non-mutating reset, factory-reset error propagation).
- Transport monitor deduplication in pjsip_transport_management.c and callback-preserving
  reindexing in pjsip_transport_events.c.
- Full Dockerfile alphabetical composition of ALL 9 registration and transport patchers.
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATCH_DIR = ROOT / "engine" / "patches" / "asterisk"
PATCHER = PATCH_DIR / "volte_reregister_rekey_fallback.py"

REG_SOURCE = (
    '#include "asterisk.h"\n'
    "struct sip_outbound_registration_client_state {\n"
    "\t/*! \\brief Non-zero if we have attempted sending a REGISTER with resync */\n"
    "\tunsigned int resync_attempted:1;\n"
    "};\n"
    "\n"
    "struct registration_response {\n"
    "\t/*! \\brief Retry-After value */\n"
    "\tint retry_after;\n"
    "};\n"
    "\n"
    "#define SIM_TIMEOUT 3\n"
    "\n"
    "static pj_status_t volte_registration_client(struct sip_outbound_registration_client_state *client_state,\n"
    "\tpjsip_tx_data **tdata_p)\n"
    "{\n"
    "\tpjsip_tx_data *tdata = *tdata_p;\n"
    "\tstruct ast_sip_endpoint *endpt = NULL;\n"
    "\tstruct ast_sip_transport *transp = NULL;\n"
    "\tstruct ast_sip_transport_state *transport_state = NULL;\n"
    "\tstruct ast_sip_auth *auth;\n"
    "\tint ret = -1;\n"
    "\tswitch (client_state->volte_state) {\n"
    "\tcase VOLTE_STATE_REGISTER:\n"
    "\t\tif (volte_reset_transport(transport_state)) {\n"
    '\t\t\tast_log(LOG_ERROR, "Failed to reset transport. Ignoring!\\n");\n'
    "\t\t\tgoto out;\n"
    "\t\t}\n"
    "\t\tbreak;\n"
    "\tcase VOLTE_STATE_REREGISTER:\n"
    "\t\t/* We drop the old message and hold the reference for the new message. */\n"
    "\t\tpjsip_tx_data_dec_ref(*tdata_p);\n"
    "\t\tpjsip_tx_data_add_ref(tdata);\n"
    "\t\t*tdata_p = tdata;\n"
    "\t\tbreak;\n"
    "\tdefault:\n"
    "\t\tbreak;\n"
    "\t}\n"
    "\tret = 0;\n"
    "out:\n"
    "\tao2_cleanup(endpt);\n"
    "\tao2_cleanup(transp);\n"
    "\tif (transport_state)\n"
    "\t\tao2_unlock(transport_state);\n"
    "\tao2_cleanup(transport_state);\n"
    "\treturn ret;\n"
    "}\n"
    "\n"
    "static pj_status_t registration_client_send(struct sip_outbound_registration_client_state *client_state,\n"
    "\tpjsip_tx_data *tdata)\n"
    "{\n"
    "\tpj_status_t status = PJ_SUCCESS;\n"
    "\tint *callback_invoked = NULL;\n"
    "\tpjsip_tpselector selector = { .type = PJSIP_TPSELECTOR_NONE, };\n"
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
    "\tclient_state->last_tdata = tdata;\n"
    "\n"
    "\treturn status;\n"
    "}\n"
    "\n"
    "static void volte_set_state(struct sip_outbound_registration_client_state *client_state, enum volte_state state)\n"
    "{\n"
    '\tast_debug(1, "Change VoLTE state to %s\\n", volte_state_names[state]);\n'
    "\tclient_state->volte_state = state;\n"
    "}\n"
    "\n"
    "/*! \\brief Callback function for registering */\n"
    "static int handle_client_registration(void *data)\n"
    "{\n"
    "\tRAII_VAR(struct sip_outbound_registration_client_state *, client_state, data, ao2_cleanup);\n"
    "\tpjsip_tx_data *tdata;\n"
    "\tif (client_state->status == SIP_REGISTRATION_STOPPED\n"
    "\t\t|| pjsip_regc_register(client_state->client, PJ_FALSE, &tdata) != PJ_SUCCESS) {\n"
    "\t\treturn 0;\n"
    "\t}\n"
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
    "\n"
    "static void schedule_registration(struct sip_outbound_registration_client_state *client_state, unsigned int seconds)\n"
    "{\n"
    "\tpj_time_val delay = { .sec = seconds, };\n"
    "\tpjsip_regc_info info;\n"
    "\tao2_ref(client_state, +1);\n"
    "\tif (pjsip_endpt_schedule_timer(ast_sip_get_pjsip_endpoint(), &client_state->timer, &delay) != PJ_SUCCESS) {\n"
    '\t\tast_log(LOG_WARNING, "Failed to schedule registration to server \'%.*s\' from client \'%.*s\'\\n",\n'
    "\t\t\t\t(int) info.server_uri.slen, info.server_uri.ptr,\n"
    "\t\t\t\t(int) info.client_uri.slen, info.client_uri.ptr);\n"
    "\t\tao2_ref(client_state, -1);\n"
    "\t}\n"
    "}\n"
    "\n"
    "static void cancel_sim_timer(struct registration_response *response)\n"
    "{\n"
    "\tif (pj_timer_heap_cancel_if_active(pjsip_endpt_get_timer_heap(ast_sip_get_pjsip_endpoint()),\n"
    "\t\t&response->sim_timer, response->sim_timer.id)) {\n"
    "\t}\n"
    "}\n"
    "\n"
    "static void registration_response_destroy(void *obj)\n"
    "{\n"
    "\tstruct registration_response *response = obj;\n"
    "\tcancel_sim_timer(response);\n"
    "\n"
    "\tao2_cleanup(response->client_state);\n"
    "}\n"
    "\n"
    "static void sim_timeout_cb(pj_timer_heap_t *timer_heap, struct pj_timer_entry *entry)\n"
    "{\n"
    "\tstruct registration_response *response = entry->user_data;\n"
    "\n"
    '\tast_log(LOG_ERROR, "Sim did not respond, authentication failed.\\n");\n'
    "\n"
    "\tif (response->client_state->destroy) {\n"
    "\t\t/* We have a pending deferred destruction to complete now. */\n"
    "\t\tao2_ref(response->client_state, +1);\n"
    "\t\thandle_client_state_destruction(response->client_state);\n"
    "\t}\n"
    "\n"
    "\tao2_ref(response, -1);\n"
    "}\n"
    "\n"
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
    "\n"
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
    "\n"
    "static int handle_volte_unauthorized(struct registration_response *response, uint8_t *out_auts)\n"
    "{\n"
    "\tstruct ast_sip_transport_state *transport_state = NULL;\n"
    "\tstruct security_server sec;\n"
    "\tstruct ast_sip_auth *auth;\n"
    "\tint rc, ret = -1;\n"
    "\tswitch (response->client_state->volte_state) {\n"
    "\tdefault:\n"
    '\t\tast_debug(1, "Processing REGISTER response from IMS\\n");\n'
    "\t\t/* Remove existing autorization header. */\n"
    "\t\tif (volte_del_authorization(response->old_request)) {\n"
    "\t\t\tgoto out;\n"
    "\t\t}\n"
    "\t\tif (auth->usim_ami) {\n"
    "\t\t\tpj_time_val delay = { .sec = SIM_TIMEOUT, };\n"
    '\t\t\tast_debug(1, "Asking SIM card via AMI to authenticate with the callenge.\\n");\n'
    "\t\t\tvolte_send_authrequest(response->client_state->registration_name, &algo, rand, autn);\n"
    "\t\t\tresponse->client_state->volte_response = response;\n"
    "\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_SIM_REQUEST);\n"
    "\t\t\tif (pjsip_endpt_schedule_timer(ast_sip_get_pjsip_endpoint(), &response->sim_timer, &delay) != PJ_SUCCESS) {\n"
    '\t\t\t\tast_log(LOG_WARNING, "Failed to schedule SIM response timer\\n");\n'
    "\t\t\t\tgoto out;\n"
    "\t\t\t}\n"
    "\t\t\tret = 0;\n"
    "\t\t\tgoto out;\n"
    "\t\t}\n"
    "\t}\n"
    '\t/* Get and select best candidate from "Security-Server" header. */\n'
    "\tif (volte_get_security_server(transport_state, response->rdata, &sec)) {\n"
    "\t\tgoto out;\n"
    "\t}\n"
    "out:\n"
    "\treturn ret;\n"
    "}\n"
    "\n"
    "static int store_volte_p_associated_uri(struct registration_response *response)\n"
    "{\n"
    "\tstruct ast_sip_transport_state *transport_state = NULL;\n"
    "\tint ret = -1;\n"
    "\n"
    "\treturn ret;\n"
    "}\n"
    "\n"
    "static int handle_registration_response(void *data)\n"
    "{\n"
    "\tstruct registration_response *response = data;\n"
    "\tpjsip_regc_info info;\n"
    "\tchar server_uri[PJSIP_MAX_URL_SIZE];\n"
    "\tchar client_uri[PJSIP_MAX_URL_SIZE];\n"
    "\tuint8_t auts[14];\n"
    "\n"
    "\tif ((response->code == 401 || response->code == 407) && response->client_state->volte) {\n"
    "\t\tif (handle_volte_unauthorized(response, auts)) {\n"
    "\t\t\tgoto volte_failed;\n"
    "\t\t}\n"
    "\t\tif (response->client_state->volte_state == VOLTE_STATE_SIM_REQUEST) {\n"
    "\t\t\treturn 0;\n"
    "\t\t}\n"
    "\t}\n"
    "\tif (response->code == 408 || response->code == 503) {\n"
    "\t\treturn 0;\n"
    "\t} else if (response->code == 494) {\n"
    "\t\tschedule_registration(response->client_state, 0);\n"
    "\t\treturn 0;\n"
    "\t}\n"
    "volte_failed:\n"
    "\n"
    "\tif (!PJSIP_IS_STATUS_IN_CLASS(response->code, 200)) {\n"
    "\t\tif (response->client_state->volte) {\n"
    "\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\t\tvolte_set_transport_state(response->client_state, PJ_FALSE);\n"
    "\t\t}\n"
    "\t}\n"
    "\tresponse->client_state->auth_attempted = 0;\n"
    "\tif (PJSIP_IS_STATUS_IN_CLASS(response->code, 200)) {\n"
    "\t\tif (response->expiration) {\n"
    "\t\t\tif (PJSIP_TRANSPORT_IS_RELIABLE(response->rdata->tp_info.transport)) {\n"
    "\t\t\t\tregistration_transport_monitor_setup(response->transport_key,\n"
    "\t\t\t\t\tresponse->client_state->registration_name);\n"
    "\t\t\t}\n"
    "\n"
    "\t\t\tif (response->client_state->volte) {\n"
    "\t\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_REGISTERED);\n"
    "\t\t\t\tvolte_set_transport_state(response->client_state, PJ_TRUE);\n"
    "\t\t\t}\n"
    "\t\t} else {\n"
    "\t\t\tif (PJSIP_TRANSPORT_IS_RELIABLE(response->rdata->tp_info.transport)) {\n"
    "\t\t\t\tast_sip_transport_monitor_unregister_key(response->transport_key,\n"
    "\t\t\t\t\tregistration_transport_shutdown_cb, response->client_state->registration_name,\n"
    "\t\t\t\t\tmonitor_matcher);\n"
    "\t\t\t}\n"
    "\t\t}\n"
    "\t\tsave_response_fields_to_transport(response);\n"
    "\t\tif (response->client_state->volte)\n"
    "\t\t\tstore_volte_p_associated_uri(response);\n"
    "\t\treturn 0;\n"
    "\t} else if (response->client_state->destroy) {\n"
    "\t\t/* We need to deal with the pending destruction instead. */\n"
    "\t} else if (response->retry_after) {\n"
    "\t\tschedule_retry(response, response->retry_after, server_uri, client_uri);\n"
    "\t}\n"
    "\treturn 0;\n"
    "}\n"
    "\n"
    "static void sip_outbound_registration_response_cb(struct pjsip_regc_cbparam *param)\n"
    "{\n"
    "\tstruct sip_outbound_registration_client_state *client_state = param->token;\n"
    "\tstruct registration_response *response;\n"
    "\tint *callback_invoked;\n"
    "\n"
    "\tcallback_invoked = ast_threadstorage_get(&register_callback_invoked, sizeof(int));\n"
    "\tresponse->code = param->code;\n"
    "\tresponse->expiration = param->expiration;\n"
    "\tresponse->client_state = client_state;\n"
    "\tpj_timer_entry_init(&response->sim_timer, 0, response, sim_timeout_cb);\n"
    "\tif (ast_sip_push_task(client_state->serializer, handle_registration_response, response)) {\n"
    '\t\tast_log(LOG_WARNING, "Failed to pass incoming registration response to threadpool\\n");\n'
    "\t\tao2_cleanup(response);\n"
    "\t}\n"
    "}\n"
    "\n"
    "static int ami_authresponse(struct mansession *s, const struct message *m)\n"
    "{\n"
    "\tif (!state->client_state || !state->client_state->volte_response) {\n"
    '\t\tast_debug(1, "SIM card responded: No pending AuthRequest.\\n");\n'
    '\t\tastman_send_error(s, m, "No pending AuthRequest\\n");\n'
    "\t\tao2_ref(state, -1);\n"
    "\t\treturn 0;\n"
    "\t}\n"
    "\tresponse = state->client_state->volte_response;\n"
    "\n"
    '\tast_debug(1, "SIM card responded. RES=%s IK=%s CK=%s AUTS=%s\\n", res_str, ik_str, ck_str, auts_str);\n'
    "\n"
    "\tcancel_sim_timer(response);\n"
    "\treturn 0;\n"
    "}\n"
)

VOLTE_SOURCE = (
    "pj_status_t volte_reset_transport(struct ast_sip_transport_state *transport_state)\n"
    "{\n"
    "\tpj_status_t status;\n"
    "\t/* Cleanup IPSec transform. */\n"
    "\tvolte_cleanup_xfrm(transport_state);\n"
    "\n"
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
    "\treturn PJ_SUCCESS;\n"
    "}\n"
    "\n"
    "pj_status_t volte_reset_transport_factory(struct ast_sip_transport_state *transport_state)\n"
    "{\n"
    "\tpj_status_t status;\n"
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
    "\treturn PJ_SUCCESS;\n"
    "}\n"
    "\n"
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
    "\n"
    "/* Store and get P-Associated-URI. */\n"
    "pj_status_t volte_get_p_associated_uri(struct ast_sip_transport_state *transport_state, pjsip_rx_data *rdata)\n"
    "{\n"
    "\tpjsip_generic_string_hdr *pau_hdr;\n"
    "\tint i, start = 0, end = 0;\n"
    "\n"
    "\t/* Get P-Associated-URI from header. */\n"
    "\tpau_hdr = pjsip_msg_find_hdr_by_name(rdata->msg_info.msg, &STR_P_ASSOCIATED_URI, NULL);\n"
    "\tif (!pau_hdr || !pau_hdr->hvalue.ptr) {\n"
    '\t\tast_log(LOG_NOTICE, "Missing \'P-Associated-URI\' in REGISTER response.");\n'
    "\t\treturn -EINVAL;\n"
    "\t}\n"
    "\n"
    "\t/* Get first entry, enclosed by <>. */\n"
    "\tfor (i = 0; i < pau_hdr->hvalue.slen; i++) {\n"
    "\t\tif (!start && pau_hdr->hvalue.ptr[i] == '<')\n"
    "\t\t\tstart = i + 1;\n"
    "\t\tif (!end && pau_hdr->hvalue.ptr[i] == '>')\n"
    "\t\t\tend = i;\n"
    "\t}\n"
    "\tif (!start || !end) {\n"
    '\t\tast_log(LOG_ERROR, "Missing a value, enclosed by \'<....>\' in \'P-Associated-URI\' in REGISTER response.");\n'
    "\t\treturn -EINVAL;\n"
    "\t}\n"
    "\n"
    "\t/* Store. */\n"
    "\tif (end - start < sizeof(transport_state->volte.p_associated_uri)) {\n"
    "\t\tmemcpy(transport_state->volte.p_associated_uri, pau_hdr->hvalue.ptr + start, end - start);\n"
    "\t\ttransport_state->volte.p_associated_uri[end - start] = '\\0';\n"
    "\t} else {\n"
    '\t\tast_log(LOG_ERROR, "P-Associated-URI\' too large.");\n'
    "\t\treturn -EINVAL;\n"
    "\t}\n"
    "\n"
    "\treturn PJ_SUCCESS;\n"
    "}\n"
)

TP_MGMT_SOURCE = (
    '#include "asterisk/module.h"\n'
    "static void monitored_transport_state_callback(pjsip_transport *transport, pjsip_transport_state state,\n"
    "\tconst pjsip_transport_state_info *info)\n"
    "{\n"
    "\tstruct ao2_container *transports;\n"
    "\n"
    "\t/* We only care about reliable transports */\n"
    "\tif (PJSIP_TRANSPORT_IS_RELIABLE(transport)) {\n"
    "\t\tswitch (state) {\n"
    "\t\tcase PJSIP_TP_STATE_CONNECTED:\n"
    "\t\t\tmonitored = ao2_alloc_options(sizeof(*monitored),\n"
    "\t\t\t\tmonitored_transport_destroy, AO2_ALLOC_OPT_LOCK_NOLOCK);\n"
    "\t\t\tao2_link(transports, monitored);\n"
    "\t\t\tbreak;\n"
    "\t\tdefault:\n"
    "\t\t\tbreak;\n"
    "\t\t}\n"
    "\t}\n"
    "}\n"
)

TP_EVENTS_SOURCE = (
    "static void transport_state_do_reg_callbacks(struct ao2_container *transports, pjsip_transport *transport)\n"
    "{\n"
    "\tstruct transport_monitor *monitored;\n"
    "\tchar key[IP6ADDR_COLON_PORT_BUFLEN];\n"
    "\n"
    "\tAST_SIP_MAKE_REMOTE_IPADDR_PORT_STR(transport, key);\n"
    "\n"
    "\tmonitored = ao2_find(transports, key, OBJ_SEARCH_KEY | OBJ_UNLINK);\n"
    "\tif (monitored) {\n"
    "\t\tao2_ref(monitored, -1);\n"
    "\t}\n"
    "}\n"
    "\n"
    "/*! \\brief Callback invoked when transport state changes occur */\n"
    "static void transport_state_callback(pjsip_transport *transport,\n"
    "\tpjsip_transport_state state, const pjsip_transport_state_info *info)\n"
    "{\n"
    "\tstruct ao2_container *transports;\n"
    "\tif (PJSIP_TRANSPORT_IS_RELIABLE(transport)) {\n"
    "\t\tswitch (state) {\n"
    "\t\tcase PJSIP_TP_STATE_CONNECTED:\n"
    "\t\t\tif (PJSIP_TRANSPORT_IS_SECURE(transport) &&\n"
    "\t\t\t\t!transport_tls_verify(transport, info->ext_info)) {\n"
    "\t\t\t\tpjsip_transport_shutdown(transport);\n"
    "\t\t\t\treturn;\n"
    "\t\t\t}\n"
    "\n"
    "\t\t\tmonitored = ao2_alloc_options(sizeof(*monitored),\n"
    "\t\t\t\ttransport_monitor_dtor, AO2_ALLOC_OPT_LOCK_NOLOCK);\n"
    "\t\t\tao2_link(transports, monitored);\n"
    "\t\t\tbreak;\n"
    "\t\tdefault:\n"
    "\t\t\tbreak;\n"
    "\t\t}\n"
    "\t}\n"
    "}\n"
    "\n"
    "void ast_sip_transport_monitor_unregister(pjsip_transport *transport,\n"
    "\tast_transport_monitor_shutdown_cb cb, void *data, ast_transport_monitor_data_matcher matches)\n"
    "{\n"
    "\tchar key[IP6ADDR_COLON_PORT_BUFLEN];\n"
    "\tAST_SIP_MAKE_REMOTE_IPADDR_PORT_STR(transport, key);\n"
    "\tast_sip_transport_monitor_unregister_key(key, cb, data, matches);\n"
    "}\n"
    "\n"
    "enum ast_transport_monitor_reg ast_sip_transport_monitor_register_replace(pjsip_transport *transport,\n"
    "\tast_transport_monitor_shutdown_cb cb, void *ao2_data, ast_transport_monitor_data_matcher matches)\n"
    "{\n"
    "\tchar key[IP6ADDR_COLON_PORT_BUFLEN];\n"
    "\n"
    "\tAST_SIP_MAKE_REMOTE_IPADDR_PORT_STR(transport, key);\n"
    "\treturn ast_sip_transport_monitor_register_replace_key(key, cb, ao2_data, NULL);\n"
    "}\n"
)


class VolteReregisterRekeyFallbackPatchTests(unittest.TestCase):
    def _write_tree(self, temp, reg=REG_SOURCE, volte=VOLTE_SOURCE,
                    tp_mgmt=TP_MGMT_SOURCE, tp_events=TP_EVENTS_SOURCE):
        root = Path(temp)
        files = {
            "reg": root / "res" / "res_pjsip_outbound_registration.c",
            "volte": root / "res" / "res_pjsip_outbound_registration" / "volte.c",
            "tp_mgmt": root / "res" / "res_pjsip" / "pjsip_transport_management.c",
            "tp_events": root / "res" / "res_pjsip" / "pjsip_transport_events.c",
        }
        for path, content in (
            (files["reg"], reg),
            (files["volte"], volte),
            (files["tp_mgmt"], tp_mgmt),
            (files["tp_events"], tp_events),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        return files

    def _apply(self, reg=REG_SOURCE, volte=VOLTE_SOURCE,
               tp_mgmt=TP_MGMT_SOURCE, tp_events=TP_EVENTS_SOURCE,
               before=(), after=()):
        with tempfile.TemporaryDirectory() as temp:
            files = self._write_tree(temp, reg=reg, volte=volte,
                                     tp_mgmt=tp_mgmt, tp_events=tp_events)
            env = {**os.environ, "AST_SRC": temp}
            for patcher in before:
                res = subprocess.run([sys.executable, str(patcher)], env=env,
                                     capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"{patcher.name}: {res.stderr}")
            first = subprocess.run([sys.executable, str(PATCHER)], env=env,
                                   capture_output=True, text=True)
            snap1 = {k: p.read_text() for k, p in files.items()}
            for patcher in after:
                res = subprocess.run([sys.executable, str(patcher)], env=env,
                                     capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"{patcher.name}: {res.stderr}")
            snap_after = {k: p.read_text() for k, p in files.items()}
            second = subprocess.run([sys.executable, str(PATCHER)], env=env,
                                    capture_output=True, text=True)
            snap2 = {k: p.read_text() for k, p in files.items()}
            return first, snap1, snap_after, snap2, second

    def test_positive_security_server_guard_forward_decls_and_serializer_safety(self):
        first, snap1, _, snap2, second = self._apply()
        self.assertEqual(first.returncode, 0, first.stderr)
        reg = snap1["reg"]

        # Forward declarations must precede handle_client_registration() for C99+/GCC/Clang.
        hcr_at = reg.index("static int handle_client_registration(void *data)")
        for proto in (
            "static void schedule_registration(struct sip_outbound_registration_client_state *client_state, unsigned int seconds);",
            "static void update_client_state_status(struct sip_outbound_registration_client_state *client_state, enum sip_outbound_registration_status status);",
            "static int volte_set_transport_state(struct sip_outbound_registration_client_state *client_state, pj_bool_t registered);",
        ):
            self.assertLess(reg.index(proto), hcr_at)

        # Positive (non-negated) Security-Server guard in handle_volte_unauthorized.
        unauth_block = reg[reg.index("static int handle_volte_unauthorized("):
                           reg.index("static int store_volte_p_associated_uri(")]
        self.assertRegex(
            unauth_block,
            re.compile(
                r"if \(response->client_state->volte_state == VOLTE_STATE_REREGISTER\s+"
                r"&& transport_state->volte\.registered\s+"
                r"&& response->rdata\s+"
                r"&& response->rdata->msg_info\.msg\s+"
                r"&& pjsip_msg_find_hdr_by_name\(response->rdata->msg_info\.msg,\s+"
                r"&str_security_server, NULL\)\) \{\s+ret = 1;\s+goto out;",
                re.MULTILINE,
            ),
        )
        self.assertNotIn("falling back to fresh initial registration", unauth_block)

        # Notice and 1s scheduling run strictly AFTER the destroy check.
        handler_block = reg[reg.index("static int handle_registration_response("):
                            reg.index("static void sip_outbound_registration_response_cb(")]
        destroy_at = handler_block.index("} else if (response->client_state->destroy) {")
        fallback_at = handler_block.index("} else if (volte_reregister_rekey_fallback) {")
        notice_at = handler_block.index("VoLTE re-registration challenged with '%d' and 'Security-Server'", fallback_at)
        sched_at = handler_block.index("schedule_registration(response->client_state, 1);", fallback_at)
        retry_at = handler_block.index("} else if (response->retry_after) {")
        self.assertLess(destroy_at, fallback_at)
        self.assertLess(fallback_at, notice_at)
        self.assertLess(notice_at, sched_at)
        self.assertLess(sched_at, retry_at)

        # Queued/SIM-pending guard, 3-state callback handoff, and deferred tdata add_ref.
        self.assertIn("unsigned int volte_pending_responses;", reg)
        self.assertIn("client_state->volte_pending_responses++;", reg)
        self.assertIn("response->client_state->volte_pending_responses--;", reg)
        self.assertIn("*callback_invoked = 2;", reg)
        self.assertIn("return (*callback_invoked == 1) ? -1 : ((*callback_invoked == 2) ? PJ_SUCCESS : status);",
                      reg)
        send_block = reg[reg.index("static pj_status_t registration_client_send("):hcr_at]
        self.assertLess(send_block.index("volte_registration_client(client_state, &tdata)"),
                        send_block.index("pjsip_tx_data_add_ref(tdata);"))

        # Shutdown callback must NOT acquire transport_state or mutate factory under tpmgr lock;
        # cleanup runs on the serializer inside reregister_immediately_cb() gated by monotonic
        # volte_monitor_gen AND busy checks (deferring cleanup via volte_transport_shutdown_pending
        # whenever regc is busy or a response is pending).
        shutdown_block = reg[reg.index("static void registration_transport_shutdown_cb("):
                             reg.index("static int handle_volte_unauthorized(")]
        self.assertNotIn("ao2_lock(", shutdown_block)
        self.assertNotIn("volte_reset_transport_factory(", shutdown_block)
        self.assertIn("monitor_name_matcher", shutdown_block)
        self.assertIn("ast_sip_transport_monitor_register_replace(transport,", shutdown_block)
        rereg_cb_block = reg[reg.index("static int reregister_immediately_cb("):
                             reg.index("static void registration_transport_shutdown_cb(")]
        self.assertIn("task->generation != state->client_state->volte_monitor_gen", rereg_cb_block)
        self.assertNotIn("->is_shutdown", rereg_cb_block)
        self.assertLess(
            rereg_cb_block.index("regc_info.is_busy == PJ_TRUE"),
            rereg_cb_block.index("volte_cleanup_shutdown_transport(state->client_state);"),
        )
        self.assertIn("volte_transport_shutdown_pending = 1;", rereg_cb_block)
        self.assertIn("state->client_state->volte_unregistering", rereg_cb_block)
        self.assertIn("state->client_state->status == SIP_REGISTRATION_REGISTERED", rereg_cb_block)
        self.assertIn("schedule_registration(state->client_state, 1);", rereg_cb_block)
        self.assertIn("== AST_TRANSPORT_MONITOR_REG_SUCCESS", handler_block)
        self.assertIn("!= AST_TRANSPORT_MONITOR_REG_SUCCESS", handler_block)
        self.assertIn("VoLTE transport shut down or unmonitored during '%d' response", handler_block)
        self.assertIn("volte_200_transport_dead = 1;", handler_block)
        self.assertIn("unsigned int volte_unregistering:1;", reg)
        self.assertIn("client_state->volte_unregistering = 1;", reg)
        self.assertIn("pj_bool_t is_unreg;", reg)
        self.assertIn("response->is_unreg = param->is_unreg;", reg)
        self.assertIn("} else if (response->client_state->volte && volte_is_unregister) {", handler_block)
        self.assertLess(
            handler_block.index("if (response->client_state->volte && volte_is_unregister\n"
                                "\t    && !PJSIP_IS_STATUS_IN_CLASS(response->code, 200)\n"
                                "\t    && response->code != 401 && response->code != 407)"),
            handler_block.index("if (response->code == 408 || response->code == 503)"),
        )
        self.assertLess(
            handler_block.index("if (response->code == 408 || response->code == 503)"),
            handler_block.index("response->code == 494"),
        )
        self.assertIn("update_client_state_status(response->client_state, SIP_REGISTRATION_UNREGISTERED);",
                      handler_block)
        self.assertIn("if (!volte_200_transport_dead)", handler_block)
        self.assertIn("ast_sip_transport_monitor_unregister(response->rdata->tp_info.transport,",
                      handler_block)
        self.assertIn("cancel_registration(response->client_state);", handler_block)
        self.assertIn("monitor_name_matcher", handler_block)

        # Idempotent on re-run.
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(snap2, snap1)

    def test_volte_c_null_guard_xfrm_check_and_transactional_rollback(self):
        first, snap1, _, _, _ = self._apply()
        self.assertEqual(first.returncode, 0, first.stderr)
        volte = snap1["volte"]

        reset_block = volte[volte.index("pj_status_t volte_reset_transport("):
                            volte.index("pj_status_t volte_reset_transport_factory(")]
        self.assertLess(
            reset_block.index("if (transport_state->volte.tp_factory)"),
            reset_block.index("if (transport_state->volte.transport)"),
        )
        self.assertIn("struct pjsip_transport *tp = transport_state->volte.transport;", reset_block)
        self.assertIn("&& !tp->is_shutdown && !tp->is_destroying", reset_block)
        self.assertIn("status = volte_reset_transport_factory(transport_state);", reset_block)
        self.assertIn("pj_sockaddr local_addr_tmp = transport_state->volte.local_addr_orig;", reset_block)
        self.assertIn("tp->connect_new_sock(tp, &local_addr_tmp, &transport_state->volte.remote_addr_orig);",
                      reset_block)

        factory_block = volte[volte.index("pj_status_t volte_reset_transport_factory("):
                              volte.index("pj_status_t volte_set_transport(")]
        self.assertIn("if (status == PJ_SUCCESS) {", factory_block)

        set_block = volte[volte.index("pj_status_t volte_set_transport("):]
        null_check = set_block.index("if (!tdata || !tdata->tp_info.transport || !tdata->tp_info.transport->factory)")
        first_cleanup = set_block.index("volte_cleanup_xfrm(transport_state);")
        first_deref = set_block.index("&tdata->tp_info.transport->local_addr")
        self.assertLess(null_check, first_cleanup)
        self.assertLess(null_check, first_deref)
        self.assertIn("if (!transport_state->volte.transport && !transport_state->volte.tp_factory) {",
                      set_block)
        self.assertIn("status = volte_set_xfrm(transport_state, alg, ealg, ik, ck);", set_block)
        # factory_restart_attempted must be set BEFORE calling pjsip_tcp_transport_restart()
        # because restart closes the original listener before binding the new port.
        self.assertLess(set_block.index("factory_restart_attempted = PJ_TRUE;"),
                        set_block.index("status = pjsip_tcp_transport_restart(tdata->tp_info.transport->factory"))
        err_block = set_block[set_block.index("set_transport_err:"):]
        self.assertIn("volte_cleanup_xfrm(transport_state);", err_block)
        self.assertIn("pjsip_tcp_transport_restart(factory,", err_block)
        self.assertIn("transport_state->volte.tp_factory = factory;", err_block)
        self.assertIn("transport_state->volte.transport = tdata->tp_info.transport;", err_block)

    def test_transport_monitors_deduplicate_and_preserve_shutdown_callbacks(self):
        first, snap1, _, _, _ = self._apply()
        self.assertEqual(first.returncode, 0, first.stderr)

        mgmt = snap1["tp_mgmt"]
        self.assertLess(
            mgmt.index("ao2_find(transports, transport->obj_name, OBJ_SEARCH_KEY | OBJ_NODATA | OBJ_UNLINK);"),
            mgmt.index("ao2_link(transports, monitored);"),
        )
        events = snap1["tp_events"]
        self.assertIn("static int transport_monitor_match_transport(", events)
        self.assertIn("CMP_MATCH | CMP_STOP", events)
        self.assertLess(
            events.index("static int transport_monitor_match_transport("),
            events.index("static void transport_state_do_reg_callbacks("),
        )
        do_reg_block = events[events.index("static void transport_state_do_reg_callbacks("):
                              events.index("static void transport_state_callback(")]
        self.assertIn("ao2_callback(transports, OBJ_UNLINK,\n\t\ttransport_monitor_match_transport, transport);",
                      do_reg_block)
        self.assertNotIn("ao2_find(transports, key,", do_reg_block)
        reg_ptr_block = events[events.index("enum ast_transport_monitor_reg ast_sip_transport_monitor_register_replace("):]
        self.assertIn("transport_monitor_match_transport, transport);", reg_ptr_block)
        self.assertIn("!transport->is_shutdown && !transport->is_destroying", reg_ptr_block)
        self.assertIn("matches ?: ptr_matcher", reg_ptr_block)
        unreg_ptr_block = events[events.index("void ast_sip_transport_monitor_unregister("):
                                 events.index("enum ast_transport_monitor_reg ast_sip_transport_monitor_register_replace(")]
        self.assertIn("transport_monitor_match_transport, transport);", unreg_ptr_block)
        self.assertIn("ao2_lock(transports);", events)
        self.assertIn("AST_SIP_MAKE_REMOTE_IPADDR_PORT_STR(transport, monitored->key);", events)
        self.assertIn("ao2_link_flags(transports, monitored, OBJ_NOLOCK);", events)
        self.assertLess(
            events.index("transport_tls_verify(transport, info->ext_info)"),
            events.index("ao2_callback(transports, OBJ_NOLOCK | OBJ_UNLINK,"),
        )
        self.assertLess(
            events.index("ao2_link_flags(transports, monitored, OBJ_NOLOCK);"),
            events.index("ao2_alloc_options(sizeof(*monitored),"),
        )

    def test_composes_all_nine_relevant_patchers_in_dockerfile_alphabetical_order(self):
        # Discover every patcher touching registration, volte.c, transport_management, or
        # transport_events so no script can be accidentally omitted from composition testing.
        discovered = sorted(
            p for p in PATCH_DIR.glob("*.py")
            if any(key in p.read_text(encoding="utf-8") for key in (
                "res_pjsip_outbound_registration",
                "pjsip_transport_management",
                "pjsip_transport_events",
            ))
        )
        self.assertEqual(
            [p.name for p in discovered],
            [
                "ims_public_identity_log.py",
                "prefer_dialable_public_identity.py",
                "reauth_missing_security_server.py",
                "registration_stability_events.py",
                "transport_stability_events.py",
                "volte_registration_expiry_from_contact.py",
                "volte_reregister_5xx_fallback.py",
                "volte_reregister_rekey_fallback.py",
                "volte_sim_timeout_retry.py",
            ],
        )
        idx = discovered.index(PATCHER)
        before, after = discovered[:idx], discovered[idx + 1:]

        first, _, snap_after, _, second = self._apply(before=before, after=after)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        for marker in (
            "PATCH ims_public_identity_log",
            "PATCH reauth_missing_security_server",
            "PATCH registration_stability_events",
            "PATCH volte_registration_expiry_from_contact",
            "PATCH volte_reregister_5xx_fallback",
            "PATCH volte_reregister_rekey_fallback",
            "PATCH volte_sim_timeout_retry",
        ):
            self.assertIn(marker, snap_after["reg"])
        self.assertIn("PATCH prefer_dialable_public_identity", snap_after["volte"])
        self.assertIn("PATCH volte_reregister_rekey_fallback", snap_after["volte"])
        self.assertIn("PATCH transport_stability_events", snap_after["tp_mgmt"])
        self.assertIn("PATCH volte_reregister_rekey_fallback", snap_after["tp_mgmt"])
        self.assertIn("PATCH volte_reregister_rekey_fallback", snap_after["tp_events"])

    def test_missing_anchors_fail_build_loudly(self):
        for bad_kwarg in (
            {"reg": "int noop(void) { return 0; }\n"},
            {"volte": "int noop(void) { return 0; }\n"},
            {"tp_mgmt": "int noop(void) { return 0; }\n"},
            {"tp_events": "int noop(void) { return 0; }\n"},
        ):
            with self.subTest(**bad_kwarg):
                first, *_ = self._apply(**bad_kwarg)
                self.assertEqual(first.returncode, 1)
                self.assertIn("not found", first.stderr)


if __name__ == "__main__":
    unittest.main()
