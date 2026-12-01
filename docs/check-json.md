# `gamepadspeak check --json`: the diagnostic contract

This is the one artefact the wizard, the dashboard, the installer, CI and the
"Export diagnostics" button all read. Its shape is a **public contract**. Change it only
by bumping `schema` (currently `1`) and documenting the migration here.

Everything below is proven by `local/tests/test_core_check.py`, which runs headless: no
`DISPLAY`, no game, no pad, no microphone, no network.

## Invocation

```
./gamepadspeak-cli check --json            # JSON on stdout (this is the default)
./gamepadspeak-cli check --no-json         # a human table, same data
./gamepadspeak-cli check --only pad,speech # restrict to some legs
./gamepadspeak-cli check --skip round_trip # drop some legs
./gamepadspeak-cli check --config <path>   # read a specific config.json
```

`python3 -m gamepadspeak.cli check --json` is equivalent. There is no installed console
script yet; the launcher at the repository root is the entry point CI and the installer
call, and it works from any directory or through a symlink on `PATH`.

`--only` and `--skip` reject a leg id that does not exist. A typo fails loudly with exit
2 instead of silently reporting a subset, because a subset that drops the failed leg reads
as green.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Every leg is `pass`. Only then. |
| 1 | At least one leg is `fail`. |
| 2 | No leg failed, but something is not proven: an `unknown` leg, an empty report (for example `--only` naming nothing), or a bad argument. |

An empty report is **never** a pass: `legs: []` and `overall: "unknown"` go together with
exit 2, so a CI job cannot read "nothing was checked" as success.

## The report

```json
{
  "schema": 1,
  "checked_at": "2026-11-23T04:55:32Z",
  "overall": "fail",
  "legs": [ ... eight objects, always in the order below ... ]
}
```

- `schema` is the integer version of this shape.
- `checked_at` is ISO 8601 in UTC, `Z`-suffixed, second granularity.
- `overall` is `pass`, `fail` or `unknown`. It is `fail` if any leg failed, else `unknown`
  if any leg is unknown or the list is empty, else `pass`. It always agrees with the exit
  code: `pass` maps to 0, `fail` to 1, `unknown` to 2.
- `legs` holds all eight legs, unless `--only`/`--skip` narrowed the set.

## A leg

```json
{
  "id": "speech",
  "title": "Speech",
  "status": "fail",
  "message": "The speech service could not transcribe the test phrase (HTTP 404).",
  "detail": { "stage": "failed", "http_status": 404, "...": "..." },
  "fix": "Check the speech service logs and the staged clip path."
}
```

Every leg carries exactly these six keys:

| Key | Type | Rule |
| --- | --- | --- |
| `id` | string | Stable. One of the eight ids below. Never renamed. |
| `title` | string | Short human name, for a table heading. |
| `status` | string | Exactly `pass`, `fail` or `unknown`. |
| `message` | string | One sentence, actionable, never a log line, no newline. Present on every leg. |
| `detail` | object | Structured, JSON-safe. Its keys are per leg, listed below. Never contains a token or a transcript of the user's own speech. |
| `fix` | string or null | The exact command, package or setting to act on, or null when nothing is actionable. |

`status: "unknown"` means the check could not reach a verdict, not that it failed. Today
only `round_trip` (which cannot be automated) and a leg whose probe raised will report
`unknown`.

## The eight legs, in order

Revision 2 of `ui-spec.md` deleted the in-game component, so the `addon` leg is gone and
there are eight, not nine. Nothing renumbered: an id that survives keeps its name, because
the UI stores leg ids and a rename would read as a new check.

| `id` | `title` | Passes when | Notable `detail` keys |
| --- | --- | --- | --- |
| `session` | Session | The session is really X11, not just `XDG_SESSION_TYPE` | `XDG_SESSION_TYPE`, `DISPLAY`, `WAYLAND_DISPLAY`; `x11_socket` only when a real `DISPLAY` is set |
| `dependencies` | Dependencies | `xdotool` is on PATH and PortAudio loads | `xdotool`, `portaudio` |
| `game_folder` | Game folder | `Interface/AddOns` exists at the configured or detected path | `path`, `checked`, `configured`, `reason` |
| `pad` | Controller | A controller opens and its GUID is recorded | `pads`; `name`, `guid`, `index`, `is_controller` only when one is attached; `guid_changed` when the recorded GUID moved |
| `microphone` | Microphone | The selected device opens and RMS stays above the floor for 2 s | `configured`, `devices`; `device`, `index`, `looks_like_monitor`, `rms`, `peak`, `seconds` once a device is chosen |
| `speech` | Speech | A real spoken clip is transcribed by the real route | `stage`, `http_status`, `error_body`, `transcript`, `expected`, `endpoint`, `token_present` |
| `injection` | Typing | `xdotool` sees the game window, and whether it is focused now | `window_ids`, `xdotool`; `active_window`, `focused` once a window is seen |
| `round_trip` | Round trip | Never: it is a human confirmation | `manual` |

Keys described as conditional appear only in the state that produces them, because
including a fake `name` for a controller that is not attached would be a lie the UI could
display. The always-present keys are the ones listed before the semicolon.

A leg never raises. If a probe throws, the leg reports `status: "unknown"` with the
exception in `detail.error` and a sentence saying the check could not run, so one broken
probe cannot take the report down.

## For the "Export diagnostics" button

The report is safe to hand to a stranger: it carries no speech token (only
`speech.detail.token_present` as a bool) and no transcript of anything the user said. Redact
absolute home paths before pasting into a public issue if you want to; nothing else needs
redaction.

## Testing this contract

```
python3 local/tests/test_core_check.py
```

The suite asserts the exact top-level keys, the exact per-leg keys, that all eight legs are
present in order, that `detail` round-trips through JSON, the exit-code mapping including
the empty-report case, and that an unknown leg id is rejected rather than dropped.
