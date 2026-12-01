# gamepadspeak/core: the frozen interface contract

This file is the authority for the core package. It was written by the coordinator before
implementation so that the parallel cards (CLI, web UI, silence guard, packaging) can be
written against a stable shape while the core is being built. Implement it exactly.

Every rule here traces to `docs/ui-spec.md`. Where this file and the spec disagree, the
spec wins and this file is wrong.

## Package layout

```
gamepadspeak/
  __init__.py          # empty package marker
  core/
    __init__.py        # re-exports the public names listed below
    paths.py           # XDG locations; the ONLY place that computes paths
    results.py         # Leg + Report: the structured result type every leg returns
    config.py          # schema, validation, atomic write, legacy migration
    gamefolder.py      # game folder detection
    readiness.py       # the legs, assembled
    supervisor.py      # engine lifecycle, JSONL, heartbeat, lock, cancellation
    controller.py      # gesture capture (no translation)
    audio.py           # device enumeration, level, silence verdict
    speech.py          # endpoint verification through the real transcription route
  check.py             # `gamepadspeak check` implementation (this card)
  cli.py               # entry point, argparse subcommands (this card)
```

Standard library only. Python 3.10 to 3.13. No third party import anywhere in
`gamepadspeak/`, including `numpy`: the helper owns numpy, the core does not.

## paths.py

All paths come from here so a test can redirect everything with two environment
variables. Never compute a path anywhere else.

```python
LEGACY_PROBE_DIRS   # repo-relative dirs that may hold config/trigger.json, config/wow-dir.txt
CONFIG_DIR_ENV = "GAMEPADSPEAK_CONFIG_DIR"
STATE_DIR_ENV  = "GAMEPADSPEAK_STATE_DIR"

def config_dir() -> Path      # $GAMEPADSPEAK_CONFIG_DIR else $XDG_CONFIG_HOME/gamepadspeak else ~/.config/gamepadspeak
def state_dir() -> Path       # $GAMEPADSPEAK_STATE_DIR  else $XDG_STATE_HOME/gamepadspeak  else ~/.local/state/gamepadspeak
def config_path() -> Path     # config_dir()/config.json
def state_path() -> Path      # state_dir()/state.json
def log_dir() -> Path         # state_dir()/logs
def lock_path() -> Path       # state_dir()/helper.lock
def repo_root() -> Path       # the checkout this package lives in: parents[2] of this file
def helper_script() -> Path   # <repo_root>/helper/gamepadspeak_engine.py
def helper_python() -> Path   # <repo_root>/helper/.venv/bin/python (fallback: sys.executable)
def legacy_candidates() -> list[Path]  # every place a pre-move config may live, in priority order
```

`XDG_STATE_HOME` default is `~/.local/state`. Note the spec's prose says `~/.state`;
the state directory is a cache-like location and the XDG base directory spec is the
rule followed here. Document that choice in the module docstring.

## results.py

```python
PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"

@dataclass(frozen=True)
class Leg:
    id: str                 # stable: "session", "dependencies", "game_folder",
                            #         "pad", "microphone", "speech", "injection", "round_trip"
    title: str              # "Speech"
    status: str             # PASS | FAIL | UNKNOWN
    message: str            # ONE human sentence, actionable. Never a log line.
    detail: dict = field(default_factory=dict)   # structured, JSON-safe
    fix: str | None = None  # the exact package/command/checkbox to act on, or None

    def to_dict(self) -> dict

@dataclass(frozen=True)
class Report:
    legs: list[Leg]
    checked_at: str         # ISO 8601 UTC
    overall: str            # "fail" if any fail, else "unknown" if any unknown, else "pass"

    def to_dict(self) -> dict          # {"schema":1,"checked_at":...,"overall":...,"legs":[...]}
    def leg(self, id: str) -> Leg | None
```

Rules the tests enforce:
- `status` is never anything but the three constants.
- `message` is non-empty and contains no newline.
- `detail` JSON-serialises without a custom encoder.
- A leg never raises: a check that blows up becomes `UNKNOWN` with the exception text in
  `detail["error"]` and a sentence saying the check could not run. That behaviour lives
  in one helper, `readiness.guard(leg_id, title, fn)`, so no leg hand-rolls it.

## config.py

Schema is the one in the spec, under a top level `{"schema": 1, ...}`.

