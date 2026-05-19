"""
verminator.setup.faultModel_gen
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Generates ``faultModel.cpp`` from the campaign fault runs.

Structure
---------
One C function per unique signal width: ``fault_<width>``.
The ``id`` parameter is the global FaultRun index (run_idx) which maps
to a specific signal × fault_type combination.

Example for two targets (count_reg w=64, reset w=1) with fault types:
    count_reg: stuck_at_0 (run_0000), stuck_at_1 (run_0001), bit_flip (run_0002)
    reset:     bit_flip   (run_0003)

Generated:

    extern "C" uint64_t fault_64(uint8_t id, svBit trigger, const uint64_t x) {
        switch (id) {
        case 0:  // run_0000 – count_reg – stuck_at_0
            return 0;
        case 1:  // run_0001 – count_reg – stuck_at_1
            return (~0ULL);
        case 2:  // run_0002 – count_reg – bit_flip
            return ~(*x);
        default:
            return *x;
        }
    }

    extern "C" int fault_1(uint8_t id, svBit trigger, svBit x) {
        switch (id) {
        case 3:  // run_0003 – reset – bit_flip
            return ~x;
        default:
            return x;
        }
    }

C type mapping
--------------
    width 1       → return int,      input svBit x  (by value)
    width 2–8     → return uint8_t,  input const uint8_t x
    width 9–16    → return uint16_t, input const uint16_t x
    width 17–32   → return uint32_t, input const uint32_t x
    width 33–64   → return uint64_t, input const uint64_t x
    width > 64    → not supported yet (raises ValueError)

Output
------
    02_generate/cpp/faultModel.cpp
"""


from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import FaultType, SVType, VerminatorConfig
from verminator.runners.campaign import Campaign, FaultRun
from verminator.setup.output_layout import RunLayout
from verminator.setup.verilatorConfig import VltGenResult

# ---------------------------------------------------------------------------
# C type resolution
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CTypeInfo:
    """C type information for a signal."""
    return_type: str    # e.g. "uint32_t", "int", "double"
    input_type: str     # e.g. "const svBitVecVal* x", "svBit x", "double x"
    by_value: bool      # True = x, False = *x for dereference

# Maps sv_type overrides (fixed-width SV types) to their C info.
# These take priority over width-based resolution.
_SVTYPE_MAP: dict[SVType, CTypeInfo] = {
    SVType.BYTE:     CTypeInfo("uint8_t",  "const uint8_t x", True),
    SVType.SHORTINT: CTypeInfo("uint16_t", "const uint16_t x", True),
    SVType.INT:      CTypeInfo("uint32_t", "const uint32_t x", True),
    SVType.LONGINT:  CTypeInfo("uint64_t", "const uint64_t x", True),
}

def resolve_c_type(sv_type: SVType, width: int) -> CTypeInfo:
    """
    Resolve the C return and input types for a signal.
 
    Resolution order
    ----------------
    1. Fixed SV types (byte, shortint, int, longint) → override table
    2. Width-based resolution for logic/reg/wire/bit
 
    Raises
    ------
    ValueError
        If width > 64 (not yet supported).
    """
    if width > 64:
        raise ValueError(
            f"Signal width {width} > 64 bits is not yet supported."
        )
    
    # 1. Fixed SV type overrides
    if sv_type in _SVTYPE_MAP:
        return _SVTYPE_MAP[sv_type]
    
    # 2. Width-based resolution
    if width == 1:
        return CTypeInfo("int", "svBit x", by_value=True)
    elif width <= 8:
        return CTypeInfo("uint8_t",  "const uint8_t x", by_value=True)
    elif width <= 16:
        return CTypeInfo("uint16_t", "const uint16_t x", by_value=True)
    elif width <= 32:
        return CTypeInfo("uint32_t", "const uint32_t x", by_value=True)
    else: # 33-64
        return CTypeInfo("uint64_t", "const uint64_t x", by_value=True)

def _x_deref(c_type: CTypeInfo) -> str:
    """Return the correct expression to read the input value."""
    return "x" if c_type.by_value else "*x"

def _stuck1_value(c_type: CTypeInfo, width: int) -> str:
    """Return the correct all-ones literal for stuck-at-1."""
    if c_type.by_value: # width == 1
        return "1"
    if width == 64:
        return "(~0ULL)"
    return f"((1ULL << {width}) - 1)"

# ---------------------------------------------------------------------------
# Time window condition
# ---------------------------------------------------------------------------
def _time_condition(windows: list) -> str | None:
    """
    Build a VL_TIME_Q() condition string for the given time windows.
    Returns None if no windows are defined (always active).
    """
    if not windows:
        return None
    parts = [
        f"(VL_TIME_Q() >= {w.begin} && VL_TIME_Q() < {w.end})"
        for w in windows
    ]
    return " || ".join(parts)

