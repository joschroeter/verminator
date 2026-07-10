"""
verminator.runners.golden
~~~~~~~~~~~~~~~~~~~~~~~~~
Verilates the design with ``--json-only`` to extract the signal tree,
then provides helpers to find the netlist JSON and list injectable signals.

Resolution order for the Verilator binary
------------------------------------------
1. ``input.hw.verilator_path`` in verminator.toml  (explicit override)
2. ``$VERILATOR_ROOT/bin/verilator``               (local build)
3. ``verilator`` on ``$PATH``                      (system install)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import VerminatorConfig
from verminator.setup.output_layout import RunLayout

# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------
@dataclass
class GoldenResult:
    """Result of Verilating the golden design."""
    success: bool
    verilator_bin: Path
    layout: RunLayout
    netlist_file: Path | None = None
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    errors: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        status = "SUCCESS" if self.success else "FAIL"
        return (
            f"GoldenResult({status}, "
            f"rc={self.returncode}, "
            f"netlist={self.netlist_file})"
        )

# ---------------------------------------------------------------------------
# Verilator binary resolution
# ---------------------------------------------------------------------------
def resolve_verilator_binary(config_path: Path | None) -> Path:
    """
    Return the path to the Verilator binary.

    Resolution order
    ----------------
    1. Explicit path from config (``input.hw.verilator_path``)
    2. ``$VERILATOR_ROOT/bin/verilator``
    3. ``verilator`` on ``$PATH``

    Raises
    ------
    FileNotFoundError
        If Verilator cannot be found via any of the three methods.
    """

    # 1. Explicit path from config
    if config_path is not None:
        p = Path(config_path)
        if p.is_file():
            return p
        raise FileNotFoundError(
            f"verilator_path set in config but binary not found: {p}"
        )

    # 2. $VERILATOR_ROOT/bin/verilator
    verilator_root = os.environ.get("VERILATOR_ROOT")
    if verilator_root:
        p = Path(verilator_root) / "bin" / "verilator"
        if p.is_file():
            return p
        print(
            f"[warning] $VERILATOR_ROOT is set ({verilator_root})"
            f" but {p} does not exist - falling back to $PATH.",
            file=sys.stderr,
        )

    # 3. verilator on $PATH
    found = shutil.which("verilator")
    if found:
        return Path(found)

    raise FileNotFoundError(
        "Verilator not found. Tried:\n"
        "   1. input.hw.verilator_path in config\n"
        "   2. $VERILATOR_ROOT/bin/verilator\n"
        "   3. verilator on $PATH\n"
        "Install Verilator or set VERILATOR_ROOT."
    )

# ---------------------------------------------------------------------------
# Netlist JSON helpers
# ---------------------------------------------------------------------------
def find_netlist_json(build_dir: Path) -> Path | None:
    """
    Find the Verilator AST netlist JSON in the build directory.

    ``verilator --json-only`` writes ``V<top>.tree.json`` (the NETLIST AST that
    signal extraction parses) alongside ``V<top>.tree.meta.json`` (source-file
    metadata only — NOT the tree). This matches the tree and never the meta file.
    The ``*.tree.json`` glob also subsumes the legacy
    ``V<top>Verminator.tree.json`` name; ``*__hier.json`` covers plain
    ``--hierarchical`` output.

    Returns None if no netlist tree is found.
    """
    for pattern in ["*.tree.json", "*__hier.json"]:
        candidates = sorted(
            p for p in build_dir.glob(pattern)
            # Guard against ".tree.meta.json" ever sneaking through a future glob.
            if not p.name.endswith(".tree.meta.json")
        )
        if candidates:
            return candidates[0]
    return None

def _parse_width(range_str: str | None) -> int:
    """
    Parse a Verilator range string like ``"63:0"`` into a bit width.

    Returns 1 for single-bit signals (no range or ``"0:0"``).
    """
    if not range_str:
        return 1
    try:
        hi, lo = (int(x) for x in range_str.split(":"))
        return hi - lo + 1
    except (ValueError, AttributeError):
        return 1

def _build_addr_map(node: dict | list, mapping: dict | None = None) -> dict:
    """
    Build a flat addr→node map for resolving dtypep references.
    """
    if mapping is None:
        mapping = {}
    if isinstance(node, dict):
        addr = node.get("addr")
        if addr:
            mapping[addr] = node
        for v in node.values():
            _build_addr_map(v, mapping)
    elif isinstance(node, list):
        for item in node:
            _build_addr_map(item, mapping)
    return mapping

def _resolve_width(var_node: dict, addr_map: dict) -> int:
    """
    Resolve the bit width of a VAR node by following the dtypep reference.
    """
    dtype_addr = var_node.get("dtypep")
    if dtype_addr:
        dtype_node = addr_map.get(dtype_addr, {})
        range_str = dtype_node.get("range")
        if range_str:
            return _parse_width(range_str)
    return 1

# ---------------------------------------------------------------------------
# Signal extraction
# ---------------------------------------------------------------------------
@dataclass
class SignalInfo:
    """One instrumentable signal found in the netlist."""
    path: str       # full hierarchical path, e.g. tb_counter.uut.cut.counter_reg
    dtype: str      # e.g. "logic"
    width: int      # bit width
    var_type: str   # VAR, PORT, etc.
    direction: str  # INPUT, OUTPUT, NONE

# Signal types that are considered injectable
_INJECTABLE_VAR_TYPES = {"VAR", "WIRE", "PORT"}
_INJECTABLE_DIRECTIONS = {"NONE", "OUTPUT", "INPUT"}

def extract_injectable_signals(netlist_path: Path) -> list[SignalInfo]:
    """
    Parse the Verilator netlist JSON and return all injectable signals
    with full hierarchical instance paths.

    The traversal follows CELL→modp references to build the complete
    instance hierarchy (e.g. tb_counter.uut.cut.count_reg), not just
    the flat module hierarchy.

    A signal is considered injectable if:
    - varType is VAR, WIRE, or PORT
    - direction is NONE, OUTPUT, or INPUT
    - it lives at least one instance deep (path depth >= 3); signals declared
      directly in the top module are NOT injectable (the Verilator extension
      does not support them).

    Parameters
    ----------
    netlist_path:
        Path to the ``V<top>.tree.json`` netlist AST file.

    Returns
    -------
    list[SignalInfo]
        Ordered list of injectable signals with full hierarchical paths.
    """
    with netlist_path.open() as f:
        data = json.load(f)

    addr_map = _build_addr_map(data)
    signals: list[SignalInfo] = []

    def walk_module(module_node: dict, hierarchy: list[str]) -> None:
        """Recursively walk a MODULE node, following CELL instances."""
        for stmt in module_node.get("stmtsp", []):
            ntype = stmt.get("type", "")
            nname = stmt.get("name", "")

            if ntype == "VAR":
                var_type  = stmt.get("varType", "")
                direction = stmt.get("direction", "NONE")
                # Top-level signals (declared directly in the top module) are
                # NOT injectable - the Verilator extension only supports signals
                # inside instantiated submodules. ``hierarchy`` is [top_name]
                # while walking the top module (length 1); any injectable signal
                # lives at least one instance deep (length >= 2).
                if (var_type in _INJECTABLE_VAR_TYPES
                        and direction.upper() in _INJECTABLE_DIRECTIONS
                        and len(hierarchy) >= 2):
                    signals.append(SignalInfo(
                        path=".".join(hierarchy + [nname]),
                        dtype=stmt.get("dtypeName", "logic"),
                        width=_resolve_width(stmt, addr_map),
                        var_type=var_type,
                        direction=direction,
                    ))

            elif ntype == "CELL":
                # Follow the modp reference to the instantiated module
                modp_addr = stmt.get("modp")
                if modp_addr:
                    mod_node = addr_map.get(modp_addr)
                    if mod_node and mod_node.get("type") == "MODULE":
                        walk_module(mod_node, hierarchy + [nname])

    # Start from the top-level module (level == 1)
    top = next(
        (m for m in data.get("modulesp", []) if m.get("level") == 1),
        data["modulesp"][0] if data.get("modulesp") else None,
    )
    if top:
        walk_module(top, [top["name"]])

    return signals

# ---------------------------------------------------------------------------
# Verilate command builder
# ---------------------------------------------------------------------------
def _build_verilating_cmd(
        verilator_bin: Path,
        cfg: VerminatorConfig,
        layout: RunLayout,
) -> list[str]:
    """Assemble the Verilator command for verilating with --json-only."""
    hw = cfg.input.hw
    cmd: list[str] = [
        str(verilator_bin),
        "--json-only",
        "-Mdir", str(layout.golden_build),
        "--top-module", hw.top_module,
    ]
    # User-provided Verilator flags, same as the hooked build. Needed e.g.
    # for file lists (-f manifest.flist), include dirs and defines of larger
    # designs.
    cmd.extend(hw.verilator_flags)
    for vlt in hw.vlt_files:
        cmd.append(str(vlt))
    for src in hw.design_files:
        cmd.append(str(src))
    return cmd

# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def verilate_golden(
        cfg: VerminatorConfig,
        layout: RunLayout,
        *,
        mock: bool = False,
) -> GoldenResult:
    """
    Verilate the design with ``--json-only`` to extract the signal tree.

    This step does NOT compile or simulate – it only produces the netlist
    JSON which is used by:
    - ``--list-signals`` to display injectable signals
    - ``vlt_gen`` to generate fault_config.vlt
    - ``faultModel_gen`` for signal type information

    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration.
    layout:
        RunLayout instance – output goes to ``layout.golden_build``.
    mock:
        Skip all subprocess calls and return a synthetic result.

    Returns
    -------
    GoldenResult
        On success, ``netlist_file`` points to the ``V<top>.tree.json``.
    """
    # --- Mock mode ---
    if mock:
        print("[verminator] Mock mode - skipping Verilation invocation.")
        layout.create_phase("golden")
        return GoldenResult(
            success=True,
            verilator_bin=Path("verilator"),
            layout=layout,
            stdout="(mock)",
            stderr="",
            returncode=0,
        )

    # --- Resolve Verilator binary ---
    try:
        verilator_bin = resolve_verilator_binary(cfg.input.hw.verilator_path)
    except FileNotFoundError as exc:
        return GoldenResult(
            success=False,
            verilator_bin=Path("verilator"),
            layout=layout,
            errors=[str(exc)],
        )

    # --- Create output directories ---
    layout.create_phase("golden")

    print(f"[verminator] Verilator binary : {verilator_bin}")
    print(f"[verminator] Build directory  : {layout.golden_build}")

    # --- Compile with --json-only ---
    cmd = _build_verilating_cmd(verilator_bin, cfg, layout)
    print(f"[verminator] Verilating       : {' '.join(cmd)}")

    result = _run_subprocess(cmd, cwd=Path.cwd())

    if result.returncode != 0:
        return GoldenResult(
            success=False,
            verilator_bin=verilator_bin,
            layout=layout,
            stdout=result.stdout,
            stderr=result.stderr,
            returncode=result.returncode,
            errors=[
                f"Verilator verilation failed (rc={result.returncode})",
                result.stderr,
            ],
        )

    netlist_file = find_netlist_json(layout.golden_build)
    if netlist_file is None:
        return GoldenResult(
            success=False,
            verilator_bin=verilator_bin,
            layout=layout,
            stdout=result.stdout,
            stderr=result.stderr,
            returncode=result.returncode,
            errors=["Verilator ran successfully but no V<top>.tree.json was found in build dir."],
        )

    print(f"[verminator] Netlist JSON     : {netlist_file}")

    return GoldenResult(
        success=True,
        verilator_bin=verilator_bin,
        layout=layout,
        netlist_file=netlist_file,
        stdout=result.stdout,
        stderr=result.stderr,
        returncode=result.returncode,
    )
# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------
@dataclass
class _SubprocessResult:
    returncode: int
    stdout: str
    stderr: str

def _run_subprocess(
        cmd: list[str],
        *,
        cwd: Path,
        timeout: int | None = None,
) -> _SubprocessResult:
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return _SubprocessResult(proc.returncode, proc.stdout, proc.stderr)
    except FileNotFoundError:
        return _SubprocessResult(
            returncode=127,
            stdout="",
            stderr=f"Binary not found: {cmd[0]}",
        )
    except subprocess.TimeoutExpired:
        return _SubprocessResult(
            returncode=124,
            stdout="",
            stderr=f"Timed out after {timeout}s",
        )

def _estimate_timeout(cfg: VerminatorConfig) -> int:
    """Wall-clock timeout per run. Minimum 30s, assumes ~1M cycles/s."""
    return max(cfg.simulation.timeout_cycles // 1_000_000, 30)