"""Exercise line shutdown without a SIM, a carrier or a privileged host namespace."""
import ast
import multiprocessing
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

from control.app import engine, engine_retirement, legacy_engine_drain, status
from engine import asterisk_supervisor, supervise

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "engine" / "swu_ike.py"
TREE = ast.parse(SOURCE.read_text())
METHODS = {node.name: node for node in ast.walk(TREE) if isinstance(node, ast.FunctionDef)}


def compile_methods(names, env):
    module = ast.Module(body=[METHODS[name] for name in names], type_ignores=[])
    exec(compile(module, str(SOURCE), "exec"), env)


def run_ike(env):
    block = next(n for n in ast.walk(METHODS["main"]) if isinstance(n, ast.Try)
                 and n.finalbody and any("a.start_ike()" in ast.unparse(stmt) for stmt in n.body))
    exec(compile(ast.Module(body=[block], type_ignores=[]), str(SOURCE), "exec"), env)


def worker(pipe):
    pipe.recv()


def stalled_worker(started):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    started.set()
    while True:
        signal.pause()


class TunnelShutdownTests(unittest.TestCase):
    def test_pending_stop_prevents_tunnel_creation_after_authentication(self):
        env = dict(select=select, os=os, _signal=Mock(), stopping=False, IKE=1,
                   OK=0, REPEAT_STATE=1, REPEAT_STATE_COOKIE=2, TIMEOUT=3,
                   swu_write_status=Mock(), swu_notify=Mock(), swu_log=Mock())
        names = ("start_ike", "state_connected", "_light_delete")
        compile_methods(names, env)
        tunnel = types.SimpleNamespace(tunnel=None, set_routes=Mock(), close_dataplane=Mock(),
                                       apply_cp_ts_mode=Mock(), _report_resolved_mode=Mock(),
                                       create_INFORMATIONAL_delete=Mock(return_value=b"delete"),
                                       send_data=Mock(), message_id_request=0)
        for name in names:
            setattr(tunnel, name, types.MethodType(env[name], tunnel))
        tunnel.state_1 = tunnel.state_2 = tunnel.state_3 = lambda: (0, "")

        def authenticate():
            self.assertFalse(tunnel._sa_established)
            env["stopping"] = True
            os.write(env["stop_writer"], b"x")
            return 0, ""

        tunnel.state_4 = authenticate
        env["a"] = tunnel
        tunnel.stop_fd, env["stop_writer"] = os.pipe()
        with self.assertRaises(SystemExit) as stopped:
            run_ike(env)
        self.assertEqual(stopped.exception.code, 0)
        tunnel.set_routes.assert_not_called()
        tunnel.close_dataplane.assert_called_once_with()
        self.assertFalse(tunnel._sa_established)
        tunnel._light_delete()
        tunnel.create_INFORMATIONAL_delete.assert_called_once_with(env["IKE"])
        tunnel.send_data.assert_called_once_with(b"delete")
        env["swu_notify"].assert_called_once_with("tunnel_down")

    def test_stop_pipe_interrupts_an_ike_request_waiting_for_a_reply(self):
        env = dict(ESP_PROTOCOL=1, select=select, time=time, socket=socket)
        compile_methods(["_send_request_await_response"], env)
        reader, writer = os.pipe()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as endpoint:
                tunnel = types.SimpleNamespace(userplane_mode=1, socket=endpoint, stop_fd=reader,
                                               _retrans_timeouts=[10], timeout=3,
                                               send_data=lambda _: os.write(writer, b"x"))
                with self.assertRaises(SystemExit):
                    env["_send_request_await_response"](tunnel, b"")
                self.assertEqual(endpoint.gettimeout(), 3)
        finally:
            os.close(reader)
            os.close(writer)

    def test_unresponsive_esp_child_is_reaped_and_cleanup_can_repeat(self):
        ctx = multiprocessing.get_context("spawn")
        started = ctx.Event()
        child = ctx.Process(target=stalled_worker, args=(started,), daemon=True)
        sender, receiver = ctx.Pipe()
        child.start()
        try:
            self.assertTrue(started.wait(5))
            tunnel = types.SimpleNamespace(esp_workers=[(child, sender)], tunnel=None)
            env = dict(os=os, INTER_PROCESS_DELETE_SA=1)
            compile_methods(["close_dataplane"], env)
            env["close_dataplane"](tunnel)
            env["close_dataplane"](tunnel)
            self.assertEqual(tunnel.esp_workers, [])
            self.assertNotIn(child, multiprocessing.active_children())
        finally:
            receiver.close()
            if child in multiprocessing.active_children():
                child.kill()
                child.join(2)

    def test_remote_delete_failure_still_reaps_workers_and_publishes_one_reason(self):
        down, events = [], []
        env = dict(os=os, IKE=1, INTER_PROCESS_DELETE_SA=1, swu_log=lambda text: None,
                   swu_notify=events.append, swu_write_status=lambda state, **kw: down.append((state, kw)),
                   _signal=Mock(), stopping=False)
        compile_methods(["_rekey_teardown", "close_dataplane", "state_delete"], env)
        tunnel = types.SimpleNamespace(message_id_request=0, _sa_established=True, esp_workers=[],
                                       tunnel=os.open(os.devnull, os.O_RDONLY),
                                       delete_routes=Mock(), reject_backoff_seconds=None,
                                       create_INFORMATIONAL_delete=Mock(return_value=b""),
                                       send_data=Mock(side_effect=OSError("simulated unavailable peer")))
        for name in ("state_delete", "_rekey_teardown", "close_dataplane"):
            setattr(tunnel, name, types.MethodType(env[name], tunnel))
        tunnel.start_ike = lambda: tunnel._rekey_teardown("rekey_timeout")
        env["a"] = tunnel
        tunnel.stop_fd, env["stop_writer"] = os.pipe()
        ctx = multiprocessing.get_context("spawn")
        workers = []
        try:
            for _ in range(2):
                sender, receiver = ctx.Pipe()
                process = ctx.Process(target=worker, args=(receiver,), daemon=True)
                process.start()
                receiver.close()
                workers.append(process)
                tunnel.esp_workers.append((process, sender))
            with self.assertRaises(SystemExit):
                run_ike(env)
            self.assertEqual(events, ["tunnel_down"])
            self.assertEqual(down, [("CONNECTING", {}),
                                    ("DOWN", {"reason_code": "rekey_timeout", "reason_policy": "transient"})])
            self.assertEqual(tunnel.esp_workers, [])
            self.assertFalse(tunnel._sa_established)
            tunnel.send_data.assert_called_once()
            tunnel.delete_routes.assert_called_once()
            self.assertTrue(all(p not in multiprocessing.active_children() for p in workers))
        finally:
            for p in multiprocessing.active_children():
                if p in workers:
                    p.terminate()
                    p.join(2)

    def test_actual_retransmission_lines_and_liveness_reason(self):
        lines = ("proactive rekey unanswered in 10s; retransmission 2/3\n"
                 "proactive rekey unanswered in 10s; RETRANSMISSION 3/3\n"
                 "no response after 3 transmissions -> supervised re-establish")
        self.assertEqual(engine.ike_retry_count(lines), 2)
        with patch.object(status.engine, "read_run_json", return_value={"reason_code": "liveness_timeout"}), \
                patch.object(status.engine, "usim_status", return_value={}), \
                patch.object(status.engine, "charon_log", return_value=""):
            self.assertEqual(status.classify_ike("1")[0], "tunnel_network")


