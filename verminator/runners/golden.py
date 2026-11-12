"""
verminator.runners.golden
~~~~~~~~~~~~~~~~~~~~~~~~~
Verilates the design with ``--json-only`` to extract the signal tree,
then provides helpers to find the netlist JSON and list injectable signals.

Resolution order for the Verilator binary
------------------------------------------
1. ``input.hw.verilator_path`` in verminatorConfig.toml  (explicit override)
2. ``$VERILATOR_ROOT/bin/verilator``                     (local build)
3. ``verilator`` on ``$PATH``                            (system install)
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
    return _dtype_width(addr_map.get(var_node.get("dtypep"), {}), addr_map)

# ---------------------------------------------------------------------------
# Data-type resolution helpers
# ---------------------------------------------------------------------------
# Verilator encodes node pointers as short parenthesised codes ("(G)", "(QC)",
# ...) that double as the node's own "addr" key, so ``addr_map[node["dtypep"]]``
# resolves a reference. REFDTYPE/MEMBERDTYPE/ENUMDTYPE are transparent wrappers
# we unwrap to reach the concrete type (an enum is its base type, e.g. logic [2:0]).
_WRAP_DTYPES = {"REFDTYPE", "MEMBERDTYPE", "ENUMDTYPE"}

# Basic types the extension can hook: its literal types without real and chandle
# (time, string, real, event, ... are rejected at Verilation).
_HOOKABLE_KEYWORDS = {"logic", "bit", "byte", "shortint", "int", "longint", "integer"}

# Unpacked arrays larger than this are treated as memories and not listed:
# a 1M-word RAM would otherwise produce a million signals. A single word can
# still be configured as ``mem[k]``. Register files stay well under it.
_MAX_ARRAY_EXPAND = 1024

def _resolve_ref(dtype_node: dict, addr_map: dict) -> dict:
    """Follow REFDTYPE/MEMBERDTYPE wrappers to the concrete data type node."""
    seen: set[str] = set()
    node = dtype_node
    while node and node.get("type") in _WRAP_DTYPES:
        addr = node.get("refDTypep") or node.get("subDTypep") or node.get("dtypep")
        if not addr or addr in seen:
            break
        seen.add(addr)
        node = addr_map.get(addr, {})
    return node or {}

def _parse_declrange(range_str: str | None) -> tuple[int, int]:
    """Parse an array bound like ``"[0:3]"`` or ``"3:0"`` into (a, b)."""
    if not range_str:
        return (0, 0)
    s = range_str.strip().lstrip("[").rstrip("]")
    try:
        a, b = (int(x) for x in s.split(":"))
        return (a, b)
    except (ValueError, AttributeError):
        return (0, 0)

def _dtype_width(dtype_node: dict, addr_map: dict) -> int:
    """Bit width of a concrete data type.

    Packed arrays multiply their dimension; a whole aggregate is the sum of its
    member widths (a union the widest member) - this is the width the extension
    passes to the callback when a struct/array is hooked as one value.
    """
    dt = _resolve_ref(dtype_node, addr_map)
    dtype = dt.get("type")
    if dtype == "PACKARRAYDTYPE":
        lo, hi = _parse_declrange(dt.get("declRange") or dt.get("range"))
        elem = addr_map.get(dt.get("refDTypep") or dt.get("dtypep"), {})
        return (abs(hi - lo) + 1) * _dtype_width(elem, addr_map)
    if dtype in ("STRUCTDTYPE", "UNIONDTYPE"):
        widths = [_dtype_width(addr_map.get(m.get("dtypep") or m.get("subDTypep"), {}), addr_map)
                  for m in dt.get("membersp", [])]
        if not widths:
            return 1
        return max(widths) if dtype == "UNIONDTYPE" else sum(widths)
    return _parse_width(dt.get("range"))

def _is_hookable(dtype_node: dict, addr_map: dict) -> bool:
    """True if every bit of the data type is of a basic type the extension can hook."""
    dt = _resolve_ref(dtype_node, addr_map)
    dtype = dt.get("type")
    if dtype == "BASICDTYPE":
        return (dt.get("keyword") or dt.get("name")) in _HOOKABLE_KEYWORDS
    if dtype in ("PACKARRAYDTYPE", "UNPACKARRAYDTYPE"):
        return _is_hookable(addr_map.get(dt.get("refDTypep") or dt.get("dtypep"), {}), addr_map)
    if dtype in ("STRUCTDTYPE", "UNIONDTYPE"):
        return all(_is_hookable(addr_map.get(m.get("dtypep") or m.get("subDTypep"), {}),
                                addr_map) for m in dt.get("membersp", []))
    return False  # queues, dynamic/associative arrays, class and interface refs, ...

def _dtype_name(dtype_node: dict, addr_map: dict) -> str:
    """Display name of the concrete leaf type (e.g. ``"logic"``)."""
    dt = _resolve_ref(dtype_node, addr_map)
    if dt.get("type") == "PACKARRAYDTYPE":
        return _dtype_name(addr_map.get(dt.get("refDTypep") or dt.get("dtypep"), {}), addr_map)
    if dt.get("type") in ("STRUCTDTYPE", "UNIONDTYPE"):
        # Hooked whole, an aggregate crosses the DPI as one vector: 4-state if any
        # member is, so its ABI type is logic, else bit
        names = {_dtype_name(addr_map.get(m.get("dtypep") or m.get("subDTypep"), {}), addr_map)
                 for m in dt.get("membersp", [])}
        return "bit" if names and names <= {"bit", "byte", "shortint", "int", "longint"} else "logic"
    return dt.get("name") or "logic"

def _expand_dtype(dtype_node: dict, addr_map: dict, allow_members: bool = True):
    """
    Yield ``(src_suffix, bind_suffix, width, dtype_name, kind)`` for each
    injectable leaf reachable from a data type.

    - a scalar (or packed array) is one leaf with empty suffixes, or none if
      its type cannot be hooked (real, string, time, ...);
    - a struct/union expands to one leaf per member (``.a`` suffix, both sides);
    - an unpacked array of packed elements expands to one leaf per element,
      which keeps its index on both sides (``top.s.mem[2]`` binds as
      ``["s", "mem[2]"]``, so several elements of one array bind independently).

    ``allow_members=False`` (used inside generate blocks) suppresses member
    decomposition: the extension cannot follow a struct-member path after a
    generate block, so an aggregate there is hooked whole as a single value.
    A whole aggregate and a single unpacked-array element ARE supported inside
    generate blocks, so array expansion still happens.
    """
    dt = _resolve_ref(dtype_node, addr_map)
    dtype = dt.get("type")
    if dtype in ("STRUCTDTYPE", "UNIONDTYPE") and allow_members:
        for member in dt.get("membersp", []):
            mname = member.get("name", "")
            mdt = addr_map.get(member.get("dtypep") or member.get("subDTypep"), {})
            for ss, bs, w, dn, _k in _expand_dtype(mdt, addr_map, allow_members):
                yield (f".{mname}{ss}", f".{mname}{bs}", w, dn, "member")
    elif dtype == "UNPACKARRAYDTYPE":
        lo, hi = _parse_declrange(dt.get("declRange"))
        elem = _resolve_ref(addr_map.get(dt.get("refDTypep") or dt.get("dtypep"), {}), addr_map)
        count = abs(hi - lo) + 1
        # One leaf per element, hooked as a whole and bound with its index
        # (``mem[2]``): the extension follows no member path after an index and no
        # element of an element. A memory (more words than a register file) is not
        # listed - it would swamp the list - nor is an array of unpacked aggregates;
        # a word of either can still be configured explicitly as ``mem[k]``.
        packed_elem = elem.get("type") != "UNPACKARRAYDTYPE" and not (
            elem.get("type") in ("STRUCTDTYPE", "UNIONDTYPE") and not elem.get("packed"))
        if count <= _MAX_ARRAY_EXPAND and packed_elem and _is_hookable(elem, addr_map):
            width, dname = _dtype_width(elem, addr_map), _dtype_name(elem, addr_map)
            for k in range(min(lo, hi), max(lo, hi) + 1):
                yield (f"[{k}]", f"[{k}]", width, dname, "elem")
    elif _is_hookable(dt, addr_map):
        yield ("", "", _dtype_width(dt, addr_map), _dtype_name(dt, addr_map), "scalar")

# ---------------------------------------------------------------------------
# Signal extraction
# ---------------------------------------------------------------------------
@dataclass
class SignalInfo:
    """One instrumentable signal (leaf) found in the netlist."""
    path: str                # source path for the .vlt -var, e.g. top.uut.s.mem[2]
    dtype: str               # leaf type name, e.g. "logic"
    width: int               # leaf bit width
    var_type: str            # VAR, PORT, etc.
    direction: str           # INPUT, OUTPUT, NONE
    bind_tokens: list[str] = field(default_factory=list)  # runtime DPIHOOK_PATH
    kind: str = "scalar"     # scalar | member | elem | gen | iface (or combined, e.g. "gen+elem")
    in_top: bool = False     # declared in the top module itself (often the testbench)

# Signal types that are considered injectable
_INJECTABLE_VAR_TYPES = {"VAR", "WIRE", "PORT"}
_INJECTABLE_DIRECTIONS = {"NONE", "OUTPUT", "INPUT"}

# Sensitivity edge types the extension treats as a clock use (VEdgeType::clockedStmt).
# CHANGED is the explicit list of `always @(a or b)`, so its signals count too.
_CLOCKED_EDGES = {"CHANGED", "BOTH", "POS", "NEG", "EVENT", "TRUE", "ET_INITIAL_NBA"}

def _clock_var_addrs(node: dict | list, out: set[str] | None = None,
                     in_sens: bool = False) -> set[str]:
    """
    Addresses of the VARs read inside a clocked sensitivity item, i.e. clocks and
    asynchronous resets. The extension rejects these as targets, so they are not
    injectable. Mirrors its ClockUseVisitor: any VARREF below such a SENITEM.
    """
    if out is None:
        out = set()
    if isinstance(node, dict):
        if node.get("type") == "SENITEM":
            in_sens = node.get("edgeType") in _CLOCKED_EDGES and bool(node.get("sensp"))
        elif in_sens and node.get("type") == "VARREF" and node.get("varp"):
            out.add(node["varp"])
        for v in node.values():
            if isinstance(v, (dict, list)):
                _clock_var_addrs(v, out, in_sens)
    elif isinstance(node, list):
        for item in node:
            _clock_var_addrs(item, out, in_sens)
    return out

def _combine_kind(scope_kind: str, leaf_kind: str) -> str:
    """Merge a scope kind (``""``/``"gen"``/``"iface"``) with a leaf kind (scalar/member/elem)."""
    if scope_kind and leaf_kind != "scalar":
        return f"{scope_kind}+{leaf_kind}"
    return scope_kind or leaf_kind

def extract_injectable_signals(netlist_path: Path) -> list[SignalInfo]:
    """
    Parse the Verilator netlist JSON and return all injectable signal *leaves*
    with full hierarchical instance paths.

    The traversal follows CELL→modp references (modules and interfaces) to build
    the complete instance hierarchy (e.g. tb_counter.uut.cut.count_reg), and
    additionally expands the signal types the DPI-hook extension can address as
    individual leaves:

    - struct/union members       ``top.uut.u.a``      bind ``["uut", "u.a"]``
    - unpacked-array elements     ``top.uut.s.mem[2]``  bind ``["uut", "s", "mem[2]"]``
    - generate-block signals      ``top.uut.lane[0].cnt`` bind ``["uut", "lane[0].cnt"]``
    - instances in generate       ``top.uut.lane[0].u.r`` bind ``["uut", "lane[0].u", "r"]``
    - interface signals           ``top.bi[1].data``    bind ``["bi[1]", "data"]``

    Each ``SignalInfo`` carries ``bind_tokens`` (the runtime DPIHOOK_PATH: every
    instance hop is its own token, prefixed by the generate blocks it sits in;
    everything from the first VAR/genblock onward is one source-notation leaf
    token) and a ``kind`` tag.

    A signal is injectable if its varType is VAR/WIRE/PORT, its direction is
    NONE/OUTPUT/INPUT, its type can be hooked, and it is not a clock or
    asynchronous reset (read in a clocked sensitivity list). Signals of the top
    module itself are included and flagged ``in_top``. Arrayed module instances
    (``u[0]``) are skipped: the extension rejects them.

    Parameters
    ----------
    netlist_path:
        Path to the ``V<top>.tree.json`` netlist AST file.

    Returns
    -------
    list[SignalInfo]
        Ordered list of injectable signal leaves.
    """
    with netlist_path.open() as f:
        data = json.load(f)

    addr_map = _build_addr_map(data)
    clock_vars = _clock_var_addrs(data)
    signals: list[SignalInfo] = []

    def emit_var(stmt: dict, src_hier: list[str], bind_hier: list[str],
                 gen_prefix: str, scope_kind: str, allow_members: bool = True) -> None:
        """Expand one VAR into leaves and append a SignalInfo for each."""
        if stmt.get("varType", "") not in _INJECTABLE_VAR_TYPES:
            return
        if stmt.get("direction", "NONE").upper() not in _INJECTABLE_DIRECTIONS:
            return
        if stmt.get("addr") in clock_vars:  # clock / async reset: the extension rejects it
            return
        varname = stmt.get("name", "")
        leaf_base = f"{gen_prefix}.{varname}" if gen_prefix else varname
        dtype_node = addr_map.get(stmt.get("dtypep"), {})
        if scope_kind == "iface":
            # The extension hooks an interface signal only as a whole packed value: no
            # member path into it, no element, no unpacked aggregate
            dt = _resolve_ref(dtype_node, addr_map)
            if dt.get("type") == "UNPACKARRAYDTYPE" or (
                    dt.get("type") in ("STRUCTDTYPE", "UNIONDTYPE") and not dt.get("packed")):
                return
            allow_members = False
        for src_suf, bind_suf, width, dname, leaf_kind in _expand_dtype(
                dtype_node, addr_map, allow_members):
            signals.append(SignalInfo(
                path=".".join(src_hier + [leaf_base]) + src_suf,
                dtype=dname,
                width=width,
                var_type=stmt.get("varType", ""),
                direction=stmt.get("direction", "NONE"),
                bind_tokens=bind_hier + [leaf_base + bind_suf],
                kind=_combine_kind(scope_kind, leaf_kind),
                in_top=len(src_hier) == 1,
            ))

    def walk_cell(cell: dict, src_hier: list[str], bind_hier: list[str], gen_prefix: str) -> None:
        """Descend an instance; inside a generate block its token carries the block prefix."""
        mod_node = addr_map.get(cell.get("modp")) or {}
        mtype = mod_node.get("type")
        name = cell.get("name", "")
        if mtype not in ("MODULE", "IFACE"):
            return
        if mtype == "MODULE" and "[" in name:  # arrayed module instance: not supported
            return
        token = f"{gen_prefix}.{name}" if gen_prefix else name
        walk_module(mod_node, src_hier + [token], bind_hier + [token],
                    "iface" if mtype == "IFACE" else "")

    def walk_gen(gen_node: dict, src_hier: list[str], bind_hier: list[str],
                 gen_prefix: str) -> None:
        """Descend a generate block (loop iteration, if or case; children under itemsp)."""
        for stmt in gen_node.get("itemsp", []):
            ntype = stmt.get("type", "")
            if ntype == "GENBLOCK":
                walk_gen(stmt, src_hier, bind_hier, f"{gen_prefix}.{stmt.get('name', '')}")
            elif ntype == "VAR":
                # No member decomposition inside generate: the extension cannot
                # follow a struct-member path here (whole aggregates and single
                # array elements are fine, so array expansion still applies).
                emit_var(stmt, src_hier, bind_hier, gen_prefix, "gen", allow_members=False)
            elif ntype == "CELL":
                walk_cell(stmt, src_hier, bind_hier, gen_prefix)

    def walk_module(module_node: dict, src_hier: list[str], bind_hier: list[str],
                    scope_kind: str = "") -> None:
        """Recursively walk a MODULE/IFACE node, following CELL instances."""
        for stmt in module_node.get("stmtsp", []):
            ntype = stmt.get("type", "")
            if ntype == "VAR":
                emit_var(stmt, src_hier, bind_hier, "", scope_kind)
            elif ntype == "GENBLOCK":
                # The loop template block (e.g. "lane" next to "lane[0]") only holds
                # the genvar, which the var-type filter drops
                walk_gen(stmt, src_hier, bind_hier, stmt.get("name", ""))
            elif ntype == "CELL":
                walk_cell(stmt, src_hier, bind_hier, "")

    # Start from the top-level module (level == 1). The top module name is the
    # source-path root but is NOT a bind token (bind_hier starts empty).
    top = next(
        (m for m in data.get("modulesp", []) if m.get("level") == 1),
        data["modulesp"][0] if data.get("modulesp") else None,
    )
    if top:
        walk_module(top, [top["name"]], [])

    return signals

def bind_token_map(netlist_path: Path) -> dict[str, list[str]]:
    """Map each injectable signal's source path to its runtime bind tokens."""
    return {s.path: s.bind_tokens for s in extract_injectable_signals(netlist_path)}

