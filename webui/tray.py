"""The desktop session: one served UI plus a tray icon, in one process.

`gamepadspeak ui` serves the page and nothing else: it exits when its terminal goes away,
and there is no icon to click. That is the right shape for a terminal and the wrong shape
for the launcher a package installs. This module is the launcher's shape.

What it owns, and the invariant each part protects:

* **One process, two surfaces.** The HTTP server runs on a daemon thread and the tray runs
  on the calling thread, because pystray owns the main thread on Linux (it blocks in a GLib
  loop). Both read and write the same `webui.state.Session`, so the page and the menu can
  never disagree about whether the engine is running.
* **The tray is a convenience, never the only way in.** If pystray is missing, Pillow is
  missing, there is no display, or the backend refuses because the desktop has no tray host
  (GNOME without an extension), this logs exactly one line saying so, keeps the server up,
  and keeps running until SIGTERM. The `--open` page stays the way to reach the app.
* **Quit stops everything.** `quit` shuts the server down, stops the helper through
  `Session.shutdown()`, and returns from `main()`, so the interpreter exits rather than
  leaving a thread behind. The helper is a child of this process and is stopped by name,
  not left to be reparented.
* **Closing the browser leaves the engine running.** There is no browser window handle:
  the page is served, not embedded. So the engine's lifetime is this process's lifetime,
  and only Quit ends it. That is the behaviour `docs/ui-spec.md` Revision 2 asks for, and it
  is why the tray exists at all.

Menu order is fixed and named in the spec: Open checks, Start engine, Stop engine, Quit.
Each item's `enabled` is recomputed from live status before the menu is shown, so Start is
grey while the engine runs instead of silently doing nothing.
"""

from __future__ import annotations

import argparse
import atexit
import os
import signal
import subprocess
import time
import sys
import threading
import webbrowser

from gamepadspeak.core import applog

from . import create_server
from .state import Session, migrate_legacy

#: The name a person sees on the tray and in the desktop entry. Kept identical to the
#: desktop entry's Name, so a launcher that groups windows shows one item.
APP_NAME = "GamepadSpeak"

TRAY_UNAVAILABLE = "gamepadspeak: tray unavailable ({reason}); the app is running, open {url}"


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


_WINDOW_CHILD = None


def _window_log_path() -> str | None:
    """Where the window's own output goes: ~/.local/state/gamepadspeak/window.log."""
    try:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"),
                                                               ".local", "state")
        path = os.path.join(base, "gamepadspeak")
        os.makedirs(path, exist_ok=True)
        return os.path.join(path, "window.log")
    except OSError:
        return None


_TRAY_ACTIVE = False


def tray_running() -> bool:
    """True while a tray icon is on screen and could bring the window back."""
    return _TRAY_ACTIVE


def watch_window(on_closed) -> None:
    """Call *on_closed* when the window process exits.

    Closing a window should end the app unless something is still keeping it reachable. With
    a tray icon, staying alive is the point; launched from a terminal with no tray, a closed
    window and a live console is just a process nobody can see.
    """
    child = _WINDOW_CHILD
    if child is None:
        return

    def run():
        try:
            child.wait()
        except Exception:  # noqa: BLE001
            pass
        try:
            on_closed()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=run, name="gamepadspeak-window-watch", daemon=True).start()


def stop_window() -> None:
    """Kill the window child, if one is ours. Called on shutdown so nothing outlives the app."""
    global _WINDOW_CHILD
    child = _WINDOW_CHILD
    _WINDOW_CHILD = None
    if child is None or child.poll() is not None:
        return
    try:
        child.terminate()
        child.wait(timeout=3)
    except Exception:  # noqa: BLE001
        try:
            child.kill()
        except Exception:  # noqa: BLE001
            pass


# Registered at import so *any* exit path takes the window with it: the tray's Quit hook
# covers one route, and `ui --no-tray` quitting through the page covers another. Without this
# the window and its two WebKit renderers survived the parent, which is exactly the class of
# orphan the supervisor work was meant to end. Verified by quitting from the page and finding
# the window still on screen.
atexit.register(stop_window)


