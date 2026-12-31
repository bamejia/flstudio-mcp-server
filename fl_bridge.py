"""
MIDI link between the MCP server and the FL Studio controller script.

Reloaded by the reload_server tool, so anything that must survive a reload
(open MIDI ports, queues, the script log) is only created on first import.
"""
import contextlib
import ctypes
import itertools
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from pathlib import Path

import mido
from mido import Message

# Commands go to FL Studio on the loopMIDI port named "loopMIDI Port".
# Windows appends an index to port names, so match by prefix.
OUTPUT_PORT_NAME = 'loopMIDI Port'

# FL Studio sends replies back on the same loopMIDI port. A background listener
# (mido input callback) reads everything; our own outgoing messages show up
# there too, so it only keeps what FL Studio sends:
#   - CC 116/117 tempo replies -> tempo_replies queue (read by get_tempo)
#   - SysEx script output      -> fl_log buffer (read by get_fl_log)
#   - SysEx request replies    -> the waiting fl_request call
#
# SysEx frame, shared with the FL Studio script:
#   F0 7D <type> <msg id> <chunk hi> <chunk lo> <count hi> <count lo> <payload> F7
# 7D is the MIDI "non-commercial" manufacturer ID; the payload is a chunk of
# ASCII JSON, parsed once all of a message's chunks have arrived.
INPUT_PORT_NAME = 'loopMIDI Port'
SYSEX_ID = 0x7D
SYSEX_LOG = 0x01      # FL -> server: a print() line
SYSEX_REPLY = 0x02    # FL -> server: {"id", "ok", "result" | "error"}
SYSEX_HELLO = 0x03    # server -> itself: its process id (wait_until_heard)
SYSEX_REQUEST = 0x10  # server -> FL: {"id", "cmd", "args"}
SYSEX_CHUNK_SIZE = 200

# MIDI CCs for tempo
CC_TEMPO_MSB = 113       # Tempo BPM, high 7 bits
CC_TEMPO_LSB = 114       # Tempo BPM, low 7 bits (applies the tempo)
CC_TEMPO_REQUEST = 115   # Ask FL Studio for the current tempo
CC_TEMPO_REPLY_MSB = 116 # Reply from FL Studio: BPM * 10, high 7 bits
CC_TEMPO_REPLY_LSB = 117 # Reply from FL Studio: BPM * 10, low 7 bits

# State kept across reloads
if "tempo_replies" not in globals():
    tempo_replies = queue.Queue()
    fl_log = deque(maxlen=1000)  # (unix time, text)
    _partial_sysex = {}          # (type, msg id) -> {chunk index: bytes}
    _pending_replies = {}        # request id -> queue.Queue for its reply
    _sysex_msg_id = 0
    _sysex_lock = threading.Lock()  # keeps one message's chunks together if tools run concurrently
    _request_ids = itertools.count(1)
    output_port = None
    input_port = None
if "_loopmidi" not in globals():
    _loopmidi = None  # handle of the loopMIDI process our ports belong to
    _old_ports = []   # ports we've let go of

# loopMIDI is started automatically when its port is missing and it isn't running
# (it restores its saved ports on launch). Override the path with LOOPMIDI_EXE.
LOOPMIDI_EXE = os.environ.get("LOOPMIDI_EXE", r"C:\Program Files (x86)\Tobias Erichsen\loopMIDI\loopMIDI.exe")
LOOPMIDI_WAIT = 10  # seconds to wait for the port after starting loopMIDI

def loopmidi_pid():
    """loopMIDI's process id, None when it isn't running"""
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq loopMIDI.exe", "/NH", "/FO", "CSV"], stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout
    found = re.search(r'"loopMIDI\.exe","(\d+)"', out, re.IGNORECASE)
    return int(found[1]) if found else None

def start_loopmidi():
    """Start loopMIDI, minimized without taking focus, unless it's running (another server may have just
    started it). `start` leaves it without a parent process, so an app that ends this server with
    everything it started leaves the port to the others.
    Returns True once the port exists (waits up to LOOPMIDI_WAIT s)."""
    if not loopmidi_pid():
        if not Path(LOOPMIDI_EXE).exists():
            return False
        subprocess.Popen(f'cmd /c start "" /min "{LOOPMIDI_EXE}"', stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    end = time.time() + LOOPMIDI_WAIT
    while time.time() < end:
        if any(n.startswith(OUTPUT_PORT_NAME) for n in mido.get_output_names()):
            return True
        time.sleep(0.25)
    return False

def open_output_port():
    names = [n for n in mido.get_output_names() if n.startswith(OUTPUT_PORT_NAME)]
    if not names and start_loopmidi():
        names = [n for n in mido.get_output_names() if n.startswith(OUTPUT_PORT_NAME)]
    if not names:
        hint = "" if loopmidi_pid() else f" loopMIDI isn't running and couldn't be started ({LOOPMIDI_EXE})."
        raise FLStudioError(f"No MIDI output named '{OUTPUT_PORT_NAME}'.{hint} Available outputs: {mido.get_output_names()}")
    return mido.open_output(names[0])

# FL Studio hears its own replies too (one loopMIDI port both ways), and a message sent while it
# still takes in a long reply's echo can be lost: 3 in 4 requests sent at once after a whole Vital's
# get_plugin_params (310 chunks) timed out, 1 in 5 after 5 ms, none after 15 ms (2026-12-15). So a
# message waits until FL has had ECHO_WAIT per chunk of the last message it sent.
ECHO_WAIT = 0.0003  # s per chunk (310 chunks -> 93 ms, 6x the gap that sufficed)
_quiet_at = 0.0  # time.perf_counter() at which FL has taken in its last message's echo

def wait_for_echo():
    wait = _quiet_at - time.perf_counter()
    if wait > 0:
        time.sleep(wait)

def loopmidi_ended():
    """Whether the loopMIDI our ports came from is gone"""
    return bool(_loopmidi) and kernel32.WaitForSingleObject(_loopmidi, 0) == WAIT_OBJECT_0

def drop_ports():
    """Let go of both ports, so connect opens new ones. They're kept, neither used nor closed (Python closes
    what nothing refers to): after their loopMIDI has ended, or while FL sends, that can hang this server for good."""
    global output_port, input_port, _loopmidi
    _old_ports.extend((output_port, input_port))
    if _loopmidi:
        kernel32.CloseHandle(_loopmidi)
    output_port = input_port = _loopmidi = None

_heard_hello = threading.Event()

def wait_until_heard():
    """Newly opened ports lose what's sent in their first milliseconds (3 in 4 times), so send
    ourselves something until it comes back, 1 s at most"""
    _heard_hello.clear()
    hello = Message('sysex', data=[SYSEX_ID, SYSEX_HELLO, 0, 0, 0, 0, 1, *str(os.getpid()).encode()])
    for _ in range(100):
        output_port.send(hello)
        if _heard_hello.wait(0.01):
            return

def connect():
    """Open the ports that aren't open, or whose loopMIDI has ended"""
    global output_port, input_port, _loopmidi
    if loopmidi_ended():
        drop_ports()
    if output_port and input_port:
        return
    refuse_if_stopped()  # (a script started after the user's Esc)
    if output_port is None:
        output_port = open_output_port()
        _loopmidi = kernel32.OpenProcess(SYNCHRONIZE, False, loopmidi_pid() or 0)
    if input_port is None:
        input_port = open_input_port()
    if input_port:
        wait_until_heard()

def send(msg):
    """Send a MIDI message, reopening the ports once if they were dropped"""
    wait_for_echo()
    connect()
    try:
        output_port.send(msg)
    except Exception:
        drop_ports()
        connect()
        output_port.send(msg)

def on_fl_message(msg):
    try:
        if msg.type == 'control_change' and msg.control in (CC_TEMPO_REPLY_MSB, CC_TEMPO_REPLY_LSB):
            tempo_replies.put(msg)
        elif msg.type == 'sysex' and len(msg.data) >= 7 and msg.data[0] == SYSEX_ID:
            handle_sysex(msg.data)
    except Exception as e:
        print(f"Error handling MIDI from FL Studio: {type(e).__name__}: {e}", file=sys.stderr)

def handle_sysex(data):
    global _quiet_at
    msg_type, msg_id = data[1], data[2]
    index = (data[3] << 7) | data[4]
    count = (data[5] << 7) | data[6]
    key = (msg_type, msg_id)
    if index == 0:
        _partial_sysex[key] = {}  # message ids wrap around; drop any stale leftovers
    chunks = _partial_sysex.setdefault(key, {})
    chunks[index] = bytes(data[7:])
    if len(chunks) < count:
        return
    del _partial_sysex[key]
    if msg_type in (SYSEX_LOG, SYSEX_REPLY):  # FL's message, not an echo of ours
        _quiet_at = time.perf_counter() + ECHO_WAIT * count
    payload = json.loads(b''.join(chunks[i] for i in range(count)).decode('ascii'))
    if msg_type == SYSEX_LOG:
        fl_log.append((time.time(), str(payload)))
    elif msg_type == SYSEX_HELLO:
        if payload == os.getpid():
            _heard_hello.set()
    elif msg_type == SYSEX_REPLY:
        replies = _pending_replies.get(payload.get("id"))
        if replies is not None:
            replies.put(payload)

def open_input_port():
    names = [n for n in mido.get_input_names() if n.startswith(INPUT_PORT_NAME)]
    if not names:
        return None
    dropped = len(_old_ports)
    def heard(msg):
        if len(_old_ports) == dropped:  # else we've let go of this port, and the new one hears it too
            # Look the handler up on every message so a reloaded on_fl_message takes over
            sys.modules[__name__].on_fl_message(msg)
    return mido.open_input(names[0], callback=heard)

def ensure_listener():
    connect()
    return input_port is not None

def send_sysex(msg_type, obj):
    global _sysex_msg_id
    payload = json.dumps(obj).encode('ascii')  # json escapes non-ASCII, keeping every byte 7-bit
    chunks = [payload[i:i + SYSEX_CHUNK_SIZE] for i in range(0, len(payload), SYSEX_CHUNK_SIZE)] or [b'']
    count = len(chunks)
    with _sysex_lock:
        _sysex_msg_id = (_sysex_msg_id + 1) & 0x7F
        for index, chunk in enumerate(chunks):
            send(Message('sysex', data=[SYSEX_ID, msg_type, _sysex_msg_id,
                                        index >> 7, index & 0x7F, count >> 7, count & 0x7F, *chunk]))

class FLStudioError(Exception):
    pass

class StoppedByUser(Exception):
    """The user pressed Esc (not an FLStudioError, so nothing retries it or carries on)"""

STOPPED = ("Stopped: the user pressed Esc. Do nothing more in FL Studio (nor this again) until they say to continue; "
           "then call resume.")
STOP_FILE = Path(__file__).with_name("stopped.txt")  # there from the user's Esc until resume: every process sees it
heed_stops = True  # False in keyboard_listener: it only does what the user's own shortcuts ask

def note_stop():
    """The user pressed Esc: refuse_if_stopped raises from now on, in every process, until resume"""
    with contextlib.suppress(OSError):
        STOP_FILE.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))

