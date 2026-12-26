"""Voice and hand gestures while VacuumTube (YouTube) is on screen.

The helper (serve.py) hands every voice / gesture command to `handle` first. When VacuumTube is the
window in front, the command is turned into the matching key press or volume change there; otherwise
`handle` answers NOT_MINE and the command goes to the Media Center app as always.

Only VacuumTube's own volume is changed (the slider it has in Windows' volume mixer), never the PC's.
Python standard library only. Windows only; anywhere else nothing is ever "in front".
"""
import ctypes
import os
import sys
import threading
import time
import uuid
from ctypes import wintypes

NOT_MINE = object()
EXE = "vacuumtube.exe"
WIN = sys.platform == "win32"

WM_CLOSE, WM_KEYDOWN, WM_KEYUP = 0x0010, 0x0100, 0x0101
VK_RETURN, VK_ESCAPE, VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN, VK_PLAY = 0x0D, 0x1B, 0x25, 0x26, 0x27, 0x28, 0xB3
EXTENDED = {VK_LEFT, VK_UP, VK_RIGHT, VK_DOWN, VK_PLAY}

# action -> (key, how many times)
KEYS = {
    "up": (VK_UP, 1), "down": (VK_DOWN, 1), "left": (VK_LEFT, 1), "right": (VK_RIGHT, 1),
    "select": (VK_RETURN, 1), "enter": (VK_RETURN, 1), "ok": (VK_RETURN, 1),
    "back": (VK_ESCAPE, 1), "previousmenu": (VK_ESCAPE, 1),
    "playpause": (VK_PLAY, 1), "play": (VK_PLAY, 1), "pause": (VK_PLAY, 1),
    "pageup": (VK_UP, 3), "pagedown": (VK_DOWN, 3),
}

# Skipping uses the fast forward / rewind keys of a TV remote (the arrows would move along the buttons
# under the video instead). The first press only opens the timeline, each one after that moves 10
# seconds, and play makes it jump there.
VK_FORWARD, VK_REWIND = 0xE4, 0xE3
SKIPS = {"stepforward": (VK_FORWARD, 3), "stepback": (VK_REWIND, 1),   # 30 seconds on, 10 back
         "fastforward": (VK_FORWARD, 6), "rewind": (VK_REWIND, 3)}     # a minute on, 30 seconds back

if WIN:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32")
    ENUM_CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [ENUM_CB, wintypes.LPARAM]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.GetForegroundWindow.restype = wintypes.HWND
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]


# ---------------------------------------------------------------- the window
def _exe_of(pid):
    h = kernel32.OpenProcess(0x1000, False, pid)  # just enough access to read its name
    if not h:
        return ""
    try:
        buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        ok = kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
        return os.path.basename(buf.value).lower() if ok else ""
    finally:
        kernel32.CloseHandle(h)


def _title(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, 256)
    return buf.value


def find_windows():
    """(VacuumTube's window or None, whether it's the window you're using). VacuumTube ignores keys
    while another window is active, so then commands go to the Media Center as always."""
    if not WIN:
        return None, False
    found = []

    def each(hwnd, _):
        if user32.IsWindowVisible(wintypes.HWND(hwnd)) and _title(hwnd):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
            if _exe_of(pid.value) == EXE:
                found.append(hwnd)
        return True

    user32.EnumWindows(ENUM_CB(each), 0)
    active = user32.GetForegroundWindow()
    if active in found:
        return active, True
    return (found[0] if found else None), False


def press(hwnd, vk, times=1):
    """The key goes straight to VacuumTube's window, so it never lands in another program."""
    scan = user32.MapVirtualKeyW(vk, 0) << 16
    ext = 1 << 24 if vk in EXTENDED else 0
    for i in range(times):
        if i:
            time.sleep(0.12)
        user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 1 | scan | ext)
        time.sleep(0.05)
        user32.PostMessageW(hwnd, WM_KEYUP, vk, 1 | scan | ext | (1 << 30) | (1 << 31))


# ---------------------------------------------------------------- its sound (Windows' volume mixer)
def _guid(s):
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(s).bytes_le)


