"""
verminator.runner.campaign
~~~~~~~~~~~~~~~~~~~~~~~~~~
Builds the fault injection matrix from the config and plans all runs.
 
A single ``FaultRun`` represents one unique combination of:
    - FaultTarget  (signal path, sv_type, width, ...)
    - FaultType    (bit_flip, stuck_at_0, ...)
    - TimeWindow   (begin/end cycle range, or None = entire simulation)
    - run_idx    (for multiple runs per combination, e.g. different seeds)
 
Directory layout (inside 04_simulation/)
-----------------------------------------
    04_simulation/
        run_0000/   ← created by the C++ binary at runtime
        run_0001/
        ...
        campaign.json   ← full fault matrix metadata (written by Verminator)
 
Notes
-----
- depth = 'custom' is the only supported mode right now.
  Preset modes (minimal / medium / extensive) are not yet implemented
  and will raise NotImplementedError.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterator

from verminator.config.models import (
    FaultDepth,
    FaultTarget,
    FaultType,
    VerminatorConfig,
)
from verminator.setup.output_layout import RunLayout

# ---------------------------------------------------------------------------
# FaultRun - one entry in the fault matrix
# ---------------------------------------------------------------------------
@dataclass
class FaultRun:
    """
    Represents a single, fully-specified fault injection run.
 
    Attributes
    ----------
    run_idx:
        Zero-based global index across the entire campaign.
    target:
        The FaultTarget this run injects into.
    fault_type:
        The specific fault type for this run.
    time_window_begin:
        Start cycle for injection. None means the entire simulation.
    time_window_end:
        End cycle for injection. None means the entire simulation.
    seed:
        RNG seed for this specific run (base seed + run_idx).
    """

    run_idx: int
    target: FaultTarget
    fault_type: FaultType
    time_window_begin: int | None
    time_window_end: int | None
    seed: int

    @property
    def run_id(self) -> str:
        """
        Short directory-safe identifier, e.g. ``run_0042``.
        The full metadata is in ``campaign.json``.
        """
        return f"run_{self.run_idx:04d}"

    @property
    def has_time_window(self) -> bool:
        return self.time_window_begin is not None
    
    def to_dict(self) -> dict:
        """Serialise to a JSON-safe dictionary for campaign.json"""
        return {
            "run_id": self.run_id,
            "run_idx": self.run_idx,
            "seed": self.seed,
            "target": {
                "name": self.target.label,
                "path": self.target.path,
                "sv_type": self.target.sv_type.value,
                "width": self.target.width,
                "specific_signal": self.target.specific_signal,
            },
            "fault_type": self.fault_type.value,
            "time_window": (
                {"begin": self.time_window_begin, "end": self.time_window_end}
                if self.has_time_window
                else None
            ),
        }
    
# ---------------------------------------------------------------------------
# Campaign - the full matrix
# ---------------------------------------------------------------------------
@dataclass
class Campaign:
    """
    The complete fault injection campaign derived from the config.
 
    Attributes
    ----------
    runs:
        Ordered list of all FaultRuns – one per unique combination.
    base_seed:
        The seed from the config, used as the base for per-run seeds.
    """

    runs: list[FaultRun] = field(default_factory=list)
    base_seed: int = 42

    @property
    def total_runs(self) -> int:
        return len(self.runs)
    
    def __iter__(self) -> Iterator[FaultRun]:
        return iter(self.runs)
    
    def __len__(self) -> int:
        return self.total_runs
    
    def summary(self) -> str:
        """One-line human readable summary."""
        if not self.runs:
            return "Campaign (0 runs)"
        
        targets = {r.target.label for r in self.runs}
        fault_types = {r.fault_type.value for r in self.runs}

        return(
            f"Campaign("
            f"{self.total_runs} runs, "
            f"{len(targets)} target(s), "
            f"fault_types={sorted(fault_types)}"
        )
    
    def to_dict(self) -> dict:
        """Serialise the full campaign for campaign.json"""
        return {
            "total_runs": self.total_runs,
            "base_seed": self.base_seed,
            "runs": [r.to_dict() for r in self.runs],
        }
    
    def save(self, layout: RunLayout) -> Path:
        """
        Write ``campaign.json`` ``into 04_simulation/``.
        
        Returns the path to the written file.
        """
        layout.create_phase("simulation")
        out = layout.simulation / "campaign.json"
        out.write_text(json.dumps(self.to_dict(), indent=2))
        return out
    
# ---------------------------------------------------------------------------
# Campaign - builder
# ---------------------------------------------------------------------------
def build_campaign(cfg: VerminatorConfig) -> Campaign:
    """
    Derive the full fault matrix from the validated config.
 
    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration.
 
    Returns
    -------
    Campaign
        All planned FaultRuns in deterministic order:
        target → fault_type → time_window → (single run per combination).
 
    Raises
    ------
    NotImplementedError
        If ``depth`` is not ``'custom'``.
    ValueError
        If ``depth='custom'`` but no targets are defined.
    """

    fi = cfg.simulation.fault_injection

    if fi.depth != FaultDepth.CUSTOM:
        raise NotImplementedError(
            f"depth='{fi.depth.value}' is not yet implemented."
            "Only depth='custom' is supportet in this version."
        )
    
    if not fi.targets:
        raise ValueError(
            "depth='custom' requires at least one target -"
            "add [[simulation.fault_injection.targets]] to your config."
        )
    
    base_seed = cfg.simulation.seed
    runs: list[FaultRun] = []

    for target in fi.targets:
        for fault_type in target.fault_types:
            if target.time_windows:
                # One run per time window
                for window in target.time_windows:
                    idx = len(runs)
                    runs.append(FaultRun(
                        run_idx=idx,
                        target=target,
                        fault_type=fault_type,
                        time_window_begin=window.begin,
                        time_window_end=window.end,
                        seed=base_seed + idx,
                    ))
            else:
                # No time windows -> one run covering the entire simulation
                idx = len(runs)
                runs.append(FaultRun(
                    run_idx=idx,
                    target=target,
                    fault_type=fault_type,
                    time_window_begin=None,
                    time_window_end=None,
                    seed=base_seed + idx,
                ))

    return Campaign(runs=runs, base_seed=base_seed)

# ---------------------------------------------------------------------------
# Pretty printer
# ---------------------------------------------------------------------------
def print_campaign(campaign: Campaign) -> None:
    """Print a human-readable overview of all planned runs."""
    print(f"\n  {campaign.summary()}")
    print("  " + "─" * 50)

    current_target = None
    for run in campaign:
        # Print target header when it changes
        if run.target.label != current_target:
            current_target = run.target.label
            print(f"\n  Target : {run.target.label}")
            print(f"           {run.target.path}  [{run.target.sv_type.value}{run.target.width}]")

        window = (
            f"[{run.time_window_begin}-{run.time_window_end}]"
            if run.has_time_window
            else "[entire simulation]"
        )
        print(
            f"    {run.run_id}  "
            f"fault={run.fault_type.value:<12}  "
            f"window={window:<28}  "
            f"seed={run.seed}"
        )
    print()