def refuse_if_stopped():
    """Raise if the user's Esc stopped the tools. Not while an error is being handled: that puts things back"""
    if heed_stops and STOP_FILE.exists() and not sys.exc_info()[1]:
        raise StoppedByUser(STOPPED)

stop_pressed = threading.Event()  # set by block_input when the user presses Esc: the action stops at its next step

_stops_held = 0  # how many stop_later blocks run

@contextlib.contextmanager
def stop_later():
    """The user's Esc doesn't cut short what's inside (putting things back): it stops the tool after it"""
    global _stops_held
    _stops_held += 1
    try:
        yield
    finally:
        _stops_held -= 1

def stop_if_asked(held=False):
    """Raise StoppedByUser once if the user pressed Esc; what cleans up after it isn't stopped. held: also in
    a stop_later"""
    if stop_pressed.is_set() and (held or not _stops_held):
        stop_pressed.clear()
        raise StoppedByUser(STOPPED)

# --- What the user allows ------------------------------------------------------
# The user switches these in chat (set_permissions): taking focus (bringing FL to
# the front for a moment, for shortcut keys) is allowed unless they switch it off;
# the mouse only while they've switched it on. Saved next to this file, so restarts
# and reloads keep them; every focus or mouse action checks them first.
PERMISSIONS_FILE = Path(__file__).with_name("permissions.json")
PERMISSION_DEFAULTS = {"focus": True, "mouse": False}
PERMISSION_ERRORS = {
    "focus": "Taking focus is switched off (the user asked), so FL Studio can't come to the front. "
             "Ask the user to switch it back on.",
    "mouse": "Mouse use is switched off. Only the user can switch it on.",
}

def permissions():
    try:
        saved = json.loads(PERMISSIONS_FILE.read_text())
    except (OSError, ValueError):
        saved = {}
    return {name: bool(saved.get(name, default)) for name, default in PERMISSION_DEFAULTS.items()}

def save_permissions(**changes):
    current = dict(permissions(), **{k: bool(v) for k, v in changes.items() if v is not None})
    PERMISSIONS_FILE.write_text(json.dumps(current))
    return current

def require(*names):
    """Raise unless the user allows each of names ("focus", "mouse") and no full-screen game
    or app is open (refuse_if_full_screen)"""
    allowed = permissions()
    for name in names:
        if not allowed[name]:
            raise FLStudioError(PERMISSION_ERRORS[name])
    if names:
        refuse_if_full_screen()

EXPORT_FORM = "TWAVRenderForm"  # FL's export window

def exporting():
    """Whether FL's export window is open. FL answers no requests while it renders, and runs those
    sent meanwhile once it's done."""
    form = user32.FindWindowW(EXPORT_FORM, None)
    return bool(form and user32.IsWindowVisible(form))

def refuse_if_exporting():
    if exporting():
        raise FLStudioError("FL Studio is exporting (its export window is open): it answers nothing until that's done.")

def no_reply(timeout):
    """The error for a request FL Studio didn't answer in timeout seconds, with the likely reason"""
    windows, loopmidi = fl_windows(), loopmidi_pid()
    if not windows:
        why = "It isn't open."
    elif loopmidi and process_started(loopmidi) > process_started(window_process(windows[0][0])[0]):
        why = ("loopMIDI was started after FL, so FL may not use its port yet: ask the user to press "
               "\"Refresh device list\" in FL's MIDI settings (F10).")
    else:
        why = (f"Check in FL's MIDI settings (F10) that '{INPUT_PORT_NAME}' is enabled as input and output with the same "
               "port number, and that the Test Controller script is loaded and up to date.")
    return FLStudioError(f"No reply from FL Studio within {timeout}s. {why}")

def fl_request(cmd, timeout=10.0, **args):
    """Run a command in the FL Studio script and return its result"""
    stop_if_asked()
    refuse_if_exporting()
    if not ensure_listener():
        raise FLStudioError(f"No MIDI input named '{INPUT_PORT_NAME}'. Available inputs: {mido.get_input_names()}")
    request_id = next(_request_ids)
    replies = _pending_replies[request_id] = queue.Queue()
    try:
        send_sysex(SYSEX_REQUEST, {"id": request_id, "cmd": cmd, "args": args})
        try:
            reply = replies.get(timeout=timeout)
        except queue.Empty:
            raise no_reply(timeout) from None
    finally:
        del _pending_replies[request_id]
    if not reply["ok"]:
        raise FLStudioError(reply["error"])
    return reply["result"]

# --- Piano roll notes ----------------------------------------------------------
# The controller script can't read piano roll notes, but a piano roll script can:
# ExportNotes.pyscript writes them to piano_roll_state.json in its own folder.
# Piano roll scripts only run from FL's menu or its "Run last script again"
# shortcut (Ctrl+Alt+Y), so the server focuses FL Studio, presses that shortcut
# and waits for a file carrying the request id it wrote to export_request.json.
FL_USER_DATA_DIR = Path(os.environ.get("FL_USER_DATA_DIR", Path.home() / "Documents" / "Image-Line" / "FL Studio"))
PIANO_ROLL_SCRIPTS_DIR = FL_USER_DATA_DIR / "Settings" / "Piano roll scripts"
EXPORT_REQUEST_FILE = PIANO_ROLL_SCRIPTS_DIR / "export_request.json"
EXPORT_STATE_FILE = PIANO_ROLL_SCRIPTS_DIR / "piano_roll_state.json"
FL_PROCESS_NAME = "fl64.exe"

