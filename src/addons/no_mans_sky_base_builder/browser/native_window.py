"""Keep a new Blender window above the one it was opened from, at a given size.

Blender's Python API can't size a window or keep it on top, so this talks to
the OS:

- Windows: wm.window_new already makes the new window owned by the current
  one, which Windows keeps above it. Only the size is set here. Unlike a
  macOS child window, an owned window moves and resizes on its own, so
  ownership doesn't slow dragging. What does is Blender redrawing on every
  step, which gpu_grid's move frame handles.
- macOS: the new NSWindow gets the floating window level and hides while
  Blender isn't the active app, like a tool palette. It isn't made a child
  window: AppKit moves child windows on Blender's main thread, so dragging
  one only updates as often as Blender's loop runs (about 10 times a second).
- Linux on X11: the new window is marked transient for the current one, as
  Blender does for its own dialogs.
- Linux on native Wayland: only Blender's own connection can set a parent,
  so there is no backend. snapshot() returns None and the caller falls back.

Usage: take snapshot() before wm.window_new, then pass it to adopt_new_window().
"""

import ctypes
import ctypes.util
import os
import sys

import bpy


# Windows ---
class _Win32:
    def __init__(self):
        from ctypes import wintypes

        self.wintypes = wintypes
        user32 = ctypes.windll.user32
        # Declared so 64 bit HWNDs aren't truncated to int.
        user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL]
        user32.MoveWindow.restype = wintypes.BOOL
        user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        user32.GetDpiForWindow.restype = wintypes.UINT
        self.user32 = user32

    def windows(self):
        """(parent, handles): handles is every visible top level window of this process."""
        wintypes, user32 = self.wintypes, self.user32
        pid = ctypes.windll.kernel32.GetCurrentProcessId()
        handles = set()

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def on_window(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                window_pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
                if window_pid.value == pid:
                    handles.add(int(hwnd))
            return True

        user32.EnumWindows(on_window, 0)
        # Blender already gave the new window its owner.
        return None, handles

    def adopt(self, _parent, hwnd, width, height):
        wintypes, user32 = self.wintypes, self.user32
        handle = wintypes.HWND(hwnd)
        rect = wintypes.RECT()
        if not user32.GetWindowRect(handle, ctypes.byref(rect)):
            return False
        scale = bpy.context.preferences.system.ui_scale * (user32.GetDpiForWindow(handle) or 96) / 96
        return bool(user32.MoveWindow(handle, rect.left, rect.top, int(width * scale), int(height * scale), True))


# macOS ---
class _NSSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


NS_FLOATING_WINDOW_LEVEL = 3
NS_WINDOW_COLLECTION_BEHAVIOR_FULL_SCREEN_AUXILIARY = 1 << 8


class _Cocoa:
    def __init__(self):
        path = ctypes.util.find_library("objc")
        if not path:
            raise OSError("libobjc not found")
        objc = ctypes.cdll.LoadLibrary(path)
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        self.objc = objc
        self.msg_send_address = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
        self.prototypes = {}

    def send(self, restype, receiver, selector, *args):
        """objc_msgSend called through an exact prototype. args are (ctype, value) pairs.

        It has to be cast per signature: called as a varargs function it reads
        the wrong registers on arm64.
        """
        argtypes = tuple(ctype for ctype, _ in args)
        key = (restype, argtypes)
        function = self.prototypes.get(key)
        if function is None:
            prototype = ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)
            function = self.prototypes[key] = prototype(self.msg_send_address)
        return function(receiver, self.objc.sel_registerName(selector), *(value for _, value in args))

    def windows(self):
        app = self.send(ctypes.c_void_p, self.objc.objc_getClass(b"NSApplication"), b"sharedApplication")
        if not app:
            return None, set()
        parent = self.send(ctypes.c_void_p, app, b"keyWindow") or self.send(ctypes.c_void_p, app, b"mainWindow")
        array = self.send(ctypes.c_void_p, app, b"windows")
        count = self.send(ctypes.c_ulong, array, b"count") if array else 0
        handles = {self.send(ctypes.c_void_p, array, b"objectAtIndex:", (ctypes.c_ulong, index)) for index in range(count)}
        handles.discard(None)
        return parent, handles

    def adopt(self, parent, window, width, height):
        if parent and parent != window:
            # Above Blender's windows, and out of the way when another app is active.
            self.send(None, window, b"setLevel:", (ctypes.c_long, NS_FLOATING_WINDOW_LEVEL))
            self.send(None, window, b"setHidesOnDeactivate:", (ctypes.c_bool, True))
            # Lets it show over Blender in full screen, as Blender does for dialogs.
            self.send(None, window, b"setCollectionBehavior:", (ctypes.c_ulong, NS_WINDOW_COLLECTION_BEHAVIOR_FULL_SCREEN_AUXILIARY))
        # In points, so only Blender's UI scale applies.
        scale = bpy.context.preferences.system.ui_scale
        self.send(None, window, b"setContentSize:", (_NSSize, _NSSize(width * scale, height * scale)))
        return bool(parent)