def _clean_env() -> dict:
    """This process's environment minus the variables the bundle sets for itself.

    AppRun exports PYTHONHOME and PYTHONPATH so the bundled interpreter finds its own tree.
    Inherited by /usr/bin/python3 they break it, and inherited by the tray helper below they
    made matplotlib (a pygame dependency) crash on start. One scrubber, used everywhere a
    different interpreter is started.
    """
    env = dict(os.environ)
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONSTARTUP", "VIRTUAL_ENV"):
        env.pop(name, None)
    return env


def open_ui(url: str) -> tuple[str, str]:
    """Show the app: a native window when the desktop can host one, else a browser.

    Returns (what it did, why) so callers report the truth instead of assuming. "browser"
    with a reason is a fallback that happened to work; callers print the reason, because a
    generic hint about installing packages is wrong when the real cause was a dead display. The window runs as
    a separate process (webui/window.py) on purpose: PyGObject cannot be imported into the
    bundled interpreter, and a WebKit crash must not take the engine with it.

    There is deliberately no abstraction here. One function, two outcomes.
    """
    global _WINDOW_CHILD
    reason = ""
    # The availability test runs in the *system* interpreter, because that is the one that
    # will host the window. Testing it with an `import gi` in this process is wrong inside
    # the AppImage: PYTHONHOME points at the bundled 3.12 tree, whose sys.path does not hold
    # the distribution's gi bindings, so the import fails there even though /usr/bin/python3
    # has gi and WebKit2 just fine. That made the AppImage fall back to a browser tab on a
    # machine that had everything needed for a real window.
    interpreter = os.environ.get("GAMEPADSPEAK_WINDOW_PYTHON", "/usr/bin/python3")
    # The probe also opens a display connection, because a machine can have every binding
    # installed and no working display for them. Without that, a window that dies on its
    # first frame looks like a success and no browser fallback ever opens.
    probe = ("import sys\n"
             "import gi\n"
             "gi.require_version('Gtk', '3.0')\n"
             "gi.require_version('WebKit2', '4.1')\n"
             "from gi.repository import Gtk, WebKit2\n"
             "ok, _ = Gtk.init_check(sys.argv)\n"
             "sys.exit(0 if ok else 7)\n")
    try:
        result = subprocess.run([interpreter, "-c", probe], capture_output=True, text=True,
                                timeout=20, env=_clean_env())
    except OSError:
        reason = f"no {interpreter}"
    except subprocess.TimeoutExpired:
        reason = "the window interpreter did not answer"
    else:
        if result.returncode == 7:
            reason = "the display cannot host a GTK window"
        elif result.returncode != 0:
            first = (result.stderr or "").strip().splitlines()
            reason = first[-1][:120] if first else "the window interpreter refused"

    if not reason:
        child = os.path.join(os.path.dirname(os.path.abspath(__file__)), "window.py")
        try:
            # The environment is scrubbed for the same reason the probe is: PYTHONHOME and
            # PYTHONPATH exist to point the *bundled* interpreter at its own tree, and they
            # make the system interpreter unable to find its own standard library.
            # stderr goes to a file, not /dev/null: when the window is the thing that hangs,
            # WebKit's own complaint is the only evidence there is, and discarding it turned a
            # reproducible lock-up into an unreproducible anecdote.
            log_path = _window_log_path()
            handle = open(log_path, "ab") if log_path else subprocess.DEVNULL
            _WINDOW_CHILD = subprocess.Popen([interpreter, child, url],
                                             stdout=handle,
                                             stderr=handle,
                                             env=_clean_env())
            # A window that dies within a moment of starting is not a window. Checking once
            # here is what keeps the fallback honest; it costs 0.4 s, well under the time the
            # page needs to paint anyway.
            time.sleep(0.4)
            if _WINDOW_CHILD.poll() not in (None,):
                reason = f"the window closed immediately (exit {_WINDOW_CHILD.returncode})"
            else:
                return "window", ""
        except OSError as exc:
            reason = f"the window helper could not start ({exc})"

    try:
        opened = webbrowser.open(url)
    except Exception as exc:  # noqa: BLE001
        return "none", f"{reason}; nothing could show the page either ({exc})"
    if opened is False:
        return "none", f"{reason}; no browser answered; the address is {url}"
    return "browser", reason


