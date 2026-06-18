"""
verminator.setup.faultModel
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Generates ``faultModel.cpp`` from the campaign's FaultEffects.

Structure
---------
One C function per unique signal width: ``fault_<width>``.
The ``id`` parameter is the effect's ``case_id``. Each case applies one
(signal, fault_type, time_windows) effect.

Because case_ids are globally unique across the whole campaign, a given
fault_<width> function only ever receives the case_ids of effects whose
signals have that width.

C type mapping
--------------
    width 1       -> return int,      input svBit x  (by value)
    width 2-8     -> return uint8_t,  input const uint8_t x
    width 9-16    -> return uint16_t, input const uint16_t x
    width 17-32   -> return uint32_t, input const uint32_t x
    width 33-64   -> return uint64_t, input const uint64_t x
    width > 64    -> not supported (raises ValueError)

Output
------
    02_generate/cpp/faultModel.cpp
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import FaultType, SVType, VerminatorConfig
from verminator.runners.campaign import Campaign, FaultEffect
from verminator.setup.output_layout import RunLayout
from verminator.setup.verilatorConfig import VltGenResult


# ---------------------------------------------------------------------------
# C type resolution
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CTypeInfo:
    return_type: str
    input_type: str
    by_value: bool


_SVTYPE_MAP: dict[SVType, CTypeInfo] = {
    SVType.BYTE:     CTypeInfo("uint8_t",  "const uint8_t x",  True),
    SVType.SHORTINT: CTypeInfo("uint16_t", "const uint16_t x", True),
    SVType.INT:      CTypeInfo("uint32_t", "const uint32_t x", True),
    SVType.LONGINT:  CTypeInfo("uint64_t", "const uint64_t x", True),
}


def resolve_c_type(sv_type: SVType, width: int) -> CTypeInfo:
    """Resolve C return and input types for a signal."""
    if width > 64:
        raise ValueError(f"Signal width {width} > 64 bits is not yet supported.")
    if sv_type in _SVTYPE_MAP:
        return _SVTYPE_MAP[sv_type]
    if width == 1:
        return CTypeInfo("int", "svBit x", by_value=True)
    elif width <= 8:
        return CTypeInfo("uint8_t", "const uint8_t x", by_value=True)
    elif width <= 16:
        return CTypeInfo("uint16_t", "const uint16_t x", by_value=True)
    elif width <= 32:
        return CTypeInfo("uint32_t", "const uint32_t x", by_value=True)
    else:  # 33-64
        return CTypeInfo("uint64_t", "const uint64_t x", by_value=True)


def _x_deref(c_type: CTypeInfo) -> str:
    return "x" if c_type.by_value else "*x"


def _stuck1_value(width: int) -> str:
    """All-ones literal for stuck-at-1, correct for any width up to 64."""
    if width == 1:
        return "1"
    if width == 64:
        return "(~0ULL)"
    return f"((1ULL << {width}) - 1)"


# ---------------------------------------------------------------------------
# Time window condition
# ---------------------------------------------------------------------------
def _time_condition(windows: list) -> str | None:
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
def _case_body(effect: FaultEffect, c_type: CTypeInfo, indent: str = "        ") -> list[str]:
    xval = _x_deref(c_type)
    time_cond = _time_condition(effect.time_windows)
    lines: list[str] = []

    if effect.fault_type == FaultType.STUCK_AT_0:
        effect_stmt = "return 0;"
        comment = "// Stuck-at-0"
    elif effect.fault_type == FaultType.STUCK_AT_1:
        effect_stmt = f"return {_stuck1_value(effect.width)};"
        comment = "// Stuck-at-1"
    elif effect.fault_type == FaultType.BIT_FLIP:
        effect_stmt = f"return ~({xval});"
        comment = "// Bit-flip"
    else:
        # FaultType.RANDOM is resolved to a concrete type in build_campaign,
        # so nothing unresolved should ever reach code generation. Fail loudly
        # rather than emitting a silent pass-through (which injects no fault).
        raise ValueError(
            f"Cannot generate faultModel.cpp for fault_type "
            f"'{effect.fault_type.value}' (path '{effect.path}'): expected a "
            f"concrete type (bit_flip/stuck_at_0/stuck_at_1). "
            f"FaultType.RANDOM must be resolved before code generation."
        )

    lines.append(f"{indent}{comment}")
    if time_cond:
        lines.append(f"{indent}if ({time_cond}) {{")
        lines.append(f"{indent}    {effect_stmt}")
        lines.append(f"{indent}}} else {{")
        lines.append(f"{indent}    return {xval};")
        lines.append(f"{indent}}}")
    else:
        lines.append(f"{indent}{effect_stmt}")

    return lines


# ---------------------------------------------------------------------------
# Function generation
# ---------------------------------------------------------------------------
def _generate_function(width: int, effects: list[FaultEffect]) -> list[str]:
    """Render one fault_<width> function covering all effects of that width."""
    c_type = resolve_c_type(effects[0].sv_type, width)
    xval = _x_deref(c_type)
    callback = f"fault_{width}"

    signature = (
        f'extern "C" {c_type.return_type} {callback}'
        f"(int id, svBit trigger, {c_type.input_type})"
    )

    lines = [signature + " {"]
    lines.append("    switch (id)")
    lines.append("    {")

    for eff in effects:
        lines.append(f"    case {eff.case_id}:")
        lines.append(f"        // case {eff.case_id}: {eff.path} - {eff.fault_type.value}")
        lines.extend(_case_body(eff, c_type, indent="        "))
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
    by_width: dict[int, list[FaultEffect]] = defaultdict(list)
    for eff in campaign.effects:
        by_width[eff.width].append(eff)

    lines: list[str] = [
        "// faultModel.cpp",
        "// Generated by Verminator - do not edit manually.",
        "//",
        "// One function per signal width: fault_<width>.",
        "// The 'id' parameter is the effect case_id.",
        "// Each case applies one (signal, fault_type, time_windows) effect.",
        "",
        "#include <svdpi.h>",
        "#include <verilated.h>",
        "#include <cstdint>",
        "",
    ]

    for width in sorted(by_width.keys()):
        lines += _generate_function(width, by_width[width])
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Result + entry point
# ---------------------------------------------------------------------------
@dataclass
class FaultModelResult:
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
    """Generate ``faultModel.cpp`` from the campaign's effects."""
    if not vlt_result.success:
        return FaultModelResult(
            success=False,
            errors=["VLT generation failed - cannot generate faultModel.cpp"],
        )

    if campaign.total_effects == 0:
        return FaultModelResult(
            success=False,
            errors=["Campaign has no effects - nothing to generate."],
        )

    try:
        content = _render_fault_model(campaign)
    except ValueError as exc:
        return FaultModelResult(success=False, errors=[str(exc)])

    if mock:
        print("[verminator] Mock mode - skipping faultModel.cpp write.")
        print(content)
        return FaultModelResult(success=True)

    layout.create_phase("generate")
    cpp_file = layout.generate_cpp / "faultModel.cpp"
    cpp_file.write_text(content)

    print(f"[verminator] Generated faultModel.cpp : {cpp_file}")
    return FaultModelResult(success=True, cpp_file=cpp_file)