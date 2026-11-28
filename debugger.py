"""
Windows x64 Software (INT3) & Hardware (DR0-DR3) Debugger.

- Runs DebugActiveProcess, WaitForDebugEvent, ContinueDebugEvent, and
  DebugActiveProcessStop on a single debugger thread (required by Windows).
- Handles the initial loader breakpoint cleanly without crashing the target.
- Software INT3 breakpoints restore the original byte, rewind RIP by 1,
  and single-step to re-arm the breakpoint persistently.
- Hardware watchpoints (DR0-DR3) detect which instruction (RIP) writes to or
  reads/writes a watched data address ("Find what writes to this address").
"""

import ctypes as C
import threading
import time
from ctypes import wintypes as W

k = C.WinDLL("kernel32", use_last_error=True)

# ── Win32 structures ─────────────────────────────────────────────────────────

class EXCEPTION_RECORD(C.Structure):
    pass


EXCEPTION_RECORD._fields_ = [
    ("ExceptionCode", W.DWORD),
    ("ExceptionFlags", W.DWORD),
    ("ExceptionRecord", C.POINTER(EXCEPTION_RECORD)),
    ("ExceptionAddress", C.c_void_p),
    ("NumberParameters", W.DWORD),
    ("ExceptionInformation", C.c_ulonglong * 15),
]


class EXCEPTION_DEBUG_INFO(C.Structure):
    _fields_ = [
        ("ExceptionRecord", EXCEPTION_RECORD),
        ("dwFirstChance", W.DWORD),
    ]


class CREATE_THREAD_DEBUG_INFO(C.Structure):
    _fields_ = [
        ("hThread", W.HANDLE),
        ("lpThreadLocalBase", C.c_void_p),
        ("lpStartAddress", C.c_void_p),
    ]


class CREATE_PROCESS_DEBUG_INFO(C.Structure):
    _fields_ = [
        ("hFile", W.HANDLE),
        ("hProcess", W.HANDLE),
        ("hThread", W.HANDLE),
        ("lpBaseOfImage", C.c_void_p),
        ("dwDebugInfoFileOffset", W.DWORD),
        ("nDebugInfoSize", W.DWORD),
        ("lpThreadLocalBase", C.c_void_p),
        ("lpStartAddress", C.c_void_p),
        ("lpImageName", C.c_void_p),
        ("fUnicode", W.WORD),
    ]


class DEBUG_EVENT_UNION(C.Union):
    _fields_ = [
        ("Exception", EXCEPTION_DEBUG_INFO),
        ("CreateThread", CREATE_THREAD_DEBUG_INFO),
        ("CreateProcess", CREATE_PROCESS_DEBUG_INFO),
        ("_pad", C.c_byte * 160),
    ]


class DEBUG_EVENT(C.Structure):
    _fields_ = [
        ("dwDebugEventCode", W.DWORD),
        ("dwProcessId", W.DWORD),
        ("dwThreadId", W.DWORD),
        ("u", DEBUG_EVENT_UNION),
    ]


class THREADENTRY32(C.Structure):
    _fields_ = [
        ("dwSize", W.DWORD),
        ("cntUsage", W.DWORD),
        ("th32ThreadID", W.DWORD),
        ("th32OwnerProcessID", W.DWORD),
        ("tpBasePri", W.LONG),
        ("tpDeltaPri", W.LONG),
        ("dwFlags", W.DWORD),
    ]


# Debug event codes
EXCEPTION_DEBUG_EVENT = 1
CREATE_THREAD_DEBUG_EVENT = 2
CREATE_PROCESS_DEBUG_EVENT = 3
EXIT_PROCESS_DEBUG_EVENT = 5

# Exception codes
EXCEPTION_BREAKPOINT = 0x80000003
EXCEPTION_SINGLE_STEP = 0x80000004
STATUS_WX86_BREAKPOINT = 0x4000001F

# Continue status
DBG_CONTINUE = 0x00010002
DBG_EXCEPTION_NOT_HANDLED = 0x80010001

