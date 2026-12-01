# GamepadSpeak UI: specification

Status: agreed 2026-11-23 after a Mixture-of-Agents review (four reference models, one
aggregator). Decisions below are settled; open questions are marked OPEN and must not be
guessed at in code.

## The shift the review forced

The sketch was a launcher: point at the game folder, install the addon, pick an endpoint,
press Start. The review's headline objection is accepted:

> **A stranger needs a verifier, not a launcher.** The four easy things are already easy.
> The five things that fail silently are Wayland injection, a microphone that is a monitor
> source, a Whisper service that is not actually warm, an addon that did not load, and the
> game not being focused when Enter fires. "Press Start" is the wrong centre of gravity.

So the first screen is **Run the checks**. Green means *verified right now*, not
*configured once*. The settings screens exist to make checks pass.

## Non-goals for v1

Not built, on purpose, with reasons:

| Not built | Why |
| --- | --- |
| Whisper/GPU model installation or administration | Support tar pit. v1 targets people who already run a compatible server, or a cloud endpoint |
| A PAD name to SDL index translator | Names are logical actions, not physical identities. Any static table is wrong on clone hardware, and a wrong mapping is indistinguishable from a crash |
| Wayland synthetic input (uinput, ydotool, root helpers) | A second product: daemon, udev rules, per-compositor support |
| A runtime dashboard over a fullscreen game | The addon is the in-game UI |
| Multi-profile, per-character config, message routing, macros | Unexercised surface |
| Tray-only design, auto-updater, telemetry, accounts, transcript history, plugin API, i18n, theming | Cost without a user |
| A general keybind editor | See the capture design below |
| Live addon status invented from files | SavedVariables and freshly written Lua are not IPC |

## Architecture

```
gamepadspeak/
  core/        # new: no UI imports, importable and testable headlessly
    config.py    # schema, atomic write, migration
    detect.py    # game folder discovery
    checks.py    # readiness legs
    supervisor.py# helper process lifecycle, heartbeat, restart policy
    probe.py     # controller capture (gesture capture, not translation)
    audio.py     # device enumeration, level meter, clip test
    speech.py    # endpoint verification through the real transcription route
  webui/       # new: stdlib http.server, single page, no build step
  helper/      # the engine: controller, capture, transcription, typing
```

The engine is the **sole trigger authority**. There is no second component: revision 2
deleted the in-game one, so nothing else can gate, read or project the state. Anything
below that describes an addon is superseded by revision 2 at the end of this file.

### Ownership, to be enforced in review

| Domain | Owner |
| --- | --- |
| User settings, installation, lifecycle controls | The UI |
| Trigger events, audio, endpoint calls, delivery, runtime state | The helper |
| The match between in-game binding and OS-side binding | **Nobody.** Only a human round trip verifies it |

That third row belongs in the README verbatim. It is a physical fact, not a gap.

## Configuration

Per-machine settings move **out of the install tree**, because a read-only install (`.deb`,
AppImage) cannot hold them:

```
~/.config/gamepadspeak/config.json     # UI is the only writer
~/.state/gamepadspeak/state.json       # helper writes atomically
~/.state/gamepadspeak/logs/            # rotated, for "Show logs"
```

Schema is versioned (`"schema": 1`), written atomically (temp file, `os.replace`), and
migrated once from the existing `local/trigger.json` and `local/wow-dir.txt`. The CLI keeps
working: it reads the same file. Existing installs must not need to re-run the installer.

Required keys:

```json
{
  "schema": 1,
  "game_dir": "/path/to/_forever_",
  "trigger": {"sdl_button": "START", "pad_guid": "030000005e04...", "captured_at": "..."},
  "modifier": {"sdl_axis": "TRIGGER_RIGHT"},
  "speech": {"url": "http://127.0.0.1:9130", "token_file": "...", "stage_dir": "...", "language": "en"},
  "audio": {"device": "<stable PortAudio name>", "min_rms": 0.008},
  "chat": {"close": "escape", "channel": null}
}
```

## Readiness legs

Every leg is checked independently and displayed separately. A single "Running" boolean is
the failure mode this design exists to prevent.

| Leg | Passes when | Fails loudly with |
| --- | --- | --- |
| Session | X11 is the actual session, not just `XDG_SESSION_TYPE` | "Log into an X11 session; XTest typing does not work on Wayland" |
| Dependencies | `xdotool` present, PortAudio loads | The exact package name to install, never an auto-install |
| Game folder | An `Interface/AddOns` tree exists at the configured path | The paths searched, and a picker |
| Addon | Installed copy equals the shipped copy, `.toc` Interface matches the client | "Stale copy" or "Interface 16001 vs client 12345", plus the checkbox to tick |
| Pad | A controller opens and its GUID is recorded | "No controller seen; press a button to wake it" |
| Microphone | Selected device opens, RMS above the floor for 2 s | "This is a monitor source, not a microphone" when it is |
| Speech | A **real spoken clip** is transcribed by the real route | The raw error body, and which of reachable/warming/verified failed |
| Injection | `xdotool` can see the game window; whether it is focused now | "The game is not focused, so nothing will be typed" |
| Round trip | Human confirms the in-game indicator, then a canned phrase arrives | Screenshot, exact expected text |

