# Local web UI

The UI is one HTML page served by the Python standard library. It binds `127.0.0.1`
only, accepts only the token printed at startup, and keeps no state between runs.

## Run it

```sh
python3 -m webui
```

The command prints one line with a tokenized URL. Open that URL in a browser on the
same machine. Closing the process stops any helper it started.

The first run also imports the settings that predate the config move
(`local/trigger.json`, `local/wow-dir.txt`) into `~/.config/gamepadspeak/config.json`,
once, and says so on stderr. It never overwrites an existing config, so a second run
imports nothing. That import lives here rather than in `gamepadspeak check` because the
spec makes the UI the only writer of the config file, and `check` must stay read-only.

Options:

```text
--port PORT                       bind a chosen loopback port, default 0
--host 127.0.0.1                  the only allowed bind address
--open                            open the URL in the default browser
--no-helper                       manage no helper process from this session
--helper-script PATH              use a different helper script
--helper-argv JSON                a JSON array of helper arguments
--helper-heartbeat-timeout SECS   default 3.0
```

For a machine without a GUI, forward the port over SSH and open the printed URL on
the client.

## Screens

- **Checks** runs the same eight readiness legs as `gamepadspeak check`, with fixes,
  details, and a copy button. Results are cached for two seconds.
- **Pad** lists controllers and the configured trigger, and can ask the engine to
  capture a press. One capture is enough: the binding is SDL's, so there is no second
  namespace to match it against.
- **Audio** lists input devices and runs a two second level test with a silence
  verdict.
- **Speech** shows the endpoint, whether a token exists, and the language. It never
  returns the token or its path.
- **Logs** tails the last lines of each log file under the state directory.

## Health

The header pill and the inset page outline show the supervisor state in words and
color. The states are:

- **GREEN**: the engine is running, heartbeating, and has no error.
- **AMBER**: the engine is starting, attached, or not yet proven healthy.
- **RED**: the engine is failed, stopped, stalled, or running with an error.

A red banner repeats `last_error` verbatim and clears when the helper becomes
healthy again.

## HTTP surface

Every `/api` request needs the token, either as the `t` query parameter or the
`X-GPS-Token` header. The page needs `t`. Responses set `Cache-Control: no-store`,
`X-Content-Type-Options: nosniff`, and a strict Content Security Policy. There are no
cookies and no external assets.

Exports redact the speech token path, the speech token value, and transcripts.

## Tests

```sh
python3 local/tests/test_webui.py
```

The suite covers the token gate, route shapes, config validation, export redaction,
page requirements, loopback binding, and the kill scenario.
