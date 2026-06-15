"""
verminator.cli
~~~~~~~~~~~~~~
Command-line entrypoint.
 
Usage
-----
    verminator run verminator.toml
    verminator run verminator.toml --dry-run
    verminator run verminator.toml --output-dir /tmp/my_run
    verminator run verminator.toml --list-signals
    verminator run verminator.toml --debug
    verminator run verminator.toml --random-signals 5
    verminator run verminator.toml --jobs 4
    verminator validate verminator.toml
    verminator example <name>
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path
from typing import Optional

import time
import typer

from verminator.analysis.perf import build_perf_summary
from verminator.config.loader import load_config
from verminator.config.models import VerminatorConfig
from verminator.setup.output_layout import RunLayout
from verminator.runners.campaign import build_campaign
from verminator.runners.golden import verilate_golden, extract_injectable_signals, find_netlist_json
from verminator.runners.hooked import build_hooked
from verminator.runners.pool import run_campaign
from verminator.setup.faultModel import generate_fault_model
from verminator.setup.simWrapper import generate_sim_wrapper
from verminator.setup.verilatorConfig import generate_vlt

app = typer.Typer(
    name="verminator",
    help="Verminator - A tool to manage an automate Fault Injecion campaigns for Verilator RTL simulations.",
    no_args_is_help=True,
    rich_markup_mode=None,
)

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
@app.command()
def run(
    config: Path = typer.Argument(
        ...,
        help="Path to Verminator configuration file (TOML format)",
        exists=True,
        readable=True,
    ),
    output_dir: Optional[Path] = typer.Option(
        None,
        "--output-dir",
        help="Override output root directory (default: ./verminator)"
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Validate config and print planned steps without executing anything.",
    ),
    list_signals: bool = typer.Option(
        False,
        "--list-signals",
        help="Run golden simulation, print injectable signals and exit.",
    ),
    random_signals: Optional[int] = typer.Option(
        None,
        "--random-signals",
        help="Randomly select N injectable signals from the golden netlist as injection targets.",
    ),
    jobs: Optional[int] = typer.Option(
        None,
        "--jobs",
        "-j",
        min=1,
        help="Number of parallel FI runs (default: cpu_count).",
    ),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Enable verbose debug output.",
    )
) -> None:
    """Load config and execute the full fault injection campaign."""
    # --- Load & validate config ---
    cfg = load_config(config)

    # --output-dir overrides whatever is in the TOML
    if output_dir is not None:
        cfg.output.results_dir = output_dir

    layout = RunLayout(base_dir=Path(cfg.output.results_dir))
    
    if debug:
        typer.echo(f"[debug] Config         : {config}")
        typer.echo(f"[debug] Results dir    : {layout.base_dir}")
        typer.echo(f"[debug] Jobs           : {jobs or 'cpu_count()'}")
    
    # --dry-run: show plan and exit
    if dry_run:
        _print_run_plan(cfg)
        raise typer.Exit()
    
    # --- Build fault campaign ---
    try:
        campaign = build_campaign(cfg)
    except (NotImplementedError, ValueError) as exc:
        typer.echo(f"[verminator] ERROR: {exc}", err=True)
        raise typer.Exit(1)

    typer.echo(f"[verminator] Config        : {config}")
    typer.echo(f"[verminator] Top module    : {cfg.input.hw.top_module}")
    typer.echo(f"[verminator] Campaign      : {campaign.summary()}")
    typer.echo(f"[verminator] Results dir   : {layout.base_dir}")
    if random_signals:
        typer.echo(f"[verminator] Random signals: {random_signals}")
    typer.echo()

    # -----------------------------------------------------------------------
    # Step 0: Firmware build (optional)
    # -----------------------------------------------------------------------
    #fw_result = build_firmware(cfg)
    #if not fw_result.success:
    #    _abort("Firmware build failed", fw_result.errors)
    #if not fw_result.skipped:
    #    typer.echo("[verminator] Firmware build OK")

    # -----------------------------------------------------------------------
    # Step 1: Golden Run
    # -----------------------------------------------------------------------
    typer.echo("[1/4] Verilate Golden model ...")
    golden_result = verilate_golden(cfg, layout)
    if not golden_result.success:
        _abort("Golden verilation failed", golden_result.errors)

    # --list-signals: list injectable signals and exit after golden run
    if list_signals:
        _list_signals(cfg, layout, golden_result, debug=debug)
        raise typer.Exit()
    
    # -----------------------------------------------------------------------
    # Step 2: Generate
    # -----------------------------------------------------------------------
    typer.echo("\n[2/4] Generating instrumentation files ...")
    vlt_result = generate_vlt(cfg, layout, campaign)
    if not vlt_result.success:
        _abort("VLT generation failed", vlt_result.errors)
    fm_result = generate_fault_model(cfg, layout, vlt_result, campaign)
    if not fm_result.success:
        _abort("faultModel.cpp generation failed", fm_result.errors)
    wrapper_result = generate_sim_wrapper(cfg, layout, campaign)
    if not wrapper_result.success:
        _abort("sim_main.cpp generation failed", wrapper_result.errors)

    # -----------------------------------------------------------------------
    # Step 3: Hooked Build
    # -----------------------------------------------------------------------
    typer.echo("\n[3/4] Building instrumented binary ...")
    t_compile = time.time()
    hooked_result = build_hooked(cfg, layout, vlt_result, fm_result, wrapper_result)
    if not hooked_result.success:
        _abort("Hooked build failed", hooked_result.errors)
    compile_time_s = time.time() - t_compile
    
    # -----------------------------------------------------------------------
    # Step 4: Sim Campaign
    # -----------------------------------------------------------------------
    typer.echo("\n[4/4] Running simulation campaign ...")
    campaign_result = run_campaign(
        cfg, layout, campaign, hooked_result,
        max_workers=jobs,
    )

    # -----------------------------------------------------------------------
    # Exit code
    # -----------------------------------------------------------------------
    if not campaign_result.success:
        typer.echo(
            f"[verminator] {campaign_result.failed} run(s) failed.",
            err=True
        )
        raise typer.Exit(1)
    
    build_perf_summary(
        layout=layout,
        config_name=str(config),
        compile_time_s=compile_time_s,
        timeout_cycles=cfg.simulation.timeout_cycles,
    )

    typer.echo("[verminator] Done.")

@app.command()
def validate(
    config: Path = typer.Argument(
        ...,
        help="Path to verminator.toml",
        exists=True,
        readable=True,
    ),
) -> None:
    """Validate a config file and print a summary - does not run any simulations."""
    cfg = load_config(config)
    _print_run_plan(cfg)

@app.command()
def example(
    name: str = typer.Argument(
        ...,
        help="Name of the bundled example to run (e.g. 'counter', 'alu').",
    ),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Enable verbose debug output.",
    ),
) -> None:
    """Run a bundled example by name."""
    # Placehodler - will resolve examples shipped with the package
    typer.echo(f"[verminator] Running example: {name}")
    if debug:
        typer.echo(f"[debug] Would look for examples/<{name}>/verminator.toml")
    typer.echo("(not yet implemented)")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _abort(message: str, errors: list[str]) -> None:
    """Print errors and exit with code 1."""
    typer.echo(f"\n[verminator] Error: {message}", err=True)
    for e in errors:
        typer.echo(f"  • {e}", err=True)
    raise typer.Exit(1)

def _print_run_plan(cfg) -> None:
    """Print a human-readable summary of what would be executed based on the config."""
    fi = cfg.simulation.fault_injection
    hw = cfg.input.hw
    sw = cfg.input.sw

    typer.echo()
    typer.secho("  Verminator - Run Plan", bold=True)
    typer.echo("  " + "─" * 40)

    typer.secho("\n  HW Input", bold=True)
    typer.echo(f"    Top module      : {hw.top_module}")
    typer.echo(f"    Design files    : {[str(p) for p in hw.design_files]}")
    typer.echo(f"    Sim files       : {[str(p) for p in hw.sim_files]}")
    typer.echo(f"    Verilator flags : {hw.verilator_flags or '(none)'}")

    typer.secho("\n  SW Input", bold=True)
    typer.echo(f"    Build firmware  : {sw.build_firmware}")
    if sw.build_firmware:
        typer.echo(f"    FW src dir      : {sw.fw_src_dir}")
        typer.echo(f"    Crosscompile    : {sw.crosscompile}")
 
    typer.secho("\n  Simulation", bold=True)
    typer.echo(f"    Testbench mode  : {cfg.simulation.tb_mode.value}")
    typer.echo(f"    Timeout cycles  : {cfg.simulation.timeout_cycles:,}")
    typer.echo(f"    Seed            : {cfg.simulation.seed}")
 
    wf = cfg.simulation.waveform
    typer.secho("\n  Waveform", bold=True)
    typer.echo(f"    Enabled         : {wf.enabled}")
    if wf.enabled:
        typer.echo(f"    Format          : {wf.format.value}")
        typer.echo(f"    Output file     : {wf.output_file}")
 
    typer.secho("\n  Fault Injection", bold=True)
    typer.echo(f"    Depth           : {fi.depth.value}")
    typer.echo(f"    Targets         : {len(fi.targets)}")
 
    for i, t in enumerate(fi.targets, 1):
        typer.echo(f"\n    Target {i}: {t.label}")
        typer.echo(f"      Path          : {t.path}")
        typer.echo(f"      SV type       : {t.sv_type.value}[{t.width}]")
        typer.echo(f"      Fault types   : {[ft.value for ft in t.fault_types]}")
        typer.echo(f"      Injection rate: {t.injection_rate}")
        if t.time_windows:
            windows = ", ".join(f"[{w.begin}–{w.end}]" for w in t.time_windows)
            typer.echo(f"      Time windows  : {windows}")
        else:
            typer.echo(f"      Time windows  : (entire simulation)")
 
    if fi.combinations:
        typer.echo(f"\n    Combinations    : {len(fi.combinations)}")
        for i, c in enumerate(fi.combinations, 1):
            typer.echo(f"\n    Combination {i}: {c.label}")
            for sig in c.signals:
                wd = f"[{sig.sv_type.value}{sig.width}]" if sig.width else "(inherited)"
                windows = (
                    ", ".join(f"[{w.begin}-{w.end}]" for w in sig.time_windows)
                    if sig.time_windows else "(entire simulation)"
                )
                typer.echo(
                    f"      - {sig.path}  {wd}  "
                    f"{sig.fault_type.value}  windows={windows}"
                )

    typer.secho("\n  Output", bold=True)
    typer.echo(f"    Results dir     : {cfg.output.results_dir}")
    typer.echo(f"    Report format   : {cfg.output.report_format.value}")
    typer.echo(f"    Log level       : {cfg.output.log_level.value}")
    typer.echo()

    # Show campaign matrix if depth=custom
    if fi.depth.value == "custom" and (fi.targets or fi.combinations):
        try:
            from verminator.runners.campaign import build_campaign, print_campaign
            campaign = build_campaign(cfg)
            typer.secho("  Fault Campaign Matrix", bold=True)
            print_campaign(campaign)
        except Exception:
            pass

def _list_signals(cfg: VerminatorConfig, layout: RunLayout, golden_result, debug: bool) -> None:
    """Parse the netlist JSON and print all injectable signals grouped by instance."""
    netlist = golden_result.netlist_file
    if netlist is None:
        netlist = find_netlist_json(layout.golden_build)

    if netlist is None:
        typer.echo("[verminator] No netlist JSON found - run Verilation of the golden design first.")
        return
    
    signals = extract_injectable_signals(netlist)

    if not signals:
        typer.echo("[verminator] No injectable signals found in the netlist.")
        return
    
    # Group signals by parent instance path
    groups: dict[str, list] = defaultdict(list)
    for s in signals:
        parts = s.path.split(".")
        parent = ".".join(parts[:-1])
        name = parts[-1]
        groups[parent].append((name, s.dtype, s.width))

    typer.echo()
    typer.secho(f"  Injectable signals ({len(signals)} found in design):", bold=True)
    typer.echo("  " + "─" * 48)

    for parent, sigs in groups.items():
        typer.echo()
        typer.secho(f"  {parent}", bold=True)
        for i, (name, dtype, width) in enumerate(sigs):
            connector = "└──" if i == len(sigs) - 1 else "├──"
            typer.echo(f"  {connector} {name:<16} {dtype:<8} [{width:>2}]")
 
    typer.echo()

# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
def main() -> None:
    app()

if __name__ == "__main__":
    main()