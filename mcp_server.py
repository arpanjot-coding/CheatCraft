"""Official MCP SDK adapter; communicates with the running desktop session."""

from mcp.server.fastmcp import FastMCP

from backend import remote

mcp = FastMCP(
    "CheatCraft",
    instructions="Memory diagnostics, writing, freezing, disassembly and debugging for the process explicitly attached in the CheatCraft desktop app.",
)


@mcp.tool()
def session_status() -> dict:
    """Inspect the attached process, scan coverage, result count and recent audit events."""
    return remote("status")


@mcp.tool()
def list_processes() -> list:
    """List running Windows processes (windowed apps and browser tabs first with RAM & role)."""
    return remote("processes")


@mcp.tool()
def probe_processes(value: str, kind: str = "auto", name_filter: str = "chrome") -> list:
    """Probe matching processes (e.g. Chrome tabs) to find which PID(s) contain a target value."""
    return remote("probe_processes", value=value, kind=kind, name_filter=name_filter)


@mcp.tool()
def search_memory(
    kind: str, value: str, start: int = 0, end: int = 0x7FFFFFFF0000, budget_mb: int = 0
) -> dict:
    """Start an exact aligned search (auto, int32, uint32, int64, float32, float64, v8_smi). budget_mb=0 scans all readable memory; max 250,000 matches."""
    return remote("scan", kind=kind, value=value, start=start, end=end, budget_mb=budget_mb)


@mcp.tool()
def refine_memory(value: str = "", mode: str = "equal") -> dict:
    """Refine candidates by equal, not_equal, changed, unchanged, increased or decreased. Only equal (and optional not_equal) use value. Successful refinement advances the baseline."""
    return remote("refine", value=value, mode=mode)


@mcp.tool()
def undo_scan() -> dict:
    """Restore the previous candidate set and baseline (undo last scan or refinement)."""
    return remote("undo_scan")


@mcp.tool()
def scan_progress() -> dict:
    """Read active scan progress without waiting for the scan's session lock."""
    return remote("scan_progress")


@mcp.tool()
def cancel_scan() -> dict:
    """Request cancellation of an active search/refinement; previous candidates are preserved."""
    return remote("cancel_scan")


@mcp.tool()
def add_watch(address: str, kind: str, label: str = "value") -> dict:
    """Watch an address in the attached process; hexadecimal strings accepted."""
    return remote("watch", address=address, kind=kind, label=label)


@mcp.tool()
def list_watches() -> list:
    """Read current watch values, or report inaccessible memory."""
    return remote("watches")


@mcp.tool()
def remove_watch(address: str) -> list:
    """Remove a watch by canonical hexadecimal address."""
    return remote("unwatch", address=address)


@mcp.tool()
def capture_snapshot(name: str) -> dict:
    """Capture current watched values under a name; overwrites same-name snapshot."""
    return remote("snapshot", name=name)


@mcp.tool()
def compare_snapshot(name: str) -> list:
    """Compare a named watch snapshot with live values; reads are not atomic."""
    return remote("compare", name=name)


@mcp.tool()
def write_memory(address: str, kind: str, value: str) -> dict:
    """Write a typed value (int32, uint32, int64, float32, float64) to an address."""
    return remote("write", address=address, kind=kind, value=value)


@mcp.tool()
def write_bytes(address: str, hex_bytes: str) -> dict:
    """Write raw hexadecimal bytes (e.g. '90 90 90' for NOPs) to an address."""
    return remote("write_bytes", address=address, hex_bytes=hex_bytes)


@mcp.tool()
def freeze_memory(address: str, kind: str, value: str) -> dict:
    """Freeze an address by writing value and continuously re-writing it."""
    return remote("freeze", address=address, kind=kind, value=value)


@mcp.tool()
def unfreeze_memory(address: str) -> dict:
    """Stop freezing an address."""
    return remote("unfreeze", address=address)


@mcp.tool()
def list_freezes() -> list:
    """List all currently frozen addresses."""
    return remote("freezes")


@mcp.tool()
def disassemble_memory(address: str, size: int = 256, max_insns: int = 60) -> list:
    """Disassemble x86-64 instructions at the given address."""
    return remote("disassemble", address=address, size=size, max_insns=max_insns)


@mcp.tool()
def debug_attach() -> dict:
    """Attach the software INT3 debugger to the current target process."""
    return remote("debug_attach")


@mcp.tool()
def debug_detach() -> dict:
    """Detach the software debugger from the target process."""
    return remote("debug_detach")


@mcp.tool()
def debug_status() -> dict:
    """Get debugger attachment status, active breakpoints and recent hits."""
    return remote("debug_status")


@mcp.tool()
def set_breakpoint(address: str) -> dict:
    """Set a software INT3 breakpoint at the given address."""
    return remote("set_breakpoint", address=address)


@mcp.tool()
def remove_breakpoint(address: str) -> dict:
    """Remove a software INT3 breakpoint at the given address."""
    return remote("remove_breakpoint", address=address)


@mcp.tool()
def set_watchpoint(address: str, access: str = "write", size: int = 4) -> dict:
    """Set a hardware watchpoint (DR0-DR3) on a data address to find which instructions write/access it."""
    return remote("set_watchpoint", address=address, access=access, size=size)


@mcp.tool()
def remove_watchpoint(address: str) -> dict:
    """Remove a hardware watchpoint from a data address."""
    return remote("remove_watchpoint", address=address)


@mcp.tool()
def debug_hits() -> list:
    """List recent breakpoint and hardware watchpoint hit events."""
    return remote("debug_hits")


if __name__ == "__main__":
    from multiprocessing import freeze_support

    freeze_support()
    mcp.run(transport="stdio")