# Linux, X11 ---
X_ANY_PROPERTY_TYPE = 0
X_SUCCESS = 0


class _X11:
    def __init__(self):
        if not os.environ.get("DISPLAY"):
            raise OSError("no X display")
        path = ctypes.util.find_library("X11")
        if not path:
            raise OSError("libX11 not found")
        x = ctypes.cdll.LoadLibrary(path)
        Window = Atom = ctypes.c_ulong
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x.XDefaultRootWindow.restype = Window
        x.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        x.XInternAtom.restype = Atom
        x.XGetWindowProperty.argtypes = [
            ctypes.c_void_p, Window, Atom, ctypes.c_long, ctypes.c_long, ctypes.c_int, Atom,
            ctypes.POINTER(Atom), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p),
        ]
        x.XGetWindowProperty.restype = ctypes.c_int
        x.XFree.argtypes = [ctypes.c_void_p]
        x.XSetTransientForHint.argtypes = [ctypes.c_void_p, Window, Window]
        x.XResizeWindow.argtypes = [ctypes.c_void_p, Window, ctypes.c_uint, ctypes.c_uint]
        self.x = x

    def _property(self, display, window, name):
        """A 32 bit property as a list of ints. Xlib hands those back as C longs."""
        x = self.x
        actual_type, actual_format = ctypes.c_ulong(), ctypes.c_int()
        count, remaining, data = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
        status = x.XGetWindowProperty(
            display, window, x.XInternAtom(display, name, 0), 0, 4096, 0, X_ANY_PROPERTY_TYPE,
            ctypes.byref(actual_type), ctypes.byref(actual_format), ctypes.byref(count),
            ctypes.byref(remaining), ctypes.byref(data),
        )
        if status != X_SUCCESS or not data.value:
            return []
        try:
            if actual_format.value != 32:
                return []
            return list(ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))[: count.value])
        finally:
            x.XFree(data)

    def _with_display(self, function):
        display = self.x.XOpenDisplay(None)
        if not display:
            raise OSError("could not open the X display")
        try:
            return function(display)
        finally:
            # Flushes the requests too.
            self.x.XCloseDisplay(display)

    def windows(self):
        def read(display):
            root = self.x.XDefaultRootWindow(display)
            pid = os.getpid()
            # Blender sets _NET_WM_PID on its windows. Under native Wayland
            # there are none, and the caller falls back.
            handles = {
                window for window in self._property(display, root, b"_NET_CLIENT_LIST")
                if self._property(display, window, b"_NET_WM_PID")[:1] == [pid]
            }
            active = self._property(display, root, b"_NET_ACTIVE_WINDOW")[:1]
            parent = active[0] if active and active[0] in handles else next(iter(handles), None)
            return parent, handles

        return self._with_display(read)

    def adopt(self, parent, window, width, height):
        # Blender's own DPI value: 72 at 1x, scaled by the system and its UI scale.
        scale = bpy.context.preferences.system.dpi / 72

        def apply(display):
            if parent and parent != window:
                self.x.XSetTransientForHint(display, window, parent)
            self.x.XResizeWindow(display, window, int(width * scale), int(height * scale))
            return bool(parent)

        return self._with_display(apply)


_backend = False


def _get_backend():
    """The backend for this platform, or None. Loaded once."""
    global _backend
    if _backend is False:
        try:
            if sys.platform == "win32":
                _backend = _Win32()
            elif sys.platform == "darwin":
                _backend = _Cocoa()
            elif sys.platform.startswith("linux"):
                _backend = _X11()
            else:
                _backend = None
        except (OSError, AttributeError, ImportError, ValueError):
            _backend = None
    return _backend


def snapshot():
    """This process' windows and the current one, to diff against after
    wm.window_new. None when the OS windows can't be reached."""
    backend = _get_backend()
    if backend is None:
        return None
    try:
        parent, handles = backend.windows()
    except (OSError, ValueError):
        return None
    if not handles:
        return None
    return parent, handles


def adopt_new_window(before, width, height, attempts=20):
    """Find the OS window opened since snapshot() returned `before`. Keep it
    above the parent window and size it to width x height (before scaling).

    Retries on a timer, as the OS window can lag a moment behind wm.window_new.
    """
    backend = _get_backend()
    parent, handles_before = before

    def adopt():
        nonlocal attempts
        try:
            new = backend.windows()[1] - handles_before
            if new:
                backend.adopt(parent, next(iter(new)), width, height)
                return None
        except (OSError, ValueError):
            return None
        attempts -= 1
        return 0.05 if attempts > 0 else None

    if adopt() is not None:
        bpy.app.timers.register(adopt, first_interval=0.05)