```python
SCHEMA = 1
DEFAULT_CONFIG: dict     # a complete, valid config with empty/None values

class ConfigError(Exception): ...

def load(path=None) -> dict          # returns a complete config; missing keys filled from
                                     # DEFAULT_CONFIG; raises ConfigError on a bad schema
def validate(raw: dict) -> dict      # returns a normalised copy or raises ConfigError
def save(cfg: dict, path=None) -> Path   # validate, then atomic write, returns the path
def atomic_write_json(path: Path, data: dict) -> None
                                     # temp file in the SAME directory, fsync, os.replace,
                                     # mode 0600 on the temp file before the rename
def migrate(legacy: Sequence[Path] | None = None, path=None) -> MigrationResult
                                     # see below
@dataclass(frozen=True)
class MigrationResult:
    migrated: bool
    source: str | None       # the file it read, as a string
    dropped: list[str]       # legacy keys that had no home, with a reason each
    wrote: str | None        # where it wrote
```

Migration rules, all testable:
- Never overwrite an existing `config.json`. If it exists, `migrated=False`, nothing written.
- Legacy sources, in order: `local/config.json`, then `local/trigger.json` (which today
  holds `raw_button`, `modifiers`, `token_file`, `stage_dir`), then `local/wow-dir.txt`
  (one line, the game directory). Merge all that exist; prefer the first for a
  conflicting key and list every conflicting source in `dropped`.
- `local/trigger.json` maps: `token_file` to `speech.token_file`, `stage_dir` to
  `speech.stage_dir`, `modifiers` to `modifier.sdl_axis`, `raw_button` to
  `trigger.raw_button`. `_comment` is dropped with a reason.
- `wow-dir.txt` maps to `game_dir`, stripped of surrounding whitespace, only if the
  directory exists.
- The result is validated and written atomically. A legacy file that is corrupt JSON is
  skipped, recorded in `dropped`, and does not prevent migration from the others.
- Migration is idempotent: a second call with `config.json` present writes nothing.

The one caller is `webui.state.migrate_legacy`, run once at UI startup before the session
loads its config (`python3 -m webui`). That placement is deliberate: the UI is the only
writer of `config.json`, and `gamepadspeak check` must stay read-only. The result is
carried into the diagnostics export as a `migration` object, so a support report says
which legacy files were read and what could not be placed.

`trigger.raw_button` is an integer or null. This is the per-pad correction the helper
already supports; the UI writes it, the helper reads it.

## gamefolder.py

```python
@dataclass(frozen=True)
class Detection:
    path: str | None        # the flavour dir that has Interface/AddOns
    checked: list[str]      # every path tried, so the failure message can name them
    reason: str             # human sentence

def looks_like_game_dir(p: Path | str) -> bool   # True when p/Interface/AddOns is a dir
def detect(configured: str | None = None, env: Mapping[str,str] | None = None,
           home: Path | None = None, extra_roots: Sequence[str] | None = None) -> Detection
```

Order: `$WOW_DIR`, the configured value, then the known Wine/Lutris/Steam layouts under
`home`, then a bounded `find` under `home` (depth 7, names `_forever_`, `_classic_beta_`,
`_retail_`, must contain `Interface`). `detect` never raises and never writes.

## readiness.py

```python
LEG_IDS = ("session","dependencies","game_folder","pad","microphone","speech",
           "injection","round_trip")

def guard(leg_id: str, title: str, fn: Callable[[], Leg]) -> Leg
def check_session(env=None) -> Leg
def check_dependencies(which=shutil.which, ctypes_loader=None) -> Leg
def check_game_folder(cfg: dict) -> Leg
def check_pad(cfg: dict, prober=None) -> Leg
def check_microphone(cfg: dict, enumerator=None, meter=None) -> Leg
def check_speech(cfg: dict, verifier=None) -> Leg
def check_injection(cfg: dict, xdotool=None) -> Leg
def check_round_trip(cfg: dict) -> Leg
def run(cfg: dict | None = None, only: Sequence[str] | None = None,
        skip: Sequence[str] = ()) -> Report
```

Every check takes its probes as optional callables so a test can inject a deterministic
answer without a desktop, a pad, a mic or a network. Each returns a `Leg`; none raises.

What each leg must say, copied from the spec's table:
- session: X11 is the actual session, not just `XDG_SESSION_TYPE`. Fail with "Log into an
  X11 session; XTest typing does not work on Wayland". Wayland or unknown means FAIL, not
  UNKNOWN, because nothing downstream can work.
- dependencies: `xdotool` on PATH and `libportaudio.so.2` loadable. Name the exact
  package to install in `fix` (`apt install xdotool libportaudio2`). Never install.
- game_folder: `Interface/AddOns` exists at the configured or detected path. Failure
  lists the paths searched in `detail["checked"]`.
