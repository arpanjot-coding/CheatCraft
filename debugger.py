"""
Software breakpoint debugger using the Windows Debug API.

Attaches to a running process as a debugger, sets INT3 breakpoints,
and reports hits back via a callback. Runs in its own thread.
"""

import ctypes as C
import struct
import threading
from ctypes import wintypes as W

k = C.WinDLL("kernel32", use_last_error=True)

# ── Win32 structs ────────────────────────────────────────────────────────────

class EXCEPTION_RECORD(C.Structure):
    pass

EXCEPTION_RECORD._fields_ = [
    ("ExceptionCode",    W.DWORD),
    ("ExceptionFlags",   W.DWORD),
    ("ExceptionRecord",  C.POINTER(EXCEPTION_RECORD)),
    ("ExceptionAddress", C.c_void_p),
    ("NumberParameters", W.DWORD),
    ("ExceptionInformation", C.c_ulonglong * 15),
]

class EXCEPTION_DEBUG_INFO(C.Structure):
    _fields_ = [
        ("ExceptionRecord", EXCEPTION_RECORD),
        ("dwFirstChance",   W.DWORD),
    ]

class CREATE_PROCESS_DEBUG_INFO(C.Structure):
    _fields_ = [
        ("hFile",                 W.HANDLE),
        ("hProcess",              W.HANDLE),
        ("hThread",               W.HANDLE),
        ("lpBaseOfImage",         C.c_void_p),
        ("dwDebugInfoFileOffset", W.DWORD),
        ("nDebugInfoSize",        W.DWORD),
        ("lpThreadLocalBase",     C.c_void_p),
        ("lpStartAddress",        C.c_void_p),
        ("lpImageName",           C.c_void_p),
        ("fUnicode",              W.WORD),
    ]

class DEBUG_EVENT_UNION(C.Union):
    _fields_ = [
        ("Exception",      EXCEPTION_DEBUG_INFO),
        ("CreateProcess",  CREATE_PROCESS_DEBUG_INFO),
        ("_pad",           C.c_byte * 160),
    ]

class DEBUG_EVENT(C.Structure):
    _fields_ = [
        ("dwDebugEventCode", W.DWORD),
        ("dwProcessId",      W.DWORD),
        ("dwThreadId",       W.DWORD),
        ("u",                DEBUG_EVENT_UNION),
    ]

# Debug event codes
EXCEPTION_DEBUG_EVENT     = 1
CREATE_PROCESS_DEBUG_EVENT = 3
EXIT_PROCESS_DEBUG_EVENT  = 5

# Exception codes
EXCEPTION_BREAKPOINT      = 0x80000003
EXCEPTION_SINGLE_STEP     = 0x80000004

# Continue status
DBG_CONTINUE              = 0x00010002
DBG_EXCEPTION_NOT_HANDLED = 0x80010001

k.DebugActiveProcess.argtypes = [W.DWORD]
k.DebugActiveProcess.restype  = W.BOOL
k.DebugActiveProcessStop.argtypes = [W.DWORD]
k.DebugActiveProcessStop.restype  = W.BOOL
k.WaitForDebugEvent.argtypes  = [C.POINTER(DEBUG_EVENT), W.DWORD]
k.WaitForDebugEvent.restype   = W.BOOL
k.ContinueDebugEvent.argtypes = [W.DWORD, W.DWORD, W.DWORD]
k.ContinueDebugEvent.restype  = W.BOOL
k.OpenProcess.argtypes        = [W.DWORD, W.BOOL, W.DWORD]
k.OpenProcess.restype         = W.HANDLE
k.ReadProcessMemory.argtypes  = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
k.ReadProcessMemory.restype   = W.BOOL
k.WriteProcessMemory.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
k.WriteProcessMemory.restype  = W.BOOL
k.FlushInstructionCache.argtypes = [W.HANDLE, C.c_void_p, C.c_size_t]
k.FlushInstructionCache.restype  = W.BOOL
k.CloseHandle.argtypes        = [W.HANDLE]
k.OpenThread.argtypes         = [W.DWORD, W.BOOL, W.DWORD]
k.OpenThread.restype          = W.HANDLE
k.SuspendThread.argtypes      = [W.HANDLE]
k.SuspendThread.restype       = W.DWORD
k.ResumeThread.argtypes       = [W.HANDLE]
k.ResumeThread.restype        = W.DWORD

INT3 = b"\xCC"
THREAD_SUSPEND_RESUME = 0x0002
PROCESS_ALL_ACCESS    = 0x1F0FFF


