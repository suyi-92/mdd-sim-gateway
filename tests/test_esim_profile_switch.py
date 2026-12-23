from bridge_identity_fixture import verified_bridge
import asyncio
import subprocess
import tempfile
import unittest
import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from control.app import device_state, esim_recovery, main
from host import mdd_orchestrator, vpcd_modem_bridge
from host.mdd_orchestrator import Orchestrator


class BridgeRestartHandshakeTests(unittest.TestCase):
    def test_power_on_waits_for_the_selected_slot_and_retries_transient_status_errors(self):
        app = Orchestrator.__new__(Orchestrator)
        ok = SimpleNamespace(returncode=0, stdout="Primary GW: slot '2'")
        other = SimpleNamespace(returncode=0, stdout=(
            "Slot [1]:\n\tCard state: 'present'\nSlot [2]:\n\tCard state: 'absent'"))
        ready = SimpleNamespace(returncode=0, stdout="Slot [2]:\n\tCard state: 'present'")
        with patch.object(app, "_qmi_port_for_assignment", return_value="/dev/cdc-wdm3"), \
                patch.object(mdd_orchestrator, "run", side_effect=[
                    ok, ok, ok, subprocess.TimeoutExpired("qmicli", 2), other, ready]) as run, \
                patch.object(mdd_orchestrator.time, "sleep") as sleep:
            self.assertEqual(app._uim_power_cycle({}), (True, ""))
        self.assertEqual([c.args[0][-1] for c in run.call_args_list], [
            "--uim-get-card-status", "--uim-sim-power-off=2", "--uim-sim-power-on=2",
            "--uim-get-card-status", "--uim-get-card-status", "--uim-get-card-status"])
        self.assertTrue(all(c.args[0][-2] == "/dev/cdc-wdm3" for c in run.call_args_list))
        self.assertEqual(sleep.call_count, 2)

    def test_power_on_readiness_is_bounded_and_rejects_failed_status(self):
        app = Orchestrator.__new__(Orchestrator)
        ok = SimpleNamespace(returncode=0, stdout="Primary GW: slot '1'")
        failed = SimpleNamespace(returncode=1, stdout="Slot [1]:\nCard state: 'present'")
        with patch.object(app, "_qmi_port_for_assignment", return_value="/dev/cdc-wdm0"), \
                patch.object(mdd_orchestrator, "run", side_effect=[ok, ok, ok, failed]) as run, \
                patch.object(mdd_orchestrator, "UIM_READY_TIMEOUT_SECONDS", 0.25), \
                patch.object(mdd_orchestrator.time, "monotonic", side_effect=[0, 0, 0, 0.25]), \
                patch.object(mdd_orchestrator.time, "sleep") as sleep:
            self.assertEqual(app._uim_power_cycle({}), (False, "uim_ready_timeout"))
        sleep.assert_called_once_with(0.25)
        self.assertEqual(run.call_args.kwargs["timeout"], 0.25)

    def test_unconfirmed_slot_never_cycles_power(self):
        app = Orchestrator.__new__(Orchestrator)
        with patch.object(app, "_qmi_port_for_assignment", return_value="/dev/cdc-wdm0"), \
                patch.object(mdd_orchestrator, "run", return_value=SimpleNamespace(
                    returncode=0, stdout="Slot [1]:\nCard state: 'present'")) as run:
            self.assertEqual(app._uim_power_cycle({}), (False, "uim_slot_unconfirmed"))
        self.assertEqual(run.call_count, 1)

    def test_uim_power_cycle_attempts_power_on_when_power_off_raises(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Orchestrator(Path(temp) / "data", Path(temp))
            status = SimpleNamespace(returncode=0, stdout="Primary GW: slot '1'")
            powered_on = SimpleNamespace(returncode=0, stdout="")
            with patch.object(app, "_qmi_port_for_assignment", return_value="/dev/cdc-wdm0"), \
                    patch.object(mdd_orchestrator, "run",
                                 side_effect=[status, OSError("qmicli unavailable"), powered_on]) as run:
                result = app._uim_power_cycle({"usb_path": "1-2"})

        self.assertEqual(result, (False, "uim_power_cycle_failed"))
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], [
            "--uim-get-card-status", "--uim-sim-power-off=1", "--uim-sim-power-on=1"])

    def test_cat_busy_restart_resets_only_the_verified_uim_slot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = Orchestrator(root / "data", root)
            old = Mock()
            old.poll.return_value = None
            app.bridges = {"modem-1": old}
            mdd_orchestrator.atomic_json(
                app.bridge_restart_request_dir / "cat-busy.json", {
                    "request_id": "cat-busy",
                    "device_id": "modem-1",
                    "expected_iccid_sha256": hashlib.sha256(b"profile-old").hexdigest(),
                    "cellular_refresh": False,
                    "uim_reset": True,
                    "requested_at": 100,
                })
            with patch.object(app, "_uim_power_cycle", return_value=(True, "")) as reset:
                app.process_bridge_restart_requests()

            reset.assert_called_once_with({})
            old.terminate.assert_called_once()
            status = mdd_orchestrator.read_json(
                app.bridge_restart_status_dir / "cat-busy.json")
            self.assertEqual(status["state"], "resetting_uim")
            self.assertTrue(status["uim_reset"])
            self.assertFalse(app._cellular_recoveries)

    def test_switch_cycles_after_stop_once_even_if_baseband_is_stale_or_in_flight_mode(self):
        for flight in (False, True):
            with self.subTest(flight=flight), tempfile.TemporaryDirectory() as temp:
                app = Orchestrator(Path(temp) / "data", Path(temp))
                modem = {"id": "modem-1", "usb_generation": "generation-a"}
                old = Mock(returncode=0)
                old.poll.return_value = None
                app.bridges["modem-1"] = old
                app.radio_states["modem-1"] = not flight
                mdd_orchestrator.atomic_json(app.hw_state_path, {"assignments": {"modem-1": modem}})
                mdd_orchestrator.atomic_json(app.bridge_restart_request_dir / "switch.json", {
                    "request_id": "switch", "device_id": "modem-1", "usb_generation": "generation-a",
                    "expected_iccid_sha256": hashlib.sha256(b"profile-target").hexdigest(),
                    "uim_reset": True, "cellular_refresh": True})

                def reset(assignment):
                    old.wait.assert_called_once()
                    self.assertNotIn("modem-1", app.bridges)
                    self.assertEqual(assignment, modem)
                    return True, ""

                with patch.object(app, "_uim_power_cycle", side_effect=reset) as cycle, \
                        patch.object(app, "modem_snapshot", return_value={
                            "sim_iccid": "profile-old",
                            "mm_object": "/org/freedesktop/ModemManager1/Modem/9"}) as snapshot, \
                        patch.object(mdd_orchestrator, "run") as run:
                    app.process_bridge_restart_requests()
                    if flight:
                        app.process_cellular_recoveries([modem], {"modem-1": {"flight_mode": True}}, False)
                        snapshot.assert_not_called()
                        self.assertEqual(app._cellular_recoveries["modem-1"]["state"], "waiting_flight_mode")
                        self.assertEqual(app._cellular_recoveries["modem-1"]["identity_deadline_at"], 0.0)
                    self.assertIs(app.radio_states["modem-1"], not flight)
                    self.assertEqual(app.process_cellular_recoveries([modem], {}, True), {"modem-1"})
                    recovery = app._cellular_recoveries["modem-1"]
                    self.assertEqual(recovery["state"], "waiting_identity")
                    self.assertTrue(recovery["power_cycle_completed"])
                    self.assertGreater(recovery["identity_deadline_at"], 0)
                    snapshot.return_value = {"sim_iccid": "profile-target", "sim_present": True,
                                             "subscription_available": True}
                    self.assertEqual(app.process_cellular_recoveries([modem], {}, True), set())
                    self.assertEqual(app._cellular_recoveries["modem-1"]["state"], "ready")
                cycle.assert_called_once()
                run.assert_not_called()

    def test_restart_completes_only_for_new_pid_ready_channels_and_target_iccid(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = Orchestrator(root / "data", root)
            old = Mock()
            old.poll.return_value = None
            other = Mock()
            other.poll.return_value = None
            app.bridges = {"modem-1": old, "modem-2": other}
            app.bridge_ports = {"modem-1": 15360, "modem-2": 15616}
            request_id = "switch-1"
            mdd_orchestrator.atomic_json(
                app.bridge_restart_request_dir / f"{request_id}.json", {
                    "request_id": request_id,
                    "device_id": "modem-1",
                    "expected_iccid_sha256": hashlib.sha256(
                        b"profile-target").hexdigest(),
                    "requested_at": 100,
                })

            app.process_bridge_restart_requests()

            old.terminate.assert_called_once()
            old.wait.assert_called_once_with(mdd_orchestrator.BRIDGE_STOP_GRACE_SECONDS)
            other.terminate.assert_not_called()
            self.assertNotIn("modem-1", app.bridges)
            status_path = app.bridge_restart_status_dir / f"{request_id}.json"
            self.assertEqual(mdd_orchestrator.read_json(status_path)["state"], "stopped")

            replacement = SimpleNamespace(pid=22, poll=lambda: None)
            app.bridges["modem-1"] = replacement
            identity_path = app.data / "modems" / "modem-1.json"
            mdd_orchestrator.atomic_json(identity_path, {
                "bridge_pid": 11, "channel_status": "ready", "channel_allocated": 3,
                "iccid": "profile-target",
            })
            app.finish_bridge_restart_requests({"modem-1", "modem-2"})
            self.assertEqual(mdd_orchestrator.read_json(status_path)["state"], "spawned")

            mdd_orchestrator.atomic_json(identity_path, {
                **verified_bridge(), "bridge_pid": 22, "channel_status": "ready", "channel_allocated": 3,
                "iccid": "profile-old",
            })
            app.finish_bridge_restart_requests({"modem-1", "modem-2"})
            self.assertEqual(mdd_orchestrator.read_json(status_path)["state"], "spawned")

            mdd_orchestrator.atomic_json(identity_path, {
                **verified_bridge(), "bridge_pid": 22, "channel_status": "ready", "channel_allocated": 3,
                "iccid": "profile-target",
            })
            app.finish_bridge_restart_requests({"modem-1", "modem-2"})
            status = mdd_orchestrator.read_json(status_path)
            self.assertEqual(status["state"], "channels_ready")
            self.assertEqual(status["bridge_pid"], 22)
            self.assertIs(app.bridges["modem-2"], other)

    def test_requests_for_two_modems_have_independent_status_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = Orchestrator(root / "data", root)
            first, second = Mock(), Mock()
            first.poll.return_value = second.poll.return_value = None
            app.bridges = {"modem-1": first, "modem-2": second}
            for request_id, device_id in (("switch-1", "modem-1"),
                                          ("switch-2", "modem-2")):
                mdd_orchestrator.atomic_json(
                    app.bridge_restart_request_dir / f"{request_id}.json", {
                        "request_id": request_id, "device_id": device_id,
                        "expected_iccid_sha256": hashlib.sha256(
                            f"profile-{device_id[-1]}".encode()).hexdigest(),
                    })

            app.process_bridge_restart_requests()

            self.assertEqual(
                mdd_orchestrator.read_json(
                    app.bridge_restart_status_dir / "switch-1.json")["device_id"],
                "modem-1")
            self.assertEqual(
                mdd_orchestrator.read_json(
                    app.bridge_restart_status_dir / "switch-2.json")["device_id"],
                "modem-2")


class ESimProfileSwitchControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(main.cfg, 'upsert_instance', side_effect=lambda value, **kw: value))

    def test_bridge_request_binds_durable_cellular_recovery_to_usb_generation(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(main.cfg, "DATA_DIR", temp), \
                patch.object(main.device_state, "status", return_value={
                    "devices": {"modem-1": {"usb_generation": "generation-a"}}}):
            request_id, _status_path = main._esim_write_bridge_restart_request(
                "modem-1", "profile-target")
            request = mdd_orchestrator.read_json(
                Path(temp) / "orchestrator" / "bridge-restart-requests" / f"{request_id}.json")
        self.assertTrue(request["cellular_refresh"])
        self.assertEqual(request["usb_generation"], "generation-a")
        self.assertEqual(request["expected_iccid_sha256"],
                         hashlib.sha256(b"profile-target").hexdigest())
        self.assertNotIn("profile-target", str(request))

    async def test_failed_host_convergence_never_enables_or_starts_line(self):
        with patch.object(main, "_esim_restart_modem_bridge", new=AsyncMock(
                side_effect=main.HTTPException(503, "identity mismatch"))), \
                patch.object(main.cfg, "upsert_instance") as enable, \
                patch.object(main, "api_instance_start", new=AsyncMock()) as start:
            with self.assertRaises(main.HTTPException):
                await main._esim_recover_profile_switch("reader", "modem-1", "profile-target")
        enable.assert_not_called()
        start.assert_not_awaited()

    def test_modem_reader_list_ignores_the_driver_spare_slot(self):
        readers = [
            "VoWiFi Modem modem-1 00 00",
            "VoWiFi Modem modem-1 00 01",
            "VoWiFi Modem modem-1 00 02",
            "VoWiFi Modem modem-1 00 03",
        ]
        identity = {
            "hardware_id": "modem-1", "channel_allocated": 3,
            "logical_channels": [
                {"slot": 0, "channel": 1, "role": "pin"},
                {"slot": 1, "channel": 2, "role": "swu"},
                {"slot": 2, "channel": 3, "role": "ims"},
            ],
        }
        with patch.object(main, "_modem_identity_for_reader", return_value=identity), \
                patch.object(main.sim, "list_readers", return_value=readers), \
                patch.object(main.hub, "cards", {}):
            active = main._esim_modem_reader_names(readers[0], "modem-1")

        self.assertEqual(active, readers[:3])
        self.assertEqual(device_state.vpcd_modem_reader_slot(readers[2]), 2)
        self.assertEqual(device_state.vpcd_modem_reader_slot("SCR Prime 00 00"), None)

    def test_legacy_line_is_scoped_from_its_live_modem_match(self):
        reader = "VoWiFi Modem modem-1 00 00"
        with patch.object(main.hub, "cards", {
                reader: {"name": reader, "present": True, "matched": "legacy"}}):
            self.assertTrue(main._esim_instance_uses_modem(
                {"id": "legacy"}, "modem-1"))

    async def test_refresh_requires_every_virtual_reader_to_report_target_iccid(self):
        readers = [
            "VoWiFi Modem modem-1 00 00",
            "VoWiFi Modem modem-1 00 01",
            "VoWiFi Modem modem-1 00 02",
        ]
        target = SimpleNamespace(
            iccid="profile-target", imsi="imsi-target", mcc="234", mnc="15",
            mnc_len=2, pin_enabled=False, pin_tries=3, smsc="",
            carrier_identity={})
        cards = {reader: {"name": reader, "index": index, "present": True,
                          "iccid": "profile-old"}
                 for index, reader in enumerate(readers)}
        instance = {"id": "2", "iccid": "profile-target"}
        with patch.object(main.sim, "list_readers", return_value=readers), \
                patch.object(main.sim, "read_card", return_value=target) as full_read, \
                patch.object(main.sim, "read_iccid",
                             return_value="profile-target") as iccid_read, \
                patch.object(main, "_match_instance_by_iccid", return_value=instance), \
                patch.object(main, "_carrier_identity_update", return_value={}), \
                patch.object(main, "_modem_active_slot_capacity", return_value=3), \
                patch.object(main.hub, "cards", cards), \
                patch.object(main.hub, "broadcast", new=AsyncMock()):
            info, refreshed = await main._esim_refresh_modem_readers(
                readers[0], "modem-1", "profile-target")

        self.assertEqual(info["iccid"], "profile-target")
        self.assertEqual(refreshed, readers)
        self.assertEqual({card["iccid"] for card in cards.values()}, {"profile-target"})
        full_read.assert_called_once_with(0)
        self.assertEqual([call.args[0] for call in iccid_read.call_args_list], [1, 2])

    async def test_refresh_does_not_probe_the_unbacked_driver_spare(self):
        readers = [
            "VoWiFi Modem modem-1 00 00",
            "VoWiFi Modem modem-1 00 01",
            "VoWiFi Modem modem-1 00 02",
            "VoWiFi Modem modem-1 00 03",
        ]
        target = SimpleNamespace(
            iccid="profile-target", imsi="imsi-target", mcc="234", mnc="15",
            mnc_len=2, pin_enabled=False, pin_tries=3, smsc="",
            carrier_identity={})
        cards = {reader: {"name": reader, "index": index, "present": index < 3,
                          "iccid": "profile-old" if index < 3 else None}
                 for index, reader in enumerate(readers)}
        identity = {
            "hardware_id": "modem-1", "channel_allocated": 3,
            "logical_channels": [{"slot": slot, "channel": slot + 1}
                                 for slot in range(3)],
        }
        instance = {"id": "2", "iccid": "profile-target"}

        def read_card(index):
            self.assertLess(index, 3, "the unbacked 00 03 reader must never be probed")
            return target

        def read_iccid(index):
            self.assertLess(index, 3, "the unbacked 00 03 reader must never be probed")
            return "profile-target"

        with patch.object(main, "_modem_identity_for_reader", return_value=identity), \
                patch.object(main.sim, "list_readers", return_value=readers), \
                patch.object(main.sim, "read_card", side_effect=read_card), \
                patch.object(main.sim, "read_iccid", side_effect=read_iccid), \
                patch.object(main, "_match_instance_by_iccid", return_value=instance), \
                patch.object(main, "_carrier_identity_update", return_value={}), \
                patch.object(main.hub, "cards", cards), \
                patch.object(main.hub, "broadcast", new=AsyncMock()):
            _info, refreshed = await main._esim_refresh_modem_readers(
                readers[0], "modem-1", "profile-target")

        self.assertEqual(refreshed, readers[:3])
        self.assertIsNone(cards[readers[3]]["iccid"])

    def test_target_egress_is_prewarmed_without_persisting_enabled_state(self):
        target = {"id": "2", "iccid": "profile-target", "enabled": False,
                  "provisioning_state": "ready"}
        other = {"id": "3", "iccid": "profile-other", "enabled": False}
        with patch.object(main, "_match_instance_by_iccid", return_value=target), \
                patch.object(main.cfg, "list_instances", return_value=[target, other]), \
                patch.object(main.egress, "publish") as publish:
            self.assertTrue(main._esim_prewarm_target_egress("profile-target"))

        preview = publish.call_args.kwargs["instances"]
        self.assertTrue(preview[0]["enabled"])
        self.assertFalse(preview[1]["enabled"])
        self.assertFalse(target["enabled"])

    async def test_post_switch_line_retries_a_transient_country_exit(self):
        target = {"id": "2", "iccid": "profile-target", "enabled": True}
        error = main.HTTPException(503, {
            "code": "egress_unavailable", "message": "country exit is starting"})
        events = AsyncMock()
        with patch.object(main.cfg, "get_instance", return_value=target), \
                patch.object(main.engine, "is_running", return_value=False), \
                patch.object(main, "api_instance_start",
                             new=AsyncMock(side_effect=[error, {"ok": True}])) as start, \
                patch.object(main, "_esim_profile_event", new=events), \
                patch.object(main, "_record_lifecycle"), \
                patch.object(main, "ESIM_LINE_RECOVERY_RETRY_DELAY", 0), \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "iccid": "profile-target"},
                }), patch.object(main.hub, "esim_line_recoveries", set()):
            await main._esim_start_profile_line(
                "reader", "modem-1", "profile-target", "2")

        self.assertEqual(start.await_count, 2)
        self.assertEqual(
            [call.args[2] for call in events.await_args_list],
            ["recovery_retry", "line_started"])

    async def test_switch_passes_its_read_proof_to_the_live_identity_preflight(self):
        target = {"id": "2", "iccid": "profile-target", "enabled": True,
                  "reader_index": 1}
        scheduled = []

        def capture(coro):
            scheduled.append(coro)
            coro.close()
            return Mock()

        preflight = AsyncMock(return_value={"ok": True})
        with patch.object(main.cfg, "get_instance", return_value=target), \
                patch.object(main.cfg, "get_settings", return_value={}), \
                patch.object(main, "_card_identity_mismatch", return_value=None), \
                patch.object(main, "_preflight_pin", new=preflight), \
                patch.object(main, "_reader_port_for_instance", return_value=None), \
                patch.object(main, "_reader_index_for_instance", return_value=1), \
                patch.object(main, "_start_engine_checked", return_value="container") as start, \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "iccid": "profile-target",
                               "pin_enabled": False},
                }), patch.object(main.hub, "reset_health"), \
                patch.object(main.hub, "drop_ami", new=AsyncMock()), \
                patch.object(main.asyncio, "create_task", side_effect=capture):
            result = await main._start_instance(
                "2", pin_preflight_proof={"proof": "this-switch"},
                health_reason="esim_profile_switch",
                engine_reason="esim_profile_switch")

        self.assertTrue(result["ok"])
        preflight.assert_awaited_once_with(target, pin_proof={"proof": "this-switch"})
        self.assertEqual(start.call_args.kwargs["reason"], "esim_profile_switch")
        self.assertEqual(len(scheduled), 1)

    async def test_changed_or_pin_locked_card_does_not_reuse_the_switch_preflight(self):
        target = {"id": "2", "iccid": "profile-target", "enabled": True,
                  "reader_index": 1}
        scheduled = []

        def capture(coro):
            scheduled.append(coro)
            coro.close()
            return Mock()

        preflight = AsyncMock(return_value={"ok": True})
        with patch.object(main.cfg, "get_instance", return_value=target), \
                patch.object(main.cfg, "get_settings", return_value={}), \
                patch.object(main, "_card_identity_mismatch", return_value=None), \
                patch.object(main, "_preflight_pin", new=preflight), \
                patch.object(main, "_reader_port_for_instance", return_value=None), \
                patch.object(main, "_reader_index_for_instance", return_value=1), \
                patch.object(main, "_start_engine_checked", return_value="container"), \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "iccid": "profile-target",
                               "pin_enabled": True},
                }), patch.object(main.hub, "reset_health"), \
                patch.object(main.hub, "drop_ami", new=AsyncMock()), \
                patch.object(main.asyncio, "create_task", side_effect=capture):
            await main._start_instance("2", pin_preflight_proof={"proof": "this-switch"})

        preflight.assert_awaited_once_with(target, pin_proof={"proof": "this-switch"})
        self.assertEqual(len(scheduled), 1)

    def test_processed_notification_is_removed_from_only_the_selected_cached_se(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(main, "_ESIM_CACHE_PATH", str(Path(temp, "esim-cache.json"))), \
                patch.object(main.time, "time", return_value=200):
            main._esim_cache_write({
                "eid-one": {"ts": 100, "ses": [
                    {"id": "first", "profiles": [{"iccid": "profile-target"}],
                     "notifications": [{"seqNumber": 73}, {"seqNumber": 74}]},
                    {"id": "second", "profiles": [{"iccid": "profile-other"}],
                     "notifications": [{"seqNumber": 75}]},
                ]},
                "eid-two": {"ts": 100, "ses": [
                    {"id": "first", "profiles": [{"iccid": "profile-unrelated"}],
                     "notifications": [{"seqNumber": 76}]},
                ]},
            })

            self.assertTrue(main._esim_cache_remove_notifications(
                "profile-target", "first"))
            cached = main._esim_cache_load()

        self.assertEqual(cached["eid-one"]["ses"][0]["notifications"], [])
        self.assertEqual(
            cached["eid-one"]["ses"][1]["notifications"], [{"seqNumber": 75}])
        self.assertEqual(
            cached["eid-two"]["ses"][0]["notifications"], [{"seqNumber": 76}])
        self.assertEqual(cached["eid-one"]["ts"], 200)

    def test_chip_cache_never_persists_transient_notifications(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(main, "_ESIM_CACHE_PATH", str(Path(temp, "esim-cache.json"))):
            main._esim_cache_store([{
                "id": "default", "eid": "eid-one",
                "profiles": [{"iccid": "profile-target"}],
                "notifications": [{"seqNumber": 73}],
            }], "")
            cached = main._esim_cache_load()

        self.assertEqual(cached["eid-one"]["ses"][0]["notifications"], [])

    async def test_legacy_cached_notifications_are_not_reported_as_live(self):
        cached = {"ts": 100, "imei": "", "ses": [{
            "id": "default", "profiles": [{"iccid": "profile-target"}],
            "notifications": [{"seqNumber": 73}],
        }]}
        with patch.object(main, "_esim_resolve_reader", return_value=("reader", 0)), \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "iccid": "profile-target"},
                }), patch.object(main, "_esim_cache_for_iccid", return_value=cached):
            result = await main.api_esim_chip_cached(reader="reader")

        self.assertTrue(result["cached"])
        self.assertEqual(result["ses"][0]["notifications"], [])
        self.assertEqual(cached["ses"][0]["notifications"], [{"seqNumber": 73}])

    async def test_cached_chip_prefers_current_vpcd_metadata_over_stale_monitor_row(self):
        reader = "VoWiFi Modem modem-1 00 00"
        cached = {"ts": 200, "imei": "", "ses": [{
            "id": "default", "profiles": [{"iccid": "profile-current"}],
            "notifications": [],
        }]}
        with patch.object(main, "_esim_resolve_reader", return_value=(reader, 0)), \
                patch.object(main, "_modem_identity_for_reader", return_value={
                    **verified_bridge(), "hardware_id": "modem-1", "channel_status": "ready",
                    "iccid": "profile-current",
                }), patch.object(main.hub, "cards", {
                    reader: {"present": True, "iccid": "profile-stale", "matched": "9"},
                }), patch.object(main, "_esim_cache_for_iccid",
                                 return_value=cached) as cache_for:
            result = await main.api_esim_chip_cached(reader=reader)

        self.assertTrue(result["cached"])
        cache_for.assert_called_once_with("profile-current")

    async def test_unready_vpcd_metadata_never_borrows_the_previous_card_cache(self):
        reader = "VoWiFi Modem modem-1 00 00"
        with patch.object(main, "_esim_resolve_reader", return_value=(reader, 0)), \
                patch.object(main, "_modem_identity_for_reader", return_value={
                    "hardware_id": "modem-1", "channel_status": "allocating",
                    "iccid": "profile-current",
                }), patch.object(main.hub, "cards", {
                    reader: {"present": True, "iccid": "profile-stale", "matched": "9"},
                }), patch.object(main, "_esim_cache_for_iccid",
                                 return_value=None) as cache_for:
            result = await main.api_esim_chip_cached(reader=reader)

        self.assertFalse(result["cached"])
        cache_for.assert_not_called()

    def test_vpcd_download_imei_comes_from_current_hardware_not_stale_line(self):
        reader = "VoWiFi Modem modem-1 00 00"
        with patch.object(main, "_modem_identity_for_reader", return_value={
                    "hardware_id": "modem-1", "imei": "490154203237518",
                }), patch.object(main.hub, "cards", {
                    reader: {"present": True, "matched": "9"},
                }), patch.object(main.cfg, "get_instance", return_value={
                    "id": "9", "imei": "350000000000018",
                }) as get_instance:
            value = main._esim_imei_for_reader(reader)

        self.assertEqual(value, "490154203237518")
        get_instance.assert_not_called()

    async def test_same_name_vpcd_replug_refreshes_binding_and_stops_only_its_claimant(self):
        reader = "VoWiFi Modem modem-1 00 00"
        stale_line = {"id": "9", "iccid": "profile-stale"}
        with patch.object(main, "_modem_identity_for_reader", return_value={
                    **verified_bridge(), "hardware_id": "modem-1", "channel_status": "ready",
                    "iccid": "profile-current",
                }), patch.object(main.hub, "cards", {
                    reader: {"present": True, "iccid": "profile-stale", "matched": "9"},
                }), patch.object(main, "_find_running_by_reader",
                                 return_value=stale_line), \
                patch.object(main, "_stop_instance", new=AsyncMock()) as stop, \
                patch.object(main, "_on_card_insert", new=AsyncMock()) as inserted:
            changed = await main._reconcile_vpcd_card_identity(reader, 4)

        self.assertTrue(changed)
        stop.assert_awaited_once_with("9", "vpcd_identity_changed")
        inserted.assert_awaited_once_with(reader, 4, verify=True)

    async def test_maintenance_window_still_reconciles_ready_vpcd_identity(self):
        reader = "VoWiFi Modem modem-1 00 00"
        announced = asyncio.Event()

        async def broadcast(*_args, **_kwargs):
            announced.set()

        reconcile = AsyncMock(return_value=True)
        with patch.object(main.card, "reader_states", return_value=[{
                    "name": reader, "index": 4, "present": True,
                }]), patch.object(main.hub, "cards", {
                    reader: {"name": reader, "index": 4, "present": True,
                             "iccid": "profile-stale"},
                }), patch.object(main.hub, "lpa_busy", {}), \
                patch.object(main, "_reconcile_vpcd_card_identity", reconcile), \
                patch.object(main.hub, "broadcast",
                             new=AsyncMock(side_effect=broadcast)), \
                patch.object(main.os.path, "getmtime", return_value=999), \
                patch.object(main.time, "time", return_value=1000):
            monitor = asyncio.create_task(main.card_monitor())
            try:
                await asyncio.wait_for(announced.wait(), 1)
            finally:
                monitor.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await monitor

        reconcile.assert_awaited_with(reader, 4)

    async def test_unchanged_vpcd_identity_does_not_restart_or_reprobe(self):
        reader = "VoWiFi Modem modem-1 00 00"
        with patch.object(main, "_modem_identity_for_reader", return_value={
                    **verified_bridge(), "hardware_id": "modem-1", "channel_status": "ready",
                    "iccid": "profile-current",
                }), patch.object(main.hub, "cards", {
                    reader: {"present": True, "iccid": "profile-current", "matched": "2",
                             "bridge_generation": "fixture-session"},
                }), patch.object(main, "_find_running_by_reader") as claimed, \
                patch.object(main, "_on_card_insert", new=AsyncMock()) as inserted:
            changed = await main._reconcile_vpcd_card_identity(reader, 4)

        self.assertFalse(changed)
        claimed.assert_not_called()
        inserted.assert_not_awaited()

    async def test_refresh_ignores_extra_empty_enumerated_slot(self):
        """ML307X enumerates 00..03 while only three logical channels are allocated."""
        readers = [
            "VoWiFi Modem modem-1 00 00",
            "VoWiFi Modem modem-1 00 01",
            "VoWiFi Modem modem-1 00 02",
            "VoWiFi Modem modem-1 00 03",
        ]
        target = SimpleNamespace(
            iccid="profile-target", imsi="imsi-target", mcc="515", mnc="66",
            mnc_len=2, pin_enabled=False, pin_tries=3, smsc="",
            carrier_identity={})
        empty = SimpleNamespace(
            iccid="", imsi="", mcc="", mnc="", mnc_len=None, pin_enabled=False,
            pin_tries=3, smsc="", carrier_identity={})

        def read_card(idx):
            return empty if idx == 3 else target

        cards = {reader: {"name": reader, "index": index, "present": index < 3,
                          "iccid": "profile-old"}
                 for index, reader in enumerate(readers)}
        instance = {"id": "2", "iccid": "profile-target"}
        with patch.object(main.sim, "list_readers", return_value=readers), \
                patch.object(main.sim, "read_card", side_effect=read_card), \
                patch.object(main.sim, "read_iccid", return_value="profile-target"), \
                patch.object(main, "_match_instance_by_iccid", return_value=instance), \
                patch.object(main, "_carrier_identity_update", return_value={}), \
                patch.object(main, "_modem_active_slot_capacity", return_value=3), \
                patch.object(main.hub, "cards", cards), \
                patch.object(main.hub, "broadcast", new=AsyncMock()):
            info, refreshed = await main._esim_refresh_modem_readers(
                readers[0], "modem-1", "profile-target")

        self.assertEqual(info["iccid"], "profile-target")
        self.assertEqual(refreshed, readers[:3])
        self.assertEqual(cards[readers[3]]["iccid"], "profile-old")

    async def test_prepare_and_restore_preserve_the_exact_running_snapshot(self):
        lines = {
            "1": {"id": "1", "enabled": True, "imei_source_device_id": "modem-1"},
            "2": {"id": "2", "enabled": True, "imei_source_device_id": "modem-1"},
            "3": {"id": "3", "enabled": True, "imei_source_device_id": "modem-2"},
        }

        def get_instance(iid):
            return dict(lines[str(iid)])

        def upsert(value):
            iid = str(value["id"])
            lines[iid].update(value)
            return dict(lines[iid])

        with patch.object(main.cfg, "list_instances",
                          side_effect=lambda: [dict(line) for line in lines.values()]), \
                patch.object(main.cfg, "get_instance", side_effect=get_instance), \
                patch.object(main.cfg, "upsert_instance", side_effect=upsert), \
                patch.object(main.cfg, "get_settings", return_value={}), \
                patch.object(main.engine, "is_running",
                             side_effect=lambda iid: str(iid) == "1"), \
                patch.object(main.engine, "stop") as stop, \
                patch.object(main, "_start_engine_checked") as start, \
                patch.object(main.hub, "drop_ami", new=AsyncMock()), \
                patch.object(main.egress, "publish"):
            previous = await main._esim_prepare_profile_switch("modem-1")
            self.assertFalse(lines["1"]["enabled"])
            self.assertFalse(lines["2"]["enabled"])
            self.assertTrue(lines["3"]["enabled"])
            await main._esim_restore_profile_switch(previous)

        stop.assert_called_once_with("1")
        self.assertTrue(lines["1"]["enabled"])
        self.assertTrue(lines["2"]["enabled"])
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0]["id"], "1")

    def _switch_siblings(self):
        lines = {iid: {"id": iid, "enabled": True, "imei_source_device_id": "modem-1"}
                 for iid in ("one", "two")}

        def save(update):
            line = lines[update["id"]]
            line.update(update)
            return dict(line)

        self.enterContext(patch.object(main, "hub", main.Hub()))
        main.hub.drop_ami = AsyncMock()
        self.enterContext(patch.object(main.cfg, "list_instances", return_value=list(lines.values())))
        self.enterContext(patch.object(main.cfg, "get_instance", side_effect=lines.get))
        self.enterContext(patch.object(main.cfg, "get_settings", return_value={}))
        self.enterContext(patch.object(main.cfg, "upsert_instance", side_effect=save))
        self.enterContext(patch.object(main.engine, "is_running", return_value=True))
        return lines

    async def test_retirement_failure_rolls_back_only_confirmed_stopped_siblings(self):
        lines = self._switch_siblings()
        restored = []

        def check_restart(inst, *_):
            restored.append((inst["id"], all(line["enabled"] for line in lines.values())))

        failure = main.engine_retirement.RetirementError("busy")
        with patch.object(main.engine, "stop", side_effect=[True, failure]), \
                patch.object(main.egress, "publish") as publish, \
                patch.object(main, "_start_engine_checked", side_effect=check_restart) as start:
            with self.assertRaises(main.engine_retirement.RetirementError):
                await main._esim_prepare_profile_switch("modem-1")
            self.assertTrue(all(line["enabled"] for line in lines.values()))
            publish.assert_called_once()
            start.assert_called_once()
            self.assertEqual(restored, [("one", True)])
            health = main.hub.health_for("two")
            self.assertEqual(health["frozen_code"], "shutdown_pending")
            self.assertEqual(health["frozen_reason"], "Engine shutdown is incomplete.")
            self.assertIsNone(health["next_retry_at"])

    async def test_manual_stop_of_first_sibling_survives_second_retirement_failure(self):
        lines = self._switch_siblings()
        main.hub.drop_ami.side_effect = lambda iid: main._cancel_automatic_start(iid, "user_requested")
        failure = main.engine_retirement.RetirementError("busy")
        with patch.object(main.engine, "stop", side_effect=[True, failure]), \
                patch.object(main.egress, "publish"), patch.object(main, "_start_engine_checked") as start:
            with self.assertRaises(main.engine_retirement.RetirementError):
                await main._esim_prepare_profile_switch("modem-1")
        self.assertIn("one", main.hub.manual_stops)
        self.assertTrue(all(line["enabled"] for line in lines.values()))
        start.assert_not_called()

    async def test_rollback_rechecks_epoch_and_manual_stop_under_line_lock(self):
        self._switch_siblings()
        published = asyncio.Event()
        with patch.object(main.engine, "stop"), patch.object(main.egress, "publish", side_effect=published.set), \
                patch.object(main, "_start_engine_checked") as start:
            previous = await main._esim_prepare_profile_switch("modem-1")
            published.clear()
            lock = main.hub.instance_locks["one"] = asyncio.Lock()
            async with lock:
                restoring = asyncio.create_task(main._esim_restore_profile_switch(previous))
                await asyncio.wait_for(published.wait(), timeout=1)
                main.hub.hotplug_epochs["one"] = previous["one"]["epoch"] + 1
                main.hub.manual_stops.add("two")
            await restoring
        start.assert_not_called()

    async def test_publish_failure_restores_both_siblings_even_if_republish_fails(self):
        lines = self._switch_siblings()
        with patch.object(main.engine, "stop"), \
                patch.object(main.egress, "publish", side_effect=[OSError("initial"), OSError("rollback")]) as publish, \
                patch.object(main, "_start_engine_checked") as start:
            with self.assertRaisesRegex(OSError, "initial"):
                await main._esim_prepare_profile_switch("modem-1")
        self.assertEqual(publish.call_count, 2)
        self.assertTrue(all(line["enabled"] for line in lines.values()))
        self.assertCountEqual([call.args[0]["id"] for call in start.call_args_list], ["one", "two"])

    async def test_successful_lpa_with_failed_recovery_reports_the_switch(self):
        """Recovery failure after a successful enable must not read as a failed switch.

        The eUICC already runs the new profile; lines stay fail-closed, but the response
        says the switch happened so the UI can show the true profile state (issue #26).
        """
        error = main.HTTPException(503, "bridge failed")
        with patch.object(main, "_esim_resolve_reader", return_value=("reader", 0)), \
                patch.object(main, "_esim_switch_identity",
                             return_value=("modem-1", "modem-1")), \
                patch.object(main, "_esim_prepare_profile_switch",
                             new=AsyncMock(return_value={"1": {"enabled": True,
                                                                "running": True}})), \
                patch.object(main, "_esim_modem_reader_names", return_value=["reader"]), \
                patch.object(main, "_esim_prewarm_target_egress", return_value=True), \
                patch.object(main, "_esim_profile_event", new=AsyncMock()), \
                patch.object(main, "_esim_resolve_se_owned", new=AsyncMock(return_value={"id": "se", "aid": "a"})), \
                patch.object(main, "_esim_enable_verified", new=lambda *_a, **_k: object()), \
                patch.object(main, "_esim_run", new=AsyncMock()), \
                patch.object(main, "_esim_cache_update_profile"), \
                patch.object(main, "_esim_recover_profile_switch",
                             new=AsyncMock(side_effect=error)), \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "identity_state": "confirmed"},
                }), \
                patch.object(main.egress, "publish"), \
                patch.object(main, "_esim_restore_profile_switch",
                             new=AsyncMock()) as restore:
            result = await main.api_esim_enable("profile-target", {})

        self.assertTrue(result["ok"])
        self.assertEqual(result["iccid"], "profile-target")
        self.assertEqual(result["recovery_error"], "The modem SIM bridge did not recover.")
        self.assertEqual(result["notification_status"]["state"], "failed")
        self.assertEqual(result["notification_status"]["reason_code"], "reader_unavailable")
        restore.assert_not_awaited()
        self.assertNotIn("reader", main.hub.lpa_busy)

    async def test_successful_modem_switch_returns_while_line_starts_in_background(self):
        recovery = {
            "card": {"iccid": "profile-target"},
            "readers": ["reader"],
            "instance_id": "2",
            "bridge": {"state": "channels_ready"},
        }
        scheduled = []

        def capture(coro):
            scheduled.append(coro)
            coro.close()
            return Mock()

        events = AsyncMock()
        with patch.object(main, "_esim_resolve_reader", return_value=("reader", 0)), \
                patch.object(main, "_esim_switch_identity",
                             return_value=("modem-1", "modem-1")), \
                patch.object(main, "_esim_prepare_profile_switch",
                             new=AsyncMock(return_value={})), \
                patch.object(main, "_esim_modem_reader_names", return_value=["reader"]), \
                patch.object(main, "_esim_prewarm_target_egress", return_value=True), \
                patch.object(main, "_esim_profile_event", new=events), \
                patch.object(main, "_esim_resolve_se_owned", new=AsyncMock(return_value={"id": "se", "aid": "a"})), \
                patch.object(main, "_esim_enable_verified", new=lambda *_a, **_k: object()), \
                patch.object(main, "_esim_run", new=AsyncMock()), \
                patch.object(main, "_esim_cache_update_profile"), \
                patch.object(main, "_esim_recover_profile_switch",
                             new=AsyncMock(return_value=recovery)), \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "identity_state": "confirmed"},
                }), \
                patch.object(main.asyncio, "create_task", side_effect=capture):
            result = await main.api_esim_enable("profile-target", {})

        self.assertTrue(result["ok"])
        self.assertTrue(result["recovery_pending"])
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(
            [call.args[2] for call in events.await_args_list],
            ["switching", "enabled"])
        self.assertNotIn("reader", main.hub.lpa_busy)

    async def test_post_switch_probe_retries_through_the_refresh_window(self):
        old = SimpleNamespace(iccid="profile-old")
        new = SimpleNamespace(iccid="profile-new")
        reads = [RuntimeError("card is resetting"), old, new]

        def read_card(_idx):
            value = reads.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        with patch.object(main.sim, "read_card", side_effect=read_card), \
                patch.object(main, "ESIM_CARD_REFRESH_INTERVAL", 0):
            result = await main._esim_probe_card(
                0, expect_iccid="profile-new", attempts=5)
        self.assertEqual(result.iccid, "profile-new")

    async def test_post_switch_probe_reports_the_card_truth_when_attempts_run_out(self):
        old = SimpleNamespace(iccid="profile-old")
        with patch.object(main.sim, "read_card", return_value=old), \
                patch.object(main, "ESIM_CARD_REFRESH_INTERVAL", 0):
            result = await main._esim_probe_card(
                0, expect_iccid="profile-new", attempts=3)
        self.assertEqual(result.iccid, "profile-old")

    async def test_switch_waiter_releases_a_transient_card_verification(self):
        cards = {"reader": {"present": True, "identity_state": "pending"}}

        async def confirm():
            await asyncio.sleep(0)
            cards["reader"]["identity_state"] = "confirmed"

        with patch.object(main.hub, "cards", cards), \
                patch.object(main, "ESIM_CARD_REFRESH_INTERVAL", 0):
            task = asyncio.create_task(confirm())
            await main._esim_wait_for_confirmed_card("reader", timeout=1)
            await task

        self.assertEqual(cards["reader"]["identity_state"], "confirmed")

    async def test_switch_waiter_keeps_the_fail_closed_timeout(self):
        cards = {"reader": {"present": True, "identity_state": "pending",
                             "identity_reason": "reader_busy"}}
        with patch.object(main.hub, "cards", cards), \
                patch.object(main, "ESIM_CARD_REFRESH_INTERVAL", 0):
            with self.assertRaises(main.HTTPException) as caught:
                await main._esim_wait_for_confirmed_card("reader", timeout=0)

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["code"], "card_identity_unconfirmed")

    async def test_native_reader_switch_disables_the_old_profiles_line(self):
        lines = {"7": {"id": "7", "enabled": True}}

        def upsert(value):
            lines[str(value["id"])].update(value)
            return dict(lines[str(value["id"])])

        with patch.object(main.hub, "cards",
                          {"reader": {"name": "reader", "matched": "7"}}), \
                patch.object(main.cfg, "get_instance",
                             side_effect=lambda iid: dict(lines[str(iid)])), \
                patch.object(main.cfg, "upsert_instance", side_effect=upsert), \
                patch.object(main.hub, "reset_health"), \
                patch.object(main.egress, "publish"):
            previous = await main._esim_prepare_reader_profile_switch("reader")

        self.assertFalse(lines["7"]["enabled"])
        self.assertEqual(previous, {"7": {"enabled": True, "running": False}})

    async def test_native_enable_omits_cat_refresh_but_requires_host_identity_probe(self):
        for readable in (True, False):
            with self.subTest(readable=readable):
                probe = AsyncMock(side_effect=None if readable else main.HTTPException(
                    409, {"code": "card_unreadable"}))
                with patch.object(main, "_esim_resolve_reader", return_value=("reader", 0)), \
                        patch.object(main, "_esim_switch_identity", return_value=("reader:reader", "")), \
                        patch.object(main, "_esim_resolve_se_owned", new=AsyncMock(
                            return_value={"id": "se", "aid": "fixture-aid"})), \
                        patch.object(main, "_esim_prepare_reader_profile_switch", new=AsyncMock(
                            return_value={"7": {"enabled": True, "running": False}})), \
                        patch.object(main, "_esim_guard_engine"), \
                        patch.object(main, "_match_instance_by_iccid", return_value=None), \
                        patch.object(main.hub, "cards", {
                            "reader": {"present": True, "identity_state": "confirmed"},
                        }), \
                        patch.object(main.hub, "lpa_busy", {}), \
                        patch.object(main.lpa, "run_lpac", new=AsyncMock(
                            return_value=SimpleNamespace(data={}))) as command, \
                        patch.object(main.lpa, "maybe_process_notifications", new=AsyncMock()), \
                        patch.object(main, "_esim_refresh_card", new=probe), \
                        patch.object(main, "_esim_profile_operation_result", new=AsyncMock()) as result, \
                        patch.object(main, "_esim_cache_update_profile") as cache, \
                        patch.object(main, "_esim_profile_event", new=AsyncMock()), \
                        patch.object(main, "_esim_restore_profile_switch", new=AsyncMock()) as restore:
                    if readable:
                        self.assertTrue((await main._enable_esim_profile("profile-target"))["ok"])
                        cache.assert_called_once_with("profile-target", state="enabled")
                        result.assert_awaited_once_with("profile-target")
                    else:
                        with self.assertRaises(main.HTTPException) as caught:
                            await main._enable_esim_profile("profile-target")
                        self.assertEqual(caught.exception.detail["code"], "card_unreadable")
                        cache.assert_not_called()
                        result.assert_not_awaited()
                    command.assert_awaited_once_with(
                        "profile", "enable", "profile-target", "0",
                        reader_name="reader", aid="fixture-aid", timeout=90)
                    probe.assert_awaited_once_with(
                        "reader", 0, expect_iccid="profile-target",
                        attempts=main.ESIM_CARD_REFRESH_ATTEMPTS)
                    restore.assert_not_awaited()
                    self.assertEqual(main.hub.lpa_busy, {})

    async def test_modem_enable_retains_cat_refresh_by_default(self):
        with patch.object(main.lpa, "run_lpac", new=AsyncMock(
                return_value=SimpleNamespace(data={}))) as command:
            await main._esim_enable_verified(
                "VoWiFi Modem modem-1 00 00", "profile-target",
                aid="fixture-aid", process_notifications=False)
        command.assert_awaited_once_with(
            "profile", "enable", "profile-target", "1",
            reader_name="VoWiFi Modem modem-1 00 00", aid="fixture-aid", timeout=90)

    async def test_modem_enable_pairs_lpac_refresh_with_the_target_bridge_reset(self):
        name = "VoWiFi Modem modem-1 00 00"
        target = {"id": "2", "iccid": "profile-target"}
        directory = self.enterContext(tempfile.TemporaryDirectory())
        store = esim_recovery.RecoveryStore(str(Path(directory) / "tasks.json"))
        self.enterContext(patch.object(main, "esim_recoveries", store))
        self.enterContext(patch.object(main, "_esim_resolve_reader", return_value=(name, 0)))
        self.enterContext(patch.object(main, "_esim_modem_reader_names", return_value=[name]))
        self.enterContext(patch.object(main, "_esim_prepare_profile_switch", new=AsyncMock(return_value={})))
        self.enterContext(patch.object(main, "_esim_resolve_se_owned", new=AsyncMock(
            return_value={"id": "se", "aid": "fixture-aid"})))
        self.enterContext(patch.object(main, "_esim_guard_engine"))
        self.enterContext(patch.object(main, "_esim_vowifi_requested", return_value=False))
        self.enterContext(patch.object(main, "_esim_profile_operation_result", new=AsyncMock()))
        self.enterContext(patch.object(main, "_esim_cache_update_profile"))
        self.enterContext(patch.object(main, "_modem_identity_for_reader", return_value=verified_bridge()))
        self.enterContext(patch.object(main, "_match_instance_by_iccid", return_value=target))
        self.enterContext(patch.object(main, "_refresh_instance_reader_binding", return_value=target))
        self.enterContext(patch.object(main, "_esim_refresh_modem_readers", new=AsyncMock(
            return_value=({"present": True, "iccid": "profile-target"}, [name]))))
        self.enterContext(patch.object(main, "_esim_wait_notification_reader", new=AsyncMock()))
        self.enterContext(patch.object(main.lpa, "auto_process_notifications", return_value=False))
        self.enterContext(patch.object(main.egress, "publish"))
        self.enterContext(patch.object(main.network_operations, "reset"))
        self.enterContext(patch.object(main.hub, "broadcast", new=AsyncMock()))
        self.enterContext(patch.object(main.hub, "cards", {
            name: {"present": True, "identity_state": "confirmed", "iccid": "profile-old"}}))
        for supported in (True, False, None):
            observed = {"present": True, "usb_generation": "generation-a"}
            if supported is not None:
                observed["uim_reset_supported"] = supported
            with self.subTest(supported=supported), \
                    patch.object(device_state, "status", return_value={"devices": {
                        "modem-1": observed, "modem-2": {"uim_reset_supported": True}}}), \
                    patch.object(main.lpa, "run_lpac", new=AsyncMock(
                        return_value=SimpleNamespace(data={}))) as command, \
                    patch.object(main, "_esim_restart_modem_bridge", new=AsyncMock(return_value={
                        "request_id": "switch", "state": "channels_ready",
                        "cellular_recovery": {"state": "waiting_flight_mode"}})) as restart:
                result = await main.api_esim_enable("profile-target", {})
                self.assertEqual(result["recovery"]["bridge_state"], "channels_ready")
                command.assert_awaited_once_with(
                    "profile", "enable", "profile-target", "0" if supported else "1",
                    reader_name=name, aid="fixture-aid", timeout=90)
                restart.assert_awaited_once_with("modem-1", "profile-target", uim_reset=bool(supported))
                self.assertIs(store.latest("modem-1")["uim_reset"], bool(supported))

    async def test_modem_cat_busy_resets_uim_and_retries_once(self):
        cat_busy = main.HTTPException(400, {
            "code": "esim_operation_failed",
            "diagnostic": {"step": "es10c_enable_profile", "card_result": 5},
        })
        recovery = {
            "card": {"iccid": "profile-target"}, "readers": ["reader"],
            "instance_id": "2", "bridge": {"state": "channels_ready"},
            "start_allowed": False,
        }
        target = {"id": "2", "iccid": "profile-target", "enabled": False,
                  "provisioning_state": "ready"}
        observed = {"present": True, "uim_reset_supported": True}
        self.enterContext(patch.object(device_state, "status", return_value={"devices": {"modem-1": observed}}))
        self.enterContext(patch.object(main, "_esim_restore_profile_switch", new=AsyncMock()))
        with patch.object(main, "_esim_resolve_reader", return_value=("reader", 0)), \
                patch.object(main, "_esim_switch_identity",
                             return_value=("modem-1", "modem-1")), \
                patch.object(main, "_esim_prepare_profile_switch",
                             new=AsyncMock(return_value={})), \
                patch.object(main, "_esim_modem_reader_names", return_value=["reader"]), \
                patch.object(main, "_esim_prewarm_target_egress", return_value=True), \
                patch.object(main, "_esim_profile_event", new=AsyncMock()), \
                patch.object(main, "_esim_resolve_se_owned",
                             new=AsyncMock(return_value={"id": "se", "aid": "a"})), \
                patch.object(main, "_esim_enable_verified", new=Mock(return_value=object())) as enable, \
                patch.object(main, "_esim_run", new=AsyncMock(
                    side_effect=[cat_busy, None])) as run, \
                patch.object(main, "_esim_restart_modem_bridge",
                             new=AsyncMock(return_value={"state": "channels_ready"})) as restart, \
                patch.object(main, "_esim_wait_for_confirmed_card", new=AsyncMock()), \
                patch.object(main, "_esim_recover_profile_switch",
                             new=AsyncMock(return_value=recovery)) as recover, \
                patch.object(main, "_match_instance_by_iccid", return_value=target), \
                patch.object(main, "_esim_cache_update_profile"), \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "identity_state": "confirmed",
                                "iccid": "profile-old"},
                }), \
                patch.object(main.egress, "publish"), \
                patch.object(main, "_update_esim_recovery", new=AsyncMock()), \
                patch.object(main.cfg, "upsert_instance", side_effect=lambda value, **_: value):
            result = await main.api_esim_enable("profile-target", {})
            self.assertTrue(result["ok"])
            self.assertEqual(run.await_count, 2)
            self.assertEqual([c.kwargs["refresh"] for c in enable.call_args_list], [False, False])
            self.assertTrue(recover.await_args.kwargs["uim_reset"])
            restart.assert_awaited_once_with(
                "modem-1", "profile-old", cellular_refresh=False, uim_reset=True)

            observed["uim_reset_supported"] = False
            run.side_effect = cat_busy
            with self.assertRaises(main.HTTPException) as caught:
                await main.api_esim_enable("profile-target", {})
            self.assertIs(caught.exception, cat_busy)
            self.assertTrue(enable.call_args.kwargs["refresh"])
            self.assertEqual(run.await_count, 3)
            self.assertEqual(restart.await_count, 1)

    async def test_native_reader_lpa_failure_restores_the_old_line(self):
        previous = {"7": {"enabled": True, "running": False}}
        error = main.HTTPException(400, "lpac failed")
        with patch.object(main, "_esim_resolve_reader", return_value=("reader", 0)), \
                patch.object(main, "_esim_switch_identity",
                             return_value=("reader:reader", "")), \
                patch.object(main, "_esim_resolve_se", return_value={"id": "se", "aid": None}), \
                patch.object(main, "_esim_prepare_reader_profile_switch",
                             new=AsyncMock(return_value=previous)), \
                patch.object(main, "_esim_enable_verified", new=lambda *_a, **_k: object()), \
                patch.object(main, "_esim_run", new=AsyncMock(side_effect=error)), \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "identity_state": "confirmed"},
                }), \
                patch.object(main, "_esim_restore_profile_switch",
                             new=AsyncMock()) as restore:
            with self.assertRaises(main.HTTPException):
                await main.api_esim_enable("profile-target", {})

        restore.assert_awaited_once_with(previous)

    async def test_lpa_failure_restores_previous_line_snapshot(self):
        previous = {"1": {"enabled": True, "running": True}}
        error = main.HTTPException(400, "lpac failed")
        with patch.object(main, "_esim_resolve_reader", return_value=("reader", 0)), \
                patch.object(main, "_esim_switch_identity",
                             return_value=("modem-1", "modem-1")), \
                patch.object(main, "_esim_prepare_profile_switch",
                             new=AsyncMock(return_value=previous)), \
                patch.object(main, "_esim_modem_reader_names", return_value=["reader"]), \
                patch.object(main, "_esim_prewarm_target_egress", return_value=True), \
                patch.object(main, "_esim_profile_event", new=AsyncMock()), \
                patch.object(main, "_esim_resolve_se_owned", new=AsyncMock(return_value={"id": "se", "aid": "a"})), \
                patch.object(main, "_esim_enable_verified", new=lambda *_a, **_k: object()), \
                patch.object(main, "_esim_run", new=AsyncMock(side_effect=error)), \
                patch.object(main.hub, "cards", {
                    "reader": {"present": True, "identity_state": "confirmed"},
                }), \
                patch.object(main, "_esim_restore_profile_switch",
                             new=AsyncMock()) as restore:
            with self.assertRaises(main.HTTPException):
                await main.api_esim_enable("profile-target", {})

        restore.assert_awaited_once_with(previous)
        self.assertNotIn("reader", main.hub.lpa_busy)


