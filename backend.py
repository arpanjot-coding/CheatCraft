import copy
import ctypes as C
import json
import os
import secrets
import struct
import sys
import threading
import time
from ctypes import wintypes as W
from multiprocessing import AuthenticationError
from multiprocessing.connection import BUFSIZE, Client, Listener, PipeListener
from pathlib import Path

import psutil

from memory import Process, enable_debug_privilege, is_admin, pack, processes, system_max_address, unpack, TYPES
from debugger import DebuggerState
from serialization import dumps
from storage import write_json
from version import VERSION

HOME = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
CONFIG = Path(os.environ.get("CHEATCRAFT_SESSION_FILE", str(HOME / "session.json")))


class Session:
    def __init__(self):
        self.lock = threading.RLock()
        self.process = None
        self.hits = []
        self.hit_kinds = {}
        self.kind = "int32"
        self.watches = {}
        self.snapshots = {}
        self.audit = []
        self.baseline = {}
        self.history = []
        self.cancel = threading.Event()
        self.progress = {"active": False}
        self.revision = 0
        self.last_scan = None
        self.closed = False
        self.shutdown = threading.Event()
        # ── New: freeze map {hex_addr: {kind, value, bytes}} ──
        self.freezes: dict = {}
        self._freeze_thread = threading.Thread(target=self._freeze_loop, daemon=True)
        self._freeze_thread.start()
        # ── Debugger state ────────────────────────────────────────────────────
        self.debugger = DebuggerState()

    def _freeze_loop(self):
        """Background thread: re-writes frozen values every 50 ms."""
        while not self.shutdown.is_set():
            time.sleep(0.05)
            if not self.freezes or not self.process:
                continue
            with self.lock:
                p = self.process
                if not p:
                    continue
                for addr_hex, entry in list(self.freezes.items()):
                    try:
                        p.write(int(addr_hex, 16), entry["bytes"])
                    except Exception:
                        pass  # target may have exited; cleanup on next detach

    def call(self, action, **args):
        if action == "cancel_scan":
            self.cancel.set()
            return {"requested": True, "active": self.progress.get("active", False)}
        if action == "scan_progress":
            return dict(self.progress)
        with self.lock:
            if self.closed or self.shutdown.is_set():
                raise RuntimeError("This desktop session has closed. Reconnect to CheatCraft.")
            event = None
            if action not in {"status", "watches", "processes", "overview", "export"}:
                event = {"time": time.time(), "action": action, "args": args, "outcome": "running"}
                self.audit.append(event)
                self.audit = self.audit[-200:]
            try:
                result = getattr(self, "do_" + action)(**args)
                if event is not None:
                    event["outcome"] = "completed"
                    self.revision += 1
                return result
            except Exception as e:
                if event is not None:
                    event.update(outcome="failed", error=str(e))
                raise

    def do_processes(self):
        return processes()

    def do_attach(self, pid):
        self.debugger.detach()
        self.freezes.clear()
        new = Process(int(pid))
        if self.process:
            self.process.close()
        self.process = new
        self.hits, self.watches, self.snapshots = [], {}, {}
        self.hit_kinds = {}
        self.baseline = {}
        self.history = []
        self.last_scan = None
        return self.do_status()

    def do_detach(self):
        self.debugger.detach()
        self.freezes.clear()
        if self.process:
            self.process.close()
        self.process = None
        self.hits, self.watches, self.snapshots = [], {}, {}
        self.hit_kinds = {}
        self.baseline = {}
        self.history = []
        self.last_scan = None
        return self.do_status()

    def do_status(self):
        alive, name = False, "No target"
        if self.process:
            try:
                self.process.alive()
                alive = True
            except RuntimeError:
                name = "Target exited"
            if alive:
                try:
                    name = psutil.Process(self.process.pid).name()
                except psutil.Error:
                    name = f"Process {self.process.pid}"
        return {
            "pid": self.process.pid if self.process else None,
            "type": self.kind,
            "matches": len(self.hits),
            "name": name,
            "alive": alive,
            "can_write": bool(self.process and self.process.can_write),
            "is_admin": is_admin(),
            "debug_privilege": enable_debug_privilege(),
            "can_undo": bool(self.history),
            "revision": self.revision,
            "scan": copy.deepcopy(self.last_scan),
            "audit": copy.deepcopy(self.audit[-30:]),
        }

    def do_overview(self):
        return {
            "status": self.do_status(),
            "results": self.rows(self.hits[:1000], observed=len(self.hits) > 200),
            "watches": self.do_watches(),
            "freezes": self.do_freezes(),
            "debug": self.debugger.status(),
            "snapshots": [
                {"name": name, "time": s["time"], "count": len(s["values"])}
                for name, s in self.snapshots.items()
            ],
        }

    def do_export(self):
        return copy.deepcopy(
            {
                "schema_version": 1,
                "app_version": VERSION,
                "status": self.do_status(),
                "watches": self.do_watches(),
                "snapshots": self.snapshots,
                "audit": self.audit,
            }
        )

    def require(self):
        if not self.process:
            raise ValueError("Attach a process in the desktop app first.")
        self.process.alive()
        return self.process

    def do_scan(self, kind, value, start=0, end=0x7FFFFFFF0000, budget_mb=0):
        p = self.require()
        pack(kind, value)
        start, end = int(start), int(end)
        max_addr = system_max_address()
        if start < 0 or end <= start or end > max_addr:
            raise ValueError("Invalid address range.")
        budget_mb = int(budget_mb)
        if budget_mb < 0:
            raise ValueError("Scan budget must be 0 (all memory) or positive MiB.")
        budget = budget_mb * 1024 * 1024 if budget_mb > 0 else None
        self.cancel.clear()
        if self.shutdown.is_set():
            raise RuntimeError("The desktop session is closing.")
        self.progress = {"active": True, "operation": "search", "bytes": 0, "matches": 0}
        observed = {}
        hit_kinds = {}
        try:
            hits, stats = p.search(
                kind,
                value,
                start,
                end,
                budget=budget,
                cancel=self.cancel,
                observed=observed,
                hit_kinds=hit_kinds,
                progress=lambda r: setattr(
                    self, "progress", {**r, "active": True, "operation": "search"}
                ),
            )
        finally:
            self.progress = {**self.progress, "active": False}
        self.progress = {**stats, "active": False}
        if stats["reason"] == "cancelled":
            return {
                "stats": stats,
                "matches": len(self.hits),
                "results": self.rows(self.hits[:1000], observed=len(self.hits) > 200),
                "preserved_previous": True,
            }
        if self.hits:
            self.history.append(
                (self.kind, self.hits, self.hit_kinds, self.baseline, self.last_scan)
            )
            self.history = self.history[-5:]
        self.kind, self.hits, self.hit_kinds = kind, hits, hit_kinds
        self.baseline = observed
        self.last_scan = {
            "kind": kind,
            "value": str(value),
            "start": hex(start),
            "end": hex(end),
            **stats,
        }
        return {
            "stats": stats,
            "matches": len(hits),
            "results": self.rows(hits[:1000], observed=len(hits) > 200),
        }

    def rows(self, addresses, observed=False):
        rows = []
        for a in addresses:
            knd = self.hit_kinds.get(a, self.kind)
            prev_raw = self.baseline.get(a)
            previous = unpack(knd, prev_raw) if prev_raw is not None else ""
            try:
                value = (
                    previous
                    if observed and prev_raw is not None
                    else self.require().value(a, knd)
                )
            except (OSError, RuntimeError):
                value = "unreadable"
            rows.append(
                {"address": hex(a), "value": value, "previous": previous, "type": knd}
            )
        return rows

    def do_refine(self, value="", mode="equal"):
        p = self.require()
        if mode not in {"equal", "not_equal", "changed", "unchanged", "increased", "decreased"}:
            raise ValueError(
                "Refinement mode must be equal, not_equal, changed, unchanged, increased, or decreased."
            )
        if not self.baseline:
            raise ValueError("Run an exact search before refining candidates.")
        need_val = mode == "equal" or (mode == "not_equal" and str(value).strip() != "")
        packed_expected = {}
        if need_val:
            # Validate at least for single-type or check each active kind lazily
            if self.kind != "auto":
                packed_expected[self.kind] = pack(self.kind, value)
        self.cancel.clear()
        if self.shutdown.is_set():
            raise RuntimeError("The desktop session is closing.")
        self.progress = {
            "active": True,
            "operation": "refine",
            "processed": 0,
            "total": len(self.hits),
        }
        hits, hit_kinds, observed, skipped = [], {}, {}, 0
        try:
            for index, a in enumerate(self.hits):
                if self.cancel.is_set():
                    return {
                        "matches": len(self.hits),
                        "results": self.rows(self.hits[:1000], observed=len(self.hits) > 200),
                        "stats": {"reason": "cancelled", "complete": False},
                        "preserved_previous": True,
                    }
                try:
                    knd = self.hit_kinds.get(a, self.kind)
                    before = self.baseline[a]
                    now = p.read(a, len(before))
                    expected = None
                    if need_val:
                        if knd not in packed_expected:
                            try:
                                packed_expected[knd] = pack(knd, value)
                            except ValueError:
                                packed_expected[knd] = None
                        expected = packed_expected[knd]
                    keep = (
                        (mode == "equal" and expected is not None and now == expected)
                        or (
                            mode == "not_equal"
                            and (now != expected if expected is not None else now != before)
                        )
                        or (mode == "changed" and now != before)
                        or (mode == "unchanged" and now == before)
                        or (
                            mode == "increased"
                            and unpack(knd, now) > unpack(knd, before)
                        )
                        or (
                            mode == "decreased"
                            and unpack(knd, now) < unpack(knd, before)
                        )
                    )
                    if keep:
                        hits.append(a)
                        hit_kinds[a] = knd
                        observed[a] = now
                except OSError:
                    skipped += 1
                self.progress = {**self.progress, "processed": index + 1, "matches": len(hits)}
        finally:
            self.progress = {**self.progress, "active": False}
        if self.cancel.is_set():
            return {
                "matches": len(self.hits),
                "results": self.rows(self.hits[:1000], observed=len(self.hits) > 200),
                "stats": {"reason": "cancelled", "complete": False},
                "preserved_previous": True,
            }
        self.history.append(
            (self.kind, self.hits, self.hit_kinds, self.baseline, self.last_scan)
        )
        self.history = self.history[-5:]
        self.hits = hits
        self.hit_kinds = hit_kinds
        self.baseline = observed
        if self.last_scan:
            self.last_scan = {
                **self.last_scan,
                "last_refinement": mode,
                "unreadable_candidates": skipped,
            }
        return {
            "matches": len(hits),
            "results": self.rows(hits[:1000], observed=len(hits) > 200),
            "stats": {
                "reason": "finished",
                "complete": skipped == 0,
                "unreadable_candidates": skipped,
                "mode": mode,
            },
        }

    def do_undo_scan(self):
        """Restore the previous candidate set and baseline."""
        if not self.history:
            raise ValueError("No previous scan available to undo.")
        self.kind, self.hits, self.hit_kinds, self.baseline, self.last_scan = self.history.pop()
        return {
            "matches": len(self.hits),
            "results": self.rows(self.hits[:1000], observed=len(self.hits) > 200),
            "stats": copy.deepcopy(self.last_scan) or {"reason": "restored", "complete": True},
        }

    def do_probe_processes(self, value, kind="auto", name_filter="chrome", max_procs=25):
        """Read-only probe across matching processes to find which PID(s) hold a value."""
        pack(kind, value)
        q = (name_filter or "").strip().lower()
        my_pid = os.getpid()
        candidates = [
            r
            for r in processes()
            if r["pid"] != my_pid
            and (not q or q in (r["name"] or "").lower())
            and r.get("role") not in {"Extension", "GPU", "Utility", "Crashpad"}
        ][: int(max_procs)]
        results = []
        for r in candidates:
            proc = None
            try:
                proc = Process(r["pid"])
                hk = {}
                hits, stats = proc.search(kind, value, cap=5000, hit_kinds=hk)
                by_type = {}
                for a in hits:
                    knd = hk.get(a, kind)
                    by_type[knd] = by_type.get(knd, 0) + 1
                results.append(
                    {
                        "pid": r["pid"],
                        "name": r["name"],
                        "role": r.get("role", ""),
                        "rss_mb": r.get("rss_mb", 0),
                        "matches": len(hits),
                        "by_type": by_type,
                        "bytes_scanned": stats["bytes"],
                        "skipped_bytes": stats["skipped_bytes"],
                    }
                )
            except Exception as e:
                results.append(
                    {
                        "pid": r["pid"],
                        "name": r["name"],
                        "role": r.get("role", ""),
                        "rss_mb": r.get("rss_mb", 0),
                        "matches": 0,
                        "error": str(e),
                    }
                )
            finally:
                if proc is not None:
                    proc.close()
        return sorted(results, key=lambda x: (-x["matches"], -x["rss_mb"]))

    def do_watch(self, address, kind, label="value"):
        a = int(address, 0) if isinstance(address, str) else int(address)
        if len(self.watches) >= 256 and hex(a) not in self.watches:
            raise ValueError("Watch limit reached (256).")
        value = self.require().value(a, kind)
        self.watches[hex(a)] = {"type": kind, "label": str(label)[:80]}
        return {"address": hex(a), "value": value}

    def do_watches(self):
        rows = []
        for a, w in self.watches.items():
            try:
                value = self.require().value(int(a, 16), w["type"])
            except (OSError, RuntimeError):
                value = "unreadable / exited"
            rows.append({"address": a, **w, "value": value, "frozen": "Frozen" if a in self.freezes else ""})
        return rows

    def do_unwatch(self, address):
        self.watches.pop(hex(int(address, 0)), None)
        return self.do_watches()

    def do_snapshot(self, name):
        if not name or len(name) > 80:
            raise ValueError("Snapshot name must be 1–80 characters.")
        if len(self.snapshots) >= 50 and name not in self.snapshots:
            raise ValueError("Snapshot limit reached (50).")
        if not self.watches:
            raise ValueError("Add at least one watch before capturing a snapshot.")
        self.snapshots[name] = {
            "time": time.time(),
            "pid": self.require().pid,
            "values": self.do_watches(),
        }
        return self.snapshots[name]

    def do_compare(self, name):
        if name not in self.snapshots:
            raise ValueError("Choose an existing snapshot to compare.")
        old = self.snapshots[name]
        current = {r["address"]: r for r in self.do_watches()}
        rows = []
        for r in old["values"]:
            now = current.get(r["address"])
            after = now["value"] if now else "watch removed"
            state = (
                "removed"
                if now is None
                else "type changed"
                if now["type"] != r["type"]
                else "unreadable"
                if isinstance(after, str)
                else "baseline unreadable"
                if isinstance(r["value"], str)
                else "unchanged"
                if after == r["value"]
                else "changed"
            )
            rows.append(
                {
                    "address": r["address"],
                    "label": r["label"],
                    "before": r["value"],
                    "after": after,
                    "state": state,
                    "type": r["type"],
                }
            )
        return rows

    def do_delete_snapshot(self, name):
        if name not in self.snapshots:
            raise ValueError("Choose an existing snapshot to delete.")
        del self.snapshots[name]
        return {"deleted": name}

    # ── Memory write & freeze ────────────────────────────────────────────────

    def do_write(self, address, kind, value):
        """Write a typed value to the target process memory."""
        p = self.require()
        a = int(address, 0) if isinstance(address, str) else int(address)
        data = pack(kind, value)
        p.write(a, data)
        # Update watch baseline if this address is watched
        addr_hex = hex(a)
        if addr_hex in self.watches:
            self.watches[addr_hex]["type"] = kind
        return {"address": addr_hex, "kind": kind, "value": value, "bytes_written": len(data)}

    def do_write_bytes(self, address, hex_bytes):
        """Write raw hex bytes (e.g. '90 90 90') to the target process memory."""
        p = self.require()
        a = int(address, 0) if isinstance(address, str) else int(address)
        cleaned = str(hex_bytes).replace(" ", "").replace(",", "").replace("0x", "")
        if not cleaned:
            raise ValueError("Enter hexadecimal bytes to write (e.g. 90 90).")
        try:
            data = bytes.fromhex(cleaned)
        except ValueError as e:
            raise ValueError("Invalid hexadecimal byte string.") from e
        p.write(a, data)
        return {"address": hex(a), "bytes": data.hex(), "bytes_written": len(data)}

    def do_freeze(self, address, kind, value):
        """Freeze an address: write the value now and keep re-writing it every 50 ms."""
        p = self.require()
        a = int(address, 0) if isinstance(address, str) else int(address)
        data = pack(kind, value)
        p.write(a, data)
        self.freezes[hex(a)] = {"kind": kind, "value": str(value), "bytes": data}
        return {"frozen": True, "address": hex(a), "kind": kind, "value": str(value)}

    def do_unfreeze(self, address):
        """Stop freezing an address."""
        a = int(address, 0) if isinstance(address, str) else int(address)
        removed = self.freezes.pop(hex(a), None)
        return {"unfrozen": removed is not None, "address": hex(a)}

    def do_freezes(self):
        """List all currently frozen addresses."""
        return [
            {"address": addr, "kind": e["kind"], "value": e["value"]}
            for addr, e in self.freezes.items()
        ]

    # ── Disassembler ─────────────────────────────────────────────────────────

    def do_disassemble(self, address, size=256, max_insns=60):
        """Disassemble instructions at the given address in the target process."""
        p = self.require()
        a = int(address, 0) if isinstance(address, str) else int(address)
        if a < 0 or a >= 0x7FFFFFFF0000:
            raise ValueError("Address is outside the supported application address space.")
        return p.disassemble(a, int(size), int(max_insns))

    # ── Debugger operations ───────────────────────────────────────────────────

    def do_debug_attach(self):
        """Attach the software debugger to the currently selected process."""
        p = self.require()
        return self.debugger.attach(p.pid)

    def do_debug_detach(self):
        return self.debugger.detach()

    def do_debug_status(self):
        return self.debugger.status()

    def do_set_breakpoint(self, address):
        a = int(address, 0) if isinstance(address, str) else int(address)
        return self.debugger.set_breakpoint(a)

    def do_remove_breakpoint(self, address):
        a = int(address, 0) if isinstance(address, str) else int(address)
        return self.debugger.remove_breakpoint(a)

    def do_list_breakpoints(self):
        return {"breakpoints": self.debugger.list_breakpoints()}

    def do_debug_hits(self):
        with self.debugger.lock:
            return list(reversed(self.debugger.hits[-100:]))

    def do_set_watchpoint(self, address, access="write", size=4):
        """Set a hardware watchpoint (DR0-DR3) on a data address."""
        self.require()
        a = int(address, 0) if isinstance(address, str) else int(address)
        return self.debugger.set_watchpoint(a, str(access), int(size))

    def do_remove_watchpoint(self, address):
        """Remove a hardware watchpoint from a data address."""
        a = int(address, 0) if isinstance(address, str) else int(address)
        return self.debugger.remove_watchpoint(a)

    def begin_close(self):
        self.shutdown.set()
        self.cancel.set()

    def close(self):
        self.begin_close()
        self.closed = True
        self.debugger.detach()
        if self.process:
            self.process.close()


