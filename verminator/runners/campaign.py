"""
verminator.runners.campaign
~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Builds the fault injection matrix from the config and plans all runs.

Two core concepts
-----------------
FaultEffect
    A unique (signal path, fault_type, time_windows) combination.
    Each effect becomes exactly ONE switch-case in faultModel.cpp and is
    assigned a globally unique ``case_id``.

FaultRun
    One simulation run. Contains one or more Hooks. A single-signal run has
    exactly one hook; a combination run has several. Each Hook points to an
    effect's ``case_id`` at a given signal path.

So:
    - Single-signal targets → each (target x fault_type x time_window) becomes
                              its own run with exactly ONE hook.
    - Combinations          → each combination becomes ONE run containing
                              SEVERAL hooks. All signals of the combination are
                              injected SIMULTANEOUSLY in that single run, each
                              with its own fault_type (via its own case_id).

Directory layout (inside 04_simulation/)
-----------------------------------------
    04_simulation/
        golden/         ← golden run (waveform + perf.json)
        run_0000/       ← created by the C++ binary at runtime
        run_0001/
        ...
        campaign.json   ← full fault matrix metadata

Notes
-----
- depth = 'custom' is the only supported mode right now.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from verminator.config.models import (
    FaultDepth,
    FaultTarget,
    FaultType,
    SVType,
    TimeWindow,
    VerminatorConfig,
    _validate_bitsel_bounds,
)
from verminator.setup.output_layout import RunLayout


# ---------------------------------------------------------------------------
# FaultEffect – one unique switch-case in faultModel.cpp
# ---------------------------------------------------------------------------
@dataclass
class FaultEffect:
    """
    A unique (path, fault_type, time_windows) effect.

    Each effect is one switch-case in faultModel.cpp, addressed by case_id.
    """
    case_id: int
    path: str
    fault_type: FaultType
    width: int
    sv_type: SVType
    time_windows: list[TimeWindow] = field(default_factory=list)
    label: str = ""
    # Bit selection (None/None = inject the whole signal).
    bit: int | None = None
    bit_range: tuple[int, int] | None = None

    @property
    def bit_shape(self) -> str:
        """'whole', 'pos' or 'range' – determines the DPI callback signature."""
        if self.bit is not None:
            return "pos"
        if self.bit_range is not None:
            return "range"
        return "whole"

    def to_dict(self) -> dict:
        return {
            "case_id": self.case_id,
            "path": self.path,
            "fault_type": self.fault_type.value,
            "width": self.width,
            "sv_type": self.sv_type.value,
            "bit": self.bit,
            "bit_range": list(self.bit_range) if self.bit_range else None,
            "time_windows": [
                {"begin": w.begin, "end": w.end} for w in self.time_windows
            ],
        }


# ---------------------------------------------------------------------------
# Hook – one (path, case_id) pair inside a run
# ---------------------------------------------------------------------------
@dataclass
class Hook:
    """One DPI hook: a signal path bound to an effect's case_id."""
    path: str
    case_id: int

    @property
    def path_parts(self) -> list[str]:
        """Hierarchy parts without the top module (e.g. ['uut','cut','count_reg'])."""
        return self.path.split(".")[1:]

    def to_dict(self) -> dict:
        return {"path": self.path, "case_id": self.case_id}


# ---------------------------------------------------------------------------
# FaultRun – one simulation run, one or more hooks
# ---------------------------------------------------------------------------
@dataclass
class FaultRun:
    """A single simulation run with one or more simultaneous hooks."""
    run_idx: int
    hooks: list[Hook]
    label: str
    seed: int
    is_combination: bool = False

    @property
    def run_id(self) -> str:
        """Directory-safe identifier, e.g. ``run_0042``."""
        return f"run_{self.run_idx:04d}"

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "run_idx": self.run_idx,
            "seed": self.seed,
            "label": self.label,
            "is_combination": self.is_combination,
            "hooks": [h.to_dict() for h in self.hooks],
        }