class Debugger:
    """
    Attach to a PID as a debugger, set/remove software (INT3) breakpoints,
    and receive a callback on each hit.

    callback(address: int, tid: int) is called on the debug-event thread.
    """

    def __init__(self, pid: int, callback):
        self.pid      = int(pid)
        self.callback = callback
        self._handle  = k.OpenProcess(PROCESS_ALL_ACCESS, False, self.pid)
        if not self._handle:
            raise C.WinError(C.get_last_error())
        self._breakpoints: dict[int, bytes] = {}   # addr → original byte
        self._stop      = threading.Event()
        self._thread    = threading.Thread(target=self._loop, daemon=True, name="cc-debugger")
        self.attached   = False
        self.errors: list[str] = []

    def attach(self):
        if not k.DebugActiveProcess(self.pid):
            raise C.WinError(C.get_last_error())
        self.attached = True
        self._thread.start()

    def detach(self):
        self._stop.set()
        if self.attached:
            self._remove_all_breakpoints()
            k.DebugActiveProcessStop(self.pid)
            self.attached = False
        if self._handle:
            k.CloseHandle(self._handle)
            self._handle = None

    # ── Breakpoint management ────────────────────────────────────────────────

    def _read_byte(self, address: int) -> bytes:
        buf   = C.create_string_buffer(1)
        count = C.c_size_t()
        k.ReadProcessMemory(self._handle, address, buf, 1, C.byref(count))
        return buf.raw

    def _write_byte(self, address: int, data: bytes):
        buf   = C.create_string_buffer(data, 1)
        count = C.c_size_t()
        k.WriteProcessMemory(self._handle, address, buf, 1, C.byref(count))
        k.FlushInstructionCache(self._handle, address, 1)

    def set_breakpoint(self, address: int):
        if address in self._breakpoints:
            return
        orig = self._read_byte(address)
        self._write_byte(address, INT3)
        self._breakpoints[address] = orig

    def remove_breakpoint(self, address: int):
        orig = self._breakpoints.pop(address, None)
        if orig is not None:
            self._write_byte(address, orig)

    def _remove_all_breakpoints(self):
        for addr, orig in list(self._breakpoints.items()):
            try:
                self._write_byte(addr, orig)
            except Exception:
                pass
        self._breakpoints.clear()

    def list_breakpoints(self) -> list:
        return list(self._breakpoints.keys())

    # ── Debug event loop ─────────────────────────────────────────────────────

    def _loop(self):
        event = DEBUG_EVENT()
        while not self._stop.is_set():
            if not k.WaitForDebugEvent(C.byref(event), 100):   # 100 ms timeout
                continue

            status  = DBG_CONTINUE
            code    = event.dwDebugEventCode
            pid, tid = event.dwProcessId, event.dwThreadId

            if code == EXIT_PROCESS_DEBUG_EVENT:
                k.ContinueDebugEvent(pid, tid, status)
                self.attached = False
                break

            elif code == EXCEPTION_DEBUG_EVENT:
                exc  = event.u.Exception.ExceptionRecord
                addr = exc.ExceptionAddress
                exc_code = exc.ExceptionCode

                if exc_code == EXCEPTION_BREAKPOINT and addr in self._breakpoints:
                    # Restore original byte, call user callback, single-step to re-patch
                    self._write_byte(addr, self._breakpoints[addr])
                    try:
                        self.callback(addr, tid)
                    except Exception as e:
                        self.errors.append(str(e))
                    # Re-arm: we'll put INT3 back after the single-stepped instruction
                    # For now, leave BP removed (user can re-set it)
                    status = DBG_CONTINUE
                elif exc_code == EXCEPTION_SINGLE_STEP:
                    status = DBG_CONTINUE
                else:
                    status = DBG_EXCEPTION_NOT_HANDLED

            k.ContinueDebugEvent(pid, tid, status)


# ── Session-level debugger state ─────────────────────────────────────────────

class DebuggerState:
    """Wrapper held by the Session to manage one Debugger instance."""

    def __init__(self):
        self._dbg: Debugger | None = None
        self.hits: list[dict] = []          # [{address, tid, time}]
        self.lock = threading.Lock()

    def _on_hit(self, address: int, tid: int):
        import time
        with self.lock:
            self.hits.append({"address": hex(address), "tid": tid, "time": time.time()})
            self.hits = self.hits[-500:]

    def attach(self, pid: int):
        self.detach()
        dbg = Debugger(pid, self._on_hit)
        dbg.attach()
        self._dbg = dbg
        return {"attached": True, "pid": pid}

    def detach(self):
        if self._dbg:
            try:
                self._dbg.detach()
            except Exception:
                pass
            self._dbg = None
        self.hits.clear()
        return {"detached": True}

    def set_breakpoint(self, address: int):
        if not self._dbg or not self._dbg.attached:
            raise RuntimeError("Debugger not attached. Call debug_attach first.")
        self._dbg.set_breakpoint(address)
        return {"breakpoint_set": True, "address": hex(address)}

    def remove_breakpoint(self, address: int):
        if not self._dbg or not self._dbg.attached:
            raise RuntimeError("Debugger not attached.")
        self._dbg.remove_breakpoint(address)
        return {"breakpoint_removed": True, "address": hex(address)}

    def list_breakpoints(self) -> list:
        if not self._dbg:
            return []
        return [hex(a) for a in self._dbg.list_breakpoints()]

    def status(self) -> dict:
        return {
            "attached": bool(self._dbg and self._dbg.attached),
            "breakpoints": self.list_breakpoints(),
            "hit_count": len(self.hits),
            "recent_hits": list(reversed(self.hits[-20:])),
        }
