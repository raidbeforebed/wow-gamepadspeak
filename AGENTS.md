# AGENTS.md

Instructions for an AI agent setting this up for a person. Read this before touching
anything; most of it is a list of faults that cost a real user an evening each.

## What this is

A desktop app that turns a held controller gesture into speech-to-text in World of Warcraft's
chat, on Linux. Press the trigger, speak, press again: the phrase is transcribed by a Whisper
service and typed into the game's chat box, which then closes itself.

It is one Python application (`gamepadspeak/`) plus an engine process (`helper/`) that the app
starts and supervises. There is no in-game component and nothing is installed into the game
folder.

## Hard requirements, and why each one is hard

| Requirement | Why it cannot be worked around |
| --- | --- |
| Linux with an **X11** session | Typing into the game uses `xdotool`, which is X11. On Wayland nothing can type for you; the app refuses and says so. Do not try `ydotool` or uinput as a workaround, they need a daemon and root |
| `xdotool` installed | Same reason. `sudo apt install xdotool` |
| PortAudio (`libportaudio2`) | `sounddevice` loads it at runtime. Its Linux wheels do not bundle it |
| Python 3.10 to 3.13 for the checkout path | The bundled interpreter in the AppImage already satisfies this |
| A Whisper HTTP service, **and the token it issues** | Transcription is a request to that service. Without a token every request is refused with 401 and the app can do nothing useful |
| A staging directory **inside the service's allow-root** | The service reads the clip by path. A path outside its roots is refused exactly like a bad token |

## Install

Preferred, one file:

```bash
# from the repository's Releases page
chmod +x GamepadSpeak-x86_64.AppImage
./GamepadSpeak-x86_64.AppImage
```

If it complains about FUSE: `sudo apt install libfuse2t64` on Ubuntu 24.04+ or `libfuse2` on
22.04, or run `--appimage-extract-and-run` with no admin rights.

From a checkout:

```bash
git clone <repo> && cd wow-gamepadspeak/gps
./local/install-forever.sh      # builds the venv, finds the game, reports what is missing
python3 -m gamepadspeak ui      # or local/run-forever.sh for the engine alone
```

## Verify before configuring anything

```bash
python3 -m gamepadspeak check --json
```

Eight legs, each `pass`, `fail` or `unknown`. **Read the difference:**

- `fail` is broken and actionable. Fix it.
- `unknown` means this cannot be judged right now: a quiet room, no phrase delivered yet, a
  game that is not in front while the person reads the page. It is not a fault.
- `pass` means verified at that moment.

Do not "fix" an `unknown` by loosening the check. The microphone leg is strict on purpose: a
silent two seconds cannot be told apart from a muted microphone.

## Configure

1. **Controller**: the Pad screen, "Capture trigger", then hold the trigger and press the
   other button within five seconds. It writes `~/.config/gamepadspeak/config.json`.
2. **Speech**: the Speech screen takes the service address, the file holding the token, the
   staging directory the service can read, and the language. Save, then restart the engine.
3. **Start the engine** with the Start button in the app, not by running the helper yourself.

## Where state lives

```
~/.config/gamepadspeak/config.json      settings; the UI is the only writer
~/.local/state/gamepadspeak/state.json  what the engine last did (last delivery, trigger)
~/.local/state/gamepadspeak/logs/       app.log, engine.log, window.log
```

`gamepadspeak logs -f` follows them. When `~/Agent_Fast` exists the logs are mirrored to
`~/Agent_Fast/gamepadspeak-logs/` as they are written.

## Invariants. Breaking one of these is how this project lost days

- **Never translate the game's button names into controller indices.** There is no table. SDL
  names and the game's names disagree on clone pads, and a wrong mapping is indistinguishable
  from a crash. Capture the gesture from the pad and store what SDL reports.
- **The engine is the only authority on whether the trigger fired.** The UI reads; it does not
  decide.
- **Never type into a window that is not the game.** The engine checks focus at the moment it
  types.
- **Do not call PortAudio from the UI process.** It segfaults on some ALSA setups; the probe
  runs in a child process so a crash costs a red leg, not the session.
- **Spell keys the way X does.** `xdotool` works in keysyms: `Return`, not `ENTER`. It exits 0
  while ignoring an unknown name, so the exit code will not tell you.
- **The chat box closes with Escape.** The typed `/click` route can be accepted and leave the
  box focused, after which every later keystroke goes into chat.
- **WebKit renders in software** (`WEBKIT_DISABLE_COMPOSITING_MODE` and
  `WEBKIT_DISABLE_DMABUF_RENDERER`). Without them some X11 drivers freeze the whole session.
- **Closing the window ends the app unless a tray icon exists.** A process with no window and
  no icon is not a feature.

## Failure signatures already diagnosed, so you do not have to

| Symptom | Actual cause |
| --- | --- |
| Text appears as keypresses in the world ("There is nothing to attack") | The open-chat key was rejected: `ENTER` is not a keysym. It must be `Return` |
| Every transcription refused, engine posts 401 | No token file configured, or the path is unreadable |
| Speech leg says the model did not load | The GPU is busy with the game; the service's own message says so |
| "Running, but no trigger is set" | A capture was never applied; see the Pad screen |
| A gesture is reported as not captured one second in | The capture window expired mid-gesture. It is five seconds; move faster or capture with the other hand first |
| The whole session freezes when the app opens | WebKit compositing; check those two environment variables are set |
| Engine cannot import numpy inside the AppImage | The child did not inherit the bundle's `site-packages` |

## Do not

- Add a general keybind editor. Capture a gesture and store it.
- Bundle a browser engine or move to Electron/Tauri. The window uses the system's WebKit when
  it is there and a browser otherwise.
- Install system packages on the user's behalf. Print the exact command instead.
- Rewrite the engine to "clean it up". It was written to a JSONL contract in
  `gamepadspeak/core/protocol.py`; the contract is the thing to keep, and every guard in that
  file exists because something broke.

## Tests

```bash
gps/local/tests/run.sh          # all suites, no desktop required
env -u PYTHONPATH gps/local/tests/run.sh   # if numpy imports look broken, a leaked PYTHONPATH is why
```

The suites cover the transcription client against a live service, the engine's dispatch,
combination matching, the keystroke sequence, the HTTP API, packaging layout and the logging
guarantees.