# ---------------------------------------------------------------------------
# Campaign – the full matrix
# ---------------------------------------------------------------------------
@dataclass
class Campaign:
    """The complete fault injection campaign derived from the config."""
    runs: list[FaultRun] = field(default_factory=list)
    effects: list[FaultEffect] = field(default_factory=list)
    base_seed: int = 42

    @property
    def total_runs(self) -> int:
        return len(self.runs)

    @property
    def total_effects(self) -> int:
        return len(self.effects)

    def __iter__(self) -> Iterator[FaultRun]:
        return iter(self.runs)

    def __len__(self) -> int:
        return self.total_runs

    def unique_paths(self) -> list[str]:
        """All distinct signal paths that need a DPI hook line in the .vlt."""
        seen: dict[str, None] = {}
        for e in self.effects:
            seen.setdefault(e.path, None)
        return list(seen.keys())

    def width_for_path(self, path: str) -> int:
        """Return the bit width for a given signal path (from its effects)."""
        for e in self.effects:
            if e.path == path:
                return e.width
        return 1

    def effect_for_path(self, path: str) -> FaultEffect | None:
        """Return the first effect targeting a given signal path."""
        for e in self.effects:
            if e.path == path:
                return e
        return None

    def summary(self) -> str:
        if not self.runs:
            return "Campaign (0 runs)"
        paths = {e.path for e in self.effects}
        fault_types = {e.fault_type.value for e in self.effects}
        n_combo = sum(1 for r in self.runs if r.is_combination)
        return (
            f"Campaign("
            f"{self.total_runs} runs, "
            f"{n_combo} combination(s), "
            f"{len(paths)} signal(s), "
            f"{self.total_effects} effect(s), "
            f"fault_types={sorted(fault_types)})"
        )

    def to_dict(self) -> dict:
        return {
            "total_runs": self.total_runs,
            "total_effects": self.total_effects,
            "base_seed": self.base_seed,
            "effects": [e.to_dict() for e in self.effects],
            "runs": [r.to_dict() for r in self.runs],
        }

    def save(self, layout: RunLayout) -> Path:
        layout.create_phase("simulation")
        out = layout.simulation / "campaign.json"
        out.write_text(json.dumps(self.to_dict(), indent=2))
        return out


# ---------------------------------------------------------------------------
# Campaign builder
# ---------------------------------------------------------------------------
def _window_key(windows: list[TimeWindow]) -> tuple:
    return tuple((w.begin, w.end) for w in windows)


