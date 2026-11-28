"""Windows process memory primitives: privileges, read, write, region scan, disassembly."""

import ctypes as C
import math
import os
import struct
import sys
import time
from ctypes import wintypes as W

import psutil

TYPES = {"int32": "i", "uint32": "I", "int64": "q", "float32": "f", "float64": "d"}
ALL_TYPES = ("int32", "uint32", "int64", "float32", "float64", "v8_smi")
AUTO_SCAN_TYPES = ("int32", "float64", "float32", "int64", "v8_smi")

k = C.WinDLL("kernel32", use_last_error=True)
u32 = C.WinDLL("user32", use_last_error=True)
adv = C.WinDLL("advapi32", use_last_error=True)
shell32 = C.WinDLL("shell32", use_last_error=True)

k.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
k.OpenProcess.restype = W.HANDLE
k.GetCurrentProcess.argtypes = []
k.GetCurrentProcess.restype = W.HANDLE
k.CloseHandle.argtypes = [W.HANDLE]
k.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
k.WaitForSingleObject.restype = W.DWORD
k.ReadProcessMemory.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
k.ReadProcessMemory.restype = W.BOOL
k.WriteProcessMemory.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
k.WriteProcessMemory.restype = W.BOOL
k.VirtualProtectEx.argtypes = [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, C.POINTER(W.DWORD)]
k.VirtualProtectEx.restype = W.BOOL
k.FlushInstructionCache.argtypes = [W.HANDLE, C.c_void_p, C.c_size_t]
k.FlushInstructionCache.restype = W.BOOL


class SYSTEM_INFO(C.Structure):
    _fields_ = [
        ("wProcessorArchitecture", W.WORD),
        ("wReserved", W.WORD),
        ("dwPageSize", W.DWORD),
        ("lpMinimumApplicationAddress", C.c_void_p),
        ("lpMaximumApplicationAddress", C.c_void_p),
        ("dwActiveProcessorMask", C.c_size_t),
        ("dwNumberOfProcessors", W.DWORD),
        ("dwProcessorType", W.DWORD),
        ("dwAllocationGranularity", W.DWORD),
        ("wProcessorLevel", W.WORD),
        ("wProcessorRevision", W.WORD),
    ]


k.GetSystemInfo.argtypes = [C.POINTER(SYSTEM_INFO)]
k.GetSystemInfo.restype = None


class LUID(C.Structure):
    _fields_ = [("LowPart", W.DWORD), ("HighPart", W.LONG)]


class LUID_AND_ATTRIBUTES(C.Structure):
    _fields_ = [("Luid", LUID), ("Attributes", W.DWORD)]


class TOKEN_PRIVILEGES(C.Structure):
    _fields_ = [("PrivilegeCount", W.DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]


adv.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)]
adv.OpenProcessToken.restype = W.BOOL
adv.LookupPrivilegeValueW.argtypes = [W.LPCWSTR, W.LPCWSTR, C.POINTER(LUID)]
adv.LookupPrivilegeValueW.restype = W.BOOL
adv.AdjustTokenPrivileges.argtypes = [
    W.HANDLE, W.BOOL, C.POINTER(TOKEN_PRIVILEGES), W.DWORD, C.c_void_p, C.c_void_p,
]
adv.AdjustTokenPrivileges.restype = W.BOOL
shell32.IsUserAnAdmin.argtypes = []
shell32.IsUserAnAdmin.restype = W.BOOL
shell32.ShellExecuteW.argtypes = [W.HWND, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, C.c_int]
shell32.ShellExecuteW.restype = W.HINSTANCE

# Access flags:
# 0x1F0FFF: PROCESS_ALL_ACCESS
# 0x100438: PROCESS_VM_READ | PROCESS_VM_WRITE | PROCESS_VM_OPERATION | PROCESS_QUERY_INFORMATION | SYNCHRONIZE
# 0x100410: PROCESS_VM_READ | PROCESS_QUERY_INFORMATION | SYNCHRONIZE
_ACCESS_MODES = (
    (0x1F0FFF, True),
    (0x100438, True),
    (0x100410, False),
)

_PRIVILEGE_CACHE = None