VK_CONTROL, VK_MENU, VK_Y, VK_L = 0x11, 0x12, 0x59, 0x4C
VK_RETURN, VK_RIGHT, VK_UP, VK_ESCAPE, VK_R = 0x0D, 0x27, 0x26, 0x1B, 0x52
VK_SHIFT, VK_DOWN, VK_HOME, VK_END = 0x10, 0x28, 0x24, 0x23
VK_P = 0x50
MODIFIERS = VK_SHIFT, VK_CONTROL, VK_MENU, 0x5B, 0x5C  # (the last two: Windows keys)
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x0001, 0x0002
SW_RESTORE = 9
SW_SHOWMINNOACTIVE = 7  # minimize without taking focus
GW_HWNDPREV = 3  # the window just above, in the stacking order
GW_OWNER = 4
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0004, 0x0010
HWND_BOTTOM = 1
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x0008
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0

# Own DLL instances with explicit signatures, so 64-bit window handles aren't
# truncated and other ctypes users in the process are unaffected
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32")
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.GetForegroundWindow.restype = wintypes.HWND
user32.IsIconic.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.RedrawWindow.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.HRGN, wintypes.UINT]
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.GetDlgCtrlID.argtypes = [wintypes.HWND]
user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p, wintypes.UINT,
                                       wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
try:
    # Real pixels for window rectangles and the cursor on scaled displays (per-monitor v2)
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except (AttributeError, OSError):
    pass
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
user32.GetSystemDpiForProcess.argtypes = [wintypes.HANDLE]
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

def process_path(pid):
    """Program path of a process; '' if unknown (ended or not readable)"""
    process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return ""
    path = ctypes.create_unicode_buffer(1024)
    size = wintypes.DWORD(1024)
    found = kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size))
    kernel32.CloseHandle(process)
    return path.value if found else ""

def process_started(pid):
    """When a process started, in 100 ns since 1601; 0 if unknown"""
    process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return 0
    started, *others = (ctypes.c_ulonglong() for _ in range(4))
    kernel32.GetProcessTimes(process, *map(ctypes.byref, (started, *others)))
    kernel32.CloseHandle(process)
    return started.value

def window_process(hwnd):
    """(process id, program path) of the process that owns a window; path is '' if unknown"""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value, process_path(pid.value)

def is_fl_process(path):
    return path.lower().endswith("\\" + FL_PROCESS_NAME)

def fl_windows():
    """(handle, title) of FL Studio's visible top-level windows"""
    windows = []

    @WNDENUMPROC
    def check(hwnd, _):
        if user32.IsWindowVisible(hwnd) and is_fl_process(window_process(hwnd)[1]):
            title = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title, 512)
            windows.append((hwnd, title.value))
        return True

    user32.EnumWindows(check, 0)
    return windows

def focus_window(hwnd, accept=None, attempts=6):
    """Bring a window to the front; True once it (or any window in accept) is in
    front. Windows only lets the foreground app hand over focus, so briefly attach
    to its input queue while switching. That doesn't always work the first time,
    so retry, and after a few tries also tap Alt (which lifts Windows' lock)."""
    accept = set(accept or ()) | {hwnd}
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    for attempt in range(attempts):
        foreground_thread = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
        this_thread = kernel32.GetCurrentThreadId()
        user32.AttachThreadInput(this_thread, foreground_thread, True)
        try:
            if attempt >= 3:
                user32.keybd_event(VK_MENU, 0, 0, 0)
                user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            user32.AttachThreadInput(this_thread, foreground_thread, False)
        time.sleep(0.05)
        if user32.GetForegroundWindow() in accept:
            return True
        time.sleep(0.1)
    return False

def window_title(hwnd):
    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title, 512)
    return title.value

def visible_window_above(hwnd):
    """The nearest window above hwnd in the stacking order that is a normal window on
    screen (visible, not minimized, not owned by another, not always-on-top), or None.
    Hidden helper windows sit in the order too, so the window directly above often isn't one."""
    above = user32.GetWindow(hwnd, GW_HWNDPREV)
    while above:
        if (user32.IsWindowVisible(above) and not user32.IsIconic(above)
                and not user32.GetWindow(above, GW_OWNER)
                and not user32.GetWindowLongW(above, GWL_EXSTYLE) & WS_EX_TOPMOST):
            return above
        above = user32.GetWindow(above, GW_HWNDPREV)
    return None

def press_keys(*vks):
    """Press keys together (modifiers first), then release them in reverse order. Page
    Up..Delete (arrows, Home, End, Insert) go as extended keys: otherwise Windows takes them
    for numpad keys and drops a held Shift (Shift+Down then scrolls instead of moving)."""
    require_fl_in_front()
    flags = lambda vk: KEYEVENTF_EXTENDEDKEY if 0x21 <= vk <= 0x2E else 0
    for vk in vks:
        user32.keybd_event(vk, 0, flags(vk), 0)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, flags(vk) | KEYEVENTF_KEYUP, 0)

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        # Sized for the largest member (MOUSEINPUT), as SendInput expects
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
KEYEVENTF_UNICODE = 0x0004

def type_text(text):
    """Type text into the focused control as Unicode characters (any language, symbols).
    FL's name boxes dropped a Unicode space, so spaces go as the Space key."""
    require_fl_in_front()
    for char in text:
        if char == " ":
            press_keys(0x20)
            time.sleep(0.01)
            continue
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            event = INPUT(type=1)  # INPUT_KEYBOARD
            event.ki = KEYBDINPUT(0, ord(char), flags, 0, 0)
            user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT))
        time.sleep(0.01)

def press_ctrl_alt_y():
    press_keys(VK_CONTROL, VK_MENU, VK_Y)

def fl_main_window():
    """(FL's main window, handles of all its windows). FL's main window is titled
    "... FL Studio 20xx"; FL also has untitled helper windows. Detached editors like the
    piano roll are windows owned by it: they move with it in the stacking order, FL routes
    shortcuts to whichever of them it has focused, and the piano roll window is recreated
    when it's reopened, so its handle can't be kept."""
    windows = fl_windows()
    if not windows:
        raise FLStudioError("Couldn't find FL Studio's window. Is FL Studio running?")
    unowned = [(hwnd, title) for hwnd, title in windows if not user32.GetWindow(hwnd, GW_OWNER)]
    main = (next((hwnd for hwnd, title in unowned if "fl studio" in title.lower()), None)
            or (unowned or windows)[0][0])
    return main, {hwnd for hwnd, _ in windows}

WH_KEYBOARD_LL, WH_MOUSE_LL, WM_QUIT, WM_TIMER = 13, 14, 0x12, 0x113
ESC_PRESSED, ACTION_ENDED = 0x8000, 0x8001  # (WM_APP on) block_input's own messages
ESC_WATCH = 2.0  # seconds: an Esc this soon after an action counts if the next one blocks the input by then
HOOK_RENEWAL = 2.0  # seconds: Windows drops a hook that answers too late without telling, so they're set anew
RELEASES = {0x101, 0x105, 0x202, 0x205, 0x208, 0x20C}  # WM_(SYS)KEYUP, WM_L/R/M/XBUTTONUP
INJECTED = {WH_KEYBOARD_LL: (8, 0x10), WH_MOUSE_LL: (12, 1)}  # where a hook's event has its flags, and the bit
HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.argtypes = user32.GetMessageW.argtypes + [wintypes.UINT]
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

TYPING_GAP = 0.4  # seconds: with another key this soon before or after it, a P is part of what the user was typing
PAUSED_HINT = "Paused: press P in FL Studio to go on (then Esc stops it)"
_pause_at = None  # time.monotonic() of the user's P while their input was blocked: pause_here heeds it
_paused = threading.Event()  # their input is free until their next P in FL, which sets _go_on
_go_on = threading.Event()
_blocks = 0  # how many input_blocked blocks run
_pauses, _left_at = 0, None  # pauses so far; where the user had the mouse as the last one ended (cursor_kept)
_on_pause = []  # called as a pause begins (uncovered shows what it hid)

def goes_on():
    """Whether a P pressed now, during a pause, ends it: without Ctrl, Alt, Shift or Windows key, FL in front, and not
    in a box of FL's (its other windows are disabled then, or it's its box for names)"""
    return (not any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in MODIFIERS) and fl_is_in_front()
            and class_name(user32.GetForegroundWindow()) != "TNameEditForm"
            and bool(user32.IsWindowEnabled(fl_main_window()[0])))