def build_campaign(cfg: VerminatorConfig) -> Campaign:
    """
    Derive the full fault matrix from the validated config.

    Order:
        1. Single-signal targets → one run per (fault_type x time_window),
           each with a single hook.
        2. Combinations → one run each, with one hook per signal.

    Effects are deduplicated: the same (path, fault_type, time_windows)
    always maps to the same case_id, whether it comes from a target or a
    combination signal.

    Raises
    ------
    NotImplementedError
        If ``depth`` is not ``'custom'``.
    ValueError
        If no targets/combinations are defined, or a combination signal
        cannot resolve its width/sv_type.
    """
    fi = cfg.simulation.fault_injection

    if fi.depth not in (FaultDepth.CUSTOM, FaultDepth.RANDOM):
        raise NotImplementedError(
            f"depth='{fi.depth.value}' is not yet implemented. "
            "Only depth='custom' and depth='random' are supported in this version."
        )

    if not fi.targets and not fi.combinations:
        raise ValueError(
            f"depth='{fi.depth.value}' requires at least one target or "
            "combination (random/fill generation must have produced none — "
            "check your --random-*/--fill-* count and the available signals)."
        )

    base_seed = cfg.simulation.seed

    # FaultType.RANDOM is resolved to a concrete type here so it never reaches
    # code generation as a silent no-op. Resolution is seeded for
    # reproducibility (independent of per-run seeds).
    _CONCRETE_FAULTS = [FaultType.BIT_FLIP, FaultType.STUCK_AT_0, FaultType.STUCK_AT_1]
    _ft_rng = random.Random(base_seed)

    def resolve_fault_type(ft: FaultType) -> FaultType:
        return _ft_rng.choice(_CONCRETE_FAULTS) if ft == FaultType.RANDOM else ft

    effects: list[FaultEffect] = []
    effect_index: dict[tuple, FaultEffect] = {}
    # Remember the (bit, bit_range) selection chosen for each path so conflicting
    # selections for the same signal are rejected.
    path_bitsel: dict[str, tuple[int | None, tuple[int, int] | None]] = {}

    def get_or_create_effect(
        path: str,
        fault_type: FaultType,
        width: int,
        sv_type: SVType,
        windows: list[TimeWindow],
        label: str,
        bit: int | None = None,
        bit_range: tuple[int, int] | None = None,
    ) -> FaultEffect:
        # A signal path must use ONE consistent bit selection everywhere (it maps
        # to a single DPI hook). Reject conflicting selections across targets /
        # combination signals for the same path.
        prev = path_bitsel.get(path)
        if prev is not None and prev != (bit, bit_range):
            raise ValueError(
                f"signal '{path}' is injected with conflicting bit selections "
                f"{prev} and {(bit, bit_range)}; a signal can only have one "
                f"bit / bit_range selection across all targets and combinations."
            )
        path_bitsel[path] = (bit, bit_range)

        key = (path, fault_type, _window_key(windows))
        if key in effect_index:
            return effect_index[key]
        eff = FaultEffect(
            case_id=len(effects),
            path=path,
            fault_type=fault_type,
            width=width,
            sv_type=sv_type,
            time_windows=list(windows),
            label=label,
            bit=bit,
            bit_range=bit_range,
        )
        effects.append(eff)
        effect_index[key] = eff
        return eff

    runs: list[FaultRun] = []
    target_by_path: dict[str, FaultTarget] = {t.path: t for t in fi.targets}

    # --- Single-signal targets ---
    for target in fi.targets:
        for fault_type in target.fault_types:
            fault_type = resolve_fault_type(fault_type)
            windows_list = target.time_windows if target.time_windows else [None]
            for window in windows_list:
                wlist = [window] if window is not None else []
                eff = get_or_create_effect(
                    target.path, fault_type, target.width,
                    target.sv_type, wlist, target.label,
                    bit=target.bit, bit_range=target.bit_range,
                )
                idx = len(runs)
                runs.append(FaultRun(
                    run_idx=idx,
                    hooks=[Hook(path=target.path, case_id=eff.case_id)],
                    label=f"{target.label} - {fault_type.value}",
                    seed=base_seed + idx,
                    is_combination=False,
                ))

    # --- Combinations ---
    for combo in fi.combinations:
        hooks: list[Hook] = []
        sig_labels: list[str] = []
        for sig in combo.signals:
            width = sig.width
            sv_type = sig.sv_type
            if width is None or sv_type is None:
                t = target_by_path.get(sig.path)
                if t is None:
                    raise ValueError(
                        f"Combination signal '{sig.path}' has no width/sv_type "
                        f"and no matching target to inherit from. "
                        f"Add width+sv_type to the combination signal, or "
                        f"define a matching [[targets]] entry."
                    )
                if width is None:
                    width = t.width
                if sv_type is None:
                    sv_type = t.sv_type

            # Time windows: a signal's own windows win; otherwise fall back
            # to the combination-level windows; otherwise whole simulation.
            windows = sig.time_windows or combo.time_windows

            # Bit selection may reference an inherited width, so bound-check now.
            _validate_bitsel_bounds(sig.bit, sig.bit_range, width, sig.path)

            sig_fault_type = resolve_fault_type(sig.fault_type)
            eff = get_or_create_effect(
                sig.path, sig_fault_type, width, sv_type,
                windows,
                f"{sig.path.split('.')[-1]} - {sig_fault_type.value}",
                bit=sig.bit, bit_range=sig.bit_range,
            )
            hooks.append(Hook(path=sig.path, case_id=eff.case_id))
            sig_labels.append(f"{sig.path.split('.')[-1]}={sig_fault_type.value}")

        idx = len(runs)
        runs.append(FaultRun(
            run_idx=idx,
            hooks=hooks,
            label=f"{combo.label} [{', '.join(sig_labels)}]",
            seed=base_seed + idx,
            is_combination=True,
        ))

    return Campaign(runs=runs, effects=effects, base_seed=base_seed)


# ---------------------------------------------------------------------------
# Pretty printer
# ---------------------------------------------------------------------------
def print_campaign(campaign: Campaign) -> None:
    """Print a human-readable overview of all planned runs."""
    print(f"\n  {campaign.summary()}")
    print("  " + "-" * 50)

    if campaign.effects:
        print("\n  Effects (faultModel.cpp cases):")
        for e in campaign.effects:
            windows = (
                ", ".join(f"[{w.begin}-{w.end}]" for w in e.time_windows)
                if e.time_windows else "[entire simulation]"
            )
            print(
                f"    case {e.case_id:<3} "
                f"{e.path}  [{e.sv_type.value}{e.width}]  "
                f"{e.fault_type.value:<12}  {windows}"
            )

    print("\n  Runs:")
    for run in campaign:
        kind = "combo " if run.is_combination else "single"
        print(f"    {run.run_id}  ({kind})  {run.label}")
        for h in run.hooks:
            print(f"        hook -> case {h.case_id:<3} {h.path}")
    print()