class SupervisorTests(unittest.TestCase):
    def test_orphaned_asterisk_owns_a_separate_session(self):
        orphan = (42, 1, 42, 42, [b"asterisk", b"-f"])
        with patch.object(supervise, "live_workers", side_effect=[[orphan], []]), \
                patch.object(os, "kill") as kill, patch.object(time, "sleep"):
            supervise.stop_asterisk(11)
        kill.assert_called_once_with(42, signal.SIGTERM)

    def test_unverified_session_prevents_ready(self):
        other = (42, 7, 42, 42, [b"asterisk", b"-f"])
        with patch.object(supervise, "live_workers", return_value=[other]), \
                patch.object(os, "kill") as kill, self.assertRaises(RuntimeError):
            supervise.stop_asterisk(11)
        kill.assert_not_called()

    def test_drain_arrives_during_render(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "draining"
            supervisor = asterisk_supervisor.Supervisor(root, root)

            def render(*args, **kwargs):
                marker.touch()
                return subprocess.CompletedProcess([], 0)

            with patch.object(asterisk_supervisor, "DRAINING", marker), \
                    patch.object(subprocess, "run", side_effect=render), \
                    patch.object(subprocess, "Popen") as spawn:
                self.assertFalse(supervisor.start())
                spawn.assert_not_called()
                supervisor.child = Mock(pid=42)
                supervisor.child.poll.return_value = None
                supervisor.stop_child()
                supervisor.child.terminate.assert_called_once()
                supervisor.child.wait.assert_called_once_with()
                supervisor.child.kill.assert_not_called()


class RetirementTests(unittest.TestCase):
    def setUp(self):
        factory = patch.object(engine_retirement.docker, "from_env")
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def container(self, state="running"):
        c = Mock()
        c.id = "original-id"
        c.status = state
        c.attrs = {"Config": {"Entrypoint": ["python3", "/usr/local/bin/supervise.py"],
                              "Labels": {"io.mdd-sim-gateway.managed": "true",
                                         "io.mdd-sim-gateway.component": "engine"}},
                   "HostConfig": {"NetworkMode": "bridge"}, "State": {"StartedAt": "first"}}
        self.factory.return_value.containers.get.return_value = c
        api = c.client.api
        api.exec_create.return_value = {"Id": "drain-id"}
        reader, writer = socket.socketpair()
        writer.close()
        self.addCleanup(reader.close)
        api.exec_start.return_value = reader
        api.exec_inspect.return_value = {"Running": False, "ExitCode": 0}
        c.stop.side_effect = lambda timeout: setattr(c, "status", "exited")
        return c

    def test_success_requires_prepare_and_explicit_stop(self):
        c = self.container()
        with patch.dict(os.environ, DOCKER_HOST="tcp://daemon.invalid:2376", DOCKER_TLS_VERIFY="1"):
            engine_retirement.retire(c)
        self.factory.assert_called_once_with(
            environment={"DOCKER_HOST": "unix:///var/run/docker.sock"},
            timeout=engine_retirement.DOCKER_TIMEOUT)
        self.factory.return_value.containers.get.assert_called_once_with("original-id")
        c.client.api.exec_create.assert_called_once_with(
            c.id, ["python3", "/usr/local/bin/supervise.py", "prepare"], tty=True)
        c.stop.assert_called_once_with(timeout=-1)
        c.remove.assert_called_once_with()
        self.factory.return_value.close.assert_called_once()

    def test_stop_preserves_container_after_confirmed_exit(self):
        c = self.container()
        engine_retirement.retire(c, remove=False)
        c.stop.assert_called_once_with(timeout=-1)
        c.remove.assert_not_called()

    def test_unowned_legacy_engine_never_receives_a_drain(self):
        c = self.container()
        c.attrs["Config"] = {"Entrypoint": ["/entrypoint.sh"]}
        with self.assertRaises(engine_retirement.RetirementError):
            engine_retirement.retire(c)
        c.client.api.exec_create.assert_not_called()
        c.stop.assert_not_called()
        c.remove.assert_not_called()

    def test_missing_generation_prevents_any_shutdown_action(self):
        c = self.container()
        c.attrs["State"].clear()
        with self.assertRaises(engine_retirement.RetirementError):
            engine_retirement.retire(c)
        c.client.api.exec_create.assert_not_called()
        c.stop.assert_not_called()
        c.remove.assert_not_called()

    def test_legacy_vmware_releases_the_swu_launcher_without_signalling_asterisk(self):
        process = legacy_engine_drain.Process
        init = process(0, [b"python3", b"-u", b"/usr/local/bin/asterisk_supervisor.py", b""], "S", "1")
        ast = process(1, [b"asterisk", b"-f"], "S", "2")
        shell = process(1, [b"/bin/bash", b"/entrypoint.sh"], "T", "3")
        swu = process(3, [b"python3", b"-u", b"/usr/local/bin/swu_ike.py"], "T", "4")
        table = {1: init, 2: ast, 3: shell, 4: swu}

        def signal_child(pid, original, sig):
            self.assertIn(pid, (3, 4))
            if sig == signal.SIGCONT:
                table.pop(pid)

        with patch.object(legacy_engine_drain, "processes", side_effect=table.copy), \
                patch.object(os, "getsid", return_value=2), \
                patch.object(os, "listdir", return_value=["lo"]), \
                patch.object(legacy_engine_drain, "send", side_effect=signal_child) as send, \
                patch.object(legacy_engine_drain, "run", return_value=b"0 modules loaded"), \
                patch.object(legacy_engine_drain, "xfrm_clear", return_value=True):
            legacy_engine_drain.drain()
            send.assert_any_call(3, shell, signal.SIGTERM)
            send.assert_any_call(4, swu, signal.SIGTERM)
            self.assertEqual(table, {1: init, 2: ast})
            with patch.object(os, "getsid", return_value=1), self.assertRaises(RuntimeError):
                legacy_engine_drain.drain()
            with patch.object(legacy_engine_drain, "processes", side_effect=[
                    table, table, {1: init, 2: ast._replace(started="5")}]), \
                    self.assertRaisesRegex(RuntimeError, "generation changed"):
                legacy_engine_drain.drain()

    def test_legacy_reconnect_backoff_rejects_unverified_launchers_before_unload_and_at_exit(self):
        process = legacy_engine_drain.Process
        table = {1: process(0, [b"python3", b"-u", b"/usr/local/bin/asterisk_supervisor.py"], "S", "1"),
                 2: process(1, [b"asterisk", b"-f"], "S", "2"),
                 7: process(0, [b"python3", b"-c", b"/entrypoint.sh swu_ike.py"], "S", "7")}
        for args in ([b"/bin/bash", b"-x", b"/entrypoint.sh"],
                     [b"sh", b"-c", b"exec python3 /usr/local/bin/swu_ike.py"]):
            unknown = {**table, 3: process(1, args, "S", "3")}
            for late in (False, True):
                with self.subTest(args=args, late=late), patch.object(os, "getpid", return_value=7), \
                        patch.object(os, "getsid", return_value=2), \
                        patch.object(os, "listdir", return_value=["lo"]), \
                        patch.object(legacy_engine_drain, "processes",
                                     side_effect=[table, table, table, unknown] if late else [unknown] * 3), \
                        patch.object(legacy_engine_drain, "xfrm_clear", return_value=True), \
                        patch.object(legacy_engine_drain, "run", return_value=b"0 modules loaded") as run:
                    with self.assertRaisesRegex(RuntimeError, "unverified legacy SWu launcher"):
                        legacy_engine_drain.drain()
                    if not late:
                        run.assert_not_called()

    def test_failed_or_restarted_engine_is_preserved(self):
        for failure in ("pending", "unknown", "restarted", "shared"):
            with self.subTest(failure=failure):
                c = self.container()
                if failure in ("pending", "unknown"):
                    c.client.api.exec_inspect.return_value["ExitCode"] = 1 if failure == "pending" else None
                elif failure == "shared":
                    c.attrs["HostConfig"]["NetworkMode"] = "host"
                else:
                    def restart(*_):
                        c.attrs["State"]["StartedAt"] = "second"
                        return {"ExitCode": 0, "Running": False}
                    c.client.api.exec_inspect.side_effect = restart
                with self.assertRaises(engine_retirement.RetirementError):
                    engine_retirement.retire(c)
                c.stop.assert_not_called()
                c.remove.assert_not_called()

    def test_eof_can_precede_the_daemons_exit_status(self):
        c = self.container()
        c.client.api.exec_inspect.side_effect = [{"Running": True, "ExitCode": None},
                                                 {"Running": False, "ExitCode": 0}]
        engine_retirement.retire(c)
        c.stop.assert_called_once_with(timeout=-1)
        c.remove.assert_called_once_with()

    def test_unresponsive_prepare_is_bounded_and_does_not_stop(self):
        c = self.container()
        reader, writer = socket.socketpair()
        self.addCleanup(writer.close)
        c.client.api.exec_start.return_value = reader
        with patch.object(engine_retirement, "PREPARE_TIMEOUT", 0.05):
            with self.assertRaisesRegex(engine_retirement.RetirementError, "timed out"):
                engine_retirement.retire(c)
        self.assertEqual(reader.fileno(), -1)
        c.stop.assert_not_called()
        c.remove.assert_not_called()

    def test_docker_stop_timeout_and_api_errors_are_shutdown_pending(self):
        from requests.exceptions import ReadTimeout
        from docker.errors import APIError
        for error in (ReadTimeout(), APIError("daemon unavailable")):
            c = self.container()
            c.stop.side_effect = error
            with self.assertRaises(engine_retirement.RetirementError):
                engine_retirement.retire(c)
            c.remove.assert_not_called()

    def test_never_started_engine_needs_no_exec(self):
        c = self.container("created")
        engine_retirement.retire(c)
        c.client.api.exec_create.assert_not_called()
        c.remove.assert_called_once_with()

    def test_legacy_startup_refusal_precedes_any_signal_or_unload(self):
        init = legacy_engine_drain.Process(0, [b"/bin/bash", b"/entrypoint.sh"], "S", "1")
        with patch.object(legacy_engine_drain, "processes", return_value={1: init}), \
                patch.object(legacy_engine_drain, "send") as send, \
                patch.object(legacy_engine_drain, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "core show uptime"):
                legacy_engine_drain.drain()
        send.assert_not_called()
        run.assert_not_called()

    def test_busy_line_does_not_lock_another_line(self):
        with tempfile.TemporaryDirectory() as data, engine_retirement.line_lock(data, "1"):
            with self.assertRaises(engine_retirement.RetirementError), engine_retirement.line_lock(data, "1"):
                self.fail("second writer acquired the same line")
            with engine_retirement.line_lock(data, "2"):
                pass

    def test_residual_policy_requires_private_namespace_and_recheck(self):
        present = subprocess.CompletedProcess([], 0, stdout=b"existing policy")
        empty = subprocess.CompletedProcess([], 0, stdout=b"")
        with patch.object(supervise.subprocess, "run", return_value=present) as run:
            with self.assertRaisesRegex(RuntimeError, "remaining XFRM policy"):
                supervise.release_ims(False)
            self.assertEqual(run.call_count, 1)
        with patch.object(supervise.subprocess, "run", side_effect=[present, empty, empty, empty]) as run:
            supervise.release_ims(True)
            self.assertEqual(run.call_args_list[1].args[0], ["ip", "xfrm", "policy", "flush"])