def is_admin() -> bool:
    """Return True if the current process has Administrator privileges."""
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def enable_debug_privilege() -> bool:
    """Attempt to enable SeDebugPrivilege on the current process token."""
    global _PRIVILEGE_CACHE
    if _PRIVILEGE_CACHE is True:
        return True
    token = W.HANDLE()
    # TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY = 0x0028
    if not adv.OpenProcessToken(k.GetCurrentProcess(), 0x0028, C.byref(token)):
        _PRIVILEGE_CACHE = False
        return False
    try:
        luid = LUID()
        if not adv.LookupPrivilegeValueW(None, "SeDebugPrivilege", C.byref(luid)):
            _PRIVILEGE_CACHE = False
            return False
        tp = TOKEN_PRIVILEGES()
        tp.PrivilegeCount = 1
        tp.Privileges[0].Luid = luid
        tp.Privileges[0].Attributes = 0x00000002  # SE_PRIVILEGE_ENABLED
        ok = adv.AdjustTokenPrivileges(token, False, C.byref(tp), 0, None, None)
        err = C.get_last_error()
        # ERROR_SUCCESS (0) means all requested privileges were adjusted;
        # ERROR_NOT_ALL_ASSIGNED (1300) means the token lacks SeDebugPrivilege.
        granted = bool(ok) and err == 0
        _PRIVILEGE_CACHE = granted
        return granted
    finally:
        k.CloseHandle(token)


def relaunch_as_admin() -> bool:
    """Re-launch the current application with a UAC Administrator prompt."""
    exe = sys.executable
    if getattr(sys, "frozen", False):
        params = " ".join(f'"{a}"' for a in sys.argv[1:])
    else:
        if os.path.basename(exe).lower() == "python.exe":
            pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
            if os.path.exists(pythonw):
                exe = pythonw
        params = " ".join(f'"{a}"' for a in sys.argv)
    rc = shell32.ShellExecuteW(None, "runas", exe, params, os.getcwd(), 1)
    return int(rc) > 32


def system_max_address() -> int:
    """Return the platform's maximum user-mode application address (rounded up to page)."""
    si = SYSTEM_INFO()
    k.GetSystemInfo(C.byref(si))
    top = si.lpMaximumApplicationAddress or 0x7FFFFFFEFFFF
    return min(0x7FFFFFFF0000, ((top + 0xFFF) // 0x1000) * 0x1000)


class MBI(C.Structure):
    _fields_ = [
        ("BaseAddress", C.c_void_p),
        ("AllocationBase", C.c_void_p),
        ("AllocationProtect", W.DWORD),
        ("PartitionId", W.WORD),
        ("RegionSize", C.c_size_t),
        ("State", W.DWORD),
        ("Protect", W.DWORD),
        ("Type", W.DWORD),
    ]


k.VirtualQueryEx.argtypes = [W.HANDLE, C.c_void_p, C.POINTER(MBI), C.c_size_t]
k.VirtualQueryEx.restype = C.c_size_t


# ── Disassembler (capstone with safe hex fallback) ────────────────────────────
try:
    import capstone

    _cs = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    _cs.detail = True
    _CAPSTONE_OK = True
except ImportError:
    _cs = None
    _CAPSTONE_OK = False


def disassemble_bytes(data: bytes, base_address: int, max_insns: int = 100) -> list:
    """Disassemble raw bytes starting at base_address. Returns list of dicts."""
    if not _CAPSTONE_OK:
        rows = []
        for offset in range(0, min(len(data), max_insns * 8), 8):
            chunk = data[offset : offset + 8]
            rows.append(
                {
                    "address": hex(base_address + offset),
                    "mnemonic": "db",
                    "op_str": " ".join(f"{b:02x}" for b in chunk)
                    + "  (install capstone for full x86-64)",
                    "bytes": chunk.hex(),
                    "size": len(chunk),
                }
            )
        return rows
    result = []
    for insn in _cs.disasm(data, base_address):
        result.append(
            {
                "address": hex(insn.address),
                "mnemonic": insn.mnemonic,
                "op_str": insn.op_str,
                "bytes": insn.bytes.hex(),
                "size": insn.size,
            }
        )
        if len(result) >= max_insns:
            break
    return result


def _window_titles() -> dict[int, str]:
    """Map PID -> visible top-level window title."""
    titles: dict[int, str] = {}
    cb_type = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)

    def enum_cb(hwnd, _lparam):
        if u32.IsWindowVisible(hwnd):
            length = u32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = C.create_unicode_buffer(length + 1)
                u32.GetWindowTextW(hwnd, buf, length + 1)
                text = buf.value.strip()
                if text:
                    pid = W.DWORD()
                    u32.GetWindowThreadProcessId(hwnd, C.byref(pid))
                    if pid.value and pid.value not in titles:
                        titles[pid.value] = text
        return True

    try:
        u32.EnumWindows(cb_type(enum_cb), 0)
    except Exception:
        pass
    return titles


_BROWSER_EXES = {"chrome.exe", "msedge.exe", "brave.exe", "opera.exe", "vivaldi.exe"}


def _browser_role(name: str, cmdline: list | None) -> str:
    if name.lower() not in _BROWSER_EXES or not cmdline:
        return ""
    if "--extension-process" in cmdline:
        return "Extension"
    for arg in cmdline:
        if arg.startswith("--type="):
            t = arg[7:]
            return {
                "renderer": "Tab",
                "gpu-process": "GPU",
                "utility": "Utility",
                "crashpad-handler": "Crashpad",
            }.get(t, t.title())
    return "Browser"


def processes():
    titles = _window_titles()
    rows = []
    tab_procs = []
    for p in psutil.process_iter(["pid", "name", "cmdline", "memory_info", "cpu_times"]):
        info = p.info
        pid = info["pid"]
        name = info.get("name") or ""
        title = titles.get(pid, "")
        role = _browser_role(name, info.get("cmdline"))
        mem = info.get("memory_info")
        rss_mb = round(mem.rss / 1048576, 1) if mem else 0.0
        ct = info.get("cpu_times")
        cpu_s = round((ct.user + ct.system) if ct else 0.0, 1)
        row = {
            "pid": pid,
            "name": name,
            "title": title,
            "role": role,
            "rss_mb": rss_mb,
            "cpu_s": cpu_s,
            "live_cpu": 0.0,
        }
        rows.append(row)
        if role == "Tab":
            try:
                p.cpu_percent(None)
                tab_procs.append((p, row))
            except psutil.Error:
                pass
    if tab_procs:
        time.sleep(0.15)
        for p, row in tab_procs:
            try:
                live = round(p.cpu_percent(None), 1)
            except psutil.Error:
                live = 0.0
            row["live_cpu"] = live
            if live > 0.1 or row["cpu_s"] >= 15.0:
                row["role"] = "Active Tab"

    def sort_key(r):
        role = r["role"]
        if r["title"]:
            tier = 0
        elif role == "Active Tab":
            tier = 1
        elif role == "Tab":
            tier = 2
        elif r["name"] and not role:
            tier = 3
        elif role:
            tier = 4
        else:
            tier = 5
        return (
            tier,
            -r["live_cpu"] if role == "Active Tab" else 0.0,
            -r["cpu_s"] if role in ("Active Tab", "Tab") else 0.0,
            -r["rss_mb"] if role in ("Active Tab", "Tab") else 0.0,
            r["name"].lower(),
            r["pid"],
        )

    return sorted(rows, key=sort_key)


def type_size(kind: str) -> int:
    if kind == "v8_smi":
        return 4
    if kind in TYPES:
        return struct.calcsize(TYPES[kind])
    raise ValueError("Unsupported value type: " + str(kind))


def pack(kind, value):
    if kind == "auto":
        for candidate in AUTO_SCAN_TYPES:
            try:
                return pack(candidate, value)
            except ValueError:
                continue
        raise ValueError("Enter a valid numeric value.")
    if kind == "v8_smi":
        try:
            n = int(value)
            if n < -(2**30) or n >= 2**30:
                raise OverflowError("V8 SMI out of 31-bit signed range")
            return struct.pack("<i", n * 2)
        except (ValueError, OverflowError, struct.error) as e:
            raise ValueError("Enter a valid integer within 31-bit V8 SMI range.") from e
    if kind not in TYPES:
        raise ValueError("Unsupported value type: " + str(kind))
    try:
        number = float(value) if kind.startswith("float") else int(value)
        if isinstance(number, float) and not math.isfinite(number):
            raise ValueError("A finite number is required.")
        return struct.pack("<" + TYPES[kind], number)
    except (ValueError, OverflowError, struct.error) as e:
        raise ValueError(f"Enter a valid {kind} value within its numeric range.") from e


def unpack(kind, data):
    if kind == "v8_smi":
        return struct.unpack("<i", data)[0] >> 1
    return struct.unpack("<" + TYPES[kind], data)[0]


class Process:
    def __init__(self, pid):
        if C.sizeof(C.c_void_p) != 8:
            raise RuntimeError("Use 64-bit Python.")
        enable_debug_privilege()
        self.pid = int(pid)
        self.created = psutil.Process(pid).create_time()
        self.handle = None
        self.can_write = False
        last_err = 0
        for access, writable in _ACCESS_MODES:
            h = k.OpenProcess(access, False, self.pid)
            if h:
                self.handle = h
                self.can_write = writable
                break
            last_err = C.get_last_error()
        if not self.handle:
            if last_err == 5:
                hint = (
                    "CheatCraft is not running as Administrator; click 'Elevate (Admin)' to access elevated processes."
                    if not is_admin()
                    else "The target uses Protected Process Light (PPL) or kernel anti-cheat protection, which Windows blocks from user-mode."
                )
                raise PermissionError(
                    5,
                    f"Windows denied access to PID {self.pid}. {hint}",
                )
            raise C.WinError(last_err)

    def close(self):
        if self.handle:
            k.CloseHandle(self.handle)
            self.handle = None

    def alive(self):
        if not self.handle or k.WaitForSingleObject(self.handle, 0) != 258:
            raise RuntimeError("Target exited. Attach again.")

    def read(self, address, size):
        self.alive()
        buf = C.create_string_buffer(size)
        count = C.c_size_t()
        if (
            not k.ReadProcessMemory(self.handle, address, buf, size, C.byref(count))
            or count.value != size
        ):
            raise OSError("Memory is no longer readable at " + hex(address))
        return buf.raw

    def write(self, address: int, data: bytes) -> int:
        """Write bytes to the target process. Returns number of bytes written."""
        self.alive()
        if not self.can_write:
            raise PermissionError(
                f"Read-only handle for PID {self.pid}. Run CheatCraft as Administrator to write memory."
            )
        if address < 0 or address >= 0x7FFFFFFF0000:
            raise ValueError("Address is outside the supported application address space.")
        if not data:
            return 0
        buf = C.create_string_buffer(data, len(data))
        count = C.c_size_t()
        # First try writing directly; if the page is read-only/execute-only, adjust protection.
        ok = k.WriteProcessMemory(self.handle, address, buf, len(data), C.byref(count))
        if not ok or count.value != len(data):
            old_protect = W.DWORD(0)
            prot_changed = bool(
                k.VirtualProtectEx(self.handle, address, len(data), 0x40, C.byref(old_protect))
            )
            try:
                count.value = 0
                ok = k.WriteProcessMemory(self.handle, address, buf, len(data), C.byref(count))
                err = C.get_last_error()
            finally:
                if prot_changed:
                    k.VirtualProtectEx(
                        self.handle, address, len(data), old_protect.value, C.byref(W.DWORD(0))
                    )
            if not ok or count.value != len(data):
                raise OSError(
                    f"WriteProcessMemory failed at {hex(address)} (WinError {err}): "
                    f"wrote {count.value}/{len(data)} bytes"
                )
        k.FlushInstructionCache(self.handle, address, len(data))
        return count.value

    def disassemble(self, address: int, size: int = 256, max_insns: int = 60) -> list:
        """Read `size` bytes at address and return disassembled instructions."""
        self.alive()
        try:
            data = self.read(address, size)
        except OSError as e:
            return [
                {
                    "address": hex(address),
                    "mnemonic": "error",
                    "op_str": str(e),
                    "bytes": "",
                    "size": 0,
                }
            ]
        return disassemble_bytes(data, address, max_insns)

    def value(self, address, kind):
        if kind not in ALL_TYPES:
            raise ValueError("Unsupported value type: " + str(kind))
        if address < 0 or address >= 0x7FFFFFFF0000:
            raise ValueError("Address is outside the supported application address space.")
        return unpack(kind, self.read(address, type_size(kind)))

    def regions(self, start=0, end=0x7FFFFFFF0000):
        self.alive()
        address = start
        while address < end:
            mbi = MBI()
            if not k.VirtualQueryEx(self.handle, address, C.byref(mbi), C.sizeof(mbi)):
                code = C.get_last_error()
                self.alive()
                if code == 87:  # Above the target's highest accessible address (including WOW64).
                    return
                raise OSError(
                    code, f"Cannot enumerate memory at {hex(address)}; the scan did not finish."
                )
            base, size = mbi.BaseAddress or 0, mbi.RegionSize
            if size <= 0 or base + size <= address:
                raise OSError(
                    "Windows returned an invalid memory-region size; the scan did not finish."
                )
            if mbi.State == 0x1000 and not mbi.Protect & (0x100 | 0x01) and mbi.Protect & 0xEE:
                yield max(base, start), min(base + size, end) - max(base, start)
            address = base + size

    def search(
        self,
        kind,
        value,
        start=0,
        end=0x7FFFFFFF0000,
        budget=None,
        cap=250000,
        cancel=None,
        progress=None,
        observed=None,
        hit_kinds=None,
    ):
        if kind == "auto":
            needles = []
            for knd in AUTO_SCAN_TYPES:
                try:
                    needles.append((knd, pack(knd, value)))
                except ValueError:
                    pass
            if not needles:
                raise ValueError("Enter a valid numeric value.")
            max_needle = max(len(nd) for _, nd in needles)
        else:
            needles = [(kind, pack(kind, value))]
            max_needle = len(needles[0][1])

        hits, seen, scanned, skipped = [], set(), 0, 0
        started = time.monotonic()
        limit_bytes = budget if (budget is not None and budget > 0) else None

        def stats(reason):
            return {
                "bytes": scanned,
                "skipped_bytes": skipped,
                "complete": reason == "finished" and skipped == 0,
                "reason": reason,
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }

        for base, size in self.regions(start, end):
            offset = 0
            while offset < size:
                if cancel is not None and cancel.is_set():
                    return hits, stats("cancelled")
                if limit_bytes is not None and scanned >= limit_bytes:
                    return hits, stats("byte budget")
                remaining_budget = (limit_bytes - scanned) if limit_bytes is not None else size - offset
                n = min(1024 * 1024, size - offset, remaining_budget)
                address = base + offset
                try:
                    data = self.read(address, min(n + max_needle - 1, size - offset))
                    blocks = [(address, data, n)]
                except OSError:
                    # A decommitted/protected page must not hide readable neighbours.
                    blocks = []
                    cursor = address
                    while cursor < address + n:
                        if cancel is not None and cancel.is_set():
                            return hits, stats("cancelled")
                        length = min(4096 - cursor % 4096, address + n - cursor)
                        read_length = min(
                            length + max_needle - 1, 4096 - cursor % 4096, base + size - cursor
                        )
                        try:
                            blocks.append((cursor, self.read(cursor, read_length), length))
                        except OSError:
                            skipped += length
                        cursor += length
                for block_address, data, limit in blocks:
                    for matched_kind, needle in needles:
                        nlen = len(needle)
                        pos = data.find(needle)
                        while pos >= 0 and pos < limit:
                            hit_addr = block_address + pos
                            if hit_addr % nlen == 0 and hit_addr not in seen:
                                seen.add(hit_addr)
                                hits.append(hit_addr)
                                if hit_kinds is not None:
                                    hit_kinds[hit_addr] = matched_kind
                                if observed is not None:
                                    observed[hit_addr] = data[pos : pos + nlen]
                                if len(hits) >= cap:
                                    scanned += n
                                    return hits, stats("result cap")
                            pos = data.find(needle, pos + 1)
                scanned += n
                offset += n
                if progress is not None:
                    progress({**stats("scanning"), "matches": len(hits), "address": hex(address)})
        return hits, stats("cancelled" if cancel is not None and cancel.is_set() else "finished")