def _call(obj, slot, *args):
    """Call method number `slot` of a Windows COM object."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    kinds = [type(a) if isinstance(a, ctypes._SimpleCData) else ctypes.c_void_p for a in args]
    hr = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *kinds)(vtbl[slot])(obj, *args)
    if hr < 0:
        raise OSError(f"audio call failed ({hr & 0xFFFFFFFF:#x})")
    return hr


def _release(obj):
    if obj:
        vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(obj)


def _each_sound(fn):
    """Runs fn(volume object, session object) for each sound stream VacuumTube has; returns the answers."""
    out, held = [], []

    def got(obj, slot, *args):
        p = ctypes.c_void_p()
        _call(obj, slot, *args, ctypes.byref(p))
        held.append(p)
        return p

    started = ole32.CoInitializeEx(None, 0) >= 0
    try:
        enum = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(_guid("BCDE0395-E52F-467C-8E3D-C4579291692E"), None, 23,
                                    _guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), ctypes.byref(enum))
        if hr < 0:
            return out
        held.append(enum)
        device = got(enum, 4, ctypes.c_int(0), ctypes.c_int(1))
        manager = got(device, 3, _guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"), ctypes.c_ulong(23), ctypes.c_void_p())
        sessions = got(manager, 5)
        n = ctypes.c_int()
        _call(sessions, 3, ctypes.byref(n))
        for i in range(n.value):
            ctl = got(sessions, 4, ctypes.c_int(i))
            ctl2 = got(ctl, 0, _guid("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D"))
            pid = ctypes.c_ulong()
            _call(ctl2, 14, ctypes.byref(pid))
            if pid.value and _exe_of(pid.value) == EXE:
                out.append(fn(got(ctl, 0, _guid("87CE5498-68D6-44E5-9215-6DA47EF883D8")), ctl2))
    except OSError as e:
        print(f"[vacuumtube] {e}")
    finally:
        for p in reversed(held):
            _release(p)
        if started:
            ole32.CoUninitialize()
    return out


def sound():
    """{"volume": 0-100, "muted": bool, "playing": bool}, or None while it has no sound stream."""
    def read(vol, ctl):
        level, mute, state = ctypes.c_float(), ctypes.c_int(), ctypes.c_int()
        _call(vol, 4, ctypes.byref(level))
        _call(vol, 6, ctypes.byref(mute))
        _call(ctl, 3, ctypes.byref(state))
        return round(level.value * 100), bool(mute.value), state.value == 1

    got = _each_sound(read)
    if not got:
        return None
    return {"volume": max(g[0] for g in got), "muted": all(g[1] for g in got), "playing": any(g[2] for g in got)}


def _pause_if_heard(hwnd):
    """For "stop": the play key switches between play and pause, so only press it while there's really
    sound (Windows goes on saying "playing" for some seconds after a pause)."""
    def peak(vol, ctl):
        meter, p = ctypes.c_void_p(), ctypes.c_float()
        _call(ctl, 0, _guid("C02216F6-8C67-4B5B-9D00-D008E73E0064"), ctypes.byref(meter))
        try:
            _call(meter, 3, ctypes.byref(p))
        finally:
            _release(meter)
        return p.value

    for _ in range(8):
        if any(x > 0.0001 for x in _each_sound(peak)):
            press(hwnd, VK_PLAY)
            return
        time.sleep(0.06)


def set_volume(level):
    level = max(0, min(100, int(level)))
    return bool(_each_sound(lambda vol, ctl: _call(vol, 3, ctypes.c_float(level / 100.0), ctypes.c_void_p())))


def set_mute(on):
    return bool(_each_sound(lambda vol, ctl: _call(vol, 5, ctypes.c_int(1 if on else 0), ctypes.c_void_p())))


# ---------------------------------------------------------------- commands
# While the assistant listens it turns the sound down, then puts it back. If VacuumTube closes in
# between, Windows would remember the low level for next time, so the level to put back is kept here.
_duck = {"original": None}
_lock = threading.Lock()


def _restore():
    if _duck["original"] is not None and set_volume(_duck["original"]):
        _duck["original"] = None


def opened():
    """VacuumTube was just started: put back a level that couldn't be restored before it closed."""
    def later():
        end = time.time() + 180  # its sound stream only appears once something plays
        while time.time() < end and _duck["original"] is not None:
            time.sleep(2)
            with _lock:
                _restore()

    if _duck["original"] is not None:
        threading.Thread(target=later, daemon=True).start()


def handle(method, params):
    """The answer to a voice / gesture command, or NOT_MINE when it's for the Media Center."""
    if not WIN:
        return NOT_MINE
    target = params.get("target")  # the assistant says whose volume it is putting back
    if method == "Application.SetVolume" and target == "app":
        return NOT_MINE
    if method not in ("Input.ExecuteAction", "Application.GetProperties", "Application.SetVolume",
                      "Player.GetItem", "Player.Stop", "Application.CloseVacuumTube"):
        return NOT_MINE
    hwnd, front = find_windows()
    with _lock:
        if method == "Application.CloseVacuumTube":
            if not hwnd:
                return {"ok": False, "error": "YouTube isn't open."}
            _restore()
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            return {"ok": True}
        if method == "Application.SetVolume" and target == "vacuumtube":
            level = int(params.get("volume", 0))
            if params.get("original") is not None:
                _duck["original"] = int(params["original"])  # turning down for a moment
                return {"ok": set_volume(level)}
            _duck["original"] = level  # putting back
            _restore()
            return {"ok": True}
        if not front:
            return NOT_MINE
        if method == "Player.Stop":
            _pause_if_heard(hwnd)
            return NOT_MINE  # the Media Center stops too, as before
        if method == "Player.GetItem":
            s = sound()
            return {"playing": bool(s and s["playing"]), "mode": "vacuumtube", "title": "YouTube"}
        if method == "Application.GetProperties":
            s = sound() or {"volume": 100, "muted": False}
            return {"volume": s["volume"], "muted": s["muted"], "target": "vacuumtube"}
        if method == "Application.SetVolume":
            _duck["original"] = None  # you asked for this level: it's the one to keep
            return {"ok": set_volume(params.get("volume", 0))}
        action = str(params.get("action") or "").lower().replace(" ", "")
        if action == "mute":
            s = sound()
            return {"ok": bool(s) and set_mute(not s["muted"])}
        if action == "stop":
            _pause_if_heard(hwnd)
            return {"ok": True}
        if action in KEYS:
            press(hwnd, *KEYS[action])
            return {"ok": True}
        if action in SKIPS:
            key, tens = SKIPS[action]
            press(hwnd, key, tens + 1)
            time.sleep(0.4)
            press(hwnd, VK_PLAY)
            return {"ok": True}
        return {"ok": False}  # channel up, info…: nothing to do in YouTube, and not for the app behind it


if __name__ == "__main__":  # trying it by hand: python tools\vacuumtube.py [action]
    print("window, in front:", find_windows(), "sound:", sound())
    if len(sys.argv) > 1:
        print(handle("Input.ExecuteAction", {"action": sys.argv[1]}))
