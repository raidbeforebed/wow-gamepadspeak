#!/usr/bin/env python3
"""The app window.

Runs as its own process and is launched with the **system** Python, not the bundled one,
because PyGObject and WebKit are compiled extensions that only exist for the distribution's
interpreter. That is the one place the AppImage cannot be self-contained, and it is the right
trade: bundling a browser engine would add several hundred megabytes to serve a page that the
desktop can already render natively.

If PyGObject or WebKit is missing the caller falls back to the default browser and says so,
because a missing window must not mean a missing app.

    window.py <url>

The process exits when the window is closed. The server and the tray keep running, so closing
the window is not closing the app; Quit lives in the page and in the tray.
"""
import os
import sys

# WebKit2GTK renders through a compositing and dmabuf path that hangs on some X11 drivers and
# on anything without a usable GPU surface: the window paints once and the session stops
# responding, which is a desktop lock-up rather than an app crash. Software rendering costs a
# status page nothing and removes that path entirely. Set before gi is imported, because
# WebKit reads these when it initialises.
os.environ.setdefault("WEBKIT_DISABLE_COMPOSITING_MODE", "1")
os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")
os.environ.setdefault("GDK_BACKEND", "x11")

PROFILE = "gamepadspeak"          # keeps the session (and its token) out of the main profile
DEFAULT_SIZE = (1120, 780)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: window.py <url>", file=sys.stderr)
        return 2
    url = argv[1]

    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import Gtk, GLib, WebKit2
    except (ImportError, ValueError) as exc:
        print(f"no window: {exc}", file=sys.stderr)
        return 3

    # A dark preference before the first frame, so the window does not flash white before
    # the page paints. The page itself sets its own colours.
    settings = Gtk.Settings.get_default()
    if settings is not None:
        try:
            settings.set_property("gtk-application-prefer-dark-theme", True)
        except Exception:
            pass

    # init_check rather than letting the first widget raise: a display that cannot host GTK
    # (no X server, an X session that refuses the connection, a broken GL stack) must fall
    # back to the browser, not print a traceback the caller swallows.
    ok, argv = Gtk.init_check(sys.argv)
    if not ok:
        print("no window: GTK could not open a display", file=sys.stderr)
        return 4

    window = Gtk.Window(title="GamepadSpeak")
    window.set_default_size(*DEFAULT_SIZE)
    window.set_icon_name(PROFILE)

    header = Gtk.HeaderBar()
    header.set_show_close_button(True)
    header.props.title = "GamepadSpeak"
    header.props.subtitle = "controller speech for World of Warcraft"
    window.set_titlebar(header)

    web = WebKit2.WebView()
    manager = web.get_context().get_website_data_manager() if hasattr(web, "get_context") else None
    if manager is not None:
        try:
            manager.set_persistent_credential_storage_enabled(False)
        except Exception:
            pass
    web.load_uri(url)
    window.add(web)
    window.connect("destroy", Gtk.main_quit)
    window.show_all()

    # The window is the app's face, so give it focus rather than leaving it behind whatever
    # the user was looking at when the tray icon was clicked.
    window.present()
    Gtk.main()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
