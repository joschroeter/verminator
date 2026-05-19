"""
verminator.runner.pool
~~~~~~~~~~~~~~~~~~~~~~
Executes the FI simulation campaign in parallel using ProcessPoolExecutor.
 
Each FaultRun is executed by launching the hooked V<top> binary with
environment variables that identify the specific run. Progress is reported
as runs complete.
 
Parallelism
-----------
- Default: os.cpu_count() workers
- Override: ``--jobs N`` CLI flag or ``max_workers`` parameter
 
Error handling
--------------
- A failing run does NOT abort the campaign
- All errors are collected and returned in the CampaignResult
- A summary is printed at the end
 
Environment variables passed to each run
-----------------------------------------
    VERMINATOR_RUN_ID       e.g. "run_0042"
    VERMINATOR_RUN_INDEX    e.g. "42"
    VERMINATOR_SEED         e.g. "84"
    VERMINATOR_TARGET_PATH  e.g. "tb_counter.uut1.cut.count_reg"
    VERMINATOR_FAULT_TYPE   e.g. "bit_flip"
    VERMINATOR_TIME_BEGIN   e.g. "51"   (empty string if no window)
    VERMINATOR_TIME_END     e.g. "130"  (empty string if no window)
"""

from __future__ import annotations

import os
import subprocess
import sys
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
    """Outcome of a single FI simulation run."""
    run_id: str
    success: bool
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    run_dir: Path | None = None
    error: str | None = None

    def __str__(self) -> str:
        status = "PASS" if self.success else "FAIL"
        return f"RunResult({self.run_id}, {status}, rc={self.returncode})"

# ---------------------------------------------------------------------------
# Campaign result
# ---------------------------------------------------------------------------
@dataclass
class CampaignResult:
    """Aggregated outcome of the full FI campaign."""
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
# Single-run executor (runs in subprocess worker)
# ---------------------------------------------------------------------------
def _run_env(run: FaultRun) -> dict[str, str]:
    """Build the environment variables for one FaultRun."""
    env = os.environ.copy()
    env["VERMINATOR_RUN_ID"]        = run.run_id
    env["VERMINATOR_RUN_INDEX"]     = str(run.run_idx)
    env["VERMINATOR_SEED"]          = str(run.seed)
    env["VERMINATOR_TARGET_PATH"]   = run.target.path
    env["VERMINATOR_FAULT_TYPE"]    = run.fault_type.value
    env["VERMINATOR_TIME_BEGIN"]    = str(run.time_window_begin) if run.has_time_window else ""
    env["VERMINATOR_TIME_END"]      = str(run.time_window_end)   if run.has_time_window else ""
    return env

def _execute_run(
        run: FaultRun,
        binary: Path,
        run_dir: Path,
        timeout: int,
) -> RunResult:
    """
    Execute one FI run by launching the hooked binary.
 
    This function runs in a worker process (spawned by ProcessPoolExecutor)
    so it must be importable at the top level (no lambdas or closures).
 
    Parameters
    ----------
    run:
        The FaultRun to execute.
    binary:
        Path to the V<top> hooked binary.
    run_dir:
        Output directory for this run (created before launching).
    timeout:
        Wall-clock timeout in seconds.
    """
    run_dir.mkdir(parents=True, exist_ok=True)

    try:
        proc = subprocess.run(
            [str(binary)],
            env=_run_env(run),
            cwd=run_dir,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        success = proc.returncode == 0
        return RunResult(
            run_id=run.run_id,
            success=success,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            run_dir=run_dir,
            error=f"rc={proc.returncode}" if not success else None,
        )
    except FileNotFoundError:
        return RunResult(
            run_id=run.run_id,
            success=False,
            error=f"Binary not found: {binary}",
        )
    except subprocess.TimeoutExpired:
        return RunResult(
            run_id=run.run_id,
            success=False,
            error=f"Timed out after {timeout}s",
        )
    except Exception as exc:
        return RunResult(
            run_id=run.run_id,
            success=False,
            error=str(exc),
        )
    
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
    Execute the full FI campaign in parallel.
 
    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration.
    layout:
        RunLayout – run output dirs are created under ``layout.simulation``.
    campaign:
        The fully built fault campaign.
    hooked_result:
        Result from ``build_hooked()`` – provides the binary path.
    max_workers:
        Number of parallel workers. Defaults to ``os.cpu_count()``.
    mock:
        Skip all subprocess calls, return synthetic pass results.
 
    Returns
    -------
    CampaignResult
        Aggregated results – never raises even if individual runs fail.
    """
    if not hooked_result.success or hooked_result.binary is None:
        return CampaignResult(run_results=[
            RunResult(
                run_id="all",
                success=False,
                error="Hooked build failed - cannot run campaign.",
            )
        ])
    
    workers = max_workers or os.cpu_count() or 1
    timeout = _estimate_timeout(cfg)
    binary  = hooked_result.binary.resolve()

    layout.create_phase("simulation")

    print(f"[verminator] Starting campaign  : {campaign.total_runs} run(s)")
    print(f"[verminator] Parallel workers   : {workers}")
    print(f"[verminator] Binary             : {binary}")
    print(f"[verminator] Run timeout        : {timeout}s")
    print()

    # --- Mock mode ---
    if mock:
        print("[verminator] Mock mode - skipping binary execution.")
        results = [
            RunResult(
                run_id=run.run_id,
                success=True,
                returncode=0,
                run_dir=layout.simulation_run_dir(run.run_id)
            )
            for run in campaign
        ]
        cr = CampaignResult(run_results=results)
        cr.print_summary()
        return cr
    
    # --- Real execution ---
    results: list[RunResult] = []
    completed = 0

    with ProcessPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(
                _execute_run,
                run,
                binary,
                layout.simulation_run_dir(run.run_id),
                timeout,
                ) : run
                for run in campaign
        }

        for future in as_completed(futures):
            run = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                result = RunResult(
                    run_id=run.run_id,
                    success=False,
                    error=f"Executor error: {exc}",
                )
            
            results.append(result)
            completed += 1
            status = "✓" if result.success else "✗"
            print(
                f"  [{completed:>{len(str(campaign.total_runs))}}/{campaign.total_runs}]"
                f"  {status}  {result.run_id}"
                f"  {result.error or ''}",
                flush=True,
            )

    # Sort by run_idx for deterministic ouput
    results.sort(key=lambda r: r.run_id)

    campaign_result = CampaignResult(run_results=results)
    campaign_result.print_summary()
    return campaign_result

# ---------------------------------------------------------------------------
# Timeout helper (reused from golden)
# ---------------------------------------------------------------------------
def _estimate_timeout(cfg: VerminatorConfig) -> int:
    """Wall-clock timeout per run. Minimum 30s, assumes ~1M cycles/s."""
    return max(cfg.simulation.timeout_cycles // 1_000_000, 30)