# Access / Context flags
PROCESS_ALL_ACCESS = 0x1F0FFF
THREAD_ALL_CONTEXT = 0x0000001A  # SUSPEND_RESUME | GET_CONTEXT | SET_CONTEXT
TH32CS_SNAPTHREAD = 0x00000004
INVALID_HANDLE_VALUE = C.c_void_p(-1).value

# Win64 CONTEXT constants & offsets (verified on AMD64)
CONTEXT_AMD64 = 0x00100000
CONTEXT_CONTROL = CONTEXT_AMD64 | 0x00000001
CONTEXT_INTEGER = CONTEXT_AMD64 | 0x00000002
CONTEXT_DEBUG_REGISTERS = CONTEXT_AMD64 | 0x00000010
CONTEXT_FLAGS_ALL = CONTEXT_CONTROL | CONTEXT_INTEGER | CONTEXT_DEBUG_REGISTERS

_OFF_CONTEXT_FLAGS = 0x30
_OFF_EFLAGS = 0x44
_OFF_DR0 = 0x48
_OFF_DR1 = 0x50
_OFF_DR2 = 0x58
_OFF_DR3 = 0x60
_OFF_DR6 = 0x68
_OFF_DR7 = 0x70
_OFF_RIP = 0xF8

INT3 = b"\xCC"

k.DebugActiveProcess.argtypes = [W.DWORD]
k.DebugActiveProcess.restype = W.BOOL
k.DebugActiveProcessStop.argtypes = [W.DWORD]
k.DebugActiveProcessStop.restype = W.BOOL
k.DebugSetProcessKillOnExit.argtypes = [W.BOOL]
k.DebugSetProcessKillOnExit.restype = W.BOOL
k.WaitForDebugEvent.argtypes = [C.POINTER(DEBUG_EVENT), W.DWORD]
k.WaitForDebugEvent.restype = W.BOOL
k.ContinueDebugEvent.argtypes = [W.DWORD, W.DWORD, W.DWORD]
k.ContinueDebugEvent.restype = W.BOOL
k.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
k.OpenProcess.restype = W.HANDLE
k.ReadProcessMemory.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
k.ReadProcessMemory.restype = W.BOOL
k.WriteProcessMemory.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
k.WriteProcessMemory.restype = W.BOOL
k.VirtualProtectEx.argtypes = [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, C.POINTER(W.DWORD)]
k.VirtualProtectEx.restype = W.BOOL
k.FlushInstructionCache.argtypes = [W.HANDLE, C.c_void_p, C.c_size_t]
k.FlushInstructionCache.restype = W.BOOL
k.CloseHandle.argtypes = [W.HANDLE]
k.OpenThread.argtypes = [W.DWORD, W.BOOL, W.DWORD]
k.OpenThread.restype = W.HANDLE
k.SuspendThread.argtypes = [W.HANDLE]
k.SuspendThread.restype = W.DWORD
k.ResumeThread.argtypes = [W.HANDLE]
k.ResumeThread.restype = W.DWORD
k.GetThreadContext.argtypes = [W.HANDLE, C.c_void_p]
k.GetThreadContext.restype = W.BOOL
k.SetThreadContext.argtypes = [W.HANDLE, C.c_void_p]
k.SetThreadContext.restype = W.BOOL
k.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
k.CreateToolhelp32Snapshot.restype = W.HANDLE
k.Thread32First.argtypes = [W.HANDLE, C.POINTER(THREADENTRY32)]
k.Thread32First.restype = W.BOOL
k.Thread32Next.argtypes = [W.HANDLE, C.POINTER(THREADENTRY32)]
k.Thread32Next.restype = W.BOOL


def _alloc_context():
    """Allocate a 16-byte aligned Win64 CONTEXT buffer (1232 bytes)."""
    raw = (C.c_ubyte * 1248)()
    aligned = (C.addressof(raw) + 15) & ~15
    return raw, aligned


def _ctx_u32(ptr, offset):
    return C.c_uint32.from_address(ptr + offset)


def _ctx_u64(ptr, offset):
    return C.c_uint64.from_address(ptr + offset)


def _len_bits(size: int) -> int:
    return {1: 0b00, 2: 0b01, 4: 0b11, 8: 0b10}.get(size, 0b11)


