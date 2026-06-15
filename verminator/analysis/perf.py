"""
verminator.analysis.perf
~~~~~~~~~~~~~~~~~~~~~~~~
Reads perf.json files written by the simulation binary and produces:

  04_simulation/perf_summary.csv

Format:
    Header rows:
        Golden Run | CompileTime | Simulation Time | Cycles per Second
        Average FI | CompileTime | Simulation Time | Cycles per Second
    Separator row:
        ---
    Per-run rows:
        Config | Run ID | CompileTime | Simulation Time | Cycles per Second

Usage in cli.py:
    from verminator.analysis.perf import build_perf_summary

    build_perf_summary(
        layout=layout,
        config_name=str(config),
        compile_time_s=compile_time_s,
        timeout_cycles=cfg.simulation.timeout_cycles,
    )
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from verminator.setup.output_layout import RunLayout

def _read_perf_json(path: Path) -> dict | None:
    """Read a perf.json file and return its contents, or None on error."""
    try:
        with path.open() as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _cycles_per_second(sim_time_s: float, sim_cycles: int) -> float:
    if sim_time_s <= 0:
        return 0.0
    return sim_cycles / sim_time_s


def build_perf_summary(
    layout: "RunLayout",
    config_name: str,
    compile_time_s: float,
    timeout_cycles: int,
) -> Path | None:
    """
    Read all perf.json files and write perf_summary.csv.

    Parameters
    ----------
    layout:
        RunLayout – reads from golden/ and 04_simulation/run_NNNN/
    config_name:
        Name of the config file (shown in CSV).
    compile_time_s:
        Wall-clock seconds for the hooked Verilator build.
    timeout_cycles:
        Max simulation cycles from config (used as cycles upper bound).

    Returns
    -------
    Path to the written CSV, or None if no perf data was found.
    """
    # ── Read golden perf.json ─────────────────────────────────────────────
    golden_perf = _read_perf_json(layout.simulation_run_dir("golden") / "perf.json")

    # ── Read FI run perf.json files ───────────────────────────────────────
    fi_runs: list[dict] = []
    if layout.simulation.exists():
        for run_dir in sorted(layout.simulation.iterdir()):
            if not run_dir.is_dir() or not run_dir.name.startswith("run_"):
                continue
            perf = _read_perf_json(run_dir / "perf.json")
            if perf:
                fi_runs.append(perf)

    if golden_perf is None and not fi_runs:
        print("[verminator] WARNING: No perf.json files found – skipping summary.")
        return None

    # ── Compute averages ──────────────────────────────────────────────────
    def avg_fi(key: str) -> float:
        vals = [r[key] for r in fi_runs if key in r]
        return sum(vals) / len(vals) if vals else 0.0

    golden_time = golden_perf.get("sim_wall_time_s", 0.0) if golden_perf else 0.0
    golden_cycles = golden_perf.get("sim_cycles", timeout_cycles) if golden_perf else timeout_cycles
    avg_fi_time   = avg_fi("sim_wall_time_s")
    avg_fi_cycles = avg_fi("sim_cycles") or timeout_cycles

    # ── Write CSV ─────────────────────────────────────────────────────────
    layout.create_phase("simulation")
    summary_path = layout.simulation / "perf_summary.csv"

    with summary_path.open("w", newline="") as f:
        w = csv.writer(f)

        # Header rows
        w.writerow(["Run", "Compile Time (s)", "Sim Time (s)", "Cycles/s"])
        w.writerow([
            "Golden Run",
            round(compile_time_s, 3),
            round(golden_time, 4),
            round(_cycles_per_second(golden_time, golden_cycles), 1),
        ])
        if fi_runs:
            w.writerow([
                "Average FI",
                round(compile_time_s, 3),
                round(avg_fi_time, 4),
                round(_cycles_per_second(avg_fi_time, avg_fi_cycles), 1),
            ])

        # Separator
        w.writerow(["---", "---", "---", "---"])

        # Per-run detail header
        w.writerow(["Config", "Run ID", "Compile Time (s)", "Sim Time (s)", "Cycles/s"])

        # Golden detail row
        if golden_perf:
            w.writerow([
                config_name,
                "golden",
                round(compile_time_s, 3),
                round(golden_time, 4),
                round(_cycles_per_second(golden_time, golden_cycles), 1),
            ])

        # FI run rows
        for run in fi_runs:
            sim_t  = run.get("sim_wall_time_s", 0.0)
            cycles = run.get("sim_cycles", timeout_cycles)
            w.writerow([
                config_name,
                run.get("run_id", "?"),
                round(compile_time_s, 3),
                round(sim_t, 4),
                round(_cycles_per_second(sim_t, cycles), 1),
            ])

    print(f"[verminator] Performance summary : {summary_path}")
    return summary_path