def _encode_iccid(iccid: str) -> bytes:
    digits = iccid + "F" * (len(iccid) % 2)
    return bytes(int(digits[i], 16) | (int(digits[i + 1], 16) << 4)
                 for i in range(0, len(digits), 2))


class BridgeIdentityTests(unittest.TestCase):
    """The bridge must publish the card's ICCID, not the baseband's cached one.

    An eSIM profile switch happens over AT+CSIM behind the baseband, whose AT+CCID cache
    then keeps the previous profile until a SIM re-init — which made every post-switch
    bridge rebuild verification time out (issue #26).
    """

    CARD_ICCID = "8900000000000000001"
    STALE_AT_ICCID = "8900000000000000002"

    def _card(self, csim_responses):
        card = object.__new__(vpcd_modem_bridge.ModemCard)
        card.debug = False
        card.calls = []

        def csim(apdu):
            card.calls.append(apdu.hex().upper())
            response = csim_responses.get(apdu.hex().upper())
            if response is None:
                raise vpcd_modem_bridge.ModemError("unexpected APDU")
            return response

        def _at(command):
            if command in ("AT+CGSN", "AT+GSN"):
                return b"123456789012345\r\nOK"
            if command in ("AT+CCID", "AT+ICCID"):
                return b'+QCCID: %s\r\nOK' % self.STALE_AT_ICCID.encode()
            raise vpcd_modem_bridge.ModemError("unexpected AT command")

        card.csim = csim
        card._at = _at
        return card

    def test_decode_bcd_iccid(self):
        self.assertEqual(
            vpcd_modem_bridge.decode_bcd_iccid(_encode_iccid(self.CARD_ICCID)),
            self.CARD_ICCID)
        self.assertEqual(vpcd_modem_bridge.decode_bcd_iccid(b"\xab" * 10), "")

    def test_identity_prefers_the_card_over_the_baseband_cache(self):
        card = self._card({
            "00A4080C022FE2": b"\x90\x00",
            "00B000000A": _encode_iccid(self.CARD_ICCID) + b"\x90\x00",
            "00A40004023F00": b"\x90\x00",
        })
        identity = card.identity()
        self.assertEqual(identity["iccid"], self.CARD_ICCID)
        self.assertEqual(identity["imei"], "123456789012345")
        # The basic-channel file state is restored for the baseband afterwards.
        self.assertEqual(card.calls[-1], "00A40004023F00")

    def test_identity_falls_back_to_at_when_the_card_read_fails(self):
        card = self._card({})
        identity = card.identity()
        self.assertEqual(identity["iccid"], self.STALE_AT_ICCID)

    def test_incomplete_refresh_keeps_verified_hardware_imei_only(self):
        previous = {"imei": "123456789012345", "iccid": self.CARD_ICCID}
        refreshed = vpcd_modem_bridge.retain_hardware_identity(
            previous, {"imei": "", "iccid": ""})

        self.assertEqual(refreshed["imei"], previous["imei"])
        # A blank ICCID is meaningful evidence of removal, unlike a blank IMEI read.
        self.assertEqual(refreshed["iccid"], "")

    def test_complete_refresh_replaces_the_previous_identity(self):
        refreshed = vpcd_modem_bridge.retain_hardware_identity(
            {"imei": "123456789012345", "iccid": self.CARD_ICCID},
            {"imei": "350000000000018", "iccid": self.STALE_AT_ICCID})

        self.assertEqual(refreshed, {
            "imei": "350000000000018", "iccid": self.STALE_AT_ICCID})


if __name__ == "__main__":
    unittest.main()