# ---------------------------------------------------------------------------
# Case body generation
# ---------------------------------------------------------------------------
def _case_body(
    run: FaultRun,
    c_type: CTypeInfo,
    indent: str = "        ",
) -> list[str]:
    """
    Generate the lines inside a single switch case.
 
    Parameters
    ----------
    fault_type:
        The fault to apply.
    c_type:
        Resolved C type info for the signal.
    width:
        Signal width in bits.
    windows:
        List of TimeWindow objects from the config target.
    indent:
        Indentation string for the generated lines.
    """
    xval = _x_deref(c_type)
    time_cond = _time_condition(run.target.time_windows)
    lines: list[str] = []

    if run.fault_type == FaultType.STUCK_AT_0:
        effect  = "return 0;"
        comment = "// Stuck-at-0"
    elif run.fault_type == FaultType.STUCK_AT_1:
        effect  = f"return {_stuck1_value(c_type, run.target.width)};"
        comment = "// Stuck-at-1"
    elif run.fault_type == FaultType.BIT_FLIP:
        effect  = f"return ~({xval});"
        comment = "// Bit-flip"
    else:
        effect  = f"return {xval};"
        comment = f"// Unknown fault type: {run.fault_type.value}"

    lines.append(f"{indent}{comment}")
    if time_cond:
        lines.append(f"{indent}if ({time_cond}) {{")
        lines.append(f"{indent}    {effect}")
        lines.append(f"{indent}}} else {{")
        lines.append(f"{indent}    return {xval};")
        lines.append(f"{indent}}}")
    else:
        lines.append(f"{indent}{effect}")

    return lines

# ---------------------------------------------------------------------------
# Function generation
# ---------------------------------------------------------------------------
def _generate_function(width: int, runs: list[FaultRun]) -> list[str]:
    """
    Render one ``fault_<width>`` C function covering all runs of that width.

    Each case corresponds to one FaultRun (signal × fault_type combination).
    The case ID equals run.run_idx.
    """
    c_type = resolve_c_type(runs[0].target.sv_type, width)
    xval   = _x_deref(c_type)
    callback = f"fault_{width}"

    signature = (
        f'extern "C" {c_type.return_type} {callback}'
        f"(uint8_t id, svBit trigger, {c_type.input_type})"
    )

    lines = [signature + " {"]
    lines.append("    switch (id)")
    lines.append("    {")

    for run in runs:
        lines.append(f"    case {run.run_idx}:")
        lines.append(f"        // {run.run_id} – {run.target.label} – {run.fault_type.value}")
        lines.extend(_case_body(run, c_type, indent="        "))
        lines.append("        break;")

    lines.append("    default:")
    lines.append(f"        return {xval};")
    lines.append("    }")
    lines.append("}")

    return lines

# ---------------------------------------------------------------------------
# Full file generation
# ---------------------------------------------------------------------------
def _render_fault_model(campaign: Campaign) -> str:
    """Render the complete faultModel.cpp grouped by signal width."""

    # Group runs by signal width - preserving run_idx order within each group
    from collections import defaultdict
    by_width: dict[int, list[FaultRun]] = defaultdict(list)
    for run in campaign:
        by_width[run.target.width].append(run)

    lines: list[str] = [
        "// faultModel.cpp",
        "// Generated by Verminator – do not edit manually.",
        "//",
        "// One function per signal width: fault_<width>.",
        "// The 'id' parameter is the global FaultRun index (run_idx).",
        "// Each case covers one signal × fault_type combination.",
        "",
        "#include <svdpi.h>",
        "#include <verilated.h>",
        "#include <cstdint>",
        "",
    ]

    for width in sorted(by_width.keys()):
        runs = by_width[width]
        lines += _generate_function(width, runs)
        lines.append("")

    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Result + entry point
# ---------------------------------------------------------------------------
@dataclass
class FaultModelResult:
    """Result of the faultModel.cpp generation step."""
    success: bool
    cpp_file: Path | None = None
    errors: list[str] = field(default_factory=list)

def generate_fault_model(
    cfg: VerminatorConfig,
    layout: RunLayout,
    vlt_result: VltGenResult,
    campaign: Campaign,
    *,
    mock: bool = False,
) -> FaultModelResult:
    """
    Generate ``faultModel.cpp`` from the fault campaign.

    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration.
    layout:
        RunLayout – output goes to ``layout.generate_cpp``.
    vlt_result:
        Result from ``generate_vlt()`` – checked for success.
    campaign:
        The full fault campaign - provides all FaultRuns in order.
    mock:
        Skip file I/O, print generated content to stdout.

    Returns
    -------
    FaultModelResult
    """
    if not vlt_result.success:
        return FaultModelResult(
            success=False,
            errors=["VLT generation failed – cannot generate faultModel.cpp"],
        )

    if campaign.total_runs == 0:
        return FaultModelResult(
            success=False,
            errors=["Campaign is empty – no runs to generate faultModel.cpp for."],
        )

    try:
        content = _render_fault_model(campaign)
    except ValueError as exc:
        return FaultModelResult(success=False, errors=[str(exc)])

    if mock:
        print("[verminator] Mock mode – skipping faultModel.cpp write.")
        print(content)
        return FaultModelResult(success=True)

    layout.create_phase("generate")
    cpp_file = layout.generate_cpp / "faultModel.cpp"
    cpp_file.write_text(content)

    print(f"[verminator] Generated faultModel.cpp : {cpp_file}")

    return FaultModelResult(success=True, cpp_file=cpp_file)