The last leg cannot be automated. Say so in the UI rather than faking a tick.

## Supervisor

- Spawn the helper **directly**, not through the shell script.
- IPC: JSON Lines over the helper's stdin/stdout. Events:
  `starting → ready → recording → transcribing → inserting → sent`, plus `error`.
  Each carries `request_id`, `config_revision`, `ts`, and for errors an actionable message.
- **Heartbeat, not PID.** Two missed heartbeats mark it dead even if the process exists.
- **One instance lock.** Attach to a running helper; never double-spawn.
- Bounded restart backoff, and no restart loop on a config error: show the error instead.
- **Cancellation semantics:** a late transcript arriving after Stop, focus loss, or a newer
  request is invalidated, never queued.
- Closing the window asks: keep running, or stop.

The helper speaks this protocol when it is started with `--events`
(`gamepadspeak/core/protocol.py`); without the flag its output is the human log it has
always printed, on stdout. A helper that cannot import its client libraries reports a
fatal `error` naming the missing module instead of dying during import, and a
configuration that will not load is one fatal `error` followed by exit code 3, which the
supervisor shows rather than restarting. The configuration page's values reach the
helper as flags, built by `gamepadspeak/core/launch.py`.

## Controller capture (no translation)

Two captures of the same physical gesture, each side owning its own namespace:

1. **In the UI**: "Match controller" → the user holds the combination they want → the
   helper records SDL events → the UI shows "Talk combination captured". The user sees
   *"Hold RT + press START"*, never `PADRTRIGGER`, never `12`.
2. **In game**: one fixed, documented chord for the addon binding, or the addon's own
   binding entry if this client exposes addon actions. The game resolves its own names.

Persist the SDL semantic name plus the pad GUID, never a raw index and never "device 0".
On reconnect, or a GUID change, invalidate the binding and offer recalibration. No silent
mismatch.

Capture mechanics: 500 ms window, debounce, either press order accepted, no key-repeat
retrigger, and no trigger if the modifier arrives after the main button.

Edge cases that must be handled, not documented away: no stuck Recording after a restart;
a pad that reports the same button under two names (the case that produced a false in-game
indicator) must not double-fire.

## Audio, and the silence guard

- Enumerate devices with friendly names and a live VU meter.
- Persist a **stable device name**, never the PortAudio index: indices reorder across
  PipeWire reconnects.
- Test button: record 2 s, play it back, transcribe it. All three, because any one alone
  lies.
- A chosen device that disappears fails visibly. Never silently fall back to the default.
- Warn on Bluetooth: opening the mic flips the headset to HFP and drops audio quality.
- **Add an energy gate before posting.** Whisper on near-silence reliably emits
  "Thank you for watching." That must never reach guild chat. Reject clips under 0.25 s or
  under `min_rms`, and say "That looked like silence" rather than sending.

## The highest-leverage piece: one self-check command

```
gamepadspeak check --json
```

Emits every leg with `status: pass|fail|unknown`, a one-line human message, and structured
detail. It is reused by the wizard, the dashboard, the installer, CI, and the "Export
diagnostics" button (token redacted, transcripts omitted). Most support requests should end
with someone pasting this output.

## Packaging

| Target | Verdict |
| --- | --- |
| `.deb` in GitHub Releases | Primary: apt resolves PortAudio, xdotool and the toolkit |
| Arch PKGBUILD / AUR | Yes: Arch users self-serve |
| AppImage | No: `libfuse2` is missing on Ubuntu 24.04+ and bundled native libs fight PortAudio |
| Flatpak / snap | No: sandboxing blocks XTest, host game-folder writes, and the audio path |
| pipx / uv + tarball | Keep as the tinkerer path, through the existing checkout |

The Lua addon ships as data; the UI performs the per-user copy into the user-selected game
folder. `postinst` must never write into a user's game directory. Declare dependencies in
package metadata instead of installing anything at post-install.

