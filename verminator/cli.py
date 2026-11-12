"""
verminator.cli
~~~~~~~~~~~~~~
Command-line entrypoint.
 
Usage
-----
    verminator run verminatorConfig.toml
    verminator run verminatorConfig.toml --dry-run
    verminator run verminatorConfig.toml --output-dir /tmp/my_run
    verminator run verminatorConfig.toml --list-signals
    verminator run verminatorConfig.toml --debug
    verminator run verminatorConfig.toml --list-random-signals
    verminator run verminatorConfig.toml --random-signals 5
    verminator run verminatorConfig.toml --random-mix 6 --all-signals
    verminator run verminatorConfig.toml --fill-signals 50
    verminator run verminatorConfig.toml --jobs 4
    verminator validate verminatorConfig.toml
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
from verminator.runners.golden import (
    verilate_golden,
    extract_injectable_signals,
    find_netlist_json,
    path_resolver,
)
from verminator.runners.hooked import build_hooked
from verminator.runners.pool import run_campaign
from verminator.runners.randomSelect import (
    resolve_random_plan,
    compute_counts,
    generate_random,
    build_signal_pool,
)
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
    list_random_signals: bool = typer.Option(
        False,
        "--list-random-signals",
        help="Run golden simulation, print the signals available to --random-*/--fill-* and exit.",
    ),
    internal_only: Optional[bool] = typer.Option(
        None,
        "--internal-only/--all-signals",
        help="Override random.internal_only: only internal (NONE-direction) signals, or all signals incl. ports.",
    ),
    random_signals: Optional[int] = typer.Option(
        None,
        "--random-signals",
        help="Replace config with N random single-signal targets (depth custom/random).",
    ),
    random_combs: Optional[int] = typer.Option(
        None,
        "--random-combs",
        help="Replace config with N random combinations (depth custom/random).",
    ),
    random_mix: Optional[int] = typer.Option(
        None,
        "--random-mix",
        help="Replace config with N random items, half signals half combinations.",
    ),
    fill_signals: Optional[int] = typer.Option(
        None,
        "--fill-signals",
        help="Keep config targets and add random signals up to N total items (depth custom).",
    ),
    fill_combs: Optional[int] = typer.Option(
        None,
        "--fill-combs",
        help="Keep config items and add random combinations up to N total items (depth custom).",
    ),
    fill_mix: Optional[int] = typer.Option(
        None,
        "--fill-mix",
        help="Keep config items and add random signals+combinations up to N total (depth custom).",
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

    # --internal-only / --all-signals overrides random.internal_only
    if internal_only is not None:
        cfg.simulation.fault_injection.random.internal_only = internal_only

    layout = RunLayout(base_dir=Path(cfg.output.results_dir))
    
    if debug:
        typer.echo(f"[debug] Config         : {config}")
        typer.echo(f"[debug] Results dir    : {layout.base_dir}")
        typer.echo(f"[debug] Jobs           : {jobs or 'cpu_count()'}")
    
    # --- Resolve random/fill plan from flags + config ---
    fi = cfg.simulation.fault_injection
    try:
        plan = resolve_random_plan(
            depth=fi.depth.value,
            cfg_kind=fi.random.kind.value if fi.random.kind else None,
            cfg_count=fi.random.count,
            random_signals=random_signals,
            random_combs=random_combs,
            random_mix=random_mix,
            fill_signals=fill_signals,
            fill_combs=fill_combs,
            fill_mix=fill_mix,
        )
    except ValueError as exc:
        typer.echo(f"[verminator] ERROR: {exc}", err=True)
        raise typer.Exit(1)

    # --internal-only / --all-signals only affect random/fill generation or the
    # --list-random-signals pool. Warn if set without any such context so the
    # user isn't left wondering why the pool didn't change.
    if internal_only is not None and plan is None and not list_random_signals:
        flag = "--internal-only" if internal_only else "--all-signals"
        typer.echo(
            f"[verminator] WARNING: {flag} has no effect here - it only applies "
            f"to --random-*/--fill-* generation, depth='random', or "
            f"--list-random-signals.",
            err=True,
        )

    # --dry-run / --list-signals / --list-random-signals are incompatible with
    # random/fill generation: the concrete selection can't be known without
    # first verilating, and these flags are "inspect and exit" operations.
    is_list_op = list_signals or list_random_signals
    if plan is not None and (dry_run or is_list_op):
        which = (
            "--dry-run" if dry_run
            else "--list-signals" if list_signals
            else "--list-random-signals"
        )
        typer.echo(
            f"[verminator] ERROR: {which} cannot be combined with random/fill "
            f"generation. Inspect signals first (e.g. --list-random-signals), "
            f"then launch the random campaign separately.",
            err=True,
        )
        raise typer.Exit(1)

    # --dry-run: show plan and exit
    if dry_run:
        _print_run_plan(cfg)
        raise typer.Exit()

    # -----------------------------------------------------------------------
    # Step 1: Golden Run
    #   - List operations only need the netlist; they skip campaign building.
    #   - The manual run builds the campaign first (fast config errors).
    #   - The random/fill run verilates first, then injects generated targets.
    # -----------------------------------------------------------------------
    campaign = None
    if not is_list_op and plan is None:
        try:
            campaign = build_campaign(cfg)
        except (NotImplementedError, ValueError) as exc:
            typer.echo(f"[verminator] ERROR: {exc}", err=True)
            raise typer.Exit(1)
        typer.echo(f"[verminator] Config        : {config}")
        typer.echo(f"[verminator] Top module    : {cfg.input.hw.top_module}")
        typer.echo(f"[verminator] Campaign      : {campaign.summary()}")
        typer.echo(f"[verminator] Results dir   : {layout.base_dir}")
        typer.echo()
    elif not is_list_op:
        typer.echo(f"[verminator] Config        : {config}")
        typer.echo(f"[verminator] Top module    : {cfg.input.hw.top_module}")
        typer.echo(f"[verminator] Mode          : {plan.mode} ({plan.kind}, N={plan.count})")
        typer.echo(f"[verminator] Results dir   : {layout.base_dir}")
        typer.echo()

    typer.echo("[1/4] Verilate Golden model ...")
    golden_result = verilate_golden(cfg, layout)
    if not golden_result.success:
        _abort("Golden verilation failed", golden_result.errors)

    # --list-signals: list ALL injectable signals and exit
    if list_signals:
        _list_signals(cfg, layout, golden_result, debug=debug)
        raise typer.Exit()

    # --list-random-signals: list the FILTERED pool (what --random-* would use)
    if list_random_signals:
        _list_random_pool(cfg, layout, golden_result)
        raise typer.Exit()

    # --- Random/fill: extract signals, generate targets, build campaign now ---
    if plan is not None:
        campaign = _apply_random_plan(cfg, layout, golden_result, plan, debug=debug)
        typer.echo(f"[verminator] Campaign      : {campaign.summary()}")
        typer.echo()

    # Resolve each hook's runtime DPIHOOK_PATH tokens from the netlist. This is
    # the single authoritative source: a source path (top.uut.u.a) can only be
    # split into instance hops vs. a struct-member / generate leaf token with
    # the netlist's node types, not by a plain dot split. Hooks whose path is
    # not enumerated (e.g. a hand-written whole-array target) keep the naive
    # fallback in Hook.path_parts.
    if campaign is not None:
        netlist = golden_result.netlist_file or find_netlist_json(layout.golden_build)
        if netlist is not None:
            resolve = path_resolver(netlist)
            for run in campaign:
                for hook in run.hooks:
                    hook.bind_tokens = resolve(hook.path)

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
    campaign.save(layout)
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
        help="Path to verminatorConfig.toml",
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
        typer.echo(f"[debug] Would look for examples/<{name}>/verminatorConfig.toml")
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
                # width / sv_type may each be inherited from a matching target
                type_part = sig.sv_type.value if sig.sv_type is not None else "?"
                width_part = str(sig.width) if sig.width is not None else "?"
                if sig.sv_type is None and sig.width is None:
                    wd = "(inherited)"
                else:
                    wd = f"[{type_part}{width_part}]"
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

def _apply_random_plan(cfg, layout, golden_result, plan, debug: bool):
    """
    Extract injectable signals from the golden netlist, generate random
    targets/combinations per the plan, inject them into cfg, and build the
    campaign. Returns the built Campaign (exits on error).
    """
    netlist = golden_result.netlist_file or find_netlist_json(layout.golden_build)
    if netlist is None:
        _abort("Random generation needs the golden netlist, but none was found.", [])

    signals = extract_injectable_signals(netlist)
    if not signals:
        _abort("No injectable signals found in the netlist for random generation.", [])

    fi = cfg.simulation.fault_injection
    existing_items = len(fi.targets) + len(fi.combinations)
    n_signals, n_combos, count_warnings = compute_counts(plan, existing_items)
    for w in count_warnings:
        typer.echo(f"[verminator] WARNING: {w}", err=True)

    # Path exclusion only for single-signal generation in fill mode.
    exclude_paths = frozenset()
    if plan.mode == "fill" and plan.kind in ("signals", "mix"):
        exclude_paths = frozenset(t.path for t in fi.targets)

    try:
        selection = generate_random(
            signals,
            n_signals=n_signals,
            n_combos=n_combos,
            seed=cfg.simulation.seed,
            timeout_cycles=cfg.simulation.timeout_cycles,
            rcfg=fi.random,
            exclude_paths=exclude_paths,
        )
    except ValueError as exc:
        _abort(f"Random generation failed: {exc}", [])

    for w in selection.warnings:
        typer.echo(f"[verminator] WARNING: {w}", err=True)

    if plan.mode == "replace":
        fi.targets = selection.targets
        fi.combinations = selection.combinations
    else:  # fill: append to existing
        fi.targets = list(fi.targets) + selection.targets
        fi.combinations = list(fi.combinations) + selection.combinations

    if debug:
        typer.echo(
            f"[debug] Generated {len(selection.targets)} target(s), "
            f"{len(selection.combinations)} combination(s); "
            f"total items now {len(fi.targets) + len(fi.combinations)}."
        )

    try:
        return build_campaign(cfg)
    except (NotImplementedError, ValueError) as exc:
        _abort(f"Campaign build failed after random generation: {exc}", [])

def _list_random_pool(cfg: VerminatorConfig, layout: RunLayout, golden_result) -> None:
    """
    Print exactly the signals --random-*/--fill-* would draw from, using the
    same filter (build_signal_pool) as the generator. This guarantees the
    listing matches what random generation actually sees.
    """
    netlist = golden_result.netlist_file or find_netlist_json(layout.golden_build)
    if netlist is None:
        typer.echo("[verminator] No netlist JSON found - run golden verilation first.")
        return

    signals = extract_injectable_signals(netlist)
    rcfg = cfg.simulation.fault_injection.random
    pool = build_signal_pool(signals, rcfg)

    scope = "internal only (direction NONE)" if rcfg.internal_only else "all signals (incl. ports)"

    typer.echo()
    typer.secho(
        f"  Random pool ({len(pool)} signal(s), scope: {scope}):", bold=True
    )
    typer.echo("  " + "─" * 52)

    if not pool:
        typer.echo("\n  (empty - no signals match the current scope)")
        typer.echo()
        return

    # Group by parent instance path, same style as --list-signals
    groups: dict[str, list] = defaultdict(list)
    for s in pool:
        parts = s.path.split(".")
        groups[".".join(parts[:-1])].append((parts[-1], s.dtype, s.width))

    for parent, sigs in groups.items():
        typer.echo()
        typer.secho(f"  {parent}", bold=True)
        for i, (name, dtype, width) in enumerate(sigs):
            connector = "└──" if i == len(sigs) - 1 else "├──"
            typer.echo(f"  {connector} {name:<16} {dtype:<8} [{width:>2}]")

    typer.echo()
    typer.echo(f"  → --random-signals max: {len(pool)}")
    typer.echo(
        f"  → combinations possible: "
        f"{'yes' if len(pool) >= 2 else 'no (need >= 2 signals)'}"
    )
    typer.echo()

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
        groups[parent].append((name, s.dtype, s.width, s.kind, s.bind_tokens))

    typer.echo()
    typer.secho(f"  Injectable signals ({len(signals)} found in design):", bold=True)
    typer.echo("  " + "─" * 48)

    for parent, sigs in groups.items():
        typer.echo()
        typer.secho(f"  {parent}", bold=True)
        for i, (name, dtype, width, kind, bind) in enumerate(sigs):
            connector = "└──" if i == len(sigs) - 1 else "├──"
            bind_str = "[" + ", ".join(bind) + "]"
            typer.echo(f"  {connector} {name:<16} {dtype:<8} [{width:>2}]  "
                       f"({kind}) bind={bind_str}")
 
    typer.echo()

# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
def main() -> None:
    app()

if __name__ == "__main__":
    main()