def block_input(ready, released, ended, stops):
    """Thread body: swallow the user's mouse and keyboard until released (an Event) is set, and set it when they
    press Esc: that one is swallowed, noted for every process (note_stop) and sets stop_pressed (if stops). Their P
    (if stops) asks for a pause (_pause_at), another one takes that back; while _paused only a P that goes_on is
    swallowed. After ACTION_ENDED (answered with ended, an Event) it only watches for Esc, for ESC_WATCH seconds or
    until WM_QUIT (the next action blocks the input now): an Esc in such a short gap is noted then, any other is the
    user's own.
    ready: a queue that gets (thread id, whether both hooks are in). Injected events (the tools' own) pass, and so do
    key and button releases, so nothing stays held down. Windows drops the hooks if the process ends."""
    thread_id = kernel32.GetCurrentThreadId()
    esc_held = stopped = esc_in_gap = p_held = False
    key_at = time.monotonic()  # the user's last key (they may be typing as this starts)
    p_up_at = -TYPING_GAP  # when they let go of the P that paused or went on

    def swallow(kind, message, event):
        """Whether to drop this event of the user's"""
        nonlocal esc_held, stopped, esc_in_gap, p_held, key_at, p_up_at
        global _pause_at
        locked = not released.is_set()
        key = wintypes.DWORD.from_address(event).value if kind == WH_KEYBOARD_LL else None
        if key == VK_P and message in RELEASES:
            if p_held:
                p_held, p_up_at = False, time.monotonic()
        elif key == VK_P and (p_held or time.monotonic() - p_up_at < TYPING_GAP):  # its repeats, or a worn key's second press
            p_held = True
            return True
        if locked and _paused.is_set():
            if key == VK_P and message not in RELEASES and goes_on():
                p_held = True
                _paused.clear()
                _go_on.set()
                return True
            return False
        if locked and stops and key not in (None, VK_ESCAPE, *MODIFIERS) and message not in RELEASES:
            now = time.monotonic()
            p_held = key == VK_P
            if p_held and now - key_at >= TYPING_GAP:
                _pause_at = None if _pause_at else now
            elif _pause_at and now - _pause_at < TYPING_GAP:
                _pause_at = None
            key_at = now
        if key == VK_ESCAPE:
            if message in RELEASES:
                esc_held = False
            elif esc_held:  # its repeats
                return True
            elif locked:
                stopped = esc_held = True
                released.set()
                if stops:
                    stop_pressed.set()
                user32.PostThreadMessageW(thread_id, ESC_PRESSED, 0, 0)  # noted once the hook has answered
                return True
            else:
                esc_in_gap = True
        return locked and message not in RELEASES

    def hook(kind):
        offset, bit = INJECTED[kind]

        def proc(code, message, event):
            if (code >= 0 and not wintypes.DWORD.from_address(event + offset).value & bit
                    and swallow(kind, message, event)):
                return 1
            return user32.CallNextHookEx(None, code, message, event)
        return HOOKPROC(proc)

    def set_hook(kind):
        return user32.SetWindowsHookExW(kind, procs[kind], kernel32.GetModuleHandleW(None), 0)
    message = wintypes.MSG()
    user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)  # makes the thread's message queue
    procs = {kind: hook(kind) for kind in INJECTED}  # (kept: Windows calls them)
    hooks = {kind: set_hook(kind) for kind in procs}
    try:
        blocked = all(hooks.values())
        ready.put((thread_id, blocked))
        user32.SetTimer(None, 0, int(HOOK_RENEWAL * 1000), None)
        watch_timer = None
        while blocked and user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:  # runs the hooks; 0: WM_QUIT
            if message.message == ESC_PRESSED:
                note_stop()
            elif message.message == ACTION_ENDED:
                user32.UnhookWindowsHookEx(hooks.pop(WH_MOUSE_LL))
                ended.set()
                if stopped:
                    break
                watch_timer = user32.SetTimer(None, 0, int(ESC_WATCH * 1000), None)
            elif message.message == WM_TIMER and message.wParam == watch_timer:
                break
            elif message.message == WM_TIMER:
                for kind, handle in hooks.items():
                    hooks[kind] = set_hook(kind) or handle
                    if hooks[kind] != handle:
                        user32.UnhookWindowsHookEx(handle)
        if esc_in_gap and message.message == WM_QUIT:
            note_stop()
    finally:
        for handle in filter(None, hooks.values()):
            user32.UnhookWindowsHookEx(handle)

_esc_watch = None  # (thread, its id) of the last block_input, which may still watch for Esc

def let_go():
    """Let the user finish a click or key press first (1 s at most)"""
    held_until = time.monotonic() + 1.0
    while any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in range(1, 255)) and time.monotonic() < held_until:
        time.sleep(0.02)

def pause_asked():
    """Whether the user pressed P to pause (waits for the rest of TYPING_GAP: they may be typing)"""
    asked = _pause_at
    if asked:
        time.sleep(max(0, asked + TYPING_GAP - time.monotonic()))
    return bool(asked and _pause_at)

def wait_paused():
    """Give the user their mouse and keyboard back until they press P with FL in front"""
    global _pause_at, _pauses, _left_at
    main = fl_main_window()[0]
    with contextlib.suppress(FLStudioError):  # (only a help)
        fl_request("ui", hint=PAUSED_HINT)
    for show in _on_pause:
        show()
    _pause_at = None
    _go_on.clear()
    _paused.set()
    try:
        while not _go_on.wait(0.1):
            refuse_if_stopped()  # (by Esc in another process)
            if not user32.IsWindow(main):
                raise FLStudioError("FL Studio was closed while the tool was paused.")
    finally:
        _paused.clear()
    _pauses, _left_at = _pauses + 1, mouse_spot()
    let_go()

def pause_here():
    """For a long action, where it can wait: no menu or box open, nothing held down, all it knows of FL's windows
    read again afterwards. If the user pressed P: wait_paused, then the FL window that was in front and the mouse are
    where they were; returns whether it paused. (Other actions pause as they end.)"""
    stop_if_asked()
    if not _blocks or not pause_asked():
        return False
    front, spot = foreground_window(), mouse_spot()
    wait_paused()
    main, windows = fl_main_window()
    if not focus_window(front if front in windows else main, accept=windows):
        raise FLStudioError("Windows didn't let FL Studio come back to the front after the pause.")
    fl_request("ui", close_menu=True, hint="")
    if permissions()["mouse"]:
        mouse_to(*spot)
    return True

@contextlib.contextmanager
def input_blocked(warnings, stops=True):
    """Block the user's mouse and keyboard until the action ends (the tools' own input passes), so
    nothing they press lands in FL. Their Esc gives them back at once and stops the action
    (StoppedByUser) at its next step. Their P pauses it (pause_here), at the latest here, as it ends. While their
    input is free their Esc stops nothing, unless the next action blocks it within ESC_WATCH seconds: then that one
    doesn't start.
    stops: False around what puts things back: Esc gives the input back and stops only what comes next."""
    global _esc_watch, _blocks, _pause_at
    refuse_if_stopped()
    stops = stops and not STOP_FILE.exists()  # (there: this puts things back after a stop)
    let_go()
    ready, released, ended = queue.Queue(), threading.Event(), threading.Event()
    thread = threading.Thread(target=block_input, args=(ready, released, ended, stops), daemon=True)
    thread.start()
    thread_id, blocked = ready.get()
    if not blocked:
        warnings.append("Couldn't block your mouse and keyboard while FL had the focus (Esc won't stop it).")
    if _esc_watch and _esc_watch[0].is_alive():  # this one sees Esc now
        user32.PostThreadMessageW(_esc_watch[1], WM_QUIT, 0, 0)
        _esc_watch[0].join(1.0)  # (an Esc in the gap is noted by then)
    _blocks += 1
    if _blocks == 1:
        _pause_at = None
    try:
        try:
            refuse_if_stopped()
            yield
            if stops and _blocks == 1 and pause_asked():
                wait_paused()
        finally:
            _blocks -= 1
            released.set()  # (also if the thread can't end)
            if blocked:
                user32.PostThreadMessageW(thread_id, ACTION_ENDED, 0, 0)
                ended.wait(1.0)  # (an Esc is noted by then)
                _esc_watch = thread, thread_id
        stop_if_asked(held=True)  # (what's being put back around it still is)
    finally:
        stop_pressed.clear()

