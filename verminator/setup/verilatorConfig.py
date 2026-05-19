"""
verminator.setup.vlt_gen
~~~~~~~~~~~~~~~~~~~~~~~~
Generates the instrumentation .vlt file for the Verilator DPI extension.

Each injectable signal gets exactly ONE ``insert_dpihook`` directive.
The callback name encodes only the signal width (e.g. ``fault_64``).
The fault type and signal are selected at runtime via ``DPIHOOK_CASE_ID``
which is set in sim_main.cpp per FaultRun.

New format (no -id flag):
    insert_dpihook -callback "fault_64" -var "top.uut.cut.count_reg" -bit-range "63:0"
    insert_dpihook -callback "fault_1"  -var "top.uut.cut.reset"     -bit-pos 0

Output
------
    02_generate/vlt/fault_config.vlt

Validation rules
----------------
- ERROR:   Same signal path defined in two separate [[targets]] entries.
- WARNING: Same signal basename in different instances (per-instance effects
           not yet fully supported by the extension).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import FaultTarget, VerminatorConfig
from verminator.setup.output_layout import RunLayout

# ---------------------------------------------------------------------------
# Callback name
# ---------------------------------------------------------------------------
def get_callback_name(width: int) -> str:
    """
    Return the DPI callback name for a given signal width.

    Examples
    --------
        get_callback_name(1)  → "fault_1"
        get_callback_name(64) → "fault_64"
    """
    return f"fault_{width}"

# ---------------------------------------------------------------------------
# Netlist loading
# ---------------------------------------------------------------------------
_NETLIST_CANDIDATES = [
    "netlist.json",
    "hier.json",
    "Vnetlist.json",
]

def find_netlist(build_dir: Path) -> Path:
    """
    Locate the netlist JSON file in the Verilator build directory.
 
    Tries a list of known candidate filenames, then falls back to any
    ``*.json`` file in the build directory.
 
    Raises
    ------
    FileNotFoundError
        If no netlist JSON can be found.
    """
    for name in _NETLIST_CANDIDATES:
        p = build_dir / name
        if p.exists():
            return p
        
    candidates = list(build_dir.glob("*.json"))
    if candidates:
        return candidates[0]
    
    raise FileNotFoundError(
        f"No netlist JSON found in {build_dir}. "
        f"Tried: {_NETLIST_CANDIDATES} and *.json glob."
    )

def load_netlist(build_dir: Path) -> dict:
    """
    Load and return the netlist JSON as a Python dict.
 
    Parameters
    ----------
    build_dir:
        The ``01_golden/build/`` directory where Verilator wrote the netlist.
    """
    netlist_path = find_netlist(build_dir)
    with netlist_path.open() as f:
        return json.load(f)

# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def _signal_basename(path: str) -> str:
    """
    Extract the signal name without the instance hierarchy.
 
    Examples
    --------
        "tb_counter.uut1.cut.count" → "count"
        "tb_counter.uut2.cut.count" → "count"
        "top.alu.result[0]"         → "result[0]"
    """
    return path.split(".")[-1]

def validate_targets(targets: list[FaultTarget]) -> tuple[list[str], list[str]]:
    """
    Validate targets against the two DPI hook rules.
 
    Returns
    -------
    errors:
        Fatal issues – generation must be aborted.
    warnings:
        Non-fatal issues – generation continues but user is informed.
    """
    errors: list[str] = []
    warnings_out: list[str] = []

    # Rule 1 (ERROR): a signal path must not appear in more than one target entry.
    # Multiple fault_types within a single target are fine (e.g. bit_flip +
    # stuck_at_0 on the same signal). But defining the same path in two
    # separate [[targets]] blocks is forbidden because it would associate one
    # hardware signal with multiple independent callbacks.
    path_to_index: dict[str, int] = {}
    for i, target in enumerate(targets):
        if target.path in path_to_index:
            first = path_to_index[target.path]
            errors.append(
                f"Signal '{target.path}' is defined in multiple target entries "
                f"(targets[{first}] and targets[{i}]). "
                f"A signal can only be associated with one callback – "
                f"combine all fault_types into a single target entry."
            )
        else:
            path_to_index[target.path] = i

    # Rule 2 (WARNING): same signal basename in different instances sharing a callback
    # e.g. uut1.cut.count and uut2.cut.count both use "flip_4"
    basename_to_paths: dict[str, list[str]] = {}
    for target in targets:
        base = _signal_basename(target.path)
        basename_to_paths.setdefault(base, [])
        if target.path not in basename_to_paths[base]:
            basename_to_paths[base].append(target.path)

    for base, paths in basename_to_paths.items():
        if len(paths) > 1:
            warnings_out.append(
                f"Signal '{base}' appears in multiple instances: "
                f"{paths}. "
                f"The .vlt will be generated, but per-instance fault effects "
                f"are not yet supported by the Verilator extension. "
                f"All instances will receive the same fault behaviour."
            )

    return errors, warnings_out

# ---------------------------------------------------------------------------
# DPI hook entry
# ---------------------------------------------------------------------------
@dataclass
class DpiHookEntry:
    """One ``insert_dpihook`` line in the generated .vlt file."""
    callback: str                               # e.g. "fault_64"
    var: str                                    # full hierarchical signal path
    bit_pos: int | None = None                  # -bit-pos N (width == 1)
    bit_range: tuple[int, int] | None = None    # -bit-range "H:L" (width > 1)

    def render(self) -> str:
        parts = [
            "insert_dpihook",
            f'-callback "{self.callback}"',
            f'-var "{self.var}"',
        ]
        if self.bit_pos is not None:
            parts.append(f"-bit-pos {self.bit_pos}")
        elif self.bit_range is not None:
            hi, lo = self.bit_range
            parts.append(f'-bit-range "{hi}:{lo}"')
        return " ".join(parts)

# ---------------------------------------------------------------------------
# VLT generation
# ---------------------------------------------------------------------------
@dataclass
class VltGenResult:
    """Result of the .vlt generation step."""
    success: bool
    vlt_file: Path | None = None
    entries: list[DpiHookEntry] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_hooks(self) -> int:
        return len(self.entries)

def _build_hook_entries(targets: list[FaultTarget]) -> list[DpiHookEntry]:
    """
    Build one DpiHookEntry per target signal.

    Each signal gets exactly one insert_dpihook line regardless of how
    many fault_types are configured. The fault type is selected at runtime
    via DPIHOOK_CASE_ID.
    """
    entries: list[DpiHookEntry] = []

    for target in targets:
        callback = get_callback_name(target.width)

        bit_pos: int | None = None
        bit_range: tuple[int, int] | None = None
        if target.width == 1:
            bit_pos = 0
        else:
            bit_range = (target.width - 1, 0)

        entries.append(DpiHookEntry(
            callback=callback,
            var=target.path,
            bit_pos=bit_pos,
            bit_range=bit_range,
        ))
    return entries

def _render_vlt(entries: list[DpiHookEntry]) -> str:
    """Render the complete .vlt file content."""
    lines = ["`verilator_config", ""]
    for entry in entries:
        lines.append(entry.render())
    lines.append("")
    return "\n".join(lines)

def generate_vlt(
    cfg: VerminatorConfig, 
    layout: RunLayout, 
    *,
    mock: bool = False,
) -> VltGenResult:
    """
    Generate ``fault_config.vlt`` from the config targets.
 
    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration.
    layout:
        RunLayout instance – output goes to ``layout.generate_vlt``.
    mock:
        Skip file I/O, return a synthetic result for testing.
 
    Returns
    -------
    VltGenResult
        Contains the path to the written .vlt, all hook entries,
        any validation errors and warnings.
    """
    targets = cfg.simulation.fault_injection.targets

    if not targets:
        return VltGenResult(
            success=False,
            errors=["No fault injection targets defined - cannot generate .vlt"],
        )

    # --- Validate targets ---
    errors, warns = validate_targets(targets)

    # Print warnings immediatly so user sees them even before the file is written 
    for w in warns:
        print(f"[verminator] WARNING: {w}", file=sys.stderr)

    # Errors are fatal
    if errors:
        for e in errors:
            print(f"[verminator] ERROR: {e}", file=sys.stderr)
        return VltGenResult(success=False, errors=errors, warnings=warns)

    # --- Build hook entries ---
    entries = _build_hook_entries(targets)

    if mock:
        print("[verminator] Mock mode - skipping .vlt file write.")
        return VltGenResult(success=True, entries=entries, warnings=warns)

    # --- Write output ---
    layout.create_phase("generate")
    vlt_file = layout.generate_vlt / "fault_config.vlt"
    vlt_file.write_text(_render_vlt(entries))

    print(f"[verminator] Generated .vlt : {vlt_file}")
    print(f"[verminator] DPI hooks      : {len(entries)}")
    if warns:
        print(f"[verminator] Warnings       : {len(warns)} (see above)", file=sys.stderr)

    return VltGenResult(
        success=True,
        vlt_file=vlt_file,
        entries=entries,
        warnings=warns,
    )