def _tray_icon_path():
    """The PNG the tray draws, or None when nothing was installed.

    `packaging/icon.svg` is the source of truth and is not rasterised here: the tray needs a
    bitmap, and pulling an SVG rasteriser into the bundle for one image is not worth it. The
    AppImage build renders the mark into `webui/icon-64.png` beside this module, and the
    256 px copy sits at the AppDir root. Both are tried, because a source checkout that has
    run the build has the first and an installed package may have only the second.

    Returning None rather than a placeholder is deliberate: the caller turns it into the one
    degradation line, which is honest. A tray with an invented icon is a tray nobody can
    identify.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (
        os.path.join(here, "icon-64.png"),
        os.path.join(here, "gamepadspeak.png"),
        os.path.join(os.path.dirname(os.path.dirname(here)), "gamepadspeak.png"),
        os.path.join(here, os.pardir, os.pardir, "usr", "share", "icons", "hicolor",
                     "64x64", "apps", "gamepadspeak.png"),
    ):
        if os.path.isfile(path):
            return os.path.abspath(path)
    return None


class DeskApp:
    """The tray menu's model: status in, actions out, no UI toolkit of its own.

    Every method here is safe to call from a tray callback thread. None of them raises:
    a menu item that fails must report through the log and leave the app running, because
    a tray that dies on a click is indistinguishable from an app that crashed.
    """

    def __init__(self, session: Session, url: str):
        self.session = session
        self.url = url
        self._quit = threading.Event()
        self._on_quit = None
        self._tray_quit = None

    def set_quit_hook(self, fn) -> None:
        """What to call once the tray has decided to exit: server shutdown, then exit."""
        self._on_quit = fn

    def set_tray_quit(self, fn) -> None:
        """The tray's own quit path, which also stops the icon before the app's hook runs.

        Kept separate from `set_quit_hook` because the icon belongs to `run_tray`, not to this
        model: the model must not hold a reference to a toolkit object, and `quit` is also
        called from the menu action where there is no icon to stop.
        """
        self._tray_quit = fn

    # --- menu actions ---------------------------------------------------------

    def open_checks(self, icon=None, item=None) -> None:
        """Open the UI. A tray click that quietly does nothing is worse than an error.

        `webbrowser.open` returns False rather than raising when no browser is registered,
        so the return value has to be checked or the click is silent. The URL is printed on
        failure because the token is in it and the person needs a way in.
        """
        how, why = open_ui(self.url)
        if how == "none":
            _log(f"gamepadspeak: {why}; the address is {self.url}")
        elif how == "browser" and why:
            _log(f"gamepadspeak: opened in your browser: {why}")

    def start_engine(self, icon=None, item=None) -> None:
        supervisor = getattr(self.session, "supervisor", None)
        if supervisor is None:
            _log("gamepadspeak: this session manages no engine (started with --no-helper)")
            return
        try:
            supervisor.start()
        except Exception as exc:
            # Already running is the common one and is not an error a person should see;
            # anything else is worth one line, since the menu has no other channel.
            _log(f"gamepadspeak: the engine did not start: {exc}")

    def stop_engine(self, icon=None, item=None) -> None:
        supervisor = getattr(self.session, "supervisor", None)
        if supervisor is None:
            return
        try:
            supervisor.stop()
        except Exception as exc:
            _log(f"gamepadspeak: the engine did not stop cleanly: {exc}")

    def quit(self, icon=None, item=None) -> None:
        """Stop everything and let the process end. This is the menu's Quit entry.

        The order matters. The flag is set first so a concurrent menu action cannot restart
        the engine while it is being stopped. Then the app hook stops the HTTP server and the
        engine. Then the icon is stopped, which returns from `run_tray` and lets `main`
        return 0. Nothing here calls `os._exit`: a hard exit would skip the session shutdown
        and could orphan the engine.

        `icon` is whatever the caller has: the popup passes None because it does not own the
        icon, so the tray's own hook (`set_tray_quit`) is what stops the icon.
        """
        self._quit.set()
        try:
            if self._on_quit is not None:
                self._on_quit()
        except Exception as exc:
            _log(f"gamepadspeak: shutdown reported {exc}")
        try:
            if self._tray_quit is not None:
                self._tray_quit()
        except Exception as exc:
            _log(f"gamepadspeak: the tray did not stop cleanly: {exc}")
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass

    # --- live menu state ------------------------------------------------------

    def engine_running(self) -> bool:
        try:
            return str(self.session.status().get("phase", "stopped")) not in ("stopped", "failed")
        except Exception:
            return False

def _wait_forever(session: Session) -> int:
    """No tray: block until a signal, then stop the engine. The server thread serves."""
    # The event belongs to the session, not to this function: a Quit from the page has to be
    # able to end this wait, and a private local event would leave the button answering 202
    # with nothing behind it.
    stop = session.quit_event

    def on_signal(signum, frame):
        stop.set()

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, on_signal)
            except (ValueError, OSError):
                pass
    stop.wait()
    session.shutdown()
    return 0


def run_tray(app: DeskApp, session: Session, reason: str | None = None) -> str | None:
    """Start the tray, or explain why not. Returns None on a clean tray exit.

    The reason string is returned, not raised: a desktop without a tray host is a supported
    configuration, not a crash. `main` logs it once and keeps serving.

    A left click opens the UI. There is no popup menu, and that is a measurement rather than
    a preference: the tray menu used to be a tkinter toplevel, and the Tk shipped inside
    python-build-standalone has **no Xft**, so every font family resolves to the core X
    bitmap fonts. Measured in the built AppImage, 2026-11-23: asking Tk for "Noto Sans",
    "DejaVu Sans" and "Sans" all returned `fixed`, and only 65 core families were visible.
    The menu therefore rendered in a 1998 bitmap font on every machine, which is the one
    surface in this product that must not look like that.

    Dropping it costs nothing in function: every menu action already exists in the page
    (start, stop, and Quit), and a tray icon that opens the app on click is the most
    conventional behaviour a tray icon has. It also removes Tk from the bundle.

    This function does not return until the tray exits. A clean Quit returns None; a tray
    that cannot start returns the reason.
    """
    if reason is not None:
        return reason
    try:
        from . import x11_tray
    except Exception as exc:
        return f"the tray icon module is unavailable: {exc}"
    try:
        from PIL import Image  # noqa: F401  (x11_tray draws with it)
    except Exception as exc:
        return f"the tray icon could not be built: {exc}"

    # If one does get through, write it down and keep going: a tray icon is worth nothing
    # next to losing the session.
    try:
        from Xlib import display as _xdisplay

        _xdisplay.Display.set_error_handler(
            lambda err, request=None: applog.append(
                "app.log", f"X error in the tray: {err} (request {request})"))
    except Exception:  # noqa: BLE001
        pass

    display, refusal = x11_tray.probe()
    if refusal is not None:
        return refusal

    icon_path = _tray_icon_path()
    if icon_path is None:
        return "no tray icon file in the bundle (the build rasterises packaging/icon.svg into it)"

    # No display passed in: the icon opens and owns its own connection, so an X error in
    # the tray cannot act on the connection the rest of the app is using.
    global _TRAY_ACTIVE
    icon = x11_tray.TrayIcon(None, APP_NAME, icon_path)
    # Both buttons open the app. A right click conventionally opens a menu, so leaving it
    # inert would read as a broken icon; opening the same page is the honest equivalent.
    icon.on_activate = app.open_checks
    icon.on_right_click = app.open_checks
    app.set_tray_quit(icon.stop)

    thread = icon.start()
    _TRAY_ACTIVE = True
    try:
        # The tray's own thread is what keeps the app alive, so this blocks on it rather than
        # polling a flag: a quit sets `stop()`, which ends the thread, which ends this wait.
        while thread.is_alive():
            thread.join(0.25)
    except KeyboardInterrupt:
        icon.stop()
    finally:
        _TRAY_ACTIVE = False
        icon.stop()
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m webui.tray")
    parser.add_argument("--port", type=int, default=0,
                        help="port to bind on 127.0.0.1 (0 chooses one)")
    parser.add_argument("--open", action="store_true",
                        help="open the page in the default browser at startup")
    parser.add_argument("--no-open", action="store_true",
                        help="do not open a browser even when --tray implies it")
    parser.add_argument("--tray", dest="tray", action="store_true", default=True,
                        help="show a tray icon (the default for a desktop launch)")
    parser.add_argument("--no-tray", dest="tray", action="store_false",
                        help="serve only; no tray, no display needed")
    parser.add_argument("--no-helper", action="store_true",
                        help="do not manage an engine process from this session")
    parser.add_argument("--helper-script", default=None,
                        help="run this engine script instead of the installed one")
    parser.add_argument("--helper-heartbeat-timeout", type=float, default=3.0)
    args = parser.parse_args(argv)

    migration = migrate_legacy()
    if migration.migrated:
        _log(f"gamepadspeak: imported settings from {migration.source} into {migration.wrote}")

    session = Session(
        use_helper=not args.no_helper,
        helper_script=args.helper_script,
        heartbeat_timeout=args.helper_heartbeat_timeout,
        migration=migration,
    )
    try:
        server = create_server(session, host="127.0.0.1", port=args.port)
    except (ValueError, OSError) as exc:
        _log(f"gamepadspeak: could not serve the UI: {exc}")
        session.shutdown()
        return 2

    url = f"http://127.0.0.1:{server.server_address[1]}/?t={session.token}"
    # The URL is printed on stdout and nowhere else, because it carries the token and a
    # launcher that logs it to a file has written a secret to disk.
    print(url, flush=True)

    # The server thread is a daemon so that Quit can return from main() without joining it;
    # the shutdown below is what stops accepting, and the daemon flag only prevents a hang
    # if something goes wrong.
    thread = threading.Thread(target=server.serve_forever, name="gamepadspeak-ui", daemon=True)
    thread.start()

    if args.open or (args.tray and not args.no_open):
        how, why = open_ui(url)
        if how == "none":
            _log(f"gamepadspeak: {why}; the address is {url}")
        elif how == "browser":
            _log(f"gamepadspeak: opened in your browser: {why}")

    app = DeskApp(session, url)

    def stop_server():
        # shutdown() must not be called from the serving thread, which is why this runs
        # on the tray thread or a signal thread and never inline in a request handler.
        threading.Thread(target=server.shutdown, daemon=True).start()

    app.set_quit_hook(lambda: (stop_window(), stop_server(), session.shutdown()))
    # The page's Quit button must land in the same place as the tray's: the tray thread is
    # what keeps this process alive.
    session.quit_hook = app.quit

    reason = None
    if args.tray:
        display = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        if not display:
            reason = "no DISPLAY or WAYLAND_DISPLAY"
        elif os.environ.get("GAMEPADSPEAK_NO_TRAY"):
            reason = "GAMEPADSPEAK_NO_TRAY is set"

    if args.tray:
        refusal = run_tray(app, session, reason=reason)
        if refusal is not None:
            # Exactly one line, per the spec: a person who expected an icon deserves to
            # know where the app went, and a log that repeats this on every repaint is
            # noise. The server stays up and the URL above still works.
            _log(TRAY_UNAVAILABLE.format(reason=refusal, url=url))
            code = _wait_forever(session)
        else:
            code = 0
    else:
        code = _wait_forever(session)

    session.shutdown()
    try:
        server.server_close()
    except Exception:
        pass
    return code


if __name__ == "__main__":
    sys.exit(main())