class _SECURITY_ATTRIBUTES(C.Structure):
    _fields_ = [
        ("nLength", W.DWORD),
        ("lpSecurityDescriptor", C.c_void_p),
        ("bInheritHandle", W.BOOL),
    ]


def _make_user_pipe_security():
    """Build SECURITY_ATTRIBUTES allowing current user (Medium+ integrity), Admins & SYSTEM."""
    adv = C.WinDLL("advapi32", use_last_error=True)
    k32 = C.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = W.HANDLE
    k32.CloseHandle.argtypes = [W.HANDLE]
    k32.LocalFree.argtypes = [C.c_void_p]
    adv.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)]
    adv.OpenProcessToken.restype = W.BOOL
    adv.GetTokenInformation.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)]
    adv.GetTokenInformation.restype = W.BOOL
    adv.ConvertSidToStringSidW.argtypes = [C.c_void_p, C.POINTER(W.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = W.BOOL
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        W.LPCWSTR, W.DWORD, C.POINTER(C.c_void_p), C.c_void_p
    ]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = W.BOOL

    tok = W.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, C.byref(tok)):
        return None, None
    try:
        sz = W.DWORD(0)
        adv.GetTokenInformation(tok, 1, None, 0, C.byref(sz))
        buf = (C.c_ubyte * sz.value)()
        if not adv.GetTokenInformation(tok, 1, buf, sz, C.byref(sz)):
            return None, None
        psid = C.c_void_p.from_buffer(buf)
        sid_str = W.LPWSTR()
        if not adv.ConvertSidToStringSidW(psid, C.byref(sid_str)):
            return None, None
        try:
            sddl = f"D:(A;;GA;;;{sid_str.value})(A;;GA;;;BA)(A;;GA;;;SY)S:(ML;;NW;;;ME)"
        finally:
            k32.LocalFree(sid_str)
        sd = C.c_void_p()
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, C.byref(sd), None):
            return None, None
        sa = _SECURITY_ATTRIBUTES(C.sizeof(_SECURITY_ATTRIBUTES), sd, False)
        return sa, sd
    finally:
        k32.CloseHandle(tok)


