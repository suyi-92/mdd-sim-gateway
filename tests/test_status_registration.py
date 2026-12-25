import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from control.app.ami import AmiClient
from control.app import status


class RegistrationStatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.inst = {"id": "1", "enabled": True, "mcc": "310", "mnc": "240"}
        self.base = patch.multiple(
            status.engine,
            is_running=lambda _iid: True,
            read_run_json=lambda _iid, _name: {"state": "PIN_DISABLED"},
            tunnel_installed=lambda _iid: True,
            read_pcscf=lambda _iid: "present",
        )

    async def test_ami_registered_avoids_docker_cli(self):
        ami = SimpleNamespace(registration_state=AsyncMock(return_value="Registered"))
        with self.base, patch.object(status, "epdg_answer", return_value="ok"), \
                patch.object(status.engine, "registration_state", return_value="unknown") as cli:
            result = await status.compute(self.inst, ami)
        self.assertEqual(result["state"], "OK")
        ami.registration_state.assert_awaited_once()
        cli.assert_not_called()

    async def test_cli_remains_fallback_while_ami_is_starting(self):
        ami = SimpleNamespace(registration_state=AsyncMock(return_value="unknown"))
        with self.base, patch.object(status, "epdg_answer", return_value="ok"), \
                patch.object(status.engine, "registration_state", return_value="Registered"):
            result = await status.compute(self.inst, ami)
        self.assertEqual(result["state"], "OK")
        ami.registration_state.assert_awaited_once()

    async def test_silence_and_refusal_get_different_labels(self):
        # Asterisk says "Rejected" for both, but "no answer" (a stale ESP session the
        # carrier aged out) and "refused" (a real SIP 4xx) need different fixes.
        silence = "WARNING: No response received from 'sip:x' on REGISTER attempt"
        refusal = "WARNING: Fatal response '403' received from 'sip:x' on register attempt"
        for tail, expected in ((silence, "reg_unanswered"), (refusal, "reg_rejected")):
            with self.subTest(expected=expected), self.base, \
                    patch.object(status.engine, "logs", lambda _iid, _tail=200, t=tail: t), \
                    patch.object(status.engine, "registration_state", return_value="Rejected"):
                result = await status.compute(self.inst, None)
            self.assertEqual(result["reason_code"], expected)

    async def test_explicit_sip_rejection_keeps_the_server_status_code(self):
        refusal = "WARNING: Fatal response '403' received on registration attempt"
        with self.base, patch.object(status.engine, "logs", return_value=refusal), \
                patch.object(status.engine, "registration_state", return_value="Rejected"):
            result = await status.compute(self.inst, None)
        self.assertEqual(result["reason_code"], "reg_rejected")
        self.assertEqual(result["detail"]["sip_status"], 403)

    async def test_temporal_and_retry_fatal_sip_rejections_retain_status_codes(self):
        cases = (
            ("WARNING: Temporal response '503' received from 'sip:x' on registration attempt "
             "to 'sip:y', retrying in '135'", 503),
            ("WARNING: '500' fatal response received from 'sip:x' on registration attempt "
             "to 'sip:y', retrying in '30' seconds", 500),
            ("WARNING: 403 Forbidden fatal response received from 'sip:x' on registration "
             "attempt to 'sip:y', retrying in '30' seconds", 403),
        )
        for line, expected_code in cases:
            with self.subTest(expected_code=expected_code), self.base, \
                    patch.object(status.engine, "logs", return_value=line), \
                    patch.object(status.engine, "registration_state", return_value="Rejected"):
                result = await status.compute(self.inst, None)
            self.assertEqual(result["reason_code"], "reg_rejected")
            self.assertEqual(result["detail"]["sip_status"], expected_code)
            kept = status.engine._sip_evidence(line)
            self.assertEqual(len(kept), 1)
            self.assertIn(str(expected_code), kept[0])

    async def test_sip_evidence_retains_volte_reregister_fallback_notice(self):
        notice_5xx = ("NOTICE[100]: VoLTE re-registration rejected with '503' (Retry-After: 135s); "
                      "falling back to fresh initial registration in 1s")
        notice_401 = ("NOTICE[100]: VoLTE re-registration challenged with '401' and "
                      "'Security-Server'; falling back to fresh initial registration in 1s")
        dead_401 = ("NOTICE[100]: VoLTE transport shut down during '401' challenge; "
                    "falling back to fresh initial registration in 1s")
        dead_200 = ("NOTICE[100]: VoLTE transport shut down or unmonitored during '200' response; "
                    "falling back to fresh initial registration in 1s")
        send_fail = "WARNING[100]: VoLTE registration send failed; retrying in '30' seconds"
        sched_fail = "WARNING[100]: Failed to schedule registration to server 'sip:x' from client 'sip:y'"
        for line in (notice_5xx, notice_401, dead_401, dead_200, send_fail, sched_fail):
            with self.subTest(line=line):
                self.assertEqual(status.engine._sip_evidence(line), [line])

    async def test_local_registration_failure_or_401_fallback_invalidates_stale_unanswered(self):
        stale = "WARNING: No response received from 'sip:x' on registration attempt to 'sip:y', retrying in '30'"
        cases = (
            (f"{stale}\nNOTICE[100]: VoLTE re-registration challenged with '401' and 'Security-Server'; falling back to fresh initial registration in 1s",
             {"kind": "rejected", "sip_status": 401}),
            (f"{stale}\nNOTICE[100]: VoLTE transport shut down during '401' challenge; falling back to fresh initial registration in 1s",
             {"kind": "local_failure"}),
            (f"{stale}\nNOTICE[100]: VoLTE transport shut down or unmonitored during '200' response; falling back to fresh initial registration in 1s",
             {"kind": "local_failure"}),
            (f"{stale}\nWARNING[100]: VoLTE registration send failed; retrying in '30' seconds",
             {"kind": "local_failure"}),
            (f"{stale}\nWARNING[100]: Failed to schedule registration to server 'sip:x' from client 'sip:y'",
             {"kind": "local_failure"}),
        )
        for tail, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(status.registration_failure_evidence(tail), expected)
                self.assertFalse(status.registration_unanswered(tail))

    async def test_real_registration_attempt_wording_is_unanswered(self):
        real = ("schedule_retry: No response received from 'sip:x' on registration "
                "attempt to 'sip:y', retrying in '30'")
        self.assertTrue(status.registration_unanswered(real))

    async def test_log_read_error_is_not_fast_recovery_evidence(self):
        self.assertFalse(status.registration_unanswered("error: Docker API timed out"))

    async def test_unanswered_registration_records_active_channel_count(self):
        ami = SimpleNamespace(
            registration_state=AsyncMock(return_value="Rejected"),
            active_channel_count=AsyncMock(return_value=0),
        )
        real = "No response received from 'sip:x' on registration attempt"
        with self.base, patch.object(status.engine, "logs", return_value=real):
            result = await status.compute(self.inst, ami)
        self.assertEqual(result["reason_code"], "reg_unanswered")
        self.assertEqual(result["detail"]["active_channels"], 0)
        ami.active_channel_count.assert_awaited_once()

    async def test_the_newest_marker_wins_when_the_log_holds_both(self):
        log = ("WARNING: Fatal response '403' received from 'sip:x' on register attempt\n"
               "WARNING: No response received from 'sip:x' on REGISTER attempt")
        self.assertTrue(status.registration_unanswered(log))
        self.assertFalse(status.registration_unanswered("\n".join(log.splitlines()[::-1])))

    async def test_machine_readable_child_rekey_timeout_beats_generic_log_text(self):
        with patch.multiple(
                status.engine,
                charon_log=lambda _iid, _tail=400: "timeout",
                usim_status=lambda _iid: {},
                read_run_json=lambda _iid, _name: {
                    "state": "DOWN", "reason_code": "rekey_timeout"}):
            code, reason = status.classify_ike("1")
        self.assertEqual(code, "tunnel_child_rekey_timeout")
        self.assertIn("CHILD_SA", reason)

    async def test_machine_readable_no_retry_reject_is_not_tunnel_setup(self):
        with patch.multiple(
                status.engine,
                charon_log=lambda _iid, _tail=400: "received IKE_AUTH (1)",
                usim_status=lambda _iid: {},
                read_run_json=lambda _iid, _name: {
                    "state": "DOWN",
                    "reason_code": "NON_3GPP_ACCESS_TO_EPC_NOT_ALLOWED",
                    "reason_policy": "no_retry",
                }):
            code, reason = status.classify_ike("1")
        self.assertEqual(code, "tunnel_not_authorized")
        self.assertIn("not provisioned", reason)

    async def test_missing_eap_challenge_has_an_actionable_tunnel_reason(self):
        with patch.multiple(
                status.engine,
                charon_log=lambda _iid, _tail=400: "received IKE_AUTH (1)",
                usim_status=lambda _iid: {},
                read_run_json=lambda _iid, _name: {
                    "state": "DOWN", "reason_code": "no_eap_challenge"}):
            code, reason = status.classify_ike("1")
        self.assertEqual(code, "tunnel_no_eap")
        self.assertIn("supported EAP", reason)

    async def test_recovered_child_rekey_proposal_reject_does_not_misclassify_later_outage(self):
        # Each non-fatal recovery/completion marker must independently clear an earlier
        # NO_PROPOSAL_CHOSEN so removing any single marker fails this test.
        benign_logs = {
            "tunnel_connected_only": "\n".join([
                "[2026-12-25 02:00:03+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
                "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0",
            ]),
            "state_connected_only": "\n".join([
                "[2026-12-25 02:00:03+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
                "[2026-12-25 02:00:07+0800] STATE CONNECTED. Press q to quit, i to rekey ike, c to rekey child sa, r to reauth.",
            ]),
            "child_rekey_complete_only": "\n".join([
                "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0",
                "[2026-12-25 02:30:07+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
                "[2026-12-25 02:30:08+0800] [swu_ike] CHILD_SA rekey complete; next proactive rekey in ~30 min",
                "[2026-12-25 02:30:09+0800] received decoded message",
            ]),
            "ike_sa_rekeyed_only": "\n".join([
                "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0",
                "[2026-12-25 02:30:07+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
                "[2026-12-25 04:30:07+0800] [swu_ike] IKE SA rekeyed (make-before-break): new SPIi=1 SPIr=2",
            ]),
            "child_rekey_abandoned_keeping_sa": "\n".join([
                "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0",
                "[2026-12-25 02:30:07+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
                "[2026-12-25 02:30:07+0800] [swu_ike] proactive rekey abandoned (rejected by the ePDG); keeping the established SA and retrying in ~5 min. DPD still guards the tunnel.",
            ]),
            "ike_rekey_abandoned_keeping_ike_sa": "\n".join([
                "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0",
                "[2026-12-25 04:30:07+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
                "[2026-12-25 04:30:07+0800] [swu_ike] proactive IKE rekey abandoned (rejected by the ePDG); keeping the established IKE SA and retrying in ~5 min. DPD still guards the tunnel.",
            ]),
            "late_unexpected_create_child_duplicate": "\n".join([
                "[2026-12-25 02:30:08+0800] [swu_ike] CHILD_SA rekey complete; next proactive rekey in ~30 min",
                "[2026-12-25 02:30:09+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
                "[2026-12-25 02:30:09+0800] [swu_ike] ignoring unexpected CREATE_CHILD_SA response message id 3 (expected 4)",
            ]),
            "late_duplicate_create_child_response": "\n".join([
                "[2026-12-25 02:30:08+0800] [swu_ike] CHILD_SA rekey complete; next proactive rekey in ~30 min",
                "[2026-12-25 02:30:09+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
                "[2026-12-25 02:30:09+0800] [swu_ike] ignoring duplicate CREATE_CHILD_SA response message id 4",
            ]),
            "local_epdg_rekey_refusal_replying": "\n".join([
                "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0",
                "[2026-12-25 04:00:00+0800] [swu_ike] ePDG IKE SA rekey not supported; replying NO_PROPOSAL_CHOSEN",
            ]),
            "local_epdg_esp_rekey_refusal_arrow": "\n".join([
                "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0",
                "[2026-12-25 04:00:00+0800] [swu_ike] ePDG ESP rekey for known SPI deadbeef; not accepting in place -> NO_PROPOSAL_CHOSEN (supervised re-establish)",
            ]),
            "local_epdg_esp_rekey_decline_fallback": "\n".join([
                "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0",
                "[2026-12-25 04:00:00+0800] [swu_ike] in-place ESP rekey accept declined; falling back to NO_PROPOSAL_CHOSEN",
            ]),
        }
        for name, log in benign_logs.items():
            with self.subTest(case=name), patch.multiple(
                    status.engine,
                    charon_log=lambda _iid, _tail=400, t=log: t,
                    usim_status=lambda _iid: {},
                    read_run_json=lambda _iid, _name: {"state": "DOWN"}):
                code, _reason = status.classify_ike("1")
            self.assertEqual(code, "tunnel_setup")

    async def test_ike_classification_scopes_to_current_attempt_and_phase(self):
        # Prior attempt pre-EAP AUTHENTICATION_FAILED must not override a new attempt's
        # NO_PROPOSAL_CHOSEN (nor its structured terminal reason_code).
        prior_auth_then_proposal = "\n".join([
            "[2026-12-25 02:00:01+0800] STATE 1:",
            "[2026-12-25 02:00:02+0800] STATE 2:",
            "[2026-12-25 02:00:03+0800] AUTHENTICATION_FAILED before any EAP-AKA challenge",
            "[2026-12-25 02:00:10+0800] STATE 1:",
            "[2026-12-25 02:00:11+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
        ])
        with patch.multiple(
                status.engine,
                charon_log=lambda _iid, _tail=400: prior_auth_then_proposal,
                usim_status=lambda _iid: {},
                read_run_json=lambda _iid, _name: {
                    "state": "DOWN",
                    "reason_code": "NO_PROPOSAL_CHOSEN",
                    "reason_policy": "transient",
                }):
            code, _ = status.classify_ike("1")
        self.assertEqual(code, "tunnel_proposal")

        # Earlier proposal reject in a prior attempt followed by a fresh STATE 1 timeout
        # must classify as tunnel_network.
        prior_proposal_then_timeout = "\n".join([
            "[2026-12-25 02:00:01+0800] STATE 1:",
            "[2026-12-25 02:00:02+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
            "[2026-12-25 02:00:10+0800] STATE 1:",
            "[2026-12-25 02:00:24+0800] TIMEOUT : IKE_SA_INIT",
        ])
        with patch.multiple(
                status.engine,
                charon_log=lambda _iid, _tail=400: prior_proposal_then_timeout,
                usim_status=lambda _iid: {},
                read_run_json=lambda _iid, _name: {"state": "DOWN"}):
            code, _ = status.classify_ike("1")
        self.assertEqual(code, "tunnel_network")

        # Recovered INVALID_KE_PAYLOAD in STATE 1 followed by STATE 2 timeout must classify
        # as tunnel_network, not tunnel_proposal.
        invalid_ke_recovered_then_timeout = "\n".join([
            "[2026-12-25 02:00:01+0800] STATE 1:",
            "[2026-12-25 02:00:02+0800] REPEAT_STATE : INVALID_KE_PAYLOAD",
            "[2026-12-25 02:00:02+0800] STATE 1 (retry 1):",
            "[2026-12-25 02:00:03+0800] STATE 2:",
            "[2026-12-25 02:00:17+0800] TIMEOUT : IKE_AUTH",
        ])
        with patch.multiple(
                status.engine,
                charon_log=lambda _iid, _tail=400: invalid_ke_recovered_then_timeout,
                usim_status=lambda _iid: {},
                read_run_json=lambda _iid, _name: {"state": "DOWN"}):
            code, _ = status.classify_ike("1")
        self.assertEqual(code, "tunnel_network")

    async def test_unrecovered_proposal_reject_still_classifies_as_tunnel_proposal(self):
        cases = (
            "[2026-12-25 02:00:02+0800] sending IKE_SA_INIT\n"
            "[2026-12-25 02:00:03+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
            "[2026-12-25 02:00:07+0800] [swu_ike] tunnel CONNECTED inner=2001:db8::1 pcscf=2001:db8::5 iface=ipsec0\n"
            "[2026-12-25 04:00:00+0800] sending IKE_SA_INIT\n"
            "[2026-12-25 04:00:01+0800] [swu_ike] received Notify: NO_PROPOSAL_CHOSEN (14, ERROR) protocol=0",
        )
        for log in cases:
            with self.subTest(log=log), patch.multiple(
                    status.engine,
                    charon_log=lambda _iid, _tail=400, t=log: t,
                    usim_status=lambda _iid: {},
                    read_run_json=lambda _iid, _name: {"state": "DOWN"}):
                code, _reason = status.classify_ike("1")
            self.assertEqual(code, "tunnel_proposal")

    async def test_a_resolver_blip_does_not_mark_an_established_tunnel_down(self):
        # An established tunnel talks to an address, not a name. A DNS outage must surface
        # only on lines that actually need a lookup — those still to build their tunnel.
        with self.base, patch.object(status, "epdg_answer", return_value="unresolved") as resolver, \
                patch.object(status.engine, "registration_state", return_value="Registered"):
            result = await status.compute(self.inst, None)
        self.assertEqual(result["state"], "OK")
        resolver.assert_not_called()

    async def test_dns_failure_still_surfaces_while_the_tunnel_is_down(self):
        with self.base, patch.object(status.engine, "tunnel_installed", lambda _iid: False), \
                patch.object(status, "epdg_answer", return_value="unresolved"):
            result = await status.compute(self.inst, None)
        self.assertEqual(result["state"], "EPDG_UNRESOLVED")

    async def test_missing_pin_observation_during_rebuild_is_not_no_card(self):
        with patch.multiple(
                status.engine,
                is_running=lambda _iid: True,
                read_run_json=lambda _iid, _name: None):
            result = await status.compute(self.inst, None)

        self.assertEqual(result["state"], "REGISTERING")
        self.assertEqual(result["reason_code"], "registering")
        self.assertEqual(result["detail"]["registration"], "unknown")

    async def test_explicit_no_card_observation_remains_no_card(self):
        with patch.multiple(
                status.engine,
                is_running=lambda _iid: True,
                read_run_json=lambda _iid, _name: {"state": "NO_CARD"}):
            result = await status.compute(self.inst, None)

        self.assertEqual(result["state"], "NO_CARD")
        self.assertEqual(result["reason_code"], "no_card")


class AmiRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_registration_uses_bounded_command_without_detailed_action(self):
        client = AmiClient("1", "172.17.0.2", 5038, "user", "secret", "realm")
        client._mgr = object()
        client._connected = True
        client._action = AsyncMock(return_value=[{"Output": "volte_ims Registered"}])

        self.assertEqual(await client.registration_state(), "Registered")
        client._action.assert_awaited_once_with(
            {"Action": "Command", "Command": "pjsip show registrations"}, timeout=3.0)

    async def test_active_channels_uses_bounded_ami_command(self):
        client = AmiClient("1", "172.17.0.2", 5038, "user", "secret", "realm")
        client._mgr = object()
        client._connected = True
        client._action = AsyncMock(return_value=[{"Output": "2 active channels\n1 active call"}])

        self.assertEqual(await client.active_channel_count(), 2)
        client._action.assert_awaited_once_with(
            {"Action": "Command", "Command": "core show channels count"}, timeout=3.0)

    async def test_a_refused_connect_closes_its_manager(self):
        """panoramisk schedules a pinger and a reconnect timer as soon as a Manager is
        created, and the event loop keeps the object alive through them. A Manager left
        open by a failed connect pings a transport that never opened, once per interval,
        for as long as the control plane lives -- observed for hours after an upgrade
        restarted the control plane while the engine containers were still starting."""
        manager = MagicMock()
        manager.connect = AsyncMock(side_effect=ConnectionRefusedError(111, "Connection refused"))
        client = AmiClient("1", "172.17.0.2", 5038, "user", "secret", "realm")
        with patch("control.app.ami.Manager", return_value=manager):
            await client.connect()

        manager.close.assert_called_once()
        self.assertFalse(client.connected)

    async def test_a_timed_out_connect_also_closes_its_manager(self):
        manager = MagicMock()

        async def _never(*_a, **_k):
            await asyncio.sleep(3600)

        manager.connect = _never
        client = AmiClient("1", "172.17.0.2", 5038, "user", "secret", "realm")
        with patch("control.app.ami.Manager", return_value=manager), \
                patch.object(AmiClient, "CONNECT_TIMEOUT", 0.01):
            await client.connect()

        manager.close.assert_called_once()
        self.assertFalse(client.connected)

    async def test_a_successful_connect_keeps_its_manager_open(self):
        manager = MagicMock()
        manager.connect = AsyncMock(return_value=None)
        client = AmiClient("1", "172.17.0.2", 5038, "user", "secret", "realm")
        with patch("control.app.ami.Manager", return_value=manager):
            await client.connect()

        manager.close.assert_not_called()
        self.assertTrue(client.connected)

    async def test_unreadable_active_channel_count_fails_closed(self):
        client = AmiClient("1", "172.17.0.2", 5038, "user", "secret", "realm")
        client._mgr = object()
        client._connected = True
        client._action = AsyncMock(return_value=[{"Output": "unexpected"}])

        self.assertIsNone(await client.active_channel_count())


if __name__ == "__main__":
    unittest.main()
