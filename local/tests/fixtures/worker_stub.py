#!/usr/bin/env python3
"""A stand-in for the engine's JSONL worker protocol.

The real engine, `helper/gamepadspeak_engine.py`, speaks this protocol itself. This stub
is the other half of the contract: it is scripted, so the supervisor's tests can make it
answer in a fixed order, go quiet on demand, or die mid-session, none of which the real
engine can be asked to do. The two must not drift, and `test_helper_protocol.py` runs the
real engine against the same envelope rules. When the engine grows the protocol, it must
match this file; nothing else in the core may be changed to accommodate it.

Wire format, one JSON object per line, both directions.

Out of the worker (stdout):
    {"v":1,"event":"starting",...}
    {"v":1,"event":"ready",...}
    {"v":1,"event":"heartbeat","ts":<float>}
    {"v":1,"event":"recording"|"transcribing"|"inserting"|"sent",...}
    {"v":1,"event":"error","message":"...","detail":{"fatal":true|false}}
    {"v":1,"event":"pad_captured","capture":{...}}
Every event carries `v`, `event`, `request_id`, `config_revision`, `ts`.

Into the worker (stdin):
    {"v":1,"cmd":"shutdown"}
    {"v":1,"cmd":"cancel","request_id":N}
    {"v":1,"cmd":"capture_start","window_ms":500}
    {"v":1,"cmd":"cancel_capture"}

The stub also writes human log lines on stdout (prefixed "log:") to prove the supervisor
tolerates them. Options are JSON on argv[1] so a test can make it misbehave on purpose:

    {"heartbeat_interval":0.2,     # 0 disables heartbeats (a stalled worker)
     "requests":2,                 # how many fake trigger requests to run
     "late_ms":2000,               # delay a `sent` so a cancel can invalidate it
     "fatal":false,                # emit a fatal config error and exit
     "exit_after":null,            # exit N seconds after ready
     "text":"inc two mobs",        # the transcript a `sent` event carries
     "noise":true}                 # interleave human log lines with events
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

V = 1


class Worker:
    def __init__(self, opts: dict):
        self.opts = opts
        self.rev = int(opts.get("config_revision", 1))
        self.rid = 100
        self.stopping = threading.Event()
        self.cancelled: set[int] = set()
        self.lock = threading.Lock()
        self.started = time.time()

    # -- output -----------------------------------------------------------
    def emit(self, event: str, **fields) -> None:
        msg = {"v": V, "event": event, "request_id": fields.pop("request_id", None),
               "config_revision": self.rev, "ts": round(time.time(), 6)}
        msg.update(fields)
        print(json.dumps(msg, separators=(",", ":")), flush=True)

    def log(self, text: str) -> None:
        if self.opts.get("noise", True):
            # Deliberately shaped like the helper's own log. The supervisor must ignore it.
            print(f"log: [{time.strftime('%H:%M:%S')}] {text}", flush=True)

    # -- input ------------------------------------------------------------
    def reader(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except ValueError:
                continue
            name = cmd.get("cmd")
            if name == "shutdown":
                self.stopping.set()
                return
            if name == "cancel":
                target = cmd.get("request_id")
                with self.lock:
                    if target is None:
                        self.cancelled.update(range(101, self.rid + 1))
                    else:
                        self.cancelled.add(int(target))
                self.emit("cancelled", request_id=target)
            if name == "capture_start":
                window = int(cmd.get("window_ms", 500))
                self.emit("pad_captured", capture={
                    "sdl_button": "START", "sdl_axis": "TRIGGER_RIGHT",
                    "pad_guid": "030000005e0400008e02000000007801",
                    "window_ms": window})

    def is_cancelled(self, rid: int) -> bool:
        with self.lock:
            return rid in self.cancelled

    # -- behaviour --------------------------------------------------------
    def heartbeat(self) -> None:
        interval = float(self.opts.get("heartbeat_interval", 0.2))
        if interval <= 0:
            return
        while not self.stopping.wait(interval):
            self.emit("heartbeat")

    def request(self) -> None:
        self.rid = int(self.opts.get("first_request_id", 101))
        for _ in range(int(self.opts.get("requests", 1))):
            if self.stopping.is_set():
                return
            rid = self.rid
            self.rid += 1
            self.emit("recording", request_id=rid)
            self.emit("transcribing", request_id=rid)
            time.sleep(float(self.opts.get("late_ms", 2000)) / 1000.0)
            if self.stopping.is_set() or self.is_cancelled(rid):
                continue
            self.emit("inserting", request_id=rid)
            self.emit("sent", request_id=rid,
                      text=self.opts.get("text", "inc two mobs"))

    def run(self) -> int:
        self.emit("starting")
        self.log("Settings: trigger=START")
        if self.opts.get("fatal"):
            self.emit("error", message="Config revision 1 has an invalid game_dir",
                      detail={"fatal": True})
            return 3
        self.emit("ready", pid=os.getpid())
        threading.Thread(target=self.reader, daemon=True).start()
        threading.Thread(target=self.heartbeat, daemon=True).start()
        deadline = self.opts.get("exit_after")
        if deadline is not None:
            self.stopping.wait(float(deadline))
            return 0
        threading.Thread(target=self.request, daemon=True).start()
        while not self.stopping.wait(0.05):
            pass
        self.log("Bye")
        return 0


if __name__ == "__main__":
    options = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    sys.exit(Worker(options).run())
