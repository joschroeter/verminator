"""
verminator.runners.pool
~~~~~~~~~~~~~~~~~~~~~~~~
Executes the simulation campaign using ProcessPoolExecutor.

Execution model (Model B)
--------------------------
The hooked binary is launched once per run with ``--run N`` so each worker
process simulates exactly one FaultRun. The golden run is launched first
(``--golden-only``) as its own phase before the parallel FI runs.

    1. Binary --golden-only          (sequential, shown as [0/N])
    2. Binary --run 0 .. --run N-1   (parallel across workers)

Parallelism
-----------
- Default: os.cpu_count() workers
- Override: ``--jobs N`` CLI flag or ``max_workers`` parameter

A failing run does NOT abort the campaign; all errors are collected.
"""

from __future__ import annotations

import os
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import VerminatorConfig
from verminator.setup.output_layout import RunLayout
from verminator.runners.campaign import Campaign, FaultRun
from verminator.runners.hooked import HookedResult


# ---------------------------------------------------------------------------
# Per-run result
# ---------------------------------------------------------------------------
@dataclass
class RunResult:
    """Outcome of a single simulation run."""
    run_id: str
    success: bool
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    run_dir: Path | None = None
    wall_time_s: float = 0.0
    error: str | None = None

    def __str__(self) -> str:
        status = "PASS" if self.success else "FAIL"
        return f"RunResult({self.run_id}, {status}, rc={self.returncode})"


# ---------------------------------------------------------------------------
# Campaign result
# ---------------------------------------------------------------------------
@dataclass
class CampaignResult:
    """Aggregated outcome of the full campaign."""
    run_results: list[RunResult] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.run_results)

    @property
    def passed(self) -> int:
        return sum(1 for r in self.run_results if r.success)

    @property
    def failed(self) -> int:
        return self.total - self.passed

    @property
    def success(self) -> bool:
        return self.failed == 0

    def failed_runs(self) -> list[RunResult]:
        return [r for r in self.run_results if not r.success]

    def print_summary(self) -> None:
        print(f"\n[verminator] Campaign summary")
        print(f"  Total : {self.total}")
        print(f"  Passed: {self.passed}")
        print(f"  Failed: {self.failed}")
        if self.failed_runs():
            print("\n  Failed runs:")
            for r in self.failed_runs():
                print(f"    {r.run_id}  rc={r.returncode}  {r.error or ''}")
        print()


# ---------------------------------------------------------------------------
# Environment (informational – binary has everything compiled in)
# ---------------------------------------------------------------------------
def _run_env(run: FaultRun) -> dict[str, str]:
    """Build informational environment variables for one FaultRun."""
    env = os.environ.copy()
    env["VERMINATOR_RUN_ID"]      = run.run_id
    env["VERMINATOR_RUN_INDEX"]   = str(run.run_idx)
    env["VERMINATOR_SEED"]        = str(run.seed)
    env["VERMINATOR_NUM_HOOKS"]   = str(len(run.hooks))
    env["VERMINATOR_IS_COMBO"]    = "1" if run.is_combination else "0"
    env["VERMINATOR_HOOK_PATHS"]  = ";".join(h.path for h in run.hooks)
    env["VERMINATOR_CASE_IDS"]    = ";".join(str(h.case_id) for h in run.hooks)
    return env


