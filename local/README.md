# Local changes: GamepadSpeak on the Hermes PC

This checkout is `kubeden/gps` (GamepadSpeak) plus the local branch `local/gpu-stt`, which
replaced the upstream helper with an engine and deleted the in-game addon. Revision 2 of
`docs/ui-spec.md` is the authority for both decisions.

Everything in this folder is ours.

## What the local branch changes

| File | Change |
| --- | --- |
| `helper/gamepadspeak_engine.py` | new: this project's own engine, written to `gamepadspeak/core/protocol.py`. The upstream helper it replaces is deleted |
| `helper/desktop_x11.py` | new: the only module that knows the desktop. Typing and focus, nothing else |
| `helper/gpu_stt.py` | HTTP client for `whisper_server.py` (`/transcribe`, `/load`), WAV staging, chat-length clipping |
| `local/install-forever.sh` | installer for this machine (no sudo, additive, re-runnable). It writes nothing into the game folder |
| `local/tests/` | the tests that were run before shipping |

There is no `addon/` directory and no `helper/gamepadspeak_helper.py` any more. The addon
was upstream code, the repository could not be published with it, and the owner dropped it
rather than reimplementing it. The helper was upstream code too, so it was reimplemented
from its behaviour rather than edited.

## Why not the in-process model

Upstream loads `faster-whisper` in the helper. On this machine that would mean:

* a second copy of a Whisper model on disk and in RAM;
* CPU load while the game is rendering;
* `base.en` accuracy, when the machine already runs `large-v3-turbo` on the GTX 1070 Ti
  for Hermes voice notes and keeps it loaded via SENTINEL.

Measured on the deployed path, 2026-11-22: 4.11 s of speech round-tripped in **0.72 s**
through the service, transcript matching the spoken phrase on 5/5 keywords. A cold model
load costs 4.6 s, so the engine calls `POST /load` in a background thread at startup rather
than paying it on the first press.

The service is path-based (it reads a file that exists on the PC, under a directory the
service was started with `--allow-root`), so each clip is written into the staging
directory named in `local/trigger.json` and deleted immediately after the request.

## The chat box

The engine opens the chat with Enter, types the transcript with `xdotool`, sends with
Enter and closes with Escape. The typed `/click` that upstream used to close it was
abandoned: this client accepts the command, truncates it, and leaves the box focused, so
every later keystroke of the session went into chat. Escape is the keyboard twin of the
controller's B press.

That sequence is the only thing that needs a desktop. `helper/desktop_x11.py` holds it, and
its docstring says what a port to another platform must replace.

## Combination triggers (modifier + button)

A trigger can require a held modifier, which is how you take a button Controller Forever
already uses without giving its action up: holding LT makes a tap of A mean something
different in the game, and the engine only records when LT is actually down.

The modifier and the trigger are configured in the UI, or on the engine's own command line
with SDL's names, which are the only names that exist now that nothing in game reads them:

```
--modifiers TRIGGERRIGHT                one modifier
--raw-button 6                         a raw joystick index for a pad whose SDL
                                      mapping disagrees with its hardware
```

Aliases are still accepted (`LT`, `RB`, `LT+RB`); they are folded to SDL names before
anything compares them. A PAD name (`PADLTRIGGER`) is refused with a sentence rather than
translated, because there is no in-game vocabulary left to translate from.

How it behaves:

* Every configured modifier must be down when the trigger is pressed, otherwise the press
  is ignored and logged.
* A modifier used on its own is untouched. The engine only reads the controller stream, it
  never consumes or injects input for a modifier, so LT's own game action keeps working.
* The debounce only applies to accepted presses, so a correct combination immediately
  after a bare press still fires.
* Held state is cleared when a controller disconnects, so a stuck modifier cannot follow a
  reconnection. This is the axis-modifier latch: an axis that reported "held" when the pad
  vanished used to stay held forever, and every later press was swallowed.

**What this cannot do: a free-standing two-button chord** (X+Y, no modifier). SDL's
controller API reports a single button with no modifier state, so nothing here can tell a
chord from a stray press. What you get instead is a press plus a window: holding either
button of the chord makes the other one valid. Use a modifier for anything you care about.

Controller Forever's own menu opens on LT+Select and binds everything else in layers under
LT and RT, so LT and RT are the natural modifiers here; pick a trigger inside a layer CF
leaves free.

## Running

Run the installer **on the PC**, from a terminal in the desktop session. It must not be
run from the Hermes container even though the checkout is reachable there: the container
cannot see the PC's interpreters, so its venv health check misreads a perfectly good venv.

```
./local/install-forever.sh            # install
./local/install-forever.sh --check-only
local/run-forever.sh                  # run the engine
local/run-forever.sh --check
```

There is nothing to enable in game. The engine types into the chat box itself.

## Known limits

* Typing needs X11/XWayland; the PC's KDE session is X11. A Wayland port is a module swap
  in `helper/desktop_x11.py`, not a setting.
* `xdotool` and `libportaudio2` are system packages the installer cannot install (no
  sudo). It prints the single `apt` line if either is missing and refuses to claim
  success until they are there.
* Do not bind the trigger to a button that already has a game action, and do not put the
  game in Steam Input "Keyboard/Mouse" mode: on this client that causes double input and
  gamepad-UI taint. See the `wow-forever` skill.
