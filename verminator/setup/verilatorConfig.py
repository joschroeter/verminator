"""
verminator.setup.verilatorConfig
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Generates the instrumentation .vlt file for the Verilator DPI extension.

Each UNIQUE signal path (across all targets and combinations) gets exactly
ONE ``insert_dpihook`` directive. The callback name encodes only the signal
width (e.g. ``fault_64``). The fault type and case selection happen at
runtime via ``DPIHOOK_CASE_ID`` set per hook in sim_main.cpp.

Because a signal can appear in several effects (different fault_types) and in
combinations, the .vlt is derived from the campaign's unique paths – not
directly from the config targets.

Output
------
    02_generate/vlt/fault_config.vlt

Example
-------
    `verilator_config

    insert_dpihook -callback "fault_64" -var "tb_counter.uut.cut.count_reg" -bit-range "63:0"
    insert_dpihook -callback "fault_1"  -var "tb_counter.uut.cut.reset"     -bit-pos 0
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import VerminatorConfig
from verminator.runners.campaign import Campaign
from verminator.setup.output_layout import RunLayout


# ---------------------------------------------------------------------------
# Callback name
# ---------------------------------------------------------------------------
_BIT_SHAPE_SUFFIX = {"whole": "", "pos": "_bitpos", "range": "_bitrange"}


def get_callback_name(width: int, bit_shape: str = "whole") -> str:
    """Return the DPI callback name for a signal.

    The bit-selection shape is part of the name because it changes the callback
    signature the Verilator DPI-hook extension generates (whole signal → no bit
    args; -bit-pos → one bitPos arg; -bit-range → bitStartPos+bitEndPos). Signals
    that share a width but differ in shape must therefore map to distinct C
    functions, otherwise they would call the same symbol with incompatible ABIs.
    """
    return f"fault_{width}{_BIT_SHAPE_SUFFIX[bit_shape]}"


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
    bit_pos: int | None = None
    bit_range: tuple[int, int] | None = None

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


def _build_hook_entries(campaign: Campaign) -> list[DpiHookEntry]:
    """
    Build one DpiHookEntry per UNIQUE signal path in the campaign.

    The callback is fault_<width>. The fault type / case selection is done
    at runtime via DPIHOOK_CASE_ID.
    """
    entries: list[DpiHookEntry] = []
    for path in campaign.unique_paths():
        width = campaign.width_for_path(path)
        eff = campaign.effect_for_path(path)
        shape = eff.bit_shape if eff is not None else "whole"
        callback = get_callback_name(width, shape)

        # Emit a bit selector ONLY when the config explicitly asked for one.
        # A whole-signal injection carries no -bit-pos/-bit-range, so the
        # extension generates the 3-argument callback (id, trigger, value) that
        # faultModel.cpp matches. Emitting a spurious -bit-range would inject
        # extra bitStartPos/bitEndPos arguments and shift the value argument.
        bit_pos: int | None = None
        bit_range: tuple[int, int] | None = None
        if shape == "pos":
            bit_pos = eff.bit
        elif shape == "range":
            bit_range = tuple(eff.bit_range)

        entries.append(DpiHookEntry(
            callback=callback,
            var=path,
            bit_pos=bit_pos,
            bit_range=bit_range,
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