@contextlib.contextmanager
def focus_kept(window_warnings, minimize=True):
    """Block the user's input meanwhile (input_blocked; their Esc stops it).
    Afterwards, if FL Studio is in front, hand focus back to the window the user was in
    (any app) and slot FL back under the window that was just above it, so every window
    ends up in the same stacking order as before; minimize FL again if it was (minimize=False: it stays open
    under all other windows then, until the caller's minimize_fl). Problems
    are appended to window_warnings. Yields (FL's main window, its window handles)."""
    require("focus")
    with input_blocked(window_warnings):
        target, fl_handles = fl_main_window()
        previous = user32.GetForegroundWindow()
        was_minimized = bool(user32.IsIconic(target))
        above_fl = visible_window_above(target)
        try:
            yield target, fl_handles
        finally:
            # Unless the user already switched to another window meanwhile
            if previous and user32.GetForegroundWindow() in {hwnd for hwnd, _ in fl_windows()}:
                focus_window(previous)
                if was_minimized and not minimize:
                    above_fl = HWND_BOTTOM
                if above_fl and visible_window_above(target) != above_fl:
                    if not user32.SetWindowPos(target, above_fl, 0, 0, 0, 0,
                                               SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE):
                        error = ctypes.get_last_error()  # read before any other Windows call overwrites it
                        window_warnings.append(f"Couldn't put FL Studio back under {window_title(above_fl)!r} "
                                               f"(Windows error {error})")
                if was_minimized and minimize:
                    user32.ShowWindow(target, SW_SHOWMINNOACTIVE)

def fl_is_minimized():
    return bool(user32.IsIconic(fl_main_window()[0]))

def minimize_fl():
    """Minimize FL Studio, unless the user is in it by now"""
    if not fl_is_in_front():
        user32.ShowWindow(fl_main_window()[0], SW_SHOWMINNOACTIVE)

@contextlib.contextmanager
def fl_in_front(window_warnings, minimize=True):
    """Bring FL Studio's main window to the front so keys reach it; afterwards as focus_kept"""
    with focus_kept(window_warnings, minimize) as (target, fl_handles):
        was_minimized = bool(user32.IsIconic(target))
        if not focus_window(target, accept=fl_handles):
            raise FLStudioError("Windows didn't let FL Studio come to the front, so no keys were sent.")
        # Un-minimizing animates; wait until FL is really restored and in front
        ready_by = time.time() + 2.0
        while (user32.IsIconic(target) or user32.GetForegroundWindow() not in fl_handles) and time.time() < ready_by:
            time.sleep(0.05)
        time.sleep(0.5 if was_minimized else 0.15)
        yield target

def open_in_fl(path):
    """Hand a file to the running FL Studio, as if opened from Explorer (a second FL64.exe
    passes it on to the running one). FL may come to the front, so it needs focus allowed."""
    require("focus")
    main, _ = fl_main_window()
    subprocess.Popen([window_process(main)[1], str(path)])

# --- Mouse (only while the user allows it) --------------------------------------
# FL's forms are real child windows, so their rectangles anchor click positions, and
# WindowFromPoint tells what a click would hit. Detached forms (mixer, piano roll, plugin
# windows) always stay above FL's main window, and docked ones (playlist, plugin windows)
# share one workspace panel, so forms in the way are hidden for the moment and shown
# again afterwards.
MOUSEEVENTF_MOVE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0001, 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_WHEEL = 0x0008, 0x0010, 0x0800
WHEEL_NOTCH = 120
GA_PARENT, GA_ROOT = 1, 2
SW_HIDE, SW_SHOWNA = 0, 8
WM_CLOSE = 0x0010
GWL_STYLE, WS_CAPTION, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = -16, 0x00C00000, 0x80, 0x40000
user32.GetDesktopWindow.restype = wintypes.HWND
# How long to watch for a window a plugin opens when its form is shown again
# (VOCALOID6 opened its editor 0.2-0.3 s after)
POPUP_WAIT = 1.0
# RedrawWindow: invalidate, erase, frame, children, paint now
RDW_REPAINT = 0x1 | 0x4 | 0x400 | 0x80 | 0x100

def class_name(hwnd):
    buffer = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(hwnd, buffer, 64)
    return buffer.value

def window_rect(hwnd):
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom

def child_windows(parent):
    """All descendants of parent: [(hwnd, class, title, rect, visible)]"""
    found = []
    def collect(hwnd, _):
        found.append((hwnd, class_name(hwnd), window_title(hwnd), window_rect(hwnd), bool(user32.IsWindowVisible(hwnd))))
        return True
    user32.EnumChildWindows(parent, WNDENUMPROC(collect), 0)
    return found

def parent_window(hwnd):
    """hwnd's parent, or None for a top-level window (GetParent would give its owner)"""
    parent = user32.GetAncestor(hwnd, GA_PARENT)
    return None if not parent or parent == user32.GetDesktopWindow() else parent

def window_line(hwnd, last):
    """hwnd and its parents, up to last (or the top)"""
    line = [hwnd]
    while line[-1] != last and len(line) < 64:
        parent = parent_window(line[-1])
        if not parent or parent in line:
            break
        line.append(parent)
    return line

def form_under(x, y, main, target):
    """What a click at (x, y) would hit: target if the click lands in it; else the FL form
    covering it there (a form docked beside it, as plugin windows are beside the playlist, or
    a detached FL window); main if FL's main window itself is there; None for another app"""
    hwnd = user32.WindowFromPoint(wintypes.POINT(x, y))
    if not hwnd:
        return None
    line = window_line(hwnd, main)
    if target in line:
        return target
    root = user32.GetAncestor(hwnd, GA_ROOT)
    if root != main:
        return root if root in {h for h, _ in fl_windows()} else None
    # The window in hwnd's line that sits beside target or one of its parents
    target_line = set(window_line(target, main))
    return next((h for h in line if h not in target_line and parent_window(h) in target_line), main)

def in_sight(form, x, y):
    """Whether (x, y) is on a screen and, for a form in FL's main window, inside that"""
    left, top, right, bottom = window_rect(user32.GetAncestor(form, GA_ROOT))
    return left <= x < right and top <= y < bottom and bool(user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 0))

def view_shift(rect, area):
    """(dx, dy) that brings a rect into an area: 0 where it is inside; its top left first if it's too big"""
    return tuple(max(area[i] - rect[i], min(0, area[i + 2] - rect[i + 2])) for i in (0, 1))

