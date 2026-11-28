import json
import queue
import threading

from tk_runtime import prepare

prepare()
import tkinter as tk
from tkinter import filedialog, messagebox

import ttkbootstrap as tb

from backend import CONFIG, HOME, Session, start_bridge
from instance import InstanceLock
from memory import is_admin, relaunch_as_admin, system_max_address
from storage import write_json
from ui_state import DesktopView
from version import VERSION


class App(DesktopView):
    def __init__(self, session=None):
        self.instance = InstanceLock(CONFIG.with_suffix(".lock"))
        self.session = session
        try:
            self._initialize()
        except Exception:
            listener = getattr(self, "listener", None)
            if listener:
                pipe = listener.address
                listener.close()
                try:
                    if (
                        CONFIG.exists()
                        and json.loads(CONFIG.read_text(encoding="utf-8"))["pipe"] == pipe
                    ):
                        CONFIG.unlink()
                except (OSError, ValueError, KeyError):
                    pass
            if self.session is not None:
                self.session.close()
            if hasattr(self, "root"):
                self.root.destroy()
            self.instance.close()
            raise

    def _initialize(self):
        self.root = tb.Window(
            themename="darkly",
            title=f"CheatCraft {VERSION} — Game Diagnostics",
            size=(1360, 880),
            minsize=(1100, 740),
        )
        self.root.option_add("*Font", "{Segoe UI} 10")
        self.session = self.session or Session()
        self.listener = start_bridge(self.session)
        self.jobs = queue.Queue()
        self.busy = False
        self.operation_done = threading.Event()
        self.operation_done.set()
        self.proc_map = {}
        self.kind = tk.StringVar(value="int32")
        self.value = tk.StringVar(value="")
        self.start = tk.StringVar(value="0x0")
        self.end = tk.StringVar(value=hex(system_max_address()))
        self.budget_mb = tk.StringVar(value="0")
        self.status = tk.StringVar(value="Ready · Select a process to begin")
        self.target = tk.StringVar(value="No process attached")
        self.snapshot = tk.StringVar(value="baseline")
        self.address = tk.StringVar()
        self.label = tk.StringVar(value="value")
        self.write_value = tk.StringVar(value="")
        self.disasm_addr = tk.StringVar(value="")
        self.patch_hex = tk.StringVar(value="")
        self.wp_addr = tk.StringVar(value="")
        self.debug_status_var = tk.StringVar(value="Debugger: Detached")
        self.priv_badge = tk.StringVar(
            value="Admin · SeDebugPrivilege" if is_admin() else "Standard User"
        )
        self.refine_mode = tk.StringVar(value="equal")
        self.process_filter = tk.StringVar()
        self.apps_only = tk.BooleanVar(value=False)
        self.build()
        self.refresh_processes()
        self.root.after(100, self.drain)
        self.root.after(1000, self.tick)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.process_filter.trace_add("write", lambda *_: self.filter_processes())
        self.root.bind("<Escape>", lambda _: self.cancel_scan())
        self.root.bind("<Control-f>", lambda _: self.filter_entry.focus_set())
        self.root.bind("<Control-r>", lambda _: self.refresh_processes())
        self.root.report_callback_exception = self.callback_error

    def run(self, action, callback=lambda r: None, **args):
        if self.busy or self.closing or self.scan_state.get("active"):
            self.status.set("Another operation is active. Wait or cancel the scan first.")
            return
        self.busy = True
        self.operation_done.clear()
        self.banner.grid_remove()
        self.status.set("Working · " + action)
        self.progress.start()
        self.update_controls()

        def worker():
            try:
                self.jobs.put((callback, self.session.call(action, **args), None))
            except Exception as e:
                self.jobs.put((callback, None, str(e)))
            finally:
                self.operation_done.set()

        threading.Thread(target=worker, daemon=True).start()

    def drain(self):
        try:
            while True:
                callback, result, error = self.jobs.get_nowait()
                self.busy = False
                self.progress.stop()
                if error:
                    self.show_error(error)
                elif not self.closing:
                    self.status.set("Ready · operation complete")
                    callback(result)
                    self.request_view()
        except queue.Empty:
            pass
        except Exception as e:
            self.show_error(str(e))
        try:
            while True:
                result, error = self.view_queue.get_nowait()
                self.poll_pending = False
                if result and not self.closing:
                    self.apply_view(result)
                elif error and not self.closing:
                    self.show_error(error)
        except queue.Empty:
            pass
        except Exception as e:
            self.show_error(str(e))
        if self.closing and getattr(self, "cleanup_done", False):
            self.closed = True
            self.instance.close()
            self.root.destroy()
            return
        self.scan_state = self.session.call("scan_progress")
        self.update_controls()
        self.root.after(60, self.drain)

    def refresh_processes(self):
        def done(rows):
            self.proc_map = {}
            for r in rows:
                base = f"{r['name'] or '<system>'}  ·  {r['pid']}"
                role = r.get("role")
                if r.get("title"):
                    label = f"★ {base}  —  {r['title'][:45]}"
                elif role == "Active Tab":
                    label = f"★ {base}  [Active Tab · {r.get('rss_mb', 0):.0f} MB · {r.get('live_cpu', 0):.1f}% CPU]"
                elif role:
                    label = f"{base}  [{role} · {r.get('rss_mb', 0):.0f} MB]"
                else:
                    label = base
                self.proc_map[label] = r["pid"]
            self.filter_processes()

        self.run("processes", done)

    def find_tab(self):
        val = self.value.get().strip()
        flt = self.process_filter.get().strip() or "chrome"
        if not val:
            # Select top Active Tab directly
            for label in self.proc_map:
                if "[Active Tab" in label and flt.lower() in label.lower():
                    self.process_box.set(label)
                    self.update_controls()
                    self.status.set(f"Selected {label} — click Attach")
                    return
            self.show_error("Enter Target value first to probe tabs, or click Refresh.")
            return

        def done(results):
            best = next((r for r in results if r.get("matches", 0) > 0), None)
            if not best:
                self.show_error(f"No matching '{flt}' tab found holding {val}.")
                return
            for label, pid in self.proc_map.items():
                if pid == best["pid"]:
                    self.process_box.set(label)
                    break
            self.update_controls()
            self.status.set(
                f"Best match: PID {best['pid']} ({best['matches']} hits: {best.get('by_type', {})}) — attaching..."
            )
            self.root.after(20, lambda: self.run("attach", self.attached, pid=best["pid"]))

        self.run(
            "probe_processes",
            done,
            value=val,
            kind=self.kind.get(),
            name_filter=flt,
            max_procs=12,
        )

    def filter_processes(self):
        query = self.process_filter.get().strip().lower()
        only_apps = self.apps_only.get()
        self.process_box["values"] = [
            name
            for name in self.proc_map
            if query in name.lower() and (not only_apps or name.startswith("★ "))
        ]
        self.update_controls()

    def cancel_scan(self):
        result = self.session.call("cancel_scan")
        self.status.set(
            "Cancellation requested · previous candidates will be preserved"
            if result["active"]
            else "No scan is running"
        )

    def attached(self, result):
        self.start.set("0x0")
        self.end.set("0x7fffffff0000")
        self.target.set(
            f"Attached PID {result['pid']} · read-only process handle · MCP bridge available"
        )
        self.fill(self.results, [])
        self.fill(self.watches, [])
        self.fill(self.comparison, [])
        self.request_view()

    def attach(self):
        pid = self.proc_map.get(self.process_box.get())
        if pid:
            self.run("attach", self.attached, pid=pid)
        else:
            self.show_error("Select a process from the list before attaching.")

    def detach(self):
        self.run("detach", self.attached)

    def search(self, refine):
        try:
            args = {"value": self.value.get()}
            if refine:
                args["mode"] = self.refine_mode.get()
            if not refine:
                args.update(
                    kind=self.kind.get(),
                    start=int(self.start.get(), 0),
                    end=int(self.end.get(), 0),
                    budget_mb=int(self.budget_mb.get().strip() or "0"),
                )

            def done(result):
                self.fill(self.results, result["results"])
                stats = result.get("stats", {})
                detail = stats.get("reason", "finished")
                if "bytes" in stats:
                    detail += f" · {stats['bytes'] / 1048576:.2f} MiB · {stats.get('elapsed_seconds', 0):.2f}s"
                if not stats.get("complete", True):
                    detail += " · INCOMPLETE"
                if stats.get("skipped_bytes"):
                    detail += f" · {stats['skipped_bytes']} unreadable bytes"
                if result.get("preserved_previous"):
                    detail += " · previous candidates preserved"
                self.status.set(
                    f"{result['matches']:,} matches · showing {len(result['results']):,} · {detail}"
                )
                self.tables[self.results]["placeholder"].configure(
                    text="No matching candidates\nTry another value, type or address range."
                )

            self.run("refine" if refine else "scan", done, **args)
        except ValueError:
            self.show_error("Use decimal or 0x-prefixed hexadecimal range addresses.")

    def watch_selected(self):
        row = self.selected(self.results)
        if row:
            self.run("watch", address=row["address"], kind=row["type"], label=self.label.get())

    def undo_scan(self):
        def done(result):
            self.fill(self.results, result["results"])
            self.status.set(f"Restored {result['matches']:,} previous candidates")

        self.run("undo_scan", done)

    def watch_manual(self):
        self.run(
            "watch", address=self.address.get(), kind=self.watch_kind.get(), label=self.label.get()
        )

    def unwatch(self):
        selected = self.watches.selection()
        if selected:
            self.run("unwatch", address=self.selected(self.watches)["address"])

    def _target_watch_addr_kind(self):
        selected = self.watches.selection()
        if selected:
            row = self.selected(self.watches)
            return row["address"], row["type"], row["value"]
        return self.address.get().strip(), self.watch_kind.get(), ""

    def write_watch(self):
        addr, kind, _ = self._target_watch_addr_kind()
        val = self.write_value.get().strip()
        if not addr or not val:
            self.show_error("Select a watch or enter an address and a value to write.")
            return
        self.run("write", lambda r: self.status.set(f"Wrote {r['value']} to {r['address']}"),
                 address=addr, kind=kind, value=val)

    def freeze_watch(self):
        addr, kind, current = self._target_watch_addr_kind()
        val = self.write_value.get().strip() or str(current)
        if not addr or not val or val == "unreadable / exited":
            self.show_error("Select a watch or enter an address and value to freeze.")
            return
        self.run("freeze", lambda r: self.status.set(f"Froze {r['address']} = {r['value']}"),
                 address=addr, kind=kind, value=val)

    def unfreeze_watch(self):
        addr, _, _ = self._target_watch_addr_kind()
        if not addr:
            self.show_error("Select a watch or enter an address to unfreeze.")
            return
        self.run("unfreeze", lambda r: self.status.set(f"Unfroze {r['address']}"), address=addr)

    def disassemble(self):
        addr = self.disasm_addr.get().strip()
        if not addr:
            self.show_error("Enter a hexadecimal address (e.g. 0x7ff...) to disassemble.")
            return

        def done(rows):
            self.fill(self.disasm_table, rows)
            self.status.set(f"Disassembled {len(rows)} instructions at {addr}")

        self.run("disassemble", done, address=addr)

    def debug_attach(self):
        self.run("debug_attach", lambda r: self.status.set(f"Debugger attached to PID {r['pid']}"))

    def debug_detach(self):
        self.run("debug_detach", lambda _: self.status.set("Debugger detached"))

    def set_bp(self):
        row = self.selected(self.disasm_table)
        addr = row["address"] if row else self.disasm_addr.get().strip()
        if not addr:
            self.show_error("Select an instruction or enter an address to set a breakpoint.")
            return
        self.run("set_breakpoint", lambda r: self.status.set(f"Breakpoint set at {r['address']}"),
                 address=addr)

    def remove_bp(self):
        bp_row = self.selected(self.bp_table)
        dis_row = self.selected(self.disasm_table)
        addr = (bp_row or dis_row or {}).get("address") or self.disasm_addr.get().strip()
        if not addr:
            self.show_error("Select a breakpoint or enter an address to remove.")
            return
        self.run(
            "remove_breakpoint",
            lambda r: self.status.set(f"Breakpoint removed at {r['address']}"),
            address=addr,
        )

    def elevate(self):
        if is_admin():
            self.status.set("Already running as Administrator.")
            return
        if relaunch_as_admin():
            self.close()
        else:
            self.show_error("Elevation was cancelled or blocked by UAC.")

    def disassemble_selected(self, tree):
        row = self.selected(tree)
        if not row:
            return
        self.disasm_addr.set(row["address"])
        self.navigate("disasm")
        self.disassemble()

    def nop_instruction(self):
        row = self.selected(self.disasm_table)
        if not row or not row.get("bytes"):
            self.show_error("Select a disassembled instruction to NOP.")
            return
        n_bytes = len(bytes.fromhex(row["bytes"]))
        if n_bytes <= 0:
            return
        nops = " ".join(["90"] * n_bytes)
        self.run(
            "write_bytes",
            lambda r: (
                self.status.set(f"Patched {r['bytes_written']} NOP bytes at {r['address']}"),
                self.disassemble(),
            ),
            address=row["address"],
            hex_bytes=nops,
        )

    def patch_bytes(self):
        row = self.selected(self.disasm_table)
        addr = row["address"] if row else self.disasm_addr.get().strip()
        hx = self.patch_hex.get().strip()
        if not addr or not hx:
            self.show_error("Select an instruction (or enter an address) and hex bytes to patch.")
            return
        self.run(
            "write_bytes",
            lambda r: (
                self.status.set(f"Patched {r['bytes_written']} bytes at {r['address']}"),
                self.disassemble(),
            ),
            address=addr,
            hex_bytes=hx,
        )

    def watch_writes(self):
        addr, kind, _ = self._target_watch_addr_kind()
        if not addr:
            addr = self.wp_addr.get().strip()
        if not addr:
            self.show_error("Select a watch or enter a data address to watch writes.")
            return
        size = 8 if kind == "int64" or kind == "float64" else 4
        self.wp_addr.set(addr)
        self.navigate("disasm")

        def after_wp(r):
            self.status.set(f"Watching writes to {r['address']} on {r['slot']}")

        if self.last_view and self.last_view.get("debug", {}).get("attached"):
            self.run("set_watchpoint", after_wp, address=addr, access="write", size=size)
        else:
            def attach_then_wp(_):
                self.root.after(
                    50,
                    lambda: self.run(
                        "set_watchpoint", after_wp, address=addr, access="write", size=size
                    ),
                )

            self.run("debug_attach", attach_then_wp)

    def set_wp(self):
        addr = self.wp_addr.get().strip()
        if not addr:
            self.show_error("Enter a hexadecimal data address (e.g. 0x...) to watch.")
            return
        self.run(
            "set_watchpoint",
            lambda r: self.status.set(f"Hardware watchpoint {r['slot']} set at {r['address']}"),
            address=addr,
            access="write",
            size=4,
        )

    def remove_wp(self):
        row = self.selected(self.wp_table)
        addr = row["address"] if row else self.wp_addr.get().strip()
        if not addr:
            self.show_error("Select a watchpoint or enter an address to remove.")
            return
        self.run(
            "remove_watchpoint",
            lambda r: self.status.set(f"Watchpoint removed from {r['address']}"),
            address=addr,
        )

    def inspect_hit(self, event=None):
        row = self.selected(self.hits_table)
        if row and row.get("address"):
            self.disasm_addr.set(row["address"])
            self.disassemble()

    def captured(self, result):
        self.status.set(f"Captured {len(result['values'])} watched values as {self.snapshot.get()}")

    def compared(self, result):
        self.fill(self.comparison, result)
        self.status.set(f"Compared {len(result)} watched values against {self.snapshot.get()}")

    def delete_snapshot(self):
        def done(result):
            self.fill(self.comparison, [])
            self.status.set(f"Deleted snapshot {result['deleted']}")

        self.run("delete_snapshot", done, name=self.snapshot.get())

    def export(self):
        if self.busy or self.closing or self.scan_state.get("active"):
            return
        path = filedialog.asksaveasfilename(
            parent=self.root,
            defaultextension=".json",
            initialfile="cheatcraft-session.json",
            filetypes=[("JSON", "*.json")],
        )
        if path:

            def write(data):
                self.busy = True
                self.operation_done.clear()

                def worker():
                    try:
                        write_json(path, data)
                        self.jobs.put((lambda _: self.status.set("Session exported"), None, None))
                    except Exception as e:
                        self.jobs.put((lambda _: None, None, str(e)))
                    finally:
                        self.operation_done.set()

                threading.Thread(target=worker, daemon=True).start()

            self.run("export", write)

    def copy_config(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.mcp_json)
        self.status.set("MCP configuration copied")

    def tick(self):
        if self.closing or self.closed:
            return
        progress = self.session.call("scan_progress")
        if progress.get("active"):
            detail = (
                f"{progress.get('bytes', 0) / 1048576:.1f} MiB"
                if progress.get("operation") == "search"
                else f"{progress.get('processed', 0):,}/{progress.get('total', 0):,} candidates"
            )
            self.status.set(
                f"Scanning · {detail} · {progress.get('matches', 0):,} matches · Esc to cancel"
            )
        self.request_view()
        self.root.after(600, self.tick)

    def close(self):
        if self.closing or self.closed:
            return
        self.closing = True
        self.session.begin_close()
        self.status.set("Closing · cancelling active work and releasing handles")
        self.update_controls()

        def cleanup():
            try:
                self.operation_done.wait()
                with self.session.lock:
                    pipe = self.listener.address
                    self.listener.close()
                    self.session.close()
                    if CONFIG.exists():
                        config = json.loads(CONFIG.read_text(encoding="utf-8"))
                        if config["pipe"] == pipe:
                            CONFIG.unlink()
            except Exception as e:
                (HOME / "cheatcraft-error.log").write_text(str(e), encoding="utf-8")
            finally:
                self.cleanup_done = True

        threading.Thread(target=cleanup, daemon=True).start()


if __name__ == "__main__":
    from multiprocessing import freeze_support

    freeze_support()
    try:
        App().root.mainloop()
    except Exception:
        import traceback

        details = traceback.format_exc()
        log = HOME / "cheatcraft-error.log"
        log.write_text(details, encoding="utf-8")
        messagebox.showerror(
            "CheatCraft could not start",
            "Details were saved to " + str(log) + "\n\n" + details.splitlines()[-1],
        )
