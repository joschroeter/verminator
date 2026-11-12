"""
verminator.setup.faultModel
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Generates ``faultModel.cpp`` from the campaign's FaultEffects.

Structure
---------
One C function per unique callback signature, i.e. signal width and type class:
``fault_<width>`` (4-state), ``fault_<width>_bit`` (2-state), ``fault_int`` etc.
(integer atoms). The ``id`` parameter is the effect's ``case_id``. Each case
applies one (signal, fault_type, time_windows) effect.

Because case_ids are globally unique across the whole campaign, a given
function only ever receives the case_ids of effects whose signals share its
signature.

C type mapping
--------------
Mirrors what the Verilator DPI-hook extension actually emits (measured against
the generated ``*__Dpi.h``, not assumed):

    logic/reg/wire  1      -> svBit      f(int, svBit, svLogic)
    logic/reg/wire  2-8    -> char       f(int, svBit, const svLogicVecVal*)
    logic/reg/wire  9-16   -> short      f(int, svBit, const svLogicVecVal*)
    logic/reg/wire  17-32  -> int        f(int, svBit, const svLogicVecVal*)
    logic/reg/wire  33-64  -> long long  f(int, svBit, const svLogicVecVal*)
    bit             2-32   -> char/short/int, value is const svBitVecVal*
    byte/shortint/int/longint -> same C type, passed by value
    width > 64             -> void f(<vec>* result, int, svBit, const <vec>*),
                              <vec> = svLogicVecVal (4-state) / svBitVecVal (bit)

Bit selection
-------------
The .vlt carries no bit selection; every hook receives the whole signal value.
A fault therefore applies its own mask (see ``_fault_mask``), which makes
whole-signal, single-bit and bit-range injection one code path.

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


def _packed_return_type(width: int) -> str:
    """C return type Verilator gives a packed vector of this width.

    Verilator narrows a packed return to the smallest standard C integer that
    holds it, so a 4-bit signal returns ``char`` - NOT ``int``. Getting this
    wrong produces a silently mismatched ABI, because C++ links the callback by
    name only.
    """
    if width == 1:
        return "svBit"
    if width <= 8:
        return "char"
    if width <= 16:
        return "short"
    if width <= 32:
        return "int"
    return "long long"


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
        raise ValueError(
            f"Signal width {width} > 64 bits has no return-value form: the "
            f"extension emits a void callback with a leading result pointer for it "
            f"(see _generate_wide_function)."
        )

    # Integer atom types: passed by value, return type == parameter type.
    if sv_type == SVType.BYTE:
        return CTypeInfo("char", "char x", "((uint64_t)(uint8_t)x)")
    if sv_type == SVType.SHORTINT:
        return CTypeInfo("short", "short x", "((uint64_t)(uint16_t)x)")
    if sv_type == SVType.INT:
        return CTypeInfo("int", "int x", "((uint64_t)(uint32_t)x)")
    if sv_type == SVType.LONGINT:
        return CTypeInfo("long long", "long long x", "((uint64_t)x)")

    ret = _packed_return_type(width)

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


def _ones(n: int) -> str:
    """All-ones literal covering the low ``n`` bits."""
    if n >= 64:
        return "(~0ULL)"
    return f"((1ULL << {n}) - 1)"


def _fault_mask(effect: FaultEffect) -> str:
    """Mask of the bits this effect targets.

    The hook always hands over the whole signal, so the bit selection lives
    here. Expressing all three shapes as a mask collapses them into one code
    path: flip is ``^ mask``, stuck-at-0 is ``& ~mask``, stuck-at-1 is
    ``| mask``. For a whole-signal effect the mask is every bit of the signal,
    which reproduces the previous behaviour exactly.
    """
    if effect.bit is not None:
        return f"(1ULL << {effect.bit})"
    if effect.bit_range is not None:
        hi, lo = effect.bit_range
        ones = _ones(hi - lo + 1)
        return ones if lo == 0 else f"({ones} << {lo})"
    return _ones(effect.width)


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
    ret = c_type.return_type
    mask = _fault_mask(effect)
    time_cond = _time_condition(effect.time_windows)
    lines: list[str] = []

    scope = {
        "whole": "whole signal",
        "pos": f"bit {effect.bit}",
        "range": f"bits [{effect.bit_range[0]}:{effect.bit_range[1]}]"
        if effect.bit_range else "",
    }[effect.bit_shape]

    if effect.fault_type == FaultType.STUCK_AT_0:
        faulted = f"({xval}) & ~{mask}"
        comment = f"// Stuck-at-0, {scope}"
    elif effect.fault_type == FaultType.STUCK_AT_1:
        faulted = f"({xval}) | {mask}"
        comment = f"// Stuck-at-1, {scope}"
    elif effect.fault_type == FaultType.BIT_FLIP:
        faulted = f"({xval}) ^ {mask}"
        comment = f"// Bit-flip, {scope}"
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

    # The cast is explicit because Verilator narrows a packed return to the
    # smallest C integer that holds it (a 4-bit signal returns char), and the
    # mask arithmetic above is done in uint64_t.
    faulted_stmt = f"return static_cast<{ret}>({faulted});"
    passthrough = f"return static_cast<{ret}>({xval});"

    lines.append(f"{indent}{comment}")
    if time_cond:
        lines.append(f"{indent}if ({time_cond}) {{")
        lines.append(f"{indent}    {faulted_stmt}")
        lines.append(f"{indent}}} else {{")
        lines.append(f"{indent}    {passthrough}")
        lines.append(f"{indent}}}")
    else:
        lines.append(f"{indent}{faulted_stmt}")

    return lines


# ---------------------------------------------------------------------------
# Wide (> 64 bit) callbacks
# ---------------------------------------------------------------------------
def _word_masks(effect: FaultEffect, width: int) -> list[int]:
    """The fault mask of ``effect`` split into 32-bit words, least significant first."""
    if effect.bit is not None:
        mask = 1 << effect.bit
    elif effect.bit_range is not None:
        hi, lo = effect.bit_range
        mask = ((1 << (hi - lo + 1)) - 1) << lo
    else:
        mask = (1 << width) - 1
    return [(mask >> (32 * w)) & 0xFFFFFFFF for w in range((width + 31) // 32)]


def _generate_wide_function(width: int, effects: list[FaultEffect]) -> list[str]:
    """Render one fault_<width> function for a signal wider than 64 bits.

    Such a value cannot be returned, so the extension declares the callback as
    ``void cb(<vec>* result, int id, svBit trigger, const <vec>* value)``, with
    ``<vec>`` = svLogicVecVal for 4-state and svBitVecVal for 2-state types
    (measured against the generated ``*__Dpi.h``). The body copies the value into
    ``result`` and the active case applies its mask word by word.
    """
    fourstate = effects[0].sv_type in _FOURSTATE
    vec = "svLogicVecVal" if fourstate else "svBitVecVal"
    words = (width + 31) // 32
    callback = get_callback_name(width, effects[0].sv_type)

    lines = [
        f'extern "C" void {callback}({vec}* result, int id, svBit trigger, const {vec}* x) {{',
        "    (void)trigger;",
        f"    for (int w = 0; w < {words}; ++w) result[w] = x[w];  // unfaulted value",
        "    switch (id)",
        "    {",
    ]
    for eff in effects:
        if eff.fault_type not in (FaultType.STUCK_AT_0, FaultType.STUCK_AT_1, FaultType.BIT_FLIP):
            raise ValueError(
                f"Cannot generate faultModel.cpp for fault_type '{eff.fault_type.value}' "
                f"(path '{eff.path}'): expected bit_flip/stuck_at_0/stuck_at_1."
            )
        lines.append(f"    case {eff.case_id}:")
        lines.append(f"        // case {eff.case_id}: {eff.path} - {eff.fault_type.value}")
        time_cond = _time_condition(eff.time_windows)
        indent = "            " if time_cond else "        "
        if time_cond:
            lines.append(f"        if ({time_cond}) {{")
        for w, m in enumerate(_word_masks(eff, width)):
            if not m:
                continue
            word = f"result[{w}].aval" if fourstate else f"result[{w}]"
            if eff.fault_type == FaultType.BIT_FLIP:
                lines.append(f"{indent}{word} ^= 0x{m:08x}U;")
            elif eff.fault_type == FaultType.STUCK_AT_0:
                lines.append(f"{indent}{word} &= ~0x{m:08x}U;")
            else:
                lines.append(f"{indent}{word} |= 0x{m:08x}U;")
            if fourstate and eff.fault_type != FaultType.BIT_FLIP:
                # A stuck bit has a defined value, also where the input was X/Z
                lines.append(f"{indent}result[{w}].bval &= ~0x{m:08x}U;")
        if time_cond:
            lines.append("        }")
        lines.append("        break;")
    lines += ["    default:", "        break;", "    }", "}"]
    return lines


# ---------------------------------------------------------------------------
# Function generation
# ---------------------------------------------------------------------------
def _generate_function(width: int, effects: list[FaultEffect]) -> list[str]:
    """Render one fault_<width> (or fault_<width>_bit / fault_int ...) function.

    Covers every effect on a signal of this width and type class - they all
    share one DPI callback symbol and therefore one signature. Which bits each
    effect touches is decided per case, not per symbol.
    """
    if width > 64:
        return _generate_wide_function(width, effects)
    c_type = resolve_c_type(effects[0].sv_type, width)
    callback = get_callback_name(width, effects[0].sv_type)

    signature = (
        f'extern "C" {c_type.return_type} {callback}'
        f"(int id, svBit trigger, {c_type.value_param})"
    )

    lines = [signature + " {"]
    lines.append("    (void)trigger;")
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
    lines.append(f"        return static_cast<{c_type.return_type}>({c_type.value_expr});")
    lines.append("    }")
    lines.append("}")
    return lines


# ---------------------------------------------------------------------------
# Full file generation
# ---------------------------------------------------------------------------
def _render_fault_model(campaign: Campaign, top: str) -> str:
    # Group by callback: each width + type class is one DPI callback symbol with
    # its own signature. Bit selection does not split the grouping - the hook
    # always carries the whole value and each case masks what it needs.
    by_callback: dict[tuple[int, str], list[FaultEffect]] = defaultdict(list)
    for eff in campaign.effects:
        by_callback[(eff.width, get_callback_name(eff.width, eff.sv_type))].append(eff)

    lines: list[str] = [
        "// faultModel.cpp",
        "// Generated by Verminator - do not edit manually.",
        "//",
        "// One function per signal width and type class: fault_<width>(id, trigger, value),",
        "// fault_<width>_bit for 2-state vectors, fault_int etc. for integer atoms.",
        "// The hook hands over the WHOLE signal value and takes a whole value",
        "// back; each case masks the bits its fault targets.",
        "// The 'id' parameter is the effect case_id.",
        "// Each case applies one (signal, fault_type, time_windows) effect.",
        "",
        "#include <svdpi.h>",
        "#include <verilated.h>",
        "#include <cstdint>",
        "",
        "// The prototypes the extension generated: a callback below whose signature",
        "// differs from them fails to compile instead of linking with a mismatched ABI.",
        f'#include "V{top}__Dpi.h"',
        "",
    ]

    for width, callback in sorted(by_callback.keys()):
        lines += _generate_function(width, by_callback[(width, callback)])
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
        content = _render_fault_model(campaign, cfg.input.hw.top_module)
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