@contextlib.contextmanager
def in_view(form):
    """An FL window moved into view while the block runs, as far as it reaches off its screen or out of the windows
    it is in; then put back"""
    rect = window_rect(form)
    screen = monitor_rect((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
    lefts, tops, rights, bottoms = zip(screen, *map(window_rect, window_line(form, None)[1:]))
    shift = view_shift(rect, (max(lefts), max(tops), min(rights), min(bottoms)))

    def place(left, top):
        corner = wintypes.POINT(left, top)
        if parent_window(form):  # (a window of its own is placed in screen coordinates)
            user32.ScreenToClient(parent_window(form), ctypes.byref(corner))
        user32.SetWindowPos(form, None, corner.x, corner.y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
    try:
        if any(shift):
            place(rect[0] + shift[0], rect[1] + shift[1])
            time.sleep(0.2)  # drawn
        yield
    finally:
        if any(shift):
            place(*rect[:2])

def holds_plugin(form):
    return class_name(form) == "TPluginForm" or any(cls == "TPluginForm" for _, cls, *_ in child_windows(form))

def close_popups(known, wait=POPUP_WAIT):
    """Watch wait seconds for FL windows not in known (FL's own forms aside) and close each
    as its X button would: hiding one instead leaves its plugin thinking it's open, so the
    plugin doesn't open it again. Returns [(title, closed)]."""
    posted = {}
    end = time.time() + wait
    while time.time() < end:
        for hwnd, title in fl_windows():
            if hwnd not in known and hwnd not in posted and app_window(hwnd) and not class_name(hwnd).startswith("T"):
                close_window(hwnd)
                posted[hwnd] = title
        time.sleep(0.02)
    if posted:
        time.sleep(0.1)
    return [(title, not (user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd))) for hwnd, title in posted.items()]

def app_window(hwnd):
    """A window with a title bar or a taskbar button, not a tooltip, menu or shadow"""
    style, ex = user32.GetWindowLongW(hwnd, GWL_STYLE), user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    return bool(((style & WS_CAPTION) == WS_CAPTION or ex & WS_EX_APPWINDOW) and not ex & WS_EX_TOOLWINDOW)

TASKBAR_PREVIEW = "XamlExplorerHostIslandWindow"  # Explorer's window for them, as big as the screen (one per screen)

def preview_closed(x, y, main):
    """Close the preview of a taskbar button the user's mouse was on, if that's what covers FL at (x, y); returns
    whether it was. The mouse goes to a part of FL it doesn't cover; that of an app with many windows can stay open
    even then and is hidden for good (shown again it would stay; Explorer opens it anew from the next hover but one)."""
    at = lambda px, py: user32.GetAncestor(user32.WindowFromPoint(wintypes.POINT(int(px), int(py))), GA_ROOT)
    preview = at(x, y)
    if class_name(preview) != TASKBAR_PREVIEW:
        return False
    left, top, right, bottom = window_rect(main)
    for i, j in ((2, 2), (2, 1), (1, 2), (3, 2), (2, 3)):
        spot = left + (right - left) * i // 4, top + (bottom - top) * j // 4
        if at(*spot) == main:
            mouse_to(*spot)
            break
    wait_until = time.monotonic() + 0.4  # it takes 0.15 s
    while at(x, y) == preview:
        if time.monotonic() > wait_until:
            hide_window(preview)
            break
        time.sleep(0.03)
    return True

@contextlib.contextmanager
def uncovered(target_form, warnings=None):
    """Yields clear(x, y): hides the FL forms covering target_form at (x, y). They're shown
    again on exit and during a pause; a window a plugin opens then (VOCALOID6 opens its editor) is closed and
    noted in warnings."""
    main = fl_main_window()[0]
    hidden, open_before = [], {hwnd for hwnd, _ in fl_windows()}

    def show():
        known = open_before | {hwnd for hwnd, _ in fl_windows()} | set(hidden)
        for form in reversed(hidden):
            user32.ShowWindow(form, SW_SHOWNA)
            # FL doesn't repaint a form shown behind its back: it would keep a stale picture
            # (seen: the channel rack showing the playlist) until something redraws it
            user32.RedrawWindow(form, None, None, RDW_REPAINT)
        if any(holds_plugin(form) for form in hidden):
            for title, closed in close_popups(known):
                if warnings is not None:
                    warnings.append(f"Closed {title!r}, which a plugin opened when its window was shown again"
                                    if closed else f"{title!r} opened when a plugin window was shown again "
                                    "and didn't close")
        hidden.clear()

    def clear(x, y):
        for _ in range(10):
            form = form_under(int(x), int(y), main, target_form)
            if form == target_form:
                return
            if form is None and not in_sight(target_form, x, y):
                raise FLStudioError(f"FL Studio's {window_title(target_form)!r} reaches out of sight there "
                                    f"({x:.0f}, {y:.0f}): make it smaller or move it, then try again.")
            if form is None:
                if preview_closed(x, y, main):
                    continue
                raise FLStudioError(f"Another app's window covers FL Studio at ({x:.0f}, {y:.0f}).")
            if form == main:
                break
            hide_window(form)
            hidden.append(form)
            time.sleep(0.05)
        raise FLStudioError(f"Couldn't uncover FL Studio's {window_title(target_form)!r} at ({x:.0f}, {y:.0f}).")
    _on_pause.append(show)
    try:
        yield clear
    finally:
        _on_pause.remove(show)
        show()

@contextlib.contextmanager
def cursor_kept():
    """Put the mouse cursor back where it was (after a pause: where the user had it then), unless a full-screen
    app opened meanwhile (the cursor would jump inside a game)"""
    spot, pauses = mouse_spot(), _pauses
    try:
        yield
    finally:
        if not full_screen_app():
            user32.SetCursorPos(*(spot if pauses == _pauses else _left_at))

def park_spot():
    """A spot off FL's windows (the taskbar, else a screen corner FL doesn't cover), or None"""
    fl = {hwnd for hwnd, _ in fl_windows()}
    width, height = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    spots = [(width - 1, height - 1), (0, height - 1), (width - 1, 0), (0, 0)]
    taskbar = user32.FindWindowW("Shell_TrayWnd", None)
    if taskbar:
        left, top, _, bottom = window_rect(taskbar)
        spots.insert(0, (left + 2, (top + bottom) // 2))
    return next((spot for spot in spots if (hwnd := user32.WindowFromPoint(wintypes.POINT(*spot)))
                 and user32.GetAncestor(hwnd, GA_ROOT) not in fl), None)

@contextlib.contextmanager
def mouse_parked():
    """While inside, the mouse is off FL's windows (park_spot): over some of them (the mixer) FL
    keeps rewriting its hint. Put back afterwards. Nothing moves while mouse use is off or a
    full-screen app is open."""
    spot = park_spot() if permissions()["mouse"] and not full_screen_app() else None
    if not spot:
        yield
        return
    with cursor_kept():
        user32.SetCursorPos(*spot)
        time.sleep(0.05)
        yield

def hover(x, y):
    """Move the mouse to (x, y) with a real move event, so FL updates its hint for that spot"""
    require("mouse", "focus")
    require_fl_in_front()
    user32.SetCursorPos(int(x), int(y))
    user32.mouse_event(MOUSEEVENTF_MOVE, 1, 0, 0, 0)
    user32.mouse_event(MOUSEEVENTF_MOVE, 0xFFFFFFFF, 0, 0, 0)  # -1: back to (x, y)
    time.sleep(0.05)

def fl_top_windows(cls):
    """FL's visible top-level windows of a class (popup menus, dialogs) that have a size"""
    found = []
    for hwnd, _ in fl_windows():
        left, top, right, bottom = window_rect(hwnd)
        if class_name(hwnd) == cls and right > left and bottom > top:
            found.append(hwnd)
    return found

def fl_forms(cls):
    """(handle, title) of FL's open windows of a class: detached (top-level) or docked in one"""
    forms = []
    for hwnd, title in fl_windows():
        if class_name(hwnd) == cls:
            forms.append((hwnd, title))
        forms += [(child, child_title) for child, child_cls, child_title, _, visible in child_windows(hwnd)
                  if visible and child_cls == cls]
    return forms

WM_SETTEXT, WM_GETTEXT, WM_COMMAND = 0x000C, 0x000D, 0x0111
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
SMTO_ABORTIFHUNG = 0x0002
IDOK = 1
FILE_NAME_BOX = 1001  # the id of the name's text box in Windows' save dialog

def file_name_box(dialog):
    """The text box for the name in one of Windows' save dialogs, or None"""
    return next((hwnd for hwnd, cls, *_ in child_windows(dialog)
                 if cls == "Edit" and user32.GetDlgCtrlID(hwnd) == FILE_NAME_BOX), None)

def set_text(box, text):
    """Put text in another program's text box; whether the box then holds it"""
    held, reply = ctypes.create_unicode_buffer(len(text) + 2), ctypes.c_size_t()  # 2: room to see a longer text
    for message, size, buffer in ((WM_SETTEXT, 0, ctypes.create_unicode_buffer(text)), (WM_GETTEXT, len(held), held)):
        user32.SendMessageTimeoutW(box, message, size, buffer, SMTO_ABORTIFHUNG, 1000, ctypes.byref(reply))
    return held.value == text

def press_button(dialog, button):
    """Press one of a Windows dialog's buttons, by its id"""
    user32.PostMessageW(dialog, WM_COMMAND, button, 0)

def click_inside(hwnd, x, y):
    """Click at (x, y) in a window by messages: the mouse stays where it is. Whether the window took it in."""
    spot, reply = int(y) << 16 | int(x), ctypes.c_size_t()
    return all([user32.SendMessageTimeoutW(hwnd, message, keys, spot, SMTO_ABORTIFHUNG, 2000, ctypes.byref(reply))
                for message, keys in ((WM_MOUSEMOVE, 0), (WM_LBUTTONDOWN, 1), (WM_LBUTTONUP, 0))])

def hide_window(hwnd):
    user32.ShowWindow(hwnd, SW_HIDE)

def close_window(hwnd):
    """Close a window as its X button does"""
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

def foreground_window():
    """The window in front, of any program"""
    return user32.GetForegroundWindow()

def foreground_class():
    """Class name of the window that has the keyboard focus's top-level window"""
    return class_name(foreground_window())

def fl_top_window(cls):
    """FL's visible top-level window of a class (a popup menu, a dialog) that has a size, or None"""
    return next(iter(fl_top_windows(cls)), None)

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

gdi32 = ctypes.WinDLL("gdi32")
user32.GetDC.restype, user32.GetDC.argtypes = wintypes.HDC, [wintypes.HWND]
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
gdi32.CreateCompatibleDC.restype, gdi32.CreateCompatibleDC.argtypes = wintypes.HDC, [wintypes.HDC]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.SelectObject.restype, gdi32.SelectObject.argtypes = wintypes.HGDIOBJ, [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HDC,
                         ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                            ctypes.POINTER(BITMAPINFOHEADER), wintypes.UINT]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]
SRCCOPY, CAPTUREBLT = 0x00CC0020, 0x40000000

def screen_grab(left, top, right, bottom):
    """What shows on screen in a rectangle, popup menus included, copied at once (reading
    pixels one by one takes ~6 ms each): a function (x, y) -> (r, g, b) in screen coordinates"""
    left, top, width, height = int(left), int(top), int(right - left), int(bottom - top)
    screen = user32.GetDC(None)
    dc = gdi32.CreateCompatibleDC(screen)
    bitmap = gdi32.CreateCompatibleBitmap(screen, width, height)
    data = (ctypes.c_ubyte * (width * height * 4))()
    try:
        old = gdi32.SelectObject(dc, bitmap)
        gdi32.BitBlt(dc, 0, 0, width, height, screen, left, top, SRCCOPY | CAPTUREBLT)
        gdi32.SelectObject(dc, old)
        header = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), width, -height, 1, 32)  # top-down
        gdi32.GetDIBits(dc, bitmap, 0, height, data, ctypes.byref(header), 0)
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(dc)
        user32.ReleaseDC(None, screen)
    raw = bytes(data)

    def color(x, y):
        i = ((int(y) - top) * width + int(x) - left) * 4  # BGRA
        return raw[i + 2], raw[i + 1], raw[i]
    return color

def screen_colors(x, ys):
    """(r, g, b) showing on screen at x for each y, popup menus included"""
    ys = [int(y) for y in ys]
    color = screen_grab(x, min(ys), x + 1, max(ys) + 1)
    return [color(x, y) for y in ys]

def window_dpi(hwnd):
    """The DPI FL draws its windows at on every monitor: the main monitor's when FL started"""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    try:
        return user32.GetSystemDpiForProcess(process) or 96
    finally:
        kernel32.CloseHandle(process)

@contextlib.contextmanager
def keys_held(keys):
    """These keys pressed meanwhile"""
    for vk in keys:
        user32.keybd_event(vk, 0, 0, 0)
    try:
        yield
    finally:
        for vk in reversed(keys):
            user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)

