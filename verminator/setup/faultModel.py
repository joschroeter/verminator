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
from verminator.setup.verilatorConfig import VltGenResult, get_callback_name


# ---------------------------------------------------------------------------
# C type resolution
# ---------------------------------------------------------------------------
# 4-state SystemVerilog types cross the DPI boundary as svLogicVecVal arrays
# (an {aval,bval} pair per 32-bit chunk); 2-state ``bit`` vectors use
# svBitVecVal (plain uint32 chunks). The integer atom types are passed by value.
_FOURSTATE = {SVType.LOGIC, SVType.REG, SVType.WIRE}


@dataclass(frozen=True)
class CTypeInfo:
    """C typing + value access for one fault_<width> callback.

    return_type: C return type (mirrors the DPI import decl Verilator emits from
                 the target signal's dtype: ``int`` for <=32 bits, ``long long``
                 for 33-64).
    value_param: the *last* callback parameter carrying the current signal value.
                 For packed vectors this is a ``const svLogicVecVal*`` /
                 ``const svBitVecVal*`` POINTER, not a by-value scalar.
    value_expr:  a plain 64-bit integer expression usable in the case bodies.
    conv_line:   optional local declaration materialising ``value_expr`` from the
                 packed pointer (None when the value already is a scalar).
    """
    return_type: str
    value_param: str
    value_expr: str
    conv_line: str | None = None


def resolve_c_type(sv_type: SVType, width: int) -> CTypeInfo:
    """Resolve C return type + value access matching the DPI-hook ABI.

    The Verilator DPI-hook extension gives the callback's trailing value argument
    the SAME dtype as the hooked signal:
        * 4-state packed vector (logic/reg/wire) -> const svLogicVecVal*
        * 2-state packed vector (bit)            -> const svBitVecVal*
        * width 1                                -> svLogic / svBit scalar
        * int/byte/shortint/longint atoms        -> by value
    Reproducing that here is what keeps faultModel.cpp binary-compatible with the
    generated wrapper instead of receiving a raw pointer where it expects a value.
    """
    if width > 64:
        raise ValueError(f"Signal width {width} > 64 bits is not yet supported.")

    # Integer atom types: passed by value.
    if sv_type == SVType.BYTE:
        return CTypeInfo("char", "char x", "((uint64_t)(uint8_t)x)")
    if sv_type == SVType.SHORTINT:
        return CTypeInfo("short", "short x", "((uint64_t)(uint16_t)x)")
    if sv_type == SVType.INT:
        return CTypeInfo("int", "int x", "((uint64_t)(uint32_t)x)")
    if sv_type == SVType.LONGINT:
        return CTypeInfo("long long", "long long x", "((uint64_t)x)")

    ret = "long long" if width > 32 else "int"

    # Width-1 signals cross as a scalar (svLogic/svBit), by value.
    if width == 1:
        scalar = "svLogic" if sv_type in _FOURSTATE else "svBit"
        return CTypeInfo(ret, f"{scalar} x", "((uint64_t)x)")

    # Packed 2-64 bit vector: a pointer that must be dereferenced.
    if sv_type in _FOURSTATE:
        param = "const svLogicVecVal* x"
        if width > 32:
            conv = "const uint64_t xv = (uint64_t)x[0].aval | ((uint64_t)x[1].aval << 32);"
        else:
            conv = "const uint64_t xv = (uint64_t)x[0].aval;"
    else:  # 2-state bit vector
        param = "const svBitVecVal* x"
        if width > 32:
            conv = "const uint64_t xv = (uint64_t)x[0] | ((uint64_t)x[1] << 32);"
        else:
            conv = "const uint64_t xv = (uint64_t)x[0];"
    return CTypeInfo(ret, param, "xv", conv)


def _bit_params(bit_shape: str) -> str:
    """DPI bit-position parameters the extension inserts before the value.

    Must mirror the .vlt hook: whole-signal → none; -bit-pos → single ``bitPos``;
    -bit-range → ``bitStartPos`` + ``bitEndPos``. Trailing separator included so
    it slots straight into the signature.
    """
    if bit_shape == "pos":
        return "int bitPos, "
    if bit_shape == "range":
        return "int bitStartPos, int bitEndPos, "
    return ""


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
    xval = c_type.value_expr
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
def _generate_function(width: int, bit_shape: str, effects: list[FaultEffect]) -> list[str]:
    """Render one fault_<width>[_bitpos|_bitrange] function.

    Covers all effects that share the same width AND bit-selection shape (they
    share one DPI callback symbol and therefore one signature).
    """
    c_type = resolve_c_type(effects[0].sv_type, width)
    callback = get_callback_name(width, bit_shape)

    signature = (
        f'extern "C" {c_type.return_type} {callback}'
        f"(int id, svBit trigger, {_bit_params(bit_shape)}{c_type.value_param})"
    )

    lines = [signature + " {"]
    if c_type.conv_line:
        lines.append(f"    {c_type.conv_line}")
    lines.append("    switch (id)")
    lines.append("    {")

    for eff in effects:
        lines.append(f"    case {eff.case_id}:")
        lines.append(f"        // case {eff.case_id}: {eff.path} - {eff.fault_type.value}")
        lines.extend(_case_body(eff, c_type, indent="        "))
        lines.append("        break;")

    lines.append("    default:")
    lines.append(f"        return {c_type.value_expr};")
    lines.append("    }")
    lines.append("}")
    return lines


# ---------------------------------------------------------------------------
# Full file generation
# ---------------------------------------------------------------------------
def _render_fault_model(campaign: Campaign) -> str:
    # Group by (width, bit_shape): each pair is one DPI callback symbol with its
    # own signature. Sorted so 'whole' comes before the bit-selected variants.
    by_callback: dict[tuple[int, str], list[FaultEffect]] = defaultdict(list)
    for eff in campaign.effects:
        by_callback[(eff.width, eff.bit_shape)].append(eff)

    lines: list[str] = [
        "// faultModel.cpp",
        "// Generated by Verminator - do not edit manually.",
        "//",
        "// One function per (signal width, bit-selection shape):",
        "//   fault_<width>          - whole signal (value: svLogicVecVal*/scalar)",
        "//   fault_<width>_bitpos   - single bit   (adds int bitPos)",
        "//   fault_<width>_bitrange - bit range    (adds int bitStartPos, bitEndPos)",
        "// The 'id' parameter is the effect case_id.",
        "// Each case applies one (signal, fault_type, time_windows) effect.",
        "",
        "#include <svdpi.h>",
        "#include <verilated.h>",
        "#include <cstdint>",
        "",
    ]

    for width, shape in sorted(by_callback.keys()):
        lines += _generate_function(width, shape, by_callback[(width, shape)])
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