- pad: a controller opens and its GUID is recorded. "No controller seen; press a button
  to wake it" when none. The probe is `controller.list_pads`.
- microphone: the selected device opens and RMS stays above `audio.min_rms` for 2 s.
  When the device is a monitor source say "This is a monitor source, not a microphone".
  That verdict is decided by `audio.silence_verdict` / the device name, never by a human
  reading a log.
- speech: delegated to `speech.verify`. Failure carries the raw error body and says
  which of reachable / warming / verified failed.
- injection: `xdotool` sees the game window, and whether it is focused now. "The game is
  not focused, so nothing will be typed" when it is not.
- round_trip: always UNKNOWN with "This one cannot be automated: confirm the in-game
  indicator, then a canned phrase arrives." Never a fake pass.

## supervisor.py

Spawns the helper directly, never through `local/run-forever.sh`. The child protocol is
defined by `contracts/worker_stub.py` and is the only IPC the supervisor knows.

Events out of the helper, one JSON object per line on stdout:
`starting`, `ready`, `recording`, `transcribing`, `inserting`, `sent`, `error`,
`heartbeat`. Each carries `v`, `event`, `request_id`, `config_revision`, `ts`. Human log
lines may also appear on stdout and MUST be tolerated: the reader ignores any line that
does not parse as a JSON object with a known `event`. No state is ever parsed from a
human line.

Commands in, one JSON object per line on the helper's stdin:
`{"v":1,"cmd":"shutdown"}`, `{"v":1,"cmd":"cancel","request_id":N}`,
`{"v":1,"cmd":"capture_start","window_ms":500}`, `{"v":1,"cmd":"cancel_capture"}`.

```python
class SupervisorError(Exception): ...
class AlreadyRunning(SupervisorError): ...

@dataclass
class Status:
    state: str              # "stopped"|"starting"|"running"|"stalled"|"failed"
    helper_pid: int | None
    last_event: dict | None
    last_error: str | None  # the actionable message from the last `error` event
    last_heartbeat: float | None   # monotonic
    config_revision: int | None
    attached: bool          # True when this instance attached to another's helper
    def to_dict(self) -> dict

class Supervisor:
    def __init__(self, config: dict, *, python: str | Path | None = None,
                 script: str | Path | None = None, argv: Sequence[str] | None = None,
                 heartbeat_timeout: float = 3.0, max_misses: int = 2,
                 backoff=(0.5, 1.0, 2.0, 4.0, 8.0),
                 env: Mapping[str,str] | None = None, on_event: Callable[[dict],None] | None = None)
    def start(self) -> Status
    def stop(self, timeout: float = 5.0) -> Status
    def cancel(self, request_id: int | None = None) -> bool
    def status(self) -> Status
    def events(self, since: int = 0) -> list[dict]
    def is_alive(self) -> bool
```

Hard rules the tests enforce:
- Heartbeat, not PID. `is_alive()` is False once `max_misses` heartbeats have been
  missed even if the child process is still running. A test kills the heartbeat without
  killing the process and asserts the stall.
- One instance lock: `paths.lock_path()` held with `O_CREAT|O_EXCL` plus the pid. A second
  `Supervisor.start()` from the same or another process raises `AlreadyRunning` or
  attaches (`attached=True`) when the lock's pid is alive and is a helper. Never spawn twice.
- Cancellation: `cancel()` writes a `cancel` command and immediately invalidates any
  later event for that `request_id` (or for every request in flight when `None`). A late
  `transcribing` or `sent` for an invalidated id is dropped and never surfaces in
  `events()`. That is the spec's "invalidated, never queued".
- A config error event (`event == "error"` with `detail.fatal == true`) stops restarts and
  sets state `failed`. Bounded backoff otherwise, and never an unbounded loop.
- Every state transition is derived from a structured event, never from a log line.

## controller.py

```python
@dataclass(frozen=True)
class PadInfo:
    index: int; name: str; guid: str; is_controller: bool

def list_pads(sdl_init=None) -> list[PadInfo]     # [] when SDL cannot start, never raises

@dataclass(frozen=True)
class Capture:
    ok: bool; sdl_button: str | None; sdl_axis: str | None
    pad_guid: str | None; captured_at: str | None
    window_ms: int; presses: list[dict]; reason: str | None
    def to_config(self) -> dict      # ready to merge into config["trigger"/"modifier"]

class GestureCapture:
    def __init__(self, window_ms: int = 500, debounce_ms: int = 120, clock=time.monotonic)
    def feed(self, event: dict) -> Capture | None
    def result(self) -> Capture
```