def _cond_bits(access: str) -> int:
    return 0b01 if access == "write" else 0b11  # 01=write, 11=read/write


class Debugger:
    """
    Attach to a PID as a Win32 debugger.

    Supports:
    - Software (INT3) breakpoints on code addresses (auto-rewinds RIP and re-arms).
    - Hardware (DR0-DR3) watchpoints on data addresses (detects which RIP writes/reads).
    """

    def __init__(self, pid: int, callback):
        self.pid = int(pid)
        self.callback = callback
        self._handle = k.OpenProcess(PROCESS_ALL_ACCESS, False, self.pid)
        if not self._handle:
            raise C.WinError(C.get_last_error())
        self._lock = threading.Lock()
        self._breakpoints: dict[int, bytes] = {}  # addr -> original byte
        self._rearm: dict[int, int] = {}  # tid -> bp_addr waiting for single-step re-arm
        self._hw_slots: dict[int, tuple[int, str, int]] = {}  # slot 0..3 -> (addr, access, size)
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._initial_bp_ready = threading.Event()
        self._attach_error: Exception | None = None
        self._initial_bp_seen = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="cc-debugger")
        self.attached = False
        self.errors: list[str] = []

    def attach(self):
        self._stop.clear()
        self._ready.clear()
        self._initial_bp_ready.clear()
        self._attach_error = None
        self._thread.start()
        self._ready.wait(timeout=5.0)
        if self._attach_error is not None:
            if self._handle:
                k.CloseHandle(self._handle)
                self._handle = None
            raise self._attach_error
        if not self.attached:
            raise RuntimeError("Debugger failed to attach within timeout.")
        # Wait briefly for Windows' initial loader breakpoint so thread contexts are stable
        self._initial_bp_ready.wait(timeout=1.5)

    def detach(self):
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=3.0)
        self.attached = False
        if self._handle:
            k.CloseHandle(self._handle)
            self._handle = None

    # ── Memory byte helpers ──────────────────────────────────────────────────

    def _read_byte(self, address: int) -> bytes:
        buf = C.create_string_buffer(1)
        count = C.c_size_t()
        if not k.ReadProcessMemory(self._handle, address, buf, 1, C.byref(count)) or count.value != 1:
            raise OSError(f"Cannot read memory at {hex(address)} (WinError {C.get_last_error()})")
        return buf.raw

    def _write_byte(self, address: int, data: bytes):
        buf = C.create_string_buffer(data, 1)
        count = C.c_size_t()
        ok = k.WriteProcessMemory(self._handle, address, buf, 1, C.byref(count))
        if not ok or count.value != 1:
            old_protect = W.DWORD(0)
            changed = bool(k.VirtualProtectEx(self._handle, address, 1, 0x40, C.byref(old_protect)))
            try:
                count.value = 0
                ok = k.WriteProcessMemory(self._handle, address, buf, 1, C.byref(count))
                err = C.get_last_error()
            finally:
                if changed:
                    k.VirtualProtectEx(
                        self._handle, address, 1, old_protect.value, C.byref(W.DWORD(0))
                    )
            if not ok or count.value != 1:
                raise OSError(f"Cannot write breakpoint at {hex(address)} (WinError {err})")
        k.FlushInstructionCache(self._handle, address, 1)

    # ── Software breakpoints ─────────────────────────────────────────────────

    def set_breakpoint(self, address: int):
        with self._lock:
            if address in self._breakpoints:
                return
            orig = self._read_byte(address)
            self._write_byte(address, INT3)
            self._breakpoints[address] = orig

    def remove_breakpoint(self, address: int):
        with self._lock:
            orig = self._breakpoints.pop(address, None)
            if orig is not None:
                self._write_byte(address, orig)

    def _remove_all_breakpoints(self):
        with self._lock:
            for addr, orig in list(self._breakpoints.items()):
                try:
                    self._write_byte(addr, orig)
                except Exception:
                    pass
            self._breakpoints.clear()
            self._rearm.clear()

    def list_breakpoints(self) -> list[int]:
        with self._lock:
            return list(self._breakpoints.keys())

    # ── Hardware watchpoints (DR0-DR3) ───────────────────────────────────────

    def _apply_hw_to_thread(self, h_thread: int, slots_snapshot: dict[int, tuple[int, str, int]]):
        raw, ctx_ptr = _alloc_context()
        _ctx_u32(ctx_ptr, _OFF_CONTEXT_FLAGS).value = CONTEXT_DEBUG_REGISTERS
        if not k.GetThreadContext(h_thread, ctx_ptr):
            return
        dr_offsets = (_OFF_DR0, _OFF_DR1, _OFF_DR2, _OFF_DR3)
        dr7 = 0
        for slot in range(4):
            if slot in slots_snapshot:
                addr, access, size = slots_snapshot[slot]
                _ctx_u64(ctx_ptr, dr_offsets[slot]).value = addr
                dr7 |= 1 << (slot * 2)  # L0..L3 local enable
                rw = _cond_bits(access)
                ln = _len_bits(size)
                dr7 |= ((ln << 2) | rw) << (16 + slot * 4)
            else:
                _ctx_u64(ctx_ptr, dr_offsets[slot]).value = 0
        _ctx_u64(ctx_ptr, _OFF_DR6).value = 0
        _ctx_u64(ctx_ptr, _OFF_DR7).value = dr7
        _ctx_u32(ctx_ptr, _OFF_CONTEXT_FLAGS).value = CONTEXT_DEBUG_REGISTERS
        k.SetThreadContext(h_thread, ctx_ptr)

    def _sync_all_threads_hw(self):
        with self._lock:
            slots_snapshot = dict(self._hw_slots)
        snap = k.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
        if snap == INVALID_HANDLE_VALUE or not snap:
            return
        try:
            te = THREADENTRY32()
            te.dwSize = C.sizeof(THREADENTRY32)
            if not k.Thread32First(snap, C.byref(te)):
                return
            while True:
                if te.th32OwnerProcessID == self.pid:
                    ht = k.OpenThread(THREAD_ALL_CONTEXT, False, te.th32ThreadID)
                    if ht:
                        try:
                            suspended = k.SuspendThread(ht)
                            try:
                                self._apply_hw_to_thread(ht, slots_snapshot)
                            finally:
                                if suspended != 0xFFFFFFFF:
                                    k.ResumeThread(ht)
                        finally:
                            k.CloseHandle(ht)
                if not k.Thread32Next(snap, C.byref(te)):
                    break
        finally:
            k.CloseHandle(snap)

    def set_watchpoint(self, address: int, access: str = "write", size: int = 4) -> int:
        if access not in ("write", "readwrite"):
            raise ValueError("Watchpoint access must be 'write' or 'readwrite'.")
        if size not in (1, 2, 4, 8):
            raise ValueError("Watchpoint size must be 1, 2, 4, or 8 bytes.")
        if address % size != 0:
            raise ValueError(f"Address {hex(address)} must be aligned to {size} bytes.")
        with self._lock:
            for slot, (addr, _, _) in self._hw_slots.items():
                if addr == address:
                    self._hw_slots[slot] = (address, access, size)
                    break
            else:
                free_slot = next((s for s in range(4) if s not in self._hw_slots), None)
                if free_slot is None:
                    raise ValueError("All 4 hardware debug registers (DR0-DR3) are in use.")
                self._hw_slots[free_slot] = (address, access, size)
                slot = free_slot
        self._sync_all_threads_hw()
        return slot

    def remove_watchpoint(self, address: int) -> bool:
        removed = False
        with self._lock:
            for slot, (addr, _, _) in list(self._hw_slots.items()):
                if addr == address:
                    del self._hw_slots[slot]
                    removed = True
        if removed:
            self._sync_all_threads_hw()
        return removed

    def list_watchpoints(self) -> list[dict]:
        with self._lock:
            return [
                {"slot": f"DR{slot}", "address": hex(addr), "access": access, "size": size}
                for slot, (addr, access, size) in sorted(self._hw_slots.items())
            ]

    # ── Debug event loop (thread-affined to self._thread) ────────────────────

    def _loop(self):
        if not k.DebugActiveProcess(self.pid):
            self._attach_error = C.WinError(C.get_last_error())
            self._ready.set()
            return
        k.DebugSetProcessKillOnExit(False)
        self.attached = True
        self._ready.set()

        # Apply any pre-existing hardware watchpoints to threads
        self._sync_all_threads_hw()

        event = DEBUG_EVENT()
        try:
            while not self._stop.is_set():
                if not k.WaitForDebugEvent(C.byref(event), 50):
                    continue

                status = DBG_CONTINUE
                code = event.dwDebugEventCode
                pid, tid = event.dwProcessId, event.dwThreadId

                if code == EXIT_PROCESS_DEBUG_EVENT:
                    k.ContinueDebugEvent(pid, tid, DBG_CONTINUE)
                    self.attached = False
                    break

                elif code == CREATE_PROCESS_DEBUG_EVENT:
                    h_file = event.u.CreateProcess.hFile
                    if h_file:
                        k.CloseHandle(h_file)

                elif code == CREATE_THREAD_DEBUG_EVENT:
                    with self._lock:
                        slots_snapshot = dict(self._hw_slots)
                    if slots_snapshot and event.u.CreateThread.hThread:
                        self._apply_hw_to_thread(event.u.CreateThread.hThread, slots_snapshot)

                elif code == EXCEPTION_DEBUG_EVENT:
                    exc = event.u.Exception.ExceptionRecord
                    addr = exc.ExceptionAddress or 0
                    exc_code = exc.ExceptionCode

                    if exc_code in (EXCEPTION_BREAKPOINT, STATUS_WX86_BREAKPOINT):
                        with self._lock:
                            orig = self._breakpoints.get(addr)
                        if orig is not None:
                            # Restore original instruction byte, rewind RIP, single-step to re-arm
                            self._write_byte(addr, orig)
                            ht = k.OpenThread(THREAD_ALL_CONTEXT, False, tid)
                            if ht:
                                try:
                                    raw, ctx_ptr = _alloc_context()
                                    _ctx_u32(ctx_ptr, _OFF_CONTEXT_FLAGS).value = (
                                        CONTEXT_CONTROL | CONTEXT_INTEGER
                                    )
                                    if k.GetThreadContext(ht, ctx_ptr):
                                        _ctx_u64(ctx_ptr, _OFF_RIP).value = addr
                                        _ctx_u32(ctx_ptr, _OFF_EFLAGS).value |= 0x100  # Trap Flag
                                        k.SetThreadContext(ht, ctx_ptr)
                                        with self._lock:
                                            self._rearm[tid] = addr
                                finally:
                                    k.CloseHandle(ht)
                            try:
                                self.callback(addr, tid, watch_address=None, kind="breakpoint")
                            except Exception as e:
                                self.errors.append(str(e))
                            status = DBG_CONTINUE
                        elif not self._initial_bp_seen:
                            # Initial Windows attach loader breakpoint — MUST be DBG_CONTINUE
                            self._initial_bp_seen = True
                            status = DBG_CONTINUE
                            k.ContinueDebugEvent(pid, tid, status)
                            self._initial_bp_ready.set()
                            continue
                        else:
                            status = DBG_EXCEPTION_NOT_HANDLED

                    elif exc_code == EXCEPTION_SINGLE_STEP:
                        handled = False
                        with self._lock:
                            rearm_addr = self._rearm.pop(tid, None)
                            if rearm_addr is not None and rearm_addr in self._breakpoints:
                                try:
                                    self._write_byte(rearm_addr, INT3)
                                except Exception:
                                    pass
                                handled = True

                        ht = k.OpenThread(THREAD_ALL_CONTEXT, False, tid)
                        if ht:
                            try:
                                raw, ctx_ptr = _alloc_context()
                                _ctx_u32(ctx_ptr, _OFF_CONTEXT_FLAGS).value = CONTEXT_FLAGS_ALL
                                if k.GetThreadContext(ht, ctx_ptr):
                                    dr6 = _ctx_u64(ctx_ptr, _OFF_DR6).value
                                    rip = _ctx_u64(ctx_ptr, _OFF_RIP).value
                                    if dr6 & 0xF:
                                        handled = True
                                        with self._lock:
                                            slots_snapshot = dict(self._hw_slots)
                                        for slot in range(4):
                                            if (dr6 & (1 << slot)) and slot in slots_snapshot:
                                                w_addr, w_access, _ = slots_snapshot[slot]
                                                try:
                                                    self.callback(
                                                        rip,
                                                        tid,
                                                        watch_address=w_addr,
                                                        kind=f"hw_{w_access}",
                                                    )
                                                except Exception as e:
                                                    self.errors.append(str(e))
                                        _ctx_u64(ctx_ptr, _OFF_DR6).value = 0
                                        _ctx_u32(ctx_ptr, _OFF_CONTEXT_FLAGS).value = (
                                            CONTEXT_DEBUG_REGISTERS
                                        )
                                        k.SetThreadContext(ht, ctx_ptr)
                            finally:
                                k.CloseHandle(ht)
                        status = DBG_CONTINUE if handled else DBG_EXCEPTION_NOT_HANDLED

                    else:
                        status = DBG_EXCEPTION_NOT_HANDLED

                k.ContinueDebugEvent(pid, tid, status)
        finally:
            self._remove_all_breakpoints()
            with self._lock:
                self._hw_slots.clear()
            self._sync_all_threads_hw()
            if self.attached:
                k.DebugActiveProcessStop(self.pid)
                self.attached = False