**Wayland is out of scope for v1** and the wizard must say so plainly, with the one
roadmap item named: an addon bridge (helper writes the transcript where the addon reads it,
addon inserts it through the client's own API). That deletes synthetic keystrokes and the
focus requirement in one move, and needs validating against this client first.

## UI toolkit decision

The review recommended PyGObject + libadwaita. **Not adopted, deliberately:**

- This is used on KDE Plasma. libadwaita on KDE looks foreign; Adwaita headerbars and
  styling are forced and clash with the desktop.
- The UI must be verifiable here, headlessly, in the same way the helper is. A served page
  can be driven and screenshotted by a real browser in CI; a GTK window cannot.
- It adds `python3-gi`, `gir1.2-gtk-4.0` and `gir1.2-adw-1` as hard dependencies for a tool
  whose whole selling point is "install it and it works".

**Chosen:** a locally served UI, stdlib `http.server` only, one HTML/CSS/JS bundle with no
build step, bound to `127.0.0.1` on an ephemeral port with a per-launch token in the URL.
`gps ui` opens the browser. A `--app` flag wraps the same page in a WebKit2 window when
`gir1.2-webkit2-4.1` is present, for people who want a real window. No Electron, no
Tauri, no node.

## Failure modes we expect, and the mitigations

1. **Green UI over a dead helper.** Mitigation: heartbeat plus per-leg checks, never a PID.
2. **Whisper hallucination typed into guild chat.** Mitigation: energy gate, minimum clip
   length, and a visible "looked like silence" outcome.
3. **A binding that silently means something else** after a pad reconnect or a client
   update. Mitigation: persist GUID, invalidate on change, recalibrate explicitly.

## Acceptance criteria

1. `gamepadspeak check --json` runs with no display and no game, and every leg reports
   `pass`, `fail` or `unknown` with a human sentence.
2. The UI reaches a green state on a machine that is configured, and shows exactly which
   leg is red on a machine that is not, with a fixable message.
3. Killing the helper mid-session turns the UI red within two heartbeats, with the last
   error visible.
4. A silence clip produces "looked like silence" and no chat message.
5. `local/tests/run.sh` still passes, plus new tests for config migration, each check leg,
   supervisor heartbeat and cancellation, and the HTTP API.
6. On a Wayland session the wizard refuses with the documented message; nothing else in
   the app pretends to work.
7. Existing installs keep working after the config moves to `~/.config/gamepadspeak/`.

---

# Revision 2, 2026-11-23 (owner decisions)

Three decisions change the shape above. They override anything that contradicts them.

## 1. The addon is dropped

No in-game component. The helper opens the chat box, types, sends and closes on its own,
and its beeps are the feedback. Consequences to carry through:

- The `addon` readiness leg disappears. **Eight legs, not nine.**
- `core/addon.py`, the web UI's Addon screen, `local/tests/test_core_addon.py` and
  `local/tests/test_addon.lua` are deleted, along with the addon copy step in the
  installer and the addon sync in the launcher.
- The two-capture keybind dance is no longer needed: only one namespace survives (SDL), so
  "Match controller" captures a gesture once and that is the end of it.
- The "nobody owns the match between bindings" row of the ownership table goes away. That
  was only true while two systems had an opinion.

## 2. Publication blocker removed by rewriting the helper

The addon and helper were upstream code and the repo could not be published with them in
it. Dropping the addon halves that problem; the helper is then reimplemented from the
behaviour, not by editing the upstream file.

This is a clean-room rewrite with a fixed contract already in the repo:

- `core/protocol.py` is ours and defines the JSONL wire format exactly.
- `core/supervisor.py` is ours and is already tested against a stub.
- The five suites are ours and encode every bug found against the old implementation.

So the engine is written to the protocol, not to the old file's shape. It must satisfy
`local/tests/` as they stand, minus the addon tests that this revision deletes.

## 3. Ship as an AppImage, with an icon and a tray icon

Chosen over `.deb` + AUR as the primary artefact because it is one file a stranger can
download and run.

Known traps, confirmed 2026-11-23, both documented rather than hidden:

| Trap | Handling |
| --- | --- |
| AppImages need FUSE; Ubuntu 24.04+ renamed the package to `libfuse2t64` (22.04 has `libfuse2`) | The first-run error names the right package for the detected release, and `--appimage-extract-and-run` is offered as the no-admin path |
| `xdotool` and PortAudio are host binaries, not bundleable cleanly | They stay declared host dependencies. The readiness legs already name them with the exact install line |
| GNOME shows no tray icon without an extension | StatusNotifier is used (native on Plasma); on GNOME the tray item may not appear, so the UI and the `--open` flag must never depend on it |

Tray behaviour: open checks, start and stop the engine, and quit. Closing the window keeps
the engine running in the tray; quitting the tray stops everything. The tray is a
convenience, never the only way to reach the app.

## 4. Comment policy

Every module carries a docstring saying what it is for and what invariant it protects.
Every non-obvious branch carries a comment explaining **why**, not what. Specifically, the
comments must record the faults that produced the code: the axis-modifier latch, the
trailing slash from the recording tail, the truncated close command, the stale addon, and
the `numpy` shadowing from a leaked `PYTHONPATH`. A reader who deletes one of those guards
should be told what will come back.

