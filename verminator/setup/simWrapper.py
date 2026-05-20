"""
verminator.setup.simWrapper_gen
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Generates sim_main.cpp and optionally driver.cpp.
 
cpp_mode behaviour
------------------
auto
    Verminator generates both sim_main.cpp AND a driver.cpp template.
    The template contains drive_simulation() with a minimal clock loop.
    The user fills in the signal stimulus.
 
cpp_driven
    User provides driver.cpp containing:
        void drive_simulation(V<top>* dut, VerilatedContext* ctx, uint64_t max_time);
    Verminator generates only sim_main.cpp.
 
sv_driven
    SystemVerilog TB drives the simulation via eventsPending()/nextTimeSlot().
    No driver.cpp needed. Verminator generates only sim_main.cpp with an
    event-driven loop instead of calling drive_simulation().
 
sim_main.cpp structure (all modes)
-----------------------------------
    int main() {
        // ── Golden Run ──────────────────────────────
        // DPIHOOK_PATH NOT set → hooks inactive
        { init dut; open trace → 01_golden/waves/; simulate; close trace; }
 
        // ── FI Runs ─────────────────────────────────
        // DPIHOOK_PATH set per run → hooks active
        for each FaultRun:
        { init dut; set DPIHOOK_PATH; open trace → 04_simulation/run_NNNN/; simulate; close; }
    }
 
Output
------
    02_generate/cpp/sim_main.cpp
    02_generate/cpp/driver.cpp   (auto mode only)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import TbMode, VerminatorConfig, WaveformFormat
from verminator.setup.output_layout import RunLayout
from verminator.runners.campaign import Campaign, FaultRun

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _trace_cls(fmt: WaveformFormat) -> str:
    return "VerilatedFstC" if fmt == WaveformFormat.FST else "VerilatedVcdC"
 
def _trace_ext(fmt: WaveformFormat) -> str:
    return "fst" if fmt == WaveformFormat.FST else "vcd"
 
def _trace_include(fmt: WaveformFormat) -> str:
    hdr = "verilated_fst_c.h" if fmt == WaveformFormat.FST else "verilated_vcd_c.h"
    return f"#include <{hdr}>"
 
def _dpihook_init(run: FaultRun, hook_idx: int, indent: str = "    ") -> list[str]:
    """
    Render DPIHOOK_PATH and DPIHOOK_CASE_ID initialisation for one FaultRun.

    hook_index is the position of this signal in the multimap (0-based),
    used to index into DPIHOOK_PATH[][].
    DPIHOOK_CASE_ID is set to run.run_idx so faultModel.cpp selects the
    correct case (signal × fault_type combination).
    """
    parts = run.target.path.split(".")[1:]   # skip top module name
    lines = [
        f"{indent}// {run.run_id}: {run.target.path} - {run.fault_type.value}",
        f"{indent}{{{run.run_idx}, {{",
    ]
    for i, p in enumerate(parts):
        comma = "," if i < len(parts) - 1 else ""
        lines.append(f'{indent}    "{p}"{comma}')
    lines.append(f"{indent}}}}},")
    return lines

# ---------------------------------------------------------------------------
# Simulation loop snippets
# ---------------------------------------------------------------------------
def _cpp_driven_loop(max_time: int, wf: bool, indent: str = "    ") -> list[str]:
    if wf:
        return [
            f"{indent}drive_simulation(dut.get(), ctx.get(), tracep.get(), {max_time}ULL);",
        ]
    return [
        f"{indent}drive_simulation(dut.get(), ctx.get(), {max_time}ULL);",
    ]
 
def _sv_driven_loop(indent: str = "    ") -> list[str]:
    return [
        f"{indent}while (VL_LIKELY(!ctx->gotFinish())) {{",
        f"{indent}    dut->eval();",
        f"{indent}    if (!dut->eventsPending()) break;",
        f"{indent}    ctx->time(dut->nextTimeSlot());",
        f"{indent}}}",
    ]
 
def _sim_loop(cfg: VerminatorConfig, indent: str = "    ") -> list[str]:
    if cfg.simulation.tb_mode == TbMode.SV_DRIVEN:
        return _sv_driven_loop(indent)
    return _cpp_driven_loop(cfg.simulation.timeout_cycles, cfg.simulation.waveform.enabled, indent)

# ---------------------------------------------------------------------------
# Run block renderer
# ---------------------------------------------------------------------------
def _render_run_block(
        run: FaultRun | None,
        top: str,
        cfg: VerminatorConfig,
        trace_path: str,
        is_golden: bool,
) -> list[str]:
    """
    Render one simulation block (golden or FI run).
 
    Parameters
    ----------
    run:
        FaultRun for FI blocks, None for the golden block.
    top:
        Top module name.
    cfg:
        Full config.
    trace_path:
        Absolute path string for the waveform output file.
    is_golden:
        True for the golden block (no DPIHOOK_PATH, label = "golden").
    """
    wf = cfg.simulation.waveform
    fmt = wf.format
    label = "golden" if is_golden else run.run_id

    lines = [
        f"    // {'─'*60}",
        f"    // {'Golden Run' if is_golden else run.run_id + '  target=' + run.target.label + '  fault=' + run.fault_type.value}",
        f"    // {'─'*60}",
        f"    {{",
        f"        auto ctx = std::make_unique<VerilatedContext>();",
        f"        ctx->debug(0);",
        f"        ctx->commandArgs(argc, argv);",
        f"        auto dut = std::make_unique<V{top}>(ctx.get(), \"{top.upper()}\");",
        f"",
    ]

    # DPIHOOK – only for FI runs (multimap style, set in caller)
    # The multimap and DPIHOOK setup is rendered outside individual blocks
    # for FI runs – this block just calls drive_simulation / event loop

    # Trace setup
    if wf.enabled:
        tc = _trace_cls(fmt)
        ext = _trace_ext(fmt)
        lines += [
            f"        ctx->traceEverOn(true);",
            f"        auto tracep = std::make_unique<{tc}>();",
            f"        dut->trace(tracep.get(), 99);",
            f"        Verilated::mkdir(\"{Path(trace_path).parent}\");",
            f"        tracep->open(\"{trace_path}\");",
            f"",
        ]

    # Simulation loop
    lines += _sim_loop(cfg, indent="        ")
    lines.append("")
    lines.append(f"        dut->final();")

    # Trace teardown
    if wf.enabled:
        lines += [
            f"        tracep->close();",
        ]
 
    lines += [
        f"        std::cout << \"[verminator] {label} done\\n\";",
        f"    }}",
        f"",
    ]
    return lines

def _render_fi_campaign(
    campaign: "Campaign",
    top: str,
    cfg: "VerminatorConfig",
    layout: "RunLayout",
    fmt: "WaveformFormat | None",
) -> list[str]:
    """
    Render the FI campaign block using a multimap for DPIHOOK setup.

    The multimap maps DPIHOOK_CASE_ID (= run_idx) to the signal path.
    Each iteration sets DPIHOOK_CASE_ID and DPIHOOK_PATH, then simulates.
    """
    wf = cfg.simulation.waveform
    sim_base = str(layout.simulation.resolve())

    lines = [
        f"    // {'─'*60}",
        f"    // FI Campaign: {campaign.total_runs} run(s)",
        f"    // {'─'*60}",
        f"    {{",
        f"        // case_id → signal path",
        f'        std::multimap<int, std::vector<std::string>> hook_paths = {{',
    ]

    for run in campaign:
        parts = run.target.path.split(".")[1:]  # skip top module
        parts_str = ", ".join(f'"{p}"' for p in parts)
        lines.append(
            f"            {{{run.run_idx}, {{{parts_str}}}}},"
            f"  // {run.run_id}: {run.target.label} – {run.fault_type.value}"
        )

    lines += [
        f"        }};",
        f"",
        f"        for (const auto& [case_id, path] : hook_paths) {{",
        f"            auto ctx = std::make_unique<VerilatedContext>();",
        f"            ctx->debug(0);",
        f"            ctx->commandArgs(argc, argv);",
        f'            auto dut = std::make_unique<V{top}>(ctx.get(), "{top.upper()}");',
        f"",
        f"            // Set fault case and signal path",
        f"            dut->DPIHOOK_CASE_ID = case_id;",
        f"            for (size_t j = 0; j < path.size(); j++)",
        f"                dut->DPIHOOK_PATH[0][j] = path[j];",
        f"",
    ]

    # Trace setup
    if fmt is not None:
        tc  = _trace_cls(fmt)
        ext = _trace_ext(fmt)
        lines += [
            f"            ctx->traceEverOn(true);",
            f"            auto tracep = std::make_unique<{tc}>();",
            f"            dut->trace(tracep.get(), 99);",
            f'            char _run_id_buf[32];',
            f'            std::snprintf(_run_id_buf, sizeof(_run_id_buf), "run_%04d", case_id);',
            f'            std::string run_dir = "{sim_base}/" + std::string(_run_id_buf);',
            f"            Verilated::mkdir(run_dir.c_str());",
            f'            tracep->open((run_dir + "/trace.{ext}").c_str());',
            f"",
        ]

    # Simulation loop
    lines += _sim_loop(cfg, indent="            ")
    lines += [
        f"",
        f"            dut->final();",
    ]

    if fmt is not None:
        lines += [
            f"            tracep->close();",
        ]

    lines += [
        f'            std::cout << "[verminator] " << _run_id_buf << " done\\n";',
        f"        }}",
        f"    }}",
        f"",
    ]

    return lines

# ---------------------------------------------------------------------------
# Full sim_main.cpp renderer
# ---------------------------------------------------------------------------
def _render_sim_main(
        cfg: VerminatorConfig,
        campaign: Campaign,
        layout: RunLayout,
) -> str:
    top = cfg.input.hw.top_module
    wf = cfg.simulation.waveform
    fmt = wf.format
    mode = cfg.simulation.tb_mode

    lines: list[str] = [
        "// sim_main.cpp",
        "// Generated by Verminator – do not edit manually.",
        f"// tb_mode : {mode.value}",
        f"// top      : {top}",
        f"// runs     : 1 golden + {campaign.total_runs} FI run(s)",
        "",
        "#include <iostream>",
        "#include <memory>",
        "#include <string>",
        "#include <vector>",
        "#include <cstdint>",
        "#include <verilated.h>",
        f"#include \"V{top}.h\"",
        "",
    ]

    if wf.enabled:
        lines += [
            _trace_include(fmt),
            "",
        ]
    
    # Forward-declare drive_simulation for cpp_driven / auto
    if mode in (TbMode.CPP_DRIVEN, TbMode.AUTO):
        if cfg.simulation.waveform.enabled:
            lines += [
                f"// Forward declaration for drive_simulation with trace (cpp_driven / auto mode)",
                f"void drive_simulation(V{top}* dut, VerilatedContext* ctx, { _trace_cls(fmt) }* tracep, uint64_t max_time);",
                "",
            ]
        else:
            lines += [
                f"// Implemented by the user in driver.cpp",
                f"void drive_simulation(V{top}* dut, VerilatedContext* ctx, uint64_t max_time);",
                "",
            ]

    lines += [
        "int main(int argc, char** argv) {",
        f"    std::cout << \"[verminator] Starting: 1 golden + {campaign.total_runs} FI run(s)\\n\";",
        "",
    ]

    # ── Golden Run (no DPIHOOK_PATH set → hooks inactive) ──────────────
    golden_trace = str(
        (layout.golden_waves / wf.output_file.name).resolve()
    ) if wf.enabled else ""
    lines += _render_run_block(
        run=None,
        top=top,
        cfg=cfg,
        trace_path=golden_trace,
        is_golden=True,
    )

    # ── FI Runs (multimap: case_id → path) ──────────────────────────────
    lines += _render_fi_campaign(campaign, top, cfg, layout, fmt if wf.enabled else None)
 
    lines += [
        "    std::cout << \"[verminator] Campaign complete.\\n\";",
        "    return 0;",
        "}",
        "",
    ]
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# driver.cpp template (auto mode)
# ---------------------------------------------------------------------------
def _render_driver_template(cfg: VerminatorConfig) -> str:
    top = cfg.input.hw.top_module
    wf = cfg.simulation.waveform
    fmt = wf.format

    if wf.enabled:
        include_line = _trace_include(fmt)
        func_line = (
            f"void drive_simulation(V{top}* dut, "
            f"VerilatedContext* ctx, {_trace_cls(fmt)}* tracep, "
            f"uint64_t max_time) {{"
        )
        trace_dump = "        tracep->dump(sim_time);"
    else:
        include_line = "// no waveform tracing"
        func_line = (
            f"void drive_simulation(V{top}* dut, "
            f"VerilatedContext* ctx, uint64_t max_time) {{"
        )
        trace_dump = "        // no waveform dump"

    return "\n".join([
        "// driver.cpp",
        "// Generated by Verminator (auto mode) – fill in your signal stimulus.",
        f"// Called once per simulation run (golden + all FI runs).",
        "",
        f'#include "V{top}.h"',
        "#include <verilated.h>",
        include_line,
        "#include <cstdint>",
        "",
        func_line,
        "    uint64_t sim_time = 0;",
        "    // TODO: initialise your signals here",
        "    // dut->clk   = 0;",
        "    // dut->reset = 1;",
        "",
        "    while (sim_time < max_time) {",
        "        // TODO: drive clk and other signals",
        "        // dut->clk = !dut->clk;",
        "        dut->eval();",
        trace_dump,
        "        if (!dut->eventsPending()) break;",
        "        ctx->time(dut->nextTimeSlot());",
        "        sim_time++;",
        "    }",
        "}",
        "",
    ])

# ---------------------------------------------------------------------------
# Result + entry point
# ---------------------------------------------------------------------------
@dataclass
class SimWrapperResult:
    """Result of the sim_main.cpp (and optional driver.cpp) generation step."""
    success: bool
    cpp_file: Path | None = None          # sim_main.cpp
    driver_file: Path | None = None       # driver.cpp (auto mode only)
    errors: list[str] = field(default_factory=list)

def generate_sim_wrapper(
        cfg: VerminatorConfig,
        layout: RunLayout,
        campaign: Campaign,
        *,
        mock: bool = False,
) -> SimWrapperResult:
    """
    Generate sim_main.cpp and (for auto mode) driver.cpp.
 
    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration.
    layout:
        RunLayout – output goes to ``layout.generate_cpp``.
    campaign:
        The fully built fault campaign.
    mock:
        Skip file I/O, print generated content to stdout.
    """
    if campaign.total_runs == 0:
        return SimWrapperResult(
            success=False,
            errors=["Campaign is empty – no runs to generate sim_main.cpp for."],
        )
    
    try:
        sim_main_content = _render_sim_main(cfg, campaign, layout)
        driver_content = (
            _render_driver_template(cfg)
            if cfg.simulation.tb_mode == TbMode.AUTO
            else None
        )
    except Exception as exc:
        return SimWrapperResult(success=False, errors=[str(exc)])
    
    if mock:
        print("[verminator] Mock mode – sim_main.cpp:")
        print(sim_main_content)
        if driver_content:
            print("[verminator] Mock mode – driver.cpp:")
            print(driver_content)
        return SimWrapperResult(success=True)
    
    layout.create_phase("generate")

    cpp_file = layout.generate_cpp / "sim_main.cpp"
    cpp_file.write_text(sim_main_content)
    print(f"[verminator] Generated sim_main.cpp : {cpp_file}")

    driver_file = None
    if driver_content is not None:
        driver_file = layout.generate_cpp / "driver.cpp"
        driver_file.write_text(driver_content)
        print(f"[verminator] Generated driver.cpp   : {driver_file}")

    return SimWrapperResult(
        success=True,
        cpp_file=cpp_file,
        driver_file=driver_file,
    )