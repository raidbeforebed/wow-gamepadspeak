#!/usr/bin/env python3
"""Helper lifecycle: JSONL only, heartbeat liveness, cancellation and bounded restart."""
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gamepadspeak.core import paths  # noqa: E402
from gamepadspeak.core.supervisor import AlreadyRunning, Supervisor, SupervisorError  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


STUB = ROOT / "local" / "tests" / "fixtures" / "worker_stub.py"
tmp = Path(tempfile.mkdtemp(prefix="gps-supervisor-"))
old_state = os.environ.get(paths.STATE_DIR_ENV)
os.environ[paths.STATE_DIR_ENV] = str(tmp / "state")


def make_supervisor(options, **kwargs):
    return Supervisor({}, python=sys.executable, script=STUB,
                      argv=[json.dumps(options)], heartbeat_timeout=0.2, max_misses=2,
                      backoff=(), **kwargs)


def wait_for(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def scenario(name):
    directory = tmp / name
    directory.mkdir(parents=True, exist_ok=True)
    os.environ[paths.STATE_DIR_ENV] = str(directory / "state")
    (directory / "state").mkdir(parents=True, exist_ok=True)


print("== a child sees the directories this process imports from ==")
import tempfile as _tf  # noqa: E402

_fake = Path(_tf.mkdtemp(prefix="gps-reach-"))
(_fake / "gamepadspeak").mkdir()
(_fake / "site-packages").mkdir()
saved_path = list(sys.path)
try:
    sys.path[:0] = [str(_fake), str(_fake / "site-packages"), ".", ""]
    reachable = Supervisor._reachable_paths()
    check("a directory holding the package is passed on", str(_fake) in reachable, str(reachable))
    check("a site-packages directory is passed on",
          any(p.endswith("site-packages") for p in reachable), str(reachable))
    check("relative entries are not", "." not in reachable and "" not in reachable,
          str(reachable))
finally:
    sys.path[:] = saved_path

print("== a running engine with no trigger is not healthy ==")
from gamepadspeak.core.supervisor import Status  # noqa: E402


def _status(**kw):
    base = dict(state="running", helper_pid=1, last_event=None, last_error=None,
                last_heartbeat=0.0, config_revision=1, attached=False, detail={})
    base.update(kw)
    return Status(**base)


check("running with a trigger is green", _status(detail={"trigger": "raw button 6"}).health() == "green")
check("running with trigger null is red", _status(detail={"trigger": None}).health() == "red")
check("running with no trigger reported is green, not red",
      _status().health() == "green", _status().health())
check("stopped stays red", _status(state="stopped").health() == "red")
check("detail is published for the page", "detail" in _status().to_dict())

try:
    scenario("normal")
    sup = make_supervisor({"heartbeat_interval": 0.05, "requests": 1,
                           "late_ms": 300, "noise": True})
    try:
        started = sup.start()
        check("start returns a running helper", started.state == "running",
              started.state)
        check("start records the helper pid", bool(started.helper_pid))
        check("heartbeats are observed", started.last_heartbeat is not None)
        check("the helper reports ready",
              any(event.get("event") == "ready" for event in sup.events()))
        check("human log lines never become events",
              all(event.get("event") != "log" for event in sup.events()))
        # They are not discarded either: the engine's own sentences are what explains a
        # "nothing happens" report, and they used to be dropped on the floor here.
        engine_log = paths.log_dir() / "engine.log"
        check("human log lines are kept in engine.log",
              engine_log.exists() and "log:" in engine_log.read_text(encoding="utf-8",
                                                                   errors="replace"),
              str(engine_log))
        check("a running helper is green", started.health() == "green",
              started.health())

        check("a recording is observed",
              wait_for(lambda: any(event.get("event") == "recording"
                                  for event in sup.events())))
        transcribing = [event for event in sup.events()
                        if event.get("event") == "transcribing"]
        check("transcribing carries a request id", bool(transcribing and
              transcribing[0].get("request_id") is not None))
        request_id = transcribing[0]["request_id"]
        check("cancel is accepted", sup.cancel(request_id) is True)
        time.sleep(0.5)
        late = [event for event in sup.events()
                if event.get("request_id") == request_id and
                event.get("event") in ("inserting", "sent")]
        check("a cancelled request never surfaces later", late == [], str(late))

        sup._record({"v": 1, "event": "error", "request_id": None,
                     "config_revision": 1, "ts": time.time(),
                     "message": "a temporary fault"})
        check("an error while running is red", sup.status().health() == "red",
              sup.status().health())
        sup._record({"v": 1, "event": "ready", "request_id": None,
                     "config_revision": 1, "ts": time.time()})
        check("a later ready clears the last error",
              sup.status().last_error is None, str(sup.status().last_error))
        check("a later ready returns to green", sup.status().health() == "green",
              sup.status().health())

        other = Supervisor({}, python=sys.executable, script=STUB,
                           argv=[json.dumps({"heartbeat_interval": 0.05,
                                             "requests": 0})],
                           heartbeat_timeout=0.2, max_misses=2, backoff=())
        attached = other.start()
        check("a second supervisor attaches", attached.attached is True,
              str(attached.state))
        check("a second supervisor did not spawn twice",
              attached.helper_pid == started.helper_pid)
        other.stop()
        check("stopping an attached supervisor leaves the helper running",
              sup.status().state == "running")
    finally:
        stopped = sup.stop()
    check("stop reports stopped", stopped.state == "stopped")
    check("stop removes the lock", not paths.lock_path().exists())
    check("is_alive is false after stop", sup.is_alive() is False)

    scenario("killed")
    killed = make_supervisor({"heartbeat_interval": 0.05, "requests": 0})
    try:
        status = killed.start()
        check("a helper to kill is running", status.state == "running", status.state)
        os.kill(status.helper_pid, 9)
        check("a killed helper is red",
              wait_for(lambda: killed.status().health() == "red", timeout=2.0),
              killed.status().health())
        check("a killed helper keeps an error message",
              bool(killed.status().last_error), str(killed.status().last_error))
    finally:
        killed.stop()

    scenario("stalled")
    stalled = make_supervisor({"heartbeat_interval": 0, "requests": 0})
    try:
        status = stalled.start()
        check("a heartbeat-less helper starts", status.helper_pid is not None)
        check("it becomes stalled after two misses",
              wait_for(lambda: stalled.status().state == "stalled", timeout=2.0),
              stalled.status().state)
        check("a stalled helper is red", stalled.status().health() == "red",
              stalled.status().health())
        check("the process is still alive while stalled",
              os.kill(status.helper_pid, 0) is None)
        check("is_alive is false once stalled", stalled.is_alive() is False)
        stalled_error = stalled.status().last_error or ""
        check("a stalled helper says why it is red", "heartbeat" in stalled_error, stalled_error)
        check("the stall message is a sentence, not a code",
              len(stalled_error) > 40 and stalled_error.endswith("."), stalled_error)
    finally:
        stalled.stop()

    scenario("fatal")
    fatal = make_supervisor({"heartbeat_interval": 0.05, "fatal": True})
    try:
        status = fatal.start()
        check("a fatal config error is failed", status.state == "failed", status.state)
        check("the fatal error message is kept",
              "invalid game_dir" in (status.last_error or ""))
        check("a fatal error is red", status.health() == "red", status.health())
        check("health is in the status dict",
              status.to_dict().get("health") == "red",
              str(status.to_dict().get("health")))
        time.sleep(0.3)
        starts = [event for event in fatal.events() if event.get("event") == "starting"]
        check("a fatal error does not restart", len(starts) == 1, str(len(starts)))
    finally:
        fatal.stop()

    scenario("restart")
    restart = Supervisor({}, python=sys.executable, script=STUB,
                         argv=[json.dumps({"heartbeat_interval": 0.05,
                                           "requests": 0, "exit_after": 0.1})],
                         heartbeat_timeout=0.2, max_misses=2, backoff=(0.05, 0.05))
    try:
        restart.start()
        check("the helper is retried during backoff",
              wait_for(lambda: len([event for event in restart.events()
                                    if event.get("event") == "starting"]) == 3,
                       timeout=3.0),
              str(len([event for event in restart.events()
                       if event.get("event") == "starting"])))
        check("restart backoff is bounded",
              wait_for(lambda: restart.status().state == "failed", timeout=3.0),
              restart.status().state)
        starts = [event for event in restart.events() if event.get("event") == "starting"]
        check("the helper is not retried beyond the budget", len(starts) == 3,
              str(len(starts)))
    finally:
        restart.stop()

    scenario("real-helper")
    # The end-to-end point of the protocol work: the supervisor, unmodified, manages the
    # real helper rather than the stub. The helper is started with --check-free flags
    # that keep it off the microphone, the pad and the speech service; what is under test
    # is that it says starting/ready/heartbeat in the format the supervisor parses.
    helper = ROOT / "helper" / "gamepadspeak_engine.py"
    if not helper.is_file():
        check("the real engine script is present", False, str(helper))
    else:
        real = Supervisor({}, python=sys.executable, script=helper,
                          argv=["--events", "--silent", "--wow-dir", str(tmp / "wow"),
                                "--raw-button", "6", "--heartbeat-interval", "0.2",
                                "--config", str(tmp / "absent-config.json")],
                          heartbeat_timeout=0.2, max_misses=2, backoff=())
        # The desktop client libraries are not installed here, so the helper is run with
        # a stub path in front: the protocol code is real, the pad and the microphone
        # are not. When the import fails the status is failed with the reason, and that
        # is what this checks rather than pretending otherwise.
        started = real.start()
        try:
            events_seen = [event.get("event") for event in real.events()]
            if "ready" in events_seen:
                check("the real engine reports ready", True)
                check("the real engine heartbeats",
                      wait_for(lambda: any(event.get("event") == "heartbeat"
                                           for event in real.events()), timeout=2.0))
                check("the real engine is green", real.status().health() == "green",
                      real.status().health())
                stopped = real.stop()
                check("the real engine stops on a shutdown command",
                      stopped.state == "stopped", stopped.state)
            else:
                # No pygame/sounddevice here: the honest result is a failed start with a
                # message, never a green pill.
                message = real.status().last_error or ""
                check("an engine that cannot import its client libraries is reported, "
                      "not claimed healthy", real.status().health() == "red", message[:80])
                check("the failure names what is missing", "pygame" in message.lower()
                      or "portaudio" in message.lower(), message[:120])
                check("the failure is a sentence a person can act on",
                      message.rstrip().endswith("."), message[-40:])
                print("  (real result on this machine: " + message[:160] + ")")
        finally:
            real.stop()

    scenario("lock")
    paths.lock_path().parent.mkdir(parents=True, exist_ok=True)
    paths.lock_path().write_text(str(os.getpid()))
    locked = make_supervisor({"heartbeat_interval": 0.05})
    try:
        raised = False
        try:
            locked.start()
        except AlreadyRunning:
            raised = True
        except SupervisorError:
            raised = True
        check("a non-helper lock is not adopted", raised)
    finally:
        try:
            paths.lock_path().unlink()
        except OSError:
            pass
finally:
    if old_state is None:
        os.environ.pop(paths.STATE_DIR_ENV, None)
    else:
        os.environ[paths.STATE_DIR_ENV] = old_state
    shutil.rmtree(tmp, ignore_errors=True)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