class _UserPipeListener(PipeListener):
    """Named pipe listener accessible to same-user non-elevated MCP clients when elevated."""

    def __init__(self, address, backlog=None):
        self._sa, self._sd = _make_user_pipe_security()
        self._k32 = C.WinDLL("kernel32", use_last_error=True)
        self._k32.CreateNamedPipeW.argtypes = [
            W.LPCWSTR, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD, C.c_void_p
        ]
        self._k32.CreateNamedPipeW.restype = W.HANDLE
        super().__init__(address, backlog)

    def _new_handle(self, first=False):
        if self._sa is None:
            return super()._new_handle(first=first)
        flags = 0x40000003  # PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED
        if first:
            flags |= 0x00080000  # FILE_FLAG_FIRST_PIPE_INSTANCE
        mode = 0x00000006  # PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT
        handle = self._k32.CreateNamedPipeW(
            self._address, flags, mode, 255, BUFSIZE, BUFSIZE, 0, C.byref(self._sa)
        )
        invalid = C.c_void_p(-1).value
        if handle == invalid or not handle:
            raise C.WinError(C.get_last_error())
        return handle


def start_bridge(session, config_path=CONFIG):
    key = secrets.token_bytes(32)
    pipe = r"\\.\pipe\CheatCraft-" + secrets.token_hex(12)
    listener = Listener.__new__(Listener)
    listener._listener = _UserPipeListener(pipe, 1)
    listener._authkey = key
    try:
        write_json(config_path, {"pipe": pipe, "key": key.hex()})
    except Exception:
        listener.close()
        raise
    allowed = {
        "status",
        "processes",
        "probe_processes",
        "scan",
        "refine",
        "undo_scan",
        "watch",
        "watches",
        "snapshot",
        "compare",
        "unwatch",
        "cancel_scan",
        "scan_progress",
        "write",
        "write_bytes",
        "freeze",
        "unfreeze",
        "freezes",
        "disassemble",
        "debug_attach",
        "debug_detach",
        "debug_status",
        "set_breakpoint",
        "remove_breakpoint",
        "list_breakpoints",
        "set_watchpoint",
        "remove_watchpoint",
        "debug_hits",
    }
    slots = threading.BoundedSemaphore(8)

    def handle(conn):
        try:
            if not conn.poll(5):
                raise TimeoutError("No request received.")
            request = json.loads(conn.recv_bytes(1024 * 1024))
            action = request["action"]
            if action not in allowed:
                raise ValueError("Action requires desktop control.")
            result = session.call(action, **request.get("args", {}))
            conn.send_bytes(dumps({"result": result}).encode("utf-8"))
        except Exception as e:
            try:
                conn.send_bytes(dumps({"error": str(e)}).encode("utf-8"))
            except OSError:
                pass
        finally:
            conn.close()
            slots.release()

    def serve():
        while True:
            try:
                conn = listener.accept()
                if not slots.acquire(blocking=False):
                    conn.close()
                    continue
                threading.Thread(target=handle, args=(conn,), daemon=True).start()
            except AuthenticationError:
                continue
            except (OSError, EOFError):
                break

    threading.Thread(target=serve, daemon=True).start()
    return listener


def remote(action, **args):
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
        with Client(config["pipe"], family="AF_PIPE", authkey=bytes.fromhex(config["key"])) as conn:
            conn.send_bytes(dumps({"action": action, "args": args}).encode("utf-8"))
            if not conn.poll(120):
                raise TimeoutError("Desktop operation did not finish within 120 seconds.")
            result = json.loads(conn.recv_bytes(1024 * 1024))
    except (OSError, EOFError, AuthenticationError, json.JSONDecodeError) as e:
        raise RuntimeError(
            "Cannot reach the CheatCraft desktop. Open the app, attach a target, then reconnect your MCP client."
        ) from e
    if "error" in result:
        raise ValueError(result["error"])
    return result["result"]