# ── Session-level debugger state ─────────────────────────────────────────────

class DebuggerState:
    """Wrapper held by Session to manage one Debugger instance."""

    def __init__(self):
        self._dbg: Debugger | None = None
        self.hits: list[dict] = []  # [{address, watch_address, kind, tid, time}]
        self.lock = threading.Lock()

    def _on_hit(self, address: int, tid: int, watch_address=None, kind="breakpoint"):
        with self.lock:
            self.hits.append(
                {
                    "address": hex(address),
                    "watch_address": hex(watch_address) if watch_address is not None else "",
                    "kind": kind,
                    "tid": tid,
                    "time": time.time(),
                }
            )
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
        with self.lock:
            self.hits.clear()
        return {"detached": True}

    def set_breakpoint(self, address: int):
        if not self._dbg or not self._dbg.attached:
            raise RuntimeError("Debugger not attached. Attach debugger first.")
        self._dbg.set_breakpoint(address)
        return {"breakpoint_set": True, "address": hex(address)}

    def remove_breakpoint(self, address: int):
        if not self._dbg or not self._dbg.attached:
            raise RuntimeError("Debugger not attached.")
        self._dbg.remove_breakpoint(address)
        return {"breakpoint_removed": True, "address": hex(address)}

    def list_breakpoints(self) -> list[str]:
        if not self._dbg:
            return []
        return [hex(a) for a in self._dbg.list_breakpoints()]

    def set_watchpoint(self, address: int, access: str = "write", size: int = 4):
        if not self._dbg or not self._dbg.attached:
            raise RuntimeError("Debugger not attached. Attach debugger first.")
        slot = self._dbg.set_watchpoint(address, access, size)
        return {
            "watchpoint_set": True,
            "slot": f"DR{slot}",
            "address": hex(address),
            "access": access,
            "size": size,
        }

    def remove_watchpoint(self, address: int):
        if not self._dbg or not self._dbg.attached:
            raise RuntimeError("Debugger not attached.")
        removed = self._dbg.remove_watchpoint(address)
        return {"watchpoint_removed": removed, "address": hex(address)}

    def list_watchpoints(self) -> list[dict]:
        if not self._dbg:
            return []
        return self._dbg.list_watchpoints()

    def status(self) -> dict:
        with self.lock:
            recent = list(reversed(self.hits[-30:]))
            count = len(self.hits)
        return {
            "attached": bool(self._dbg and self._dbg.attached),
            "breakpoints": self.list_breakpoints(),
            "watchpoints": self.list_watchpoints(),
            "hit_count": count,
            "recent_hits": recent,
        }
