"""A StatusNotifier-less X11 system tray icon: the window, the dock, the click, the menu.

Why this file exists, and why it does not use pystray for the icon:

pystray 0.19.5 ships three Linux backends and none of them can do what the spec asks for
on a plain X11 session.

* ``_xorg`` has ``HAS_MENU = False``: "Menus are not supported on X". It draws a 24x26 icon
  and calls the default action on a click, with no popup. Worse, its icon window is created
  with ``event_mask = ExposureMask | StructureNotifyMask`` and never ``ButtonPressMask``, so
  its ``_on_button_press`` handler is unreachable and the default action never fires either.
  Measured here: a real XTest click on a docked icon produces no callback.
* ``_appindicator`` needs ``gi`` (PyGObject) plus an AppIndicator GIR typelib. Those are
  compiled against one interpreter's ABI, so the AppImage's bundled CPython cannot import
  them, and bundling them is exactly the "bundled native libs fight the host" trap the spec
  says to avoid.
* ``_gtk`` needs ``gi`` and a GTK main loop, same problem, and additionally a host tray host.

So the icon is drawn here, with python-xlib, which is pure Python and already a pystray
dependency. The protocol is small and old: own the ``_NET_SYSTEM_TRAY_S<n>`` selection
somebody else already owns by sending it a ``SYSTEM_TRAY_REQUEST_DOCK`` client message, and
the tray host reparents and resizes this window. The menu is a tkinter toplevel, because Tk
ships inside the bundled CPython.

Invariants this module protects:

* **A click on the icon always reaches this process.** The window's event mask includes
  ``ButtonPressMask``, which is the specific thing pystray's backend omits.
* **A tray that cannot dock is reported, not hidden.** ``probe()`` answers whether a systray
  host exists at all, so the caller can log one line and carry on rather than showing an icon
  nobody can see. GNOME without an extension has no host: that is a supported configuration.
* **No host toolkit is required.** python-xlib and tkinter both come from the bundled
  interpreter and the bundled wheels.

This is the X11 path only. On Wayland there is no X11 tray to own, and the caller's
degradation line covers it. A port to another platform replaces this file, the same way
``helper/desktop_x11.py`` is the single desktop-aware module on the engine side.
"""

from __future__ import annotations

import sys
import threading
from typing import Callable

#: The selection a system tray host owns, per X screen. The tray protocol's whole entry point.
_TRAY_SELECTION = "_NET_SYSTEM_TRAY_S%d"
_TRAY_OPCODE = "_NET_SYSTEM_TRAY_OPCODE"
_TRAY_REQUEST_DOCK = 0
_XEMBED_INFO = "_XEMBED_INFO"
_XEMBED_VERSION = 0
_XEMBED_MAPPED = 1 << 0


def probe():
    """Is there a system tray host to dock into? Returns (display, reason).

    ``reason`` is None when a tray is available. The caller logs it once and keeps the app
    running either way: the tray is a convenience, never the only way in.
    """
    try:
        import Xlib.display
    except Exception as exc:  # the wheel is bundled, so this means a broken image
        return None, f"python-xlib is not available: {exc}"
    try:
        display = Xlib.display.Display()
    except Exception as exc:
        return None, f"no X display: {exc}"
    try:
        selection = _TRAY_SELECTION % display.get_default_screen()
        owner = display.get_selection_owner(display.intern_atom(selection))
        if owner is None or owner == 0:
            return display, f"no system tray host owns {selection}"
        return display, None
    except Exception as exc:
        return display, f"could not query {_TRAY_SELECTION}: {exc}"