def mouse_spot():
    """Where the mouse is: (x, y)"""
    point = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    return point.x, point.y

def mouse_to(x, y):
    """Move the mouse to (x, y) in one step and without waiting: FL gets no position beside it (hover's
    small moves give it one)"""
    require("mouse", "focus")
    require_fl_in_front()
    user32.SetCursorPos(int(x), int(y))
    user32.mouse_event(MOUSEEVENTF_MOVE, 0, 0, 0, 0)

def turn_wheel(x, y, notches, held=()):
    """Turn the mouse wheel at (x, y) (up: notches > 0), holding the keys in held"""
    hover(x, y)  # checks permissions and that FL is in front
    with keys_held(held):
        time.sleep(0.03)
        user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, notches * WHEEL_NOTCH & 0xFFFFFFFF, 0)
        time.sleep(0.05)

def click(x, y, button="left", held=(), wait=0.1):
    """Click at (x, y), holding the keys in held (e.g. (VK_SHIFT,)) during it; wait: seconds for FL to act on it"""
    require("mouse", "focus")
    require_fl_in_front()
    down, up = ((MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP) if button == "left"
                else (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP))
    user32.SetCursorPos(int(x), int(y))
    with keys_held(held):
        user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(up, 0, 0, 0, 0)
    time.sleep(wait)

def drag(x, y, to_y):
    """Left-drag from (x, y) straight up or down to to_y, in small moves (FL follows each one)"""
    hover(x, y)  # checks permissions and that FL is in front
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    try:
        time.sleep(0.1)
        steps = max(2, abs(int(to_y) - int(y)) // 10)
        for i in range(1, steps + 1):
            user32.SetCursorPos(int(x), round(y + (to_y - y) * i / steps))
            user32.mouse_event(MOUSEEVENTF_MOVE, 0, 0, 0, 0)
            time.sleep(0.03)
        time.sleep(0.05)
    finally:
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.15)

class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]

user32.MonitorFromPoint.restype, user32.MonitorFromPoint.argtypes = ctypes.c_void_p, [wintypes.POINT, wintypes.DWORD]
user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]

def monitor_rect(x, y):
    """(left, top, right, bottom) of the monitor showing (x, y) (the nearest one): the mouse stops
    at its edges"""
    info = MONITORINFO(ctypes.sizeof(MONITORINFO))
    user32.GetMonitorInfoW(user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2), ctypes.byref(info))
    r = info.rcMonitor
    return r.left, r.top, r.right, r.bottom

# --- Full-screen apps (user, 2026-12-12) -----------------------------------------
# While a full-screen game or other app is open on any monitor, every focus or mouse
# action is refused (require checks): FL coming to the front, keys or clicks would
# interrupt it. Full-screen videos (browsers, players, Discord) don't count, nor do FL Studio,
# Claude and screensavers. Same video list as ScreenState.VideoApps in
# AI Scripts\Claude Scripts\claude-chat-tools.ps1: keep both in step.
# Keys and clicks also go only to FL (require_fl_in_front), so a game that opens mid-tool gets none.
BROWSERS = {"msedge", "chrome", "firefox", "brave", "opera", "vivaldi"}
VIDEO_PLAYERS = {"vlc", "mpc-hc", "mpc-hc64", "mpc-be", "mpc-be64", "mpv", "potplayer", "potplayermini",
                 "potplayermini64", "wmplayer", "microsoft.media.player", "plex", "video.ui", "kodi", "smplayer"}
VIDEO_APPS = BROWSERS | VIDEO_PLAYERS | {"discord"}  # Discord: streams and calls
OWN_APPS = {FL_PROCESS_NAME.removesuffix(".exe"), "claude"}  # never what a guard protects
FULL_SCREEN_OK_APPS = VIDEO_APPS | OWN_APPS
QUNS_RUNNING_D3D_FULL_SCREEN = 3  # a game in exclusive full-screen mode
DWMWA_CLOAKED = 14
GWL_STYLE = -16
WS_CAPTION, WS_THICKFRAME = 0x00C00000, 0x00040000
WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW, WS_EX_LAYERED = 0x20, 0x80, 0x80000
WS_EX_NOACTIVATE = 0x08000000
LWA_ALPHA = 0x2
MONITOR_DEFAULTTONULL = 0
NO_FULL_SCREEN_FOR = 1.0  # seconds a "none open" answer is reused (mouse loops check per hover)

shell32 = ctypes.WinDLL("shell32")
shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
shell32.SHQueryUserNotificationState.restype = ctypes.c_long
dwmapi = ctypes.WinDLL("dwmapi")
dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = ctypes.c_void_p
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.GetLayeredWindowAttributes.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
                                              ctypes.POINTER(wintypes.BYTE), ctypes.POINTER(wintypes.DWORD)]

def app_path(hwnd):
    """Program path of a window's process (empty if it can't be read). Store apps' windows belong to
    ApplicationFrameHost, so the program of the window inside is used."""
    path = Path(window_process(hwnd)[1])
    if path.stem.lower() == "applicationframehost":
        inner = []

        @WNDENUMPROC
        def find(child, _):
            child_path = Path(window_process(child)[1])
            if child_path.stem and child_path.stem.lower() != "applicationframehost":
                inner.append(child_path)
                return False
            return True

        user32.EnumChildWindows(hwnd, find, 0)
        path = inner[0] if inner else path
    return path

def app_of(hwnd):
    """(program name without extension, its extension) of a window's process (app_path), e.g.
    ("League of Legends", ".exe"); the window title if the program can't be read"""
    path = app_path(hwnd)
    return (path.stem, path.suffix.lower()) if path.stem else (window_title(hwnd) or "?", "")

def fills_monitor(hwnd):
    """Whether hwnd is a full-screen window: shown (not hidden, minimized or on another virtual
    desktop), with its content (no title bar) covering its whole monitor. Maximized windows with a
    title bar or resize border don't count (they cover it too when the taskbar hides itself; apps
    with their own title bar, like Electron's, keep those styles), nor do overlays that never take
    clicks or focus."""
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
        return False
    if user32.IsZoomed(hwnd) and user32.GetWindowLongW(hwnd, GWL_STYLE) & (WS_CAPTION | WS_THICKFRAME):
        return False
    if user32.GetWindow(hwnd, GW_OWNER) or class_name(hwnd) in ("Progman", "WorkerW"):
        return False
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    if style & (WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE):
        return False
    alpha, flags = wintypes.BYTE(), wintypes.DWORD()
    if (style & WS_EX_LAYERED and user32.GetLayeredWindowAttributes(hwnd, None, ctypes.byref(alpha), ctypes.byref(flags))
            and flags.value & LWA_ALPHA and not alpha.value):
        return False  # fully see-through
    cloaked = wintypes.DWORD()
    if not dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) \
            and cloaked.value:
        return False
    monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONULL)
    info = MONITORINFO(ctypes.sizeof(MONITORINFO))
    if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return False
    client, origin = wintypes.RECT(), wintypes.POINT(0, 0)
    if not user32.GetClientRect(hwnd, ctypes.byref(client)) or not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
        return False
    m = info.rcMonitor
    return (origin.x <= m.left and origin.y <= m.top
            and origin.x + client.right >= m.right and origin.y + client.bottom >= m.bottom)

