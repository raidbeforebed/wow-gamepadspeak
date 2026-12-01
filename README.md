# wow-gamepadspeak

Controller-triggered speech to chat for **WoW Forever** on Linux. Hold a modifier and
press one button, talk, press again: the text is transcribed locally, typed into chat,
and the chat box closes itself.

Started from [kubeden/gps](https://github.com/kubeden/gps) (GamepadSpeak). The in-game
component is gone and the engine is this project's own code, written to the JSONL contract
in `gamepadspeak/core/protocol.py`; no upstream source text remains. The changes below exist
because each one fixed a specific fault that took a live client to find.

## Install

One file, from [Releases](../../releases):

```bash
chmod +x GamepadSpeak-x86_64.AppImage
./GamepadSpeak-x86_64.AppImage
```

Double-clicking works too. It opens a window; the first screen checks this machine and tells
you what is missing. Nothing to configure in game, no addon to copy.

If it complains about FUSE, install `libfuse2t64` (Ubuntu 24.04+) or `libfuse2` (22.04), or
run it with `--appimage-extract-and-run` and no admin rights at all.

### If you are an AI agent

Read [`AGENTS.md`](AGENTS.md) first. It lists the hard requirements, the order to do things
in, the invariants that must not be broken, and the failure signatures already diagnosed. The
short version: run `gamepadspeak check --json`, read `fail` as broken and `unknown` as "cannot
be judged right now", and never invent a button-name-to-index table.

### From a checkout

```
git clone <this repo> && cd wow-gamepadspeak/gps
./local/install-forever.sh
python3 -m gamepadspeak ui
```

The installer builds a venv, finds the game folder and reports what is missing rather than
installing system packages behind your back. It writes nothing into the game folder.

## What this adds over upstream

| Change | Why |
| --- | --- |
| Transcribes with a warm GPU Whisper service rather than loading its own model | No second copy of a model, no CPU load while the game renders, `large-v3-turbo` instead of `base.en`. Measured: 4.1 s of speech in 0.72 s |
| Combination triggers: a held modifier plus the trigger button | Gamepad menus bind everything into layers, so free buttons are scarce. A press that fails the gate logs what it actually held, so "wrong button" and "modifier not held" stop looking identical |
| Per-pad raw button override | SDL and the game can name the same physical button differently on clone pads. The raw hardware index is the only stable identity |
| `--probe` | Prints every button and axis the pad sends, named. The only way to settle a mapping question without guessing |
| One-capture binding | Only SDL names exist now that nothing in game reads them, so a gesture is captured once and that is the end of it |
| Escape closes the chat box | The typed `/click` used before can be accepted and still leave the box focused, after which every later keystroke of the session goes into chat |
| No in-game component | The addon was upstream code, and a stale copy of it loads happily, lacks newer commands, and looks exactly like a broken feature. The engine opens the chat box itself |
| Machine state in `local/trigger.json` | Pad indices, token path and staging directory belong to one machine, not to the source |

## Packaging

The scaffolding in `packaging/` also builds a `.deb` and an Arch package, without a package
manager on the build machine:

```
./packaging/build_deb.py --out dist          # a .deb, needs dpkg-deb
./packaging/arch/build_arch.sh --out dist    # an Arch package, needs zstd
```

Nothing is installed into a game folder, by the packages or by the installer.
Revision 2 of [`docs/ui-spec.md`](docs/ui-spec.md) deleted the in-game component, so there
is no file to copy. `local/tests/test_packaging.py` proves it by running every maintainer
script against a fake game folder and failing if a byte changes. Details:
[`packaging/README.md`](packaging/README.md).

## Requirements

- Linux with **X11** (keystroke injection needs it; Wayland cannot type for you)
- Python 3.10 to 3.13
- `libportaudio2` and `xdotool` from your distribution
- A Whisper HTTP service you can reach, or the in-process `faster-whisper` fallback

## First run

There is nothing to enable in game: the engine opens the chat box, types, sends and closes
it with the client's own keys. Point it at the controller button you want as the trigger,
from the UI or from the desktop:

```
local/run-forever.sh            # run it
local/run-forever.sh --check    # diagnose and exit
local/run-forever.sh --probe    # show what the pad actually sends
```

## One self-check command

```
./gamepadspeak-cli check --json        # or: python3 -m gamepadspeak.cli check --json
```

Runs every readiness leg and prints one JSON report with each leg as `pass`, `fail` or
`unknown`, a one-line human sentence, a structured `detail`, and a `fix` to act on. It
needs no display, no game and no controller, so it is safe in CI and as the first thing to
paste into a support request. Exit code 0 means everything passed, 1 means something
failed, and 2 means something could not be proven. `--no-json` prints a table instead.

The exact shape is the contract in [`docs/check-json.md`](docs/check-json.md); the wizard,
the installer and CI all read it, so it is versioned and tested.

## The local UI

```
gamepadspeak ui        # installed package: starts the page and opens the browser
python3 -m webui       # from a checkout
```

Prints one tokenized URL and serves the page on `127.0.0.1` only. The landing screen runs
the same eight checks as `check --json`, and turns red within two heartbeats of the engine
dying, with the last error shown verbatim. Pad, Audio, Speech and Logs exist to make the
checks pass; Diagnostics export produces one redacted JSON file to attach to an issue.
Details, including the HTTP surface: [`webui/README.md`](webui/README.md).

Both packages install the page and a desktop entry that runs `gamepadspeak ui`, so the tool
starts from a menu with no terminal involved.

## Configuration

`local/trigger.json` is per machine and never committed. Every key is optional.

```json
{
  "raw_button": 6,
  "modifiers": "TRIGGERRIGHT",
  "token_file": "/path/to/whisper-token.txt",
  "stage_dir": "/path/the/whisper/service/can/read"
}
```

`raw_button` exists because a clone pad reported its Start button as SDL `BACK` (index 4)
while its raw hardware index was 6. `--probe` tells you which index your pad uses.

`modifiers` is an SDL axis name. The names are SDL's and only SDL's: a PAD name from this
client's own vocabulary is refused with a sentence, never translated, because a static
mapping table is wrong on clone hardware and a wrong mapping is indistinguishable from a
crash.

The UI keeps its own settings in `~/.config/gamepadspeak/config.json` (schema 1, written
atomically, mode 0600), because a read-only install cannot hold per-machine state. The
helper keeps reading `local/trigger.json`, so nothing about an existing install changes.

`local/trigger.json` and `local/wow-dir.txt` are imported into that file **once, on the
first run of `python3 -m webui`**, which is the only writer of the UI's config. The import
never overwrites an existing `config.json`, reports every legacy key it could not place,
and refuses a `game_dir` that no longer exists rather than trusting it. `gamepadspeak
check` stays read-only and never writes the file itself.

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| No beep, nothing happens | The helper is not running, or `--check` was run instead (it exits) |
| "without the full combination held" | The modifier never arrived, or arrived on another axis: run `--probe` |
| The chat box stays open after sending | The typed close command did not land; Escape is used instead |
| A stray character at the end of a message | Recording tail noise. Transcription drops a lone trailing slash and folds unicode punctuation to ASCII |

## Tests

```
local/tests/run.sh
```

The suites need no desktop: the transcription client against a live service, the engine
driven end to end over its real JSONL stream, combination matching driven by synthetic
controller events, and the exact keystroke sequence captured from a recorded key stream.
They exist because every fault in the table above was found by a test rather than by a
player.

`run.sh` also runs the offline suites, which need no display, no pad, no microphone and
no speech service: the `gamepadspeak/core` suites (`test_core_*.py`: the config, detection,
readiness, supervisor, controller, audio and speech modules behind `gamepadspeak check`),
`test_helper_protocol.py` (the real engine's event order, request ids, cancel, shutdown and
fatal config errors), `test_silence_guard.py` (a rejected clip never reaches the speech
service), `test_webui.py` (the eight check legs, the supervisor heartbeat and cancellation,
the HTTP API's token gate, every screen's endpoint, the diagnostics export and a real
SIGKILL of the engine), and `test_packaging.py`, which builds both packages and proves no
maintainer script ever writes into a game folder.

Run it with `env -u PYTHONPATH`: a leaked `PYTHONPATH` puts another interpreter's
site-packages ahead of this one and numpy then fails to import its C extension, which looks
like a fault in this code. The engine names that directory if it happens at runtime.

## Licence and attribution

Inspired by and started from [kubeden/gps](https://github.com/kubeden/gps) (GamepadSpeak).
**No upstream source text remains in this repository**: the in-game addon and the original
helper are deleted, and the engine here was written against the JSONL contract the tests
encode. Upstream's own documentation is kept verbatim in `UPSTREAM-README.md` for attribution,
and the idea, the protocol shape and the user-facing behaviour are his.

Released under the **MIT licence**; see [LICENSE](LICENSE). Use it, fork it, ship it, sell it,
just keep the copyright notice.

That covers this repository's own code. Upstream's documentation, kept in
`UPSTREAM-README.md`, is included for attribution and is not covered by that grant.
