"""
verminator.setup.verilatorConfig
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Generates the instrumentation .vlt file for the Verilator DPI extension.

Each UNIQUE signal path (across all targets and combinations) gets exactly
ONE ``insert_dpihook`` directive. The callback name encodes only the signal
width and type class (e.g. ``fault_64``, ``fault_8_bit``, ``fault_int``). The
fault type and case selection happen at runtime via ``DPIHOOK_CASE_ID`` set per
hook in sim_main.cpp.

Because a signal can appear in several effects (different fault_types) and in
combinations, the .vlt is derived from the campaign's unique paths – not
directly from the config targets.

The directive carries no bit selection. The Verilator DPI-hook extension hands
the callback the WHOLE signal value and takes a whole value back, so which bits
a fault touches is decided in faultModel.cpp (see ``faultModel._fault_mask``).
An earlier extension revision accepted ``-bit-pos``/``-bit-range`` here; those
options were removed upstream and emitting them is now a syntax error.

Output
------
    02_generate/vlt/fault_config.vlt

Example
-------
    `verilator_config

    insert_dpihook -callback "fault_64" -var "tb_counter.uut.cut.count_reg"
    insert_dpihook -callback "fault_1"  -var "tb_counter.uut.cut.en"
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import SVType, VerminatorConfig
from verminator.runners.campaign import Campaign
from verminator.setup.output_layout import RunLayout


# ---------------------------------------------------------------------------
# Callback name
# ---------------------------------------------------------------------------
def get_callback_name(width: int, sv_type: SVType = SVType.LOGIC) -> str:
    """Return the DPI callback name for a signal of this width and type.

    The name encodes exactly what determines the callback signature the
    extension generates: the width and the type class - 4-state vectors
    (``fault_8``), 2-state vectors (``fault_8_bit``) and the integer atoms, which
    are passed by value (``fault_int``). Signals that share a signature share one
    C function. Bit selection does not appear here: every hook receives the whole
    signal value, so it is decided per case regardless of which bits a fault targets.
    """
    if sv_type in (SVType.BYTE, SVType.SHORTINT, SVType.INT, SVType.LONGINT):
        return f"fault_{sv_type.value}"
    if sv_type == SVType.BIT:
        return f"fault_{width}_bit"
    return f"fault_{width}"


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------
def _signal_basename(path: str) -> str:
    """Extract the signal name without the instance hierarchy."""
    return path.split(".")[-1]


def validate_paths(paths: list[str]) -> list[str]:
    """
    Validate the unique signal paths. Returns a list of warnings.

    WARNING: same signal basename in different instances – the .vlt is still
    generated, but per-instance fault behaviour depends on the extension.
    """
    warnings_out: list[str] = []
    basename_to_paths: dict[str, list[str]] = {}
    for path in paths:
        base = _signal_basename(path)
        basename_to_paths.setdefault(base, [])
        if path not in basename_to_paths[base]:
            basename_to_paths[base].append(path)

    for base, plist in basename_to_paths.items():
        if len(plist) > 1:
            warnings_out.append(
                f"Signal '{base}' appears in multiple instances: {plist}. "
                f"The .vlt will be generated for each instance path."
            )
    return warnings_out


# ---------------------------------------------------------------------------
# DPI hook entry
# ---------------------------------------------------------------------------
@dataclass
class DpiHookEntry:
    """One ``insert_dpihook`` line in the generated .vlt file."""
    callback: str
    var: str

    def render(self) -> str:
        return (
            f'insert_dpihook -callback "{self.callback}" -var "{self.var}"'
        )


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


def _build_hook_entries(campaign: Campaign) -> list[DpiHookEntry]:
    """
    Build one DpiHookEntry per UNIQUE signal path in the campaign.

    The callback is named by width and type class (see get_callback_name). The
    fault type / case selection is done at runtime via DPIHOOK_CASE_ID.
    """
    entries: list[DpiHookEntry] = []
    for path in campaign.unique_paths():
        effect = campaign.effect_for_path(path)
        entries.append(DpiHookEntry(
            callback=get_callback_name(effect.width, effect.sv_type),
            var=path,
        ))
    return entries


def _render_vlt(entries: list[DpiHookEntry]) -> str:
    lines = ["`verilator_config", ""]
    for entry in entries:
        lines.append(entry.render())
    lines.append("")
    return "\n".join(lines)


def generate_vlt(
    cfg: VerminatorConfig,
    layout: RunLayout,
    campaign: Campaign,
    *,
    mock: bool = False,
) -> VltGenResult:
    """
    Generate ``fault_config.vlt`` from the campaign's unique signal paths.

    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration (kept for symmetry/future use).
    layout:
        RunLayout instance – output goes to ``layout.generate_vlt``.
    campaign:
        The fully built fault campaign – provides unique paths and widths.
    mock:
        Skip file I/O, return a synthetic result for testing.
    """
    if campaign.total_effects == 0:
        return VltGenResult(
            success=False,
            errors=["Campaign has no effects - cannot generate .vlt"],
        )

    paths = campaign.unique_paths()
    warns = validate_paths(paths)
    for w in warns:
        print(f"[verminator] WARNING: {w}", file=sys.stderr)

    entries = _build_hook_entries(campaign)

    if mock:
        print("[verminator] Mock mode - skipping .vlt file write.")
        return VltGenResult(success=True, entries=entries, warnings=warns)

    layout.create_phase("generate")
    vlt_file = layout.generate_vlt / "fault_config.vlt"
    vlt_file.write_text(_render_vlt(entries))

    print(f"[verminator] Generated .vlt : {vlt_file}")
    print(f"[verminator] DPI hooks      : {len(entries)} signal(s)")
    if warns:
        print(f"[verminator] Warnings       : {len(warns)} (see above)", file=sys.stderr)

    return VltGenResult(
        success=True,
        vlt_file=vlt_file,
        entries=entries,
        warnings=warns,
    )