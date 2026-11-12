"""
verminator.setup.simWrapper
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Generates sim_main.cpp with a compact, data-driven run dispatcher.

Design (Model B)
----------------
A static table ``RUNS`` holds, for every run, the list of hooks
(case_id + signal path). Each entry can have ONE hook (single-signal run)
or SEVERAL hooks (combination run – multiple signals injected at once).

    run_golden(argc, argv)          – golden reference run
    run_one(argc, argv, run_idx)    – executes RUNS[run_idx]

main() dispatches on CLI args:
    --golden-only      → run_golden only
    --run N            → run_one(N)               (used by pool.py, parallel)
    (no args)          → golden + every run in sequence (single process)

This keeps the generated file small regardless of campaign size (the table
is data, not code) so compile time stays roughly constant.

tb_mode behaviour
-----------------
auto        Verminator generates sim_main.cpp AND a driver.cpp template.
cpp_driven  User provides driver.cpp with drive_simulation().
sv_driven   SV TB drives everything; sim_main.cpp uses an event loop.

Output
------
    02_generate/cpp/sim_main.cpp
    02_generate/cpp/driver.cpp   (auto mode only)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import TbMode, VerminatorConfig, WaveformFormat
from verminator.runners.campaign import Campaign
from verminator.setup.output_layout import RunLayout


# ---------------------------------------------------------------------------
# Trace helpers
# ---------------------------------------------------------------------------
def _trace_cls(fmt: WaveformFormat) -> str:
    return "VerilatedFstC" if fmt == WaveformFormat.FST else "VerilatedVcdC"


def _trace_ext(fmt: WaveformFormat) -> str:
    return "fst" if fmt == WaveformFormat.FST else "vcd"


def _trace_include(fmt: WaveformFormat) -> str:
    hdr = "verilated_fst_c.h" if fmt == WaveformFormat.FST else "verilated_vcd_c.h"
    return f"#include <{hdr}>"


# ---------------------------------------------------------------------------
# Simulation loop / drive call
# ---------------------------------------------------------------------------
def _sim_body(cfg: VerminatorConfig, wf_enabled: bool, indent: str = "    ") -> list[str]:
    """The simulation driving statements for one run."""
    if cfg.simulation.tb_mode == TbMode.SV_DRIVEN:
        dump = ["#if VM_TRACE", f"{indent}    tracep->dump(ctx->time());", "#endif"] if wf_enabled else []
        return [
            f"{indent}while (VL_LIKELY(!ctx->gotFinish())) {{",
            f"{indent}    dut->eval();",
            *dump,
            f"{indent}    if (!dut->eventsPending()) break;",
            f"{indent}    ctx->time(dut->nextTimeSlot());",
            f"{indent}}}",
        ]
    # auto / cpp_driven → call user drive_simulation()
    cycles = cfg.simulation.timeout_cycles
    if wf_enabled:
        return [f"{indent}drive_simulation(dut.get(), ctx.get(), tracep.get(), {cycles}ULL);"]
    return [f"{indent}drive_simulation(dut.get(), ctx.get(), {cycles}ULL);"]


# ---------------------------------------------------------------------------
# RUNS table
# ---------------------------------------------------------------------------
def _render_runs_table(campaign: Campaign) -> list[str]:
    """Render the static RUNS table: a vector of vectors of HookSpec."""
    lines = [
        "// One entry per run. Each run has 1+ hooks (case_id + path parts).",
        "struct HookSpec { int case_id; std::vector<std::string> path; };",
        "static const std::vector<std::vector<HookSpec>> RUNS = {",
    ]
    for run in campaign:
        hook_strs = []
        for h in run.hooks:
            parts = ", ".join(f'"{p}"' for p in h.path_parts)
            hook_strs.append(f"{{{h.case_id}, {{{parts}}}}}")
        joined = ", ".join(hook_strs)
        kind = "combo" if run.is_combination else "single"
        lines.append(f"    {{{joined}}},  // {run.run_id} ({kind}) {run.label}")
    lines.append("};")
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# run_golden()
# ---------------------------------------------------------------------------
def _render_run_golden(top: str, cfg: VerminatorConfig, layout: RunLayout) -> list[str]:
    wf = cfg.simulation.waveform
    wf_enabled = wf.enabled
    fmt = wf.format if wf_enabled else WaveformFormat.FST
    golden_dir = str(layout.simulation_run_dir("golden").resolve())

    lines = [
        "void run_golden(int argc, char** argv) {",
        "    auto _t_start = std::chrono::steady_clock::now();",
        "    auto ctx = std::make_unique<VerilatedContext>();",
        "    ctx->debug(0);",
        "    ctx->commandArgs(argc, argv);",
        f'    auto dut = std::make_unique<V{top}>(ctx.get(), "{top.upper()}");',
        "",
    ]

    if wf_enabled:
        tc = _trace_cls(fmt)
        ext = _trace_ext(fmt)
        lines += [
            "#if VM_TRACE",
            "    ctx->traceEverOn(true);",
            f"    auto tracep = std::make_unique<{tc}>();",
            "    dut->trace(tracep.get(), 99);",
            f'    Verilated::mkdir("{golden_dir}");',
            f'    tracep->open("{golden_dir}/trace.{ext}");',
            "#endif",
            "",
        ]

    lines += _sim_body(cfg, wf_enabled, indent="    ")
    lines += ["", "    dut->final();"]

    if wf_enabled:
        lines += ["#if VM_TRACE", "    tracep->close();", "#endif"]

    lines += [
        "    // Performance data",
        "    {",
        "        auto _t_end = std::chrono::steady_clock::now();",
        "        double _wall_s = std::chrono::duration<double>(_t_end - _t_start).count();",
        "        uint64_t _sim_time = ctx->time();  // real simulated time (ticks)",
        f'        std::ofstream _pf("{golden_dir}/perf.json");',
        '        _pf << "{\\n"',
        '             << "  \\"run_id\\": \\"golden\\",\\n"',
        '             << "  \\"sim_wall_time_s\\": " << _wall_s << ",\\n"',
        '             << "  \\"sim_time\\": " << _sim_time << "\\n"',
        '             << "}\\n";',
        "    }",
        '    std::cout << "[verminator] golden done\\n";',
        "}",
        "",
    ]
    return lines


# ---------------------------------------------------------------------------
# run_one()
# ---------------------------------------------------------------------------
def _render_run_one(top: str, cfg: VerminatorConfig, layout: RunLayout) -> list[str]:
    wf = cfg.simulation.waveform
    wf_enabled = wf.enabled
    fmt = wf.format if wf_enabled else WaveformFormat.FST
    sim_base = str(layout.simulation.resolve())

    lines = [
        "void run_one(int argc, char** argv, int run_idx) {",
        "    const auto& hooks = RUNS[run_idx];",
        "    char _run_id[32];",
        '    std::snprintf(_run_id, sizeof(_run_id), "run_%04d", run_idx);',
        f'    std::string run_dir = std::string("{sim_base}") + "/" + _run_id;',
        "",
        "    auto _t_start = std::chrono::steady_clock::now();",
        "    auto ctx = std::make_unique<VerilatedContext>();",
        "    ctx->debug(0);",
        "    ctx->commandArgs(argc, argv);",
        f'    auto dut = std::make_unique<V{top}>(ctx.get(), "{top.upper()}");',
        "",
        "    // Register every hook of this run (combination = several hooks)",
        "    {",
        "        size_t i = 0;",
        "        for (const auto& h : hooks) {",
        "            dut->DPIHOOK_CASE_ID[i] = h.case_id;",
        "            for (size_t j = 0; j < h.path.size(); j++)",
        "                dut->DPIHOOK_PATH[i][j] = h.path[j];",
        "            i++;",
        "        }",
        "    }",
        "",
    ]

    if wf_enabled:
        tc = _trace_cls(fmt)
        ext = _trace_ext(fmt)
        lines += [
            "#if VM_TRACE",
            "    ctx->traceEverOn(true);",
            f"    auto tracep = std::make_unique<{tc}>();",
            "    dut->trace(tracep.get(), 99);",
            "    Verilated::mkdir(run_dir.c_str());",
            f'    tracep->open((run_dir + "/trace.{ext}").c_str());',
            "#endif",
            "",
        ]

    lines += _sim_body(cfg, wf_enabled, indent="    ")
    lines += ["", "    dut->final();"]

    if wf_enabled:
        lines += ["#if VM_TRACE", "    tracep->close();", "#endif"]

    lines += [
        "    // Performance data",
        "    {",
        "        auto _t_end = std::chrono::steady_clock::now();",
        "        double _wall_s = std::chrono::duration<double>(_t_end - _t_start).count();",
        "        uint64_t _sim_time = ctx->time();  // real simulated time (ticks)",
        '        std::ofstream _pf(run_dir + "/perf.json");',
        '        _pf << "{\\n"',
        '             << "  \\"run_id\\": \\"" << _run_id << "\\",\\n"',
        '             << "  \\"sim_wall_time_s\\": " << _wall_s << ",\\n"',
        '             << "  \\"sim_time\\": " << _sim_time << "\\n"',
        '             << "}\\n";',
        "    }",
        '    std::cout << "[verminator] " << _run_id << " done\\n";',
        "}",
        "",
    ]
    return lines


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------
def _render_main(campaign: Campaign) -> list[str]:
    n = campaign.total_runs
    return [
        "int main(int argc, char** argv) {",
        "    bool golden_only = false;",
        "    int  run_n = -1;",
        "    for (int i = 1; i < argc; i++) {",
        "        std::string a = argv[i];",
        '        if (a == "--golden-only") golden_only = true;',
        '        else if (a == "--run" && i + 1 < argc) run_n = std::atoi(argv[++i]);',
        "    }",
        "",
        "    if (golden_only) {",
        "        run_golden(argc, argv);",
        "        return 0;",
        "    }",
        "",
        "    if (run_n >= 0) {",
        f"        if (run_n >= {n}) {{",
        f'            std::cerr << "[verminator] run index " << run_n << " out of range (0..{n - 1})\\n";',
        "            return 1;",
        "        }",
        "        run_one(argc, argv, run_n);",
        "        return 0;",
        "    }",
        "",
        "    // No specific run requested: golden + every run sequentially.",
        "    run_golden(argc, argv);",
        f"    for (int i = 0; i < {n}; i++) run_one(argc, argv, i);",
        '    std::cout << "[verminator] Campaign complete.\\n";',
        "    return 0;",
        "}",
        "",
    ]


# ---------------------------------------------------------------------------
# Full sim_main.cpp renderer
# ---------------------------------------------------------------------------
def _render_sim_main(cfg: VerminatorConfig, campaign: Campaign, layout: RunLayout) -> str:
    top = cfg.input.hw.top_module
    wf = cfg.simulation.waveform
    mode = cfg.simulation.tb_mode

    lines: list[str] = [
        "// sim_main.cpp",
        "// Generated by Verminator - do not edit manually.",
        f"// tb_mode : {mode.value}",
        f"// top      : {top}",
        f"// runs     : 1 golden + {campaign.total_runs} run(s)",
        "",
        "#include <iostream>",
        "#include <fstream>",
        "#include <memory>",
        "#include <string>",
        "#include <vector>",
        "#include <chrono>",
        "#include <cstdint>",
        "#include <cstdio>",
        "#include <cstdlib>",
        "#include <verilated.h>",
        f'#include "V{top}.h"',
        "",
    ]

    if wf.enabled:
        lines += ["#if VM_TRACE", _trace_include(wf.format), "#endif", ""]

    if mode in (TbMode.CPP_DRIVEN, TbMode.AUTO):
        if wf.enabled:
            tc = _trace_cls(wf.format)
            lines += [
                "// Implemented by the user in driver.cpp",
                f"void drive_simulation(V{top}* dut, VerilatedContext* ctx,"
                f" {tc}* tracep, uint64_t max_time);",
                "",
            ]
        else:
            lines += [
                "// Implemented by the user in driver.cpp",
                f"void drive_simulation(V{top}* dut, VerilatedContext* ctx,"
                f" uint64_t max_time);",
                "",
            ]

    lines += _render_runs_table(campaign)
    lines += _render_run_golden(top, cfg, layout)
    lines += _render_run_one(top, cfg, layout)
    lines += _render_main(campaign)

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# driver.cpp template (auto mode)
# ---------------------------------------------------------------------------
def _render_driver_template(cfg: VerminatorConfig) -> str:
    top = cfg.input.hw.top_module
    wf = cfg.simulation.waveform

    if wf.enabled:
        tc = _trace_cls(wf.format)
        inc = _trace_include(wf.format)
        func_sig = (f"void drive_simulation(V{top}* dut, VerilatedContext* ctx,"
                    f" {tc}* tracep, uint64_t max_time)")
        dump = "        tracep->dump(sim_time);"
    else:
        inc = "// no waveform tracing"
        func_sig = (f"void drive_simulation(V{top}* dut, VerilatedContext* ctx,"
                    f" uint64_t max_time)")
        dump = "        // no waveform dump"

    return "\n".join([
        "// driver.cpp",
        "// Generated by Verminator (auto mode) - fill in your signal stimulus.",
        "// Called once per simulation run (golden + all FI runs).",
        "",
        f'#include "V{top}.h"',
        "#include <verilated.h>",
        inc,
        "#include <cstdint>",
        "",
        f"{func_sig} {{",
        "    uint64_t sim_time = 0;",
        "    // TODO: initialise your signals here",
        "    // dut->clk   = 0;",
        "    // dut->reset = 1;",
        "",
        "    while (sim_time < max_time) {",
        "        // TODO: drive clk and other signals",
        "        // dut->clk = !dut->clk;",
        "        dut->eval();",
        dump,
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
    success: bool
    cpp_file: Path | None = None
    driver_file: Path | None = None
    errors: list[str] = field(default_factory=list)


def generate_sim_wrapper(
    cfg: VerminatorConfig,
    layout: RunLayout,
    campaign: Campaign,
    *,
    mock: bool = False,
) -> SimWrapperResult:
    """Generate sim_main.cpp and (for auto mode) driver.cpp."""
    if campaign.total_runs == 0:
        return SimWrapperResult(
            success=False,
            errors=["Campaign is empty - no runs to generate sim_main.cpp for."],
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
        print("[verminator] Mock mode - sim_main.cpp:")
        print(sim_main_content)
        if driver_content:
            print("[verminator] Mock mode - driver.cpp:")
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