`feed` takes already-normalised events
(`{"kind":"button","name":"START","value":1,"order":0,"guid":"..."}`,
`{"kind":"axis","name":"TRIGGER_RIGHT","value":32767,"guid":"..."}`). It is pure and
deterministic, so the whole state machine is testable with no pad:
- either press order accepted, the result names the main button and the modifier axis;
- no key-repeat retrigger (a second `value:1` for the same button inside the window is
  ignored), no double-fire when one physical button arrives under two names;
- a modifier that arrives after the main button, later than `window_ms`, does not produce
  a trigger;
- the result holds semantic SDL names and the pad GUID, never an index.

The names it emits are the SDL semantic names (`START`, `TRIGGER_RIGHT`), because the
spec forbids a PAD-name to SDL-index translator. This module imports nothing from the
helper.

## audio.py

```python
@dataclass(frozen=True)
class Device:
    name: str; index: int; hostapi: str; channels: int; default_samplerate: float
    is_default: bool; looks_like_monitor: bool
    def to_dict(self) -> dict

def enumerate_inputs(sd_module=None) -> list[Device]   # [] when PortAudio is absent
def stable_name(devices: Sequence[Device], configured: str | None) -> str | None
     # returns the configured name if it is still present, else None. NEVER falls back.
def level(duration: float = 2.0, device: str | int | None = None,
          sd_module=None) -> LevelReading        # {"rms":..,"peak":..,"seconds":..,"error":..}
def compute_rms(samples: Sequence[float]) -> float
def silence_verdict(rms: float, seconds: float, min_rms: float = 0.008,
                    min_seconds: float = 0.25) -> SilenceVerdict
@dataclass(frozen=True)
class SilenceVerdict:
    silent: bool; reason: str        # "silence" | "too_short" | "ok"
    message: str                    # "That looked like silence"
```

`silence_verdict` is the single decision point the silence-guard card builds on. A
monitor source is detected by name (`.monitor`, "Monitor of", "Stereo Mix") and flagged,
because the fix is a different device, not a louder one.

## speech.py

Verification goes through the REAL route: generate a spoken clip, post it to the
configured transcription endpoint exactly as the helper does, and require a transcript
that matches the phrase. A mock is not acceptable and no test may substitute one for the
route itself; tests may substitute the endpoint with a local HTTP server that speaks the
same protocol.

```python
@dataclass(frozen=True)
class SpeechResult:
    stage: str        # "reachable" | "warming" | "verified" | "unreachable" | "failed"
    ok: bool
    message: str
    detail: dict      # {"stage":..,"http_status":..,"error_body":..,"transcript":..,
                      #  "expected":..,"endpoint":..,"token_present":bool}

def endpoint(cfg: dict) -> str
def health(cfg: dict, timeout: float = 10.0) -> SpeechResult       # reachable stage
def warm(cfg: dict, timeout: float = 60.0) -> SpeechResult         # warming stage
def transcribe_clip(wav_path: str | Path, cfg: dict, timeout: float = 120.0) -> SpeechResult
def verify(cfg: dict, *, clip_factory=None, timeout: float = 120.0) -> SpeechResult
```

- Token is read from `speech.token_file` and sent as `X-Auth-Token`. It is never logged
  and never placed in `detail`. `detail["token_present"]` is a bool.
- The clip is staged into `speech.stage_dir` (the path the *service* sees) while written
  where this process can write. Reuse the helper's convention: `stage_dir` is what is
  posted, and the file is written there directly when the two are the same machine.
- `verify` fails loudly at the first failing stage and fills `detail["error_body"]` with
  the raw body, truncated to 500 characters.
- Matching is tolerant of case, punctuation and the leading space Whisper emits: compare
  on lowercased alphanumeric words, and require at least 60 percent of the expected words
  in order. A service that returns "Thank you for watching." for a spoken sentence is
  `failed`, not `verified`.

## check.py and cli.py

```python
def run_check(cfg=None, only=(), skip=()) -> dict     # the Report's to_dict()
def main(argv: Sequence[str] | None = None) -> int    # argparse, subcommands: check
```

`gamepadspeak check` prints the JSON Report to stdout with `--json` (default) and a
human table with `--no-json`. Exit code is 0 when every leg is `pass`, 1 when any leg is
`fail`, 2 when any leg is `unknown` and none failed. It must work with no `DISPLAY`, no
game and no pad. No subcommand ever mutates state except `config`, which is not part of
this card.