class TrayIcon:
    """One docked icon. `run()` blocks on its own event loop; call `stop()` from a thread."""

    def __init__(self, display, title, png_path, size=24):
        # When no display is passed in, run() opens and owns one. Ownership decides whether
        # closing is this object's business.
        self._owns_display = display is None
        self.display = display
        self.title = title
        self.png_path = png_path
        self.size = int(size)
        self._window = None
        self._tray_owner = None
        self._gc = None
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._draw_failed = False
        self.on_activate: "Callable[[], None] | None" = None
        self.on_right_click: "Callable[[], None] | None" = None

    # --- setup ---------------------------------------------------------------

    def _create_window(self):
        from Xlib import X

        screen = self.display.screen()
        window = screen.root.create_window(
            0, 0, self.size, self.size, 0, screen.root_depth,
            # ButtonPressMask is the whole point of not using pystray: without it the click
            # never arrives and the menu cannot be opened.
            event_mask=X.ExposureMask | X.ButtonPressMask | X.ButtonReleaseMask
            | X.StructureNotifyMask,
            window_class=X.InputOutput,
        )
        window.set_wm_name(self.title)
        window.set_wm_class(f"{self.title}SystemTrayIcon", self.title)
        # Both min and preferred size: a tray host sizes the embedded window from the size
        # hints, and honouring only min_width/min_height with no PSize leaves a 1 pixel wide
        # slot, which is what happened first. The square is the icon's natural shape.
        window.set_wm_normal_hints(
            flags=Xutil_flags(),
            min_width=self.size, min_height=self.size,
            width=self.size, height=self.size,
        )
        xembed = self.display.intern_atom(_XEMBED_INFO)
        window.change_property(xembed, xembed, 32, [_XEMBED_VERSION, _XEMBED_MAPPED])
        self._gc = window.create_gc()
        return window

    def _dock(self):
        from Xlib import X
        from Xlib.protocol import event

        selection = self.display.intern_atom(_TRAY_SELECTION % self.display.get_default_screen())
        owner = self.display.get_selection_owner(selection)
        if owner is None or owner == 0:
            return False
        self._tray_owner = owner
        manager = self.display.create_resource_object("window", owner.id)
        manager_id = int(manager.id)
        # Sent with display.send_event, not window.send_event, and with CurrentTime as the
        # first data word. The tray protocol's data starts at l1; omitting the timestamp
        # shifts every field by one and the host silently ignores the request, which looks
        # exactly like a tray host that does not support docking.
        self.display.send_event(
            manager,
            event.ClientMessage(
                type=X.ClientMessage,
                client_type=self.display.intern_atom(_TRAY_OPCODE),
                window=manager_id,
                data=(32, (X.CurrentTime, _TRAY_REQUEST_DOCK, self._window.id, 0, 0)),
            ),
            event_mask=X.NoEventMask,
        )
        # Get destroy notifications so a tray host that goes away can be noticed rather than
        # leaving a window pointing at nothing.
        manager.change_attributes(event_mask=X.StructureNotifyMask)
        self.display.flush()
        return True

    # --- drawing --------------------------------------------------------------

    def _draw(self):
        """Paint the icon into the window at whatever size the host gave it."""
        if self._window is None or self._gc is None:
            return
        try:
            geometry = self._window.get_geometry()
            width, height = int(geometry.width), int(geometry.height)
        except Exception:
            return
        if width < 1 or height < 1:
            return
        try:
            from PIL import Image

            image = Image.open(self.png_path)
            image.load()
            image = image.convert("RGBA").resize((width, height))
            # The mark is drawn on an opaque plate, so a composited pixel is the pixel. Where
            # the plate's rounded corner leaves the PNG transparent, the tray background shows
            # through, which is what a rounded icon should do.
            background = Image.new("RGB", (width, height), (13, 15, 18))
            background.paste(image, (0, 0), image)
            # put_pil_image, not put_image: it computes the byte order, scanline padding and
            # depth from the display's own info. Hand-rolling those arguments produced a
            # BadMatch from the X server for every frame, which is silent unless logged and
            # leaves the icon painted once and never again.
            self._window.put_pil_image(self._gc, 0, 0, background)
            self.display.flush()
        except Exception as exc:
            # A failed repaint must not kill the icon: the menu still works, and a blank
            # square is better than a tray that stops answering. One line, then quiet: a
            # per-expose traceback would flood the log.
            if not self._draw_failed:
                self._draw_failed = True
                print(f"gamepadspeak: the tray icon could not be painted: {exc}",
                      file=sys.stderr, flush=True)

    # --- events ---------------------------------------------------------------

    def run(self):
        # The icon opens its OWN display connection. Xlib's default error handler acts on the
        # display that raised the error, and a shared display meant an unhandled X error here
        # - a BadDrawable while our window was being destroyed at shutdown - called
        # sys.exit() on whichever thread happened to hold the lock. That is how the app
        # vanished on 2026-11-24: the tray icon died, the process followed it, and the window
        # went with it while the person was mid-session. A separate connection also keeps this
        # thread's reads from stealing events meant for the rest of the app.
        if self._owns_display:
            try:
                import Xlib.display

                self.display = Xlib.display.Display()
            except Exception as exc:  # noqa: BLE001
                print(f"gamepadspeak: the tray icon could not open a display: {exc}",
                      file=sys.stderr, flush=True)
                return
        from Xlib import X

        self._window = self._create_window()
        self._window.map()
        self.display.flush()
        self._dock()
        self._draw()

        while not self._stopping.is_set():
            try:
                pending = self.display.pending_events()
            except Exception:
                break
            if not pending:
                # The display is blocking, so wait for one event rather than spinning.
                try:
                    self.display.next_event()
                except Exception:
                    break
                continue
            self._handle(self.display.next_event())

    def _handle(self, ev):
        from Xlib import X

        kind = ev.type
        if kind == X.Expose and getattr(ev, "window", None) is not None:
            if ev.window.id == self._window.id:
                self._draw()
        elif kind == X.ConfigureNotify:
            if ev.window.id == self._window.id:
                self._draw()
        elif kind == X.ButtonRelease:
            if ev.detail == 1 and self.on_activate is not None:
                self.on_activate()
            elif ev.detail == 3 and self.on_right_click is not None:
                self.on_right_click()

    def start(self):
        self._thread = threading.Thread(target=self.run, name="gamepadspeak-tray", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self):
        """Stop the icon and release what it owns. Never raises.

        Every step is best-effort on purpose: this runs on the shutdown path, where an
        exception either aborts the rest of the teardown or, worse, comes back through Xlib's
        error handling and exits the process.
        """
        self._stopping.set()
        try:
            if self._gc is not None:
                self._gc.free()
                self._gc = None
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._window is not None:
                self._window.destroy()
                self._window = None
                self.display.flush()
        except Exception:  # noqa: BLE001
            pass
        if self._owns_display:
            # Only a connection this icon opened. Closing one someone else owns produced the
            # BadResource that started this.
            try:
                self.display.close()
            except Exception:  # noqa: BLE001
                pass


def Xutil_flags():
    """``PPosition | PSize | PMinSize``, spelled here so the import stays local."""
    from Xlib import Xutil

    return Xutil.PPosition | Xutil.PSize | Xutil.PMinSize