# ---------------------------------------------------------------------------
# Single-run executor (runs in a worker process)
# ---------------------------------------------------------------------------
def _execute_run(
    run: FaultRun,
    binary: Path,
    run_dir: Path,
    timeout: int,
) -> RunResult:
    """Execute one FI run by launching ``binary --run <idx>``."""
    run_dir.mkdir(parents=True, exist_ok=True)
    t_start = time.time()
    try:
        proc = subprocess.run(
            [str(binary), "--run", str(run.run_idx)],
            env=_run_env(run),
            cwd=run_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        wall = time.time() - t_start
        success = proc.returncode == 0
        return RunResult(
            run_id=run.run_id,
            success=success,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            run_dir=run_dir,
            wall_time_s=wall,
            error=f"rc={proc.returncode}" if not success else None,
        )
    except FileNotFoundError:
        return RunResult(run_id=run.run_id, success=False,
                         error=f"Binary not found: {binary}")
    except subprocess.TimeoutExpired:
        return RunResult(run_id=run.run_id, success=False,
                         error=f"Timed out after {timeout}s")
    except Exception as exc:
        return RunResult(run_id=run.run_id, success=False, error=str(exc))


def _execute_golden(binary: Path, golden_dir: Path, timeout: int) -> RunResult:
    """Run the golden phase via ``binary --golden-only``."""
    golden_dir.mkdir(parents=True, exist_ok=True)
    t_start = time.time()
    try:
        proc = subprocess.run(
            [str(binary), "--golden-only"],
            cwd=golden_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        wall = time.time() - t_start
        success = proc.returncode == 0
        return RunResult(
            run_id="golden",
            success=success,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            run_dir=golden_dir,
            wall_time_s=wall,
            error=f"rc={proc.returncode}" if not success else None,
        )
    except FileNotFoundError:
        return RunResult(run_id="golden", success=False,
                         error=f"Binary not found: {binary}")
    except subprocess.TimeoutExpired:
        return RunResult(run_id="golden", success=False,
                         error=f"Timed out after {timeout}s")
    except Exception as exc:
        return RunResult(run_id="golden", success=False, error=str(exc))


# ---------------------------------------------------------------------------
# Pool executor
# ---------------------------------------------------------------------------
def run_campaign(
    cfg: VerminatorConfig,
    layout: RunLayout,
    campaign: Campaign,
    hooked_result: HookedResult,
    *,
    max_workers: int | None = None,
    mock: bool = False,
) -> CampaignResult:
    """
    Execute the golden run and then all FI runs in parallel.

    Returns
    -------
    CampaignResult
        Aggregated results – never raises even if individual runs fail.
    """
    if not hooked_result.success or hooked_result.binary is None:
        return CampaignResult(run_results=[
            RunResult(run_id="all", success=False,
                      error="Hooked build failed - cannot run campaign.")
        ])

    workers = max_workers or os.cpu_count() or 1
    timeout = _estimate_timeout(cfg)
    binary = hooked_result.binary.resolve()
    total = campaign.total_runs
    width = len(str(total))

    layout.create_phase("simulation")

    print(f"[verminator] Starting campaign  : 1 golden + {total} run(s)")
    print(f"[verminator] Parallel workers   : {workers}")
    print(f"[verminator] Binary             : {binary}")
    print(f"[verminator] Run timeout        : {timeout}s")
    print()

    # --- Mock mode ---
    if mock:
        print("[verminator] Mock mode - skipping binary execution.")
        results = [
            RunResult(run_id=run.run_id, success=True, returncode=0,
                      run_dir=layout.simulation_run_dir(run.run_id))
            for run in campaign
        ]
        cr = CampaignResult(run_results=results)
        cr.print_summary()
        return cr

    results: list[RunResult] = []

    # --- Phase 1: golden run (sequential, shown as [0/N]) ---
    golden_dir = layout.simulation_run_dir("golden")
    golden_res = _execute_golden(binary, golden_dir, timeout)
    status = "✓" if golden_res.success else "✗"
    print(f"  [{0:>{width}}/{total}]  {status}  golden  {golden_res.error or ''}",
          flush=True)
    # Golden failure is fatal-ish: report but still attempt FI runs.

    # --- Phase 2: FI runs (parallel) ---
    completed = 0
    with ProcessPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                _execute_run,
                run,
                binary,
                layout.simulation_run_dir(run.run_id),
                timeout,
            ): run
            for run in campaign
        }

        for future in as_completed(futures):
            run = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = RunResult(run_id=run.run_id, success=False,
                                   error=f"Executor error: {exc}")
            results.append(result)
            completed += 1
            status = "✓" if result.success else "✗"
            print(
                f"  [{completed:>{width}}/{total}]"
                f"  {status}  {result.run_id}"
                f"  {result.error or ''}",
                flush=True,
            )

    # Sort FI results numerically (run_id is "run_NNNN"; plain string sort
    # would misorder once indices exceed the zero-padding width).
    def _run_sort_key(r: RunResult) -> tuple:
        tail = r.run_id.split("_")[-1]
        return (0, int(tail)) if tail.isdigit() else (1, r.run_id)
    results.sort(key=_run_sort_key)
    all_results = [golden_res] + results

    campaign_result = CampaignResult(run_results=all_results)
    campaign_result.print_summary()
    return campaign_result


# ---------------------------------------------------------------------------
# Timeout helper
# ---------------------------------------------------------------------------
def _estimate_timeout(cfg: VerminatorConfig) -> int:
    """Wall-clock timeout per run. Minimum 30s, assumes ~1M cycles/s."""
    return max(cfg.simulation.timeout_cycles // 1_000_000, 30)