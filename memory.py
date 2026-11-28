"""Windows process memory primitives: read, write, freeze, region scan, disassembly."""

import ctypes as C
import math
import struct
import time
from ctypes import wintypes as W

import psutil

TYPES = {"int32": "i", "uint32": "I", "int64": "q", "float32": "f", "float64": "d"}
k = C.WinDLL("kernel32", use_last_error=True)
k.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
k.OpenProcess.restype = W.HANDLE
k.CloseHandle.argtypes = [W.HANDLE]
k.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
k.WaitForSingleObject.restype = W.DWORD
k.ReadProcessMemory.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
k.ReadProcessMemory.restype = W.BOOL
k.WriteProcessMemory.argtypes = [W.HANDLE, C.c_void_p, C.c_void_p, C.c_size_t, C.POINTER(C.c_size_t)]
k.WriteProcessMemory.restype = W.BOOL
k.VirtualProtectEx.argtypes = [W.HANDLE, C.c_void_p, C.c_size_t, W.DWORD, C.POINTER(W.DWORD)]
k.VirtualProtectEx.restype = W.BOOL

# Access flags: VM_READ | VM_WRITE | VM_OPERATION | QUERY_INFORMATION | SYNCHRONIZE
_PROCESS_ACCESS = 0x1F0FFF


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


# ── Disassembler (capstone) ──────────────────────────────────────────────────
try:
    import capstone
    _cs = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    _cs.detail = True
    _CAPSTONE_OK = True
except ImportError:
    _CAPSTONE_OK = False


def disassemble_bytes(data: bytes, base_address: int, max_insns: int = 100) -> list:
    """Disassemble raw bytes starting at base_address. Returns list of dicts."""
    if not _CAPSTONE_OK:
        return [{"address": hex(base_address), "mnemonic": "<capstone not installed>",
                 "op_str": "pip install capstone", "bytes": "", "size": 0}]
    result = []
    for insn in _cs.disasm(data, base_address):
        result.append({
            "address": hex(insn.address),
            "mnemonic": insn.mnemonic,
            "op_str": insn.op_str,
            "bytes": insn.bytes.hex(),
            "size": insn.size,
        })
        if len(result) >= max_insns:
            break
    return result


def processes():
    return sorted(
        [p.info for p in psutil.process_iter(["pid", "name"])],
        key=lambda p: (p["name"] or "").lower(),
    )


def pack(kind, value):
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
    return struct.unpack("<" + TYPES[kind], data)[0]


class Process:
    def __init__(self, pid):
        if C.sizeof(C.c_void_p) != 8:
            raise RuntimeError("Use 64-bit Python.")
        self.pid = int(pid)
        self.created = psutil.Process(pid).create_time()
        self.handle = k.OpenProcess(_PROCESS_ACCESS, False, pid)
        if not self.handle:
            code = C.get_last_error()
            if code == 5:
                raise PermissionError(
                    5,
                    f"Windows denied access to PID {pid}. Run CheatCraft as Administrator "
                    f"or attach to a process under the same account and privilege level. "
                    f"Protected third-party games with anti-cheat are unsupported.",
                )
            raise C.WinError(code)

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
        if address < 0 or address >= 0x7FFFFFFF0000:
            raise ValueError("Address is outside the supported application address space.")
        buf = C.create_string_buffer(data, len(data))
        count = C.c_size_t()
        # Temporarily make the page writable if needed
        old_protect = W.DWORD(0)
        k.VirtualProtectEx(self.handle, address, len(data), 0x40, C.byref(old_protect))  # PAGE_EXECUTE_READWRITE
        ok = k.WriteProcessMemory(self.handle, address, buf, len(data), C.byref(count))
        # Restore original protection
        k.VirtualProtectEx(self.handle, address, len(data), old_protect.value or 0x20, C.byref(W.DWORD(0)))
        if not ok or count.value != len(data):
            raise OSError(f"WriteProcessMemory failed at {hex(address)}: wrote {count.value}/{len(data)} bytes")
        return count.value

    def disassemble(self, address: int, size: int = 256, max_insns: int = 60) -> list:
        """Read `size` bytes at address and return disassembled instructions."""
        self.alive()
        try:
            data = self.read(address, size)
        except OSError as e:
            return [{"address": hex(address), "mnemonic": "error", "op_str": str(e), "bytes": "", "size": 0}]
        return disassemble_bytes(data, address, max_insns)

    def value(self, address, kind):
        if kind not in TYPES:
            raise ValueError("Unsupported value type: " + str(kind))
        if address < 0 or address >= 0x7FFFFFFF0000:
            raise ValueError("Address is outside the supported application address space.")
        return unpack(kind, self.read(address, struct.calcsize(TYPES[kind])))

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
        budget=256 * 1024 * 1024,
        cap=10000,
        cancel=None,
        progress=None,
        observed=None,
    ):
        needle = pack(kind, value)
        hits, scanned, skipped = [], 0, 0
        started = time.monotonic()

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
                if scanned >= budget:
                    return hits, stats("byte budget")
                n = min(1024 * 1024, size - offset, budget - scanned)
                address = base + offset
                try:
                    data = self.read(address, min(n + len(needle) - 1, size - offset))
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
                            length + len(needle) - 1, 4096 - cursor % 4096, base + size - cursor
                        )
                        try:
                            blocks.append((cursor, self.read(cursor, read_length), length))
                        except OSError:
                            skipped += length
                        cursor += length
                for block_address, data, limit in blocks:
                    pos = data.find(needle)
                    while pos >= 0 and pos < limit:
                        if (block_address + pos) % len(needle) == 0:
                            hits.append(block_address + pos)
                            if observed is not None:
                                observed[block_address + pos] = data[pos : pos + len(needle)]
                            if len(hits) >= cap:
                                scanned += n
                                return hits, stats("result cap")
                        pos = data.find(needle, pos + 1)
                scanned += n
                offset += n
                if progress is not None:
                    progress({**stats("scanning"), "matches": len(hits), "address": hex(address)})
        return hits, stats("cancelled" if cancel is not None and cancel.is_set() else "finished")