# ---------------------------------------------------------------------------
# Path -> runtime bind tokens (for arbitrary paths, incl. hand-written config
# targets that enumeration does not emit, e.g. a single word of a large memory)
# ---------------------------------------------------------------------------
def _node_children(node: dict) -> list:
    """Direct children of a MODULE (stmtsp) or GENBLOCK (itemsp)."""
    return (node.get("stmtsp") or []) + (node.get("itemsp") or [])

def resolve_bind_tokens(path: str, data: dict, addr_map: dict) -> list[str] | None:
    """
    Resolve a source path (e.g. ``top.uut.s.mem[42]``) into its runtime
    DPIHOOK_PATH tokens by walking the netlist, mirroring the extension's
    finder: each instance (CELL) closes a token, which also carries the generate
    blocks in front of it (``lane[0].u``); after the last instance everything is
    one source-notation leaf token, indices included (``lane[0].mem[2]``).

    Returns None if the path cannot be walked (caller keeps the naive fallback).
    """
    comps = path.split(".")
    top = next((m for m in data.get("modulesp", []) if m.get("level") == 1),
               data["modulesp"][0] if data.get("modulesp") else None)
    if top is None or len(comps) < 2:
        return None

    tokens: list[str] = []
    leaf: list[str] = []        # components since the last instance hop
    cur: dict | None = top      # scope being searched; None once inside a variable
    for comp in comps[1:]:      # comps[0] is the top module, which is no token
        children = _node_children(cur) if cur is not None else []
        cell = next((c for c in children
                     if c.get("type") == "CELL" and c.get("name") == comp), None)
        if cell is not None:              # instance: closes a token, enter its module
            mod = addr_map.get(cell.get("modp"))
            if mod is None:
                return None
            tokens.append(".".join(leaf + [comp]))
            leaf = []
            cur = mod
            continue
        gblock = next((g for g in children
                       if g.get("type") == "GENBLOCK" and g.get("name") == comp), None)
        if gblock is not None:            # generate scope: keep the [idx]
            leaf.append(comp)
            cur = gblock
            continue
        name = comp.split("[", 1)[0]
        var = next((v for v in children
                    if v.get("type") == "VAR" and v.get("name") == name), None)
        if var is not None:               # variable, with an element index if any
            leaf.append(comp)
            cur = None                    # anything after a var is a struct member
            continue
        leaf.append(comp)                 # struct member (no index)

    if not leaf:
        return None
    tokens.append(".".join(leaf))
    return tokens

def path_resolver(netlist_path: Path):
    """Parse the netlist once and return ``resolve(path) -> tokens | None``."""
    with netlist_path.open() as f:
        data = json.load(f)
    addr_map = _build_addr_map(data)
    return lambda p: resolve_bind_tokens(p, data, addr_map)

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