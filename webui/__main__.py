"""Run the local web UI: python3 -m webui."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading

from . import create_server
from .state import Session, migrate_legacy


def _parser():
    parser = argparse.ArgumentParser(prog="python3 -m webui")
    parser.add_argument("--port", type=int, default=0,
                        help="port to bind on 127.0.0.1 (0 chooses one)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address; only 127.0.0.1 is allowed")
    parser.add_argument("--open", action="store_true",
                        help="open the page in the default browser")
    parser.add_argument("--no-helper", action="store_true",
                        help="do not manage a helper process from this session")
    parser.add_argument("--helper-script", default=None,
                        help="run this helper script instead of the installed one")
    parser.add_argument("--helper-argv", default=None,
                        help="JSON array of arguments for the helper")
    parser.add_argument("--helper-heartbeat-timeout", type=float, default=3.0,
                        help="seconds without a heartbeat before the helper is stalled")
    return parser


def _helper_argv(parser, raw):
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError as exc:
        parser.error(f"--helper-argv is not valid JSON: {exc}")
    if not isinstance(value, list):
        parser.error("--helper-argv must be a JSON array")
    return [str(item) for item in value]


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    helper_argv = _helper_argv(parser, args.helper_argv)
    # First run on an install that predates the config move: import local/trigger.json
    # and local/wow-dir.txt into ~/.config/gamepadspeak/config.json once. This never
    # overwrites an existing config, and the message goes to stderr so the tokenized
    # URL stays the first and only line on stdout.
    migration = migrate_legacy()
    if migration.migrated:
        print(f"webui: imported settings from {migration.source} into {migration.wrote}",
              file=sys.stderr, flush=True)
    for item in migration.dropped:
        print(f"webui: migration note: {item}", file=sys.stderr, flush=True)
    session = Session(
        use_helper=not args.no_helper,
        helper_script=args.helper_script,
        helper_argv=helper_argv,
        heartbeat_timeout=args.helper_heartbeat_timeout,
        migration=migration,
    )
    try:
        server = create_server(session, host=args.host, port=args.port)
    except ValueError as exc:
        print(f"webui: {exc}", file=sys.stderr)
        session.shutdown()
        return 2
    except OSError as exc:
        print(f"webui: could not bind: {exc}", file=sys.stderr)
        session.shutdown()
        return 2
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={session.token}"
    print(url, flush=True)
    if args.open:
        # One function decides between a native window and a browser, so `ui`, `ui --tray`
        # and the AppImage cannot disagree about how the app looks.
        from .tray import open_ui, tray_running, watch_window

        how, why = open_ui(url)
        if how == "window":
            # Closing the window ends the app unless a tray icon is there to bring it back.
            # He launched it from a terminal and closed the window, and the process sat there
            # with nothing on screen and no way to reach it.
            def _window_closed():
                if tray_running():
                    return
                print("gamepadspeak: the window closed, so the app is stopping",
                      file=sys.stderr, flush=True)
                session.shutdown()
                server.shutdown()

            watch_window(_window_closed)
        if how == "none":
            print(f"gamepadspeak: {why}; the address is {url}", file=sys.stderr, flush=True)
        elif how == "browser":
            print(f"gamepadspeak: opened in your browser: {why}", file=sys.stderr, flush=True)

    def stop(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever()
    finally:
        # Belt and braces: atexit also covers this, but the window is a separate process and
        # an orphaned one keeps a WebKit renderer alive with it.
        try:
            from .tray import stop_window

            stop_window()
        except Exception:
            pass
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
