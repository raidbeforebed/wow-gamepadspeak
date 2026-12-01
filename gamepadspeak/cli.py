"""Command-line entry point: `check` for CI and the installer, `ui` for a person."""
from __future__ import annotations

import argparse
import sys
from typing import Sequence


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gamepadspeak")
    subparsers = parser.add_subparsers(dest="command", required=True)

    check = subparsers.add_parser("check", help="report all eight readiness legs")
    check.add_argument("--json", action=argparse.BooleanOptionalAction, default=True)
    check.add_argument("--only", default="", help="comma-separated leg ids")
    check.add_argument("--skip", default="", help="comma-separated leg ids")
    check.add_argument("--config", default=None)

    # The UI is a served page, so `ui` starts the server and opens the browser. The
    # desktop entry a package installs points at exactly this command, which is what
    # makes the tool usable without a terminal.
    logs = subparsers.add_parser("logs", help="show where the app logs, and tail it")
    logs.add_argument("--name", default=None,
                      help="one log to show (app.log, engine.log, window.log)")
    logs.add_argument("-n", "--lines", type=int, default=40, help="lines to show")
    logs.add_argument("-f", "--follow", action="store_true", help="follow it (tail -f)")
    logs.set_defaults(func=_logs)

    ui = subparsers.add_parser("ui", help="serve the local UI and open it")
    ui.add_argument("--port", type=int, default=0,
                    help="port to bind on 127.0.0.1; 0 chooses one")
    ui.add_argument("--log-dir", default=None,
                    help="write the logs here (default: $XDG_STATE_HOME/gamepadspeak/logs, "
                         "mirrored to ~/Agent_Fast/gamepadspeak-logs when that exists)")
    ui.add_argument("--no-log-mirror", action="store_true",
                    help="keep the logs local and skip the shared-folder copy")
    ui.add_argument("--open", action="store_true",
                    help="open the UI once it is serving (the default unless --no-open)")
    ui.add_argument("--no-open", action="store_true",
                    help="print the URL instead of opening the app window or a browser")
    # A tray icon is the launcher's way in: the desktop entry runs `gamepadspeak ui --tray`,
    # and closing the page then leaves the engine running instead of ending it. Without the
    # flag `ui` keeps its original shape, so a terminal user is not given an icon they did
    # not ask for and cannot see under `sudo` or over ssh.
    ui.add_argument("--tray", action="store_true",
                    help="add a tray icon; needs pystray and Pillow, degrades to a log line")
    ui.add_argument("--no-tray", dest="tray", action="store_false",
                    help="serve only, no tray icon (the default without --tray)")
    ui.add_argument("--no-helper", action="store_true",
                    help="manage no helper process from this session")
    ui.add_argument("--helper-script", default=None,
                    help="run this helper script instead of the installed one")
    ui.add_argument("--helper-heartbeat-timeout", type=float, default=3.0,
                    help="seconds without a heartbeat before the helper is stalled")
    return parser


def resolve_argv(argv: Sequence[str] | None = None) -> list[str]:
    """What to parse. A bare invocation means "open the app".

    A double-click, a desktop entry with no Exec arguments and someone typing the path all
    arrive with no arguments, and the CLI used to answer every one of them with argparse's
    "the following arguments are required: command" -- the first thing a person who had just
    downloaded the AppImage saw. Anything explicit is returned untouched, so `check`,
    `ui --port 9000`, `--help` and `--version` behave exactly as before.
    """
    resolved = list(sys.argv[1:] if argv is None else argv)
    if not resolved:
        return ["ui", "--tray"]
    return resolved


def _logs(args) -> int:
    """Print the log directory and the tail of its files, optionally following one."""
    from .core import applog, paths

    directory = paths.log_dir()
    files = sorted(directory.glob("*.log")) if directory.exists() else []
    if args.follow:
        target = directory / (args.name or "app.log")
        print(f"following {target} (Ctrl+C to stop)", flush=True)
        try:
            import subprocess as sp

            return sp.call(["tail", "-n", str(args.lines), "-f", str(target)])
        except OSError:
            print("tail is not available; read the file directly", flush=True)
            return 1
    print(f"logs: {directory}")
    if not files:
        print("  nothing yet: the app writes these when it runs")
        return 0
    for path in files:
        print(f"  {path.name:14} {path.stat().st_size:>9} bytes")
    if args.name:
        target = directory / args.name
        if not target.exists():
            print(f"no such log: {target}")
            return 1
        print()
        for line in target.read_text(encoding="utf-8", errors="replace").splitlines()[-args.lines:]:
            print(line)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(resolve_argv(argv))

    if args.command == "check":
        from . import check as check_module
        forwarded = ["--only", args.only, "--skip", args.skip]
        forwarded.append("--json" if args.json else "--no-json")
        if args.config:
            forwarded.extend(["--config", args.config])
        return check_module.main(forwarded)

    if args.command == "logs":
        return _logs(args)

    if args.command == "ui":
        # Mirrored before anything else happens, so that a failure during startup is in the
        # log too: a startup crash that only ever reached a terminal left no evidence at all.
        import os

        from .core import applog

        if args.no_log_mirror:
            os.environ["GAMEPADSPEAK_LOG_MIRROR"] = "off"
        if args.log_dir:
            os.environ["GAMEPADSPEAK_LOG_DIR"] = args.log_dir
        where = applog.start_app_log()
        # Said out loud once, so nobody has to ask where the logs went. It is also the line
        # that tells a helper which directory to read.
        # stdout stays the machine-readable channel: the URL is the one thing a caller
        # parses. Everything else, including this, goes to stderr, which is also what the
        # log mirrors.
        print(f"gamepadspeak: logging to {where}", file=sys.stderr, flush=True)

        if args.tray:
            try:
                from webui.tray import main as tray_main
            except ImportError:
                print("gamepadspeak: the tray launcher is not installed; reinstall the "
                      "package, or run python3 -m webui.tray from the checkout",
                      file=sys.stderr)
                return 2
            forwarded = ["--port", str(args.port), "--helper-heartbeat-timeout",
                         str(args.helper_heartbeat_timeout)]
            if not args.no_open:
                forwarded.append("--open")
            if args.no_helper:
                forwarded.append("--no-helper")
            if args.helper_script:
                forwarded.extend(["--helper-script", args.helper_script])
            return tray_main(forwarded)
        # --no-tray means "serve the page and nothing else", which is what this entry point
        # already does. Accepting the flag here and doing nothing is deliberate: it lets one
        # command line work whether or not a tray is available, which is what an installer
        # script needs, and a launcher should not have to branch on the backend.
        try:
            from webui.__main__ import main as ui_main
        except ImportError:
            print("gamepadspeak: the UI is not installed; reinstall the package, or run "
                  "python3 -m webui from the checkout", file=sys.stderr)
            return 2
        forwarded = ["--port", str(args.port)]
        if not args.no_open:
            forwarded.append("--open")
        forwarded.extend(["--helper-heartbeat-timeout", str(args.helper_heartbeat_timeout)])
        if args.no_helper:
            forwarded.append("--no-helper")
        if args.helper_script:
            forwarded.extend(["--helper-script", args.helper_script])
        return ui_main(forwarded)

    return 2


if __name__ == "__main__":
    sys.exit(main())