def full_screen_ok(name, extension, ok_apps):
    return name.lower() in ok_apps or extension == ".scr"  # .scr: a screensaver

def full_screen_app(ok_apps=FULL_SCREEN_OK_APPS):
    """Title (or program name) of a full-screen game or app open on any monitor (in front or
    not), or None. Programs in ok_apps (default: videos, FL Studio, Claude) and screensavers
    don't count."""
    state = ctypes.c_int()
    if not shell32.SHQueryUserNotificationState(ctypes.byref(state)) and state.value == QUNS_RUNNING_D3D_FULL_SCREEN:
        front = user32.GetForegroundWindow()
        app = app_of(front) if front else None
        if app and not full_screen_ok(*app, ok_apps):
            return window_title(front).strip() or app[0]
    found = []

    @WNDENUMPROC
    def check(hwnd, _):
        if fills_monitor(hwnd):
            app = app_of(hwnd)
            if not full_screen_ok(*app, ok_apps):
                found.append(window_title(hwnd).strip() or app[0])
                return False
        return True

    user32.EnumWindows(check, 0)
    return found[0] if found else None

_no_full_screen_until = 0.0

def refuse_if_full_screen():
    global _no_full_screen_until
    if time.monotonic() < _no_full_screen_until:
        return
    name = full_screen_app()
    if name:
        raise FLStudioError(f"A full-screen app is open ({name}), so FL Studio can't come to the front or "
                            "use the mouse now. Try again once the user has closed or minimized it.")
    _no_full_screen_until = time.monotonic() + NO_FULL_SCREEN_FOR

# --- Sound over what the user watches, hears or plays (user, 2026-12-12) ------------
# Tools that make FL play sound refuse until the user says yes (their ok argument) while a
# full-screen app is open on any monitor (videos too), or the window in front is a media player,
# a game (in a game store's folder; its launcher counts too: that only asks) or playing sound
# itself. FL Studio and Claude (OWN_APPS) don't count.
MEDIA_PLAYERS = VIDEO_PLAYERS | {"spotify", "applemusic", "itunes", "amazon music", "tidal", "deezer",
                                 "foobar2000", "aimp", "winamp", "musicbee"}
GAME_FOLDERS = ("\\steamapps\\common\\", "\\epic games\\", "\\riot games\\", "\\xboxgames\\",
                "\\gog games\\", "\\gog galaxy\\games\\", "\\ea games\\",
                "\\ubisoft game launcher\\games\\")
AUDIO_SESSION_ACTIVE = 1  # AudioSessionStateActive: the session is playing
COINIT_MULTITHREADED = 0x0
ole32 = ctypes.WinDLL("ole32")
ole32.CoInitializeEx.restype, ole32.CoInitializeEx.argtypes = ctypes.c_long, [ctypes.c_void_p, wintypes.DWORD]

def playing_apps():
    """Lowercase names of the programs playing sound now (audio sessions of the default output);
    any that can't be read are left out"""
    # COM for this thread, multithreaded: the server's threads pump no window messages. A thread that
    # already has COM keeps its kind (the call only adds a reference); comtypes' first import does the
    # same with sys.coinit_flags.
    ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    sys.coinit_flags = COINIT_MULTITHREADED
    import comtypes  # imported here: ~150 ms that start-up and the other tools needn't pay
    from pycaw.pycaw import AudioUtilities
    try:
        sessions = AudioUtilities.GetAllSessions()
    except (comtypes.COMError, OSError):  # no output device
        return set()
    names = set()
    for session in sessions:
        try:
            path = process_path(session.ProcessId) if session.State == AUDIO_SESSION_ACTIVE else ""
        except comtypes.COMError:
            continue  # the session just ended
        if path:
            names.add(Path(path).stem.lower())
    return names

def in_game_folder(path):
    return any(folder in str(path).lower() for folder in GAME_FOLDERS)

def sound_would_disturb():
    """Title (or program name) of what FL's sound would play over (see above), or None"""
    front = user32.GetForegroundWindow()
    if front:
        path = app_path(front)
        program = path.stem.lower()
        if program not in OWN_APPS and (program in MEDIA_PLAYERS or in_game_folder(path)
                                        or program in playing_apps()):
            return window_title(front).strip() or path.stem
    return full_screen_app(OWN_APPS)

def ask_before_sound(ok):
    """Raise unless ok (the user said yes) or there's nothing for FL's sound to play over"""
    if ok:
        return
    what = sound_would_disturb()
    if what:
        raise FLStudioError(f"{what!r} is in front or full screen, so this would play FL Studio's sound over "
                            "it. Ask the user first; on their yes, call again with ok=true.")

def fl_is_in_front():
    """Whether the window in front is one of FL Studio's (main window, box, menu, plugin window)"""
    front = user32.GetForegroundWindow()
    return bool(front) and is_fl_process(window_process(front)[1])

def require_fl_in_front():
    """Raise unless FL Studio is in front: keys and clicks go to the window in front, which may be a
    game that just opened or wherever the user clicked. FL isn't brought back, so the user's typing
    never lands in it."""
    stop_if_asked()
    if not fl_is_in_front():
        front = user32.GetForegroundWindow()
        raise FLStudioError(f"{window_title(front).strip() or 'Another window'!r} is in front instead of FL "
                            "Studio, so the tool stopped before sending keys or clicks there.")

def fl_install_dir():
    return Path(window_process(fl_main_window()[0])[1]).parent

SHORTCUT_WAIT = 1.5  # seconds ExportNotes gets to answer Ctrl+Alt+Y before something else is tried

def run_export_notes(before_shortcut, otherwise, request, window_warnings):
    """Trigger ExportNotes in FL Studio's focused piano roll and return its output.
    before_shortcut() runs once FL Studio is on screen, right before Ctrl+Alt+Y.
    otherwise(answer, closed) runs it another way when the shortcut gets no answer, and returns its
    output or None. answer(seconds): that output, or None if it doesn't come in time; closed: whether
    the shortcut opened another script's window (it's closed by then).
    request: the fields for export_request.json, e.g. {"add_notes": [...]}.
    Problems putting the windows back are appended to window_warnings."""
    request_id = f"{time.time():.6f}"
    EXPORT_REQUEST_FILE.write_text(json.dumps({**request, "id": request_id}))

    def answer(seconds):
        deadline = time.time() + seconds
        while True:
            stop_if_asked()
            try:
                state = json.loads(EXPORT_STATE_FILE.read_text())
            except (OSError, ValueError):  # not written yet, or caught mid-write
                state = None
            if state and state.get("request_id") == request_id:
                return state
            if time.time() > deadline:
                return None
            time.sleep(0.05)

    try:
        with fl_in_front(window_warnings):
            before_shortcut()
            time.sleep(0.1)
            front = user32.GetForegroundWindow()
            press_ctrl_alt_y()
            state = answer(SHORTCUT_WAIT)
            if not state:
                closed = False
                for _ in range(3):
                    if user32.GetForegroundWindow() == front or not fl_is_in_front():
                        break
                    press_keys(VK_ESCAPE)
                    closed = True
                    time.sleep(0.3)
                state = otherwise(answer, closed)
            if not state:
                raise FLStudioError("ExportNotes didn't respond. Run it once from the piano roll's Tools menu (the "
                                    "wrench, under Scripts) so it becomes FL's last-run script, then try again."
                                    + ("" if permissions()["mouse"] else " With the mouse allowed (set_permissions, "
                                       "only once the user says so) the tools do that themselves."))
            return state
    finally:
        # Remove the request so running ExportNotes by hand later can't apply it again
        EXPORT_REQUEST_FILE.unlink(missing_ok=True)

# Open the ports on first import: the output fails loudly if loopMIDI isn't
# running, the input is opened now so script output is captured from the start
# (None, and retried on use, if the port doesn't exist yet).
connect()
