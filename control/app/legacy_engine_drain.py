"""Run inside a pre-supervisor engine during a controlled replacement.

Keep the shell or VMware supervisor and Asterisk alive, unload the IMS
registration module, and verify the namespace before allowing Docker to stop it.
"""
from collections import namedtuple
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


Process = namedtuple("Process", "parent argv state started")


def processes():
    result = {}
    for path in Path("/proc").glob("[0-9]*"):
        try:
            argv = (path / "cmdline").read_bytes().split(b"\0")
            # comm is parenthesized and may contain spaces.
            fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
            if fields[0] != "Z" and argv[0]:
                result[int(path.name)] = Process(int(fields[1]), argv, fields[0], fields[19])
        except (FileNotFoundError, ProcessLookupError):
            continue
    return result


def run(*cmd, timeout=4):
    return subprocess.run(cmd, check=True, capture_output=True, timeout=timeout).stdout


def xfrm_clear():
    return (not run("ip", "xfrm", "state", "list", "nokeys").strip()
            and not run("ip", "xfrm", "policy", "list").strip())


def send(pid, original, sig):
    current = processes().get(pid)
    if not current or current.started != original.started:
        return
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def suspend(candidates, suspended):
    for pid, proc in candidates.items():
        send(pid, proc, signal.SIGSTOP)
        suspended[pid] = proc
    deadline = time.monotonic() + 2
    while candidates:
        current = processes()
        candidates = {pid: proc for pid, proc in candidates.items()
                      if pid in current and proc.started == current[pid].started
                      and current[pid].state not in ("T", "t")}
        if time.monotonic() >= deadline and candidates:
            raise RuntimeError("legacy supervisor did not pause")
        if candidates:
            time.sleep(0.05)


def legacy_asterisk(table):
    argv = [arg for arg in table[1].argv if arg]
    vmware = (os.path.basename(argv[0]) == b"python3"
              and argv[1:] == [b"-u", b"/usr/local/bin/asterisk_supervisor.py"])
    if not vmware and argv not in ([b"/bin/bash", b"/entrypoint.sh"], [b"bash", b"/entrypoint.sh"]):
        raise RuntimeError("unrecognized legacy engine")
    ast = [pid for pid, proc in table.items()
           if os.path.basename(proc.argv[0]) == b"asterisk"]
    if (len(ast) != 1 or table[ast[0]].parent != 1
            or (vmware and (b"-f" not in table[ast[0]].argv or os.getsid(ast[0]) != ast[0]))):
        raise RuntimeError("Legacy Asterisk is not ready. Wait for PIN, tunnel and P-CSCF startup, "
                           "verify 'asterisk -rx \"core show uptime\"' in the engine, then retry.")
    return table[1].started, ast[0], table[ast[0]].started


def verify_launchers(table, verified):
    for pid, proc in table.items():
        if pid == os.getpid():
            continue
        if any(b"/entrypoint.sh" in arg or b"swu_ike.py" in arg for arg in proc.argv):
            known = verified.get(pid)
            if not known or (known.started, known.argv) != (proc.started, proc.argv):
                raise RuntimeError("unverified legacy SWu launcher")


def drain():
    table = processes()
    generation = legacy_asterisk(table)
    shells = {pid: proc for pid, proc in table.items() if proc.parent == 1
              and [arg for arg in proc.argv if arg] in (
                  [b"/bin/bash", b"/entrypoint.sh"], [b"bash", b"/entrypoint.sh"])}
    init = table[1]
    suspended = {}
    try:
        suspend(shells, suspended)
        # Stop new IKE/P-CSCF work while leaving its TUN and Asterisk alive.
        table = processes()
        ike = {pid: proc for pid, proc in table.items()
               if os.path.basename(proc.argv[0]) == b"python3"
               and (proc.argv[1:2] == [b"/usr/local/bin/swu_ike.py"]
                    or proc.argv[1:3] == [b"-u", b"/usr/local/bin/swu_ike.py"])}
        parents = {pid: proc for pid, proc in ike.items() if proc.parent not in ike}
        if any(proc.parent not in shells for proc in parents.values()):
            raise RuntimeError("unverified legacy SWu launcher")
        suspend(parents, suspended)
        # An already dispatched P-CSCF CLI operation must finish before module unload.
        table = processes()
        if legacy_asterisk(table) != generation:
            raise RuntimeError("legacy Asterisk generation changed")
        verified = {1: init, **shells, **ike}
        verify_launchers(table, verified)
        module = "res_pjsip_outbound_registration.so"
        if module.encode() in run("asterisk", "-rx", "module show like " + module):
            run("asterisk", "-rx", "module unload " + module, timeout=40)
        listing = run("asterisk", "-rx", "module show like " + module)
        if b"0 modules loaded" not in [line.strip().lower() for line in listing.splitlines()]:
            raise RuntimeError("legacy IMS registration module still active")
        if not xfrm_clear() and sys.argv[1:] == ["private"]:
            for kind in ("policy", "state"):
                run("ip", "xfrm", kind, "flush")
        if not xfrm_clear():
            raise RuntimeError("legacy IMS registration or XFRM still active")
        # With no registration module or supervisor there can be no new attach.
        for pid, proc in suspended.items():
            send(pid, proc, signal.SIGTERM)
        for pid, proc in suspended.items():
            send(pid, proc, signal.SIGCONT)
        suspended.clear()
        for pid in ike.keys() - parents.keys():
            send(pid, ike[pid], signal.SIGTERM)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            current = processes()
            verify_launchers(current, verified)
            interfaces = os.listdir("/sys/class/net")
            if "lo" not in interfaces:
                raise RuntimeError("legacy loopback interface unavailable")
            if (not any(pid in current and current[pid].started == proc.started
                        for pid, proc in {**shells, **ike}.items())
                    and os.environ.get("SWU_IFACE", "ipsec0") not in interfaces):
                if legacy_asterisk(current) != generation or not xfrm_clear():
                    raise RuntimeError("legacy namespace changed during shutdown")
                return
            time.sleep(0.15)
        raise RuntimeError("legacy tunnel is still in use")
    finally:
        for pid, proc in suspended.items():
            send(pid, proc, signal.SIGCONT)


if __name__ == "__main__":
    try:
        # A host timing out or disconnecting does not cancel an already running Docker exec.
        with open("/run/mdd-legacy-drain.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("A legacy drain is still running; retry when it finishes.")
            drain()
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        sys.exit(str(error) if isinstance(error, RuntimeError) else type(error).__name__)
