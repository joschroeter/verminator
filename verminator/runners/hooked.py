"""
verminator.runners.hooked
~~~~~~~~~~~~~~~~~~~~~~~~~
Builds the DPI-instrumented Verilator simulation binary.
 
Input files
-----------
- Original RTL design files          (from config)
- Original user .vlt files           (from config)
- Generated fault_config.vlt         (02_generate/vlt/)
- Generated faultModel.cpp           (02_generate/cpp/)
- Generated sim_main.cpp             (02_generate/cpp/)
- driver.cpp                         (02_generate/cpp/ for auto,
                                      or user path for cpp_driven,
                                      not needed for sv_driven)
 
Output
------
- V<top> binary                      (03_hooked/build/)
 
Flags added vs. golden build
-----------------------------
    --timing    Added automatically if not already in verilator_flags
"""

 
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
 
from verminator.config.models import TbMode, VerminatorConfig
from verminator.setup.output_layout import RunLayout
from verminator.runners.golden import resolve_verilator_binary, _run_subprocess, _estimate_timeout
from verminator.setup.faultModel import FaultModelResult
from verminator.setup.simWrapper import SimWrapperResult
from verminator.setup.verilatorConfig import VltGenResult
 
 
# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------
@dataclass
class HookedResult:
    """Outcome of the instrumented Verilator build."""

    success: bool
    binary: Path | None = None
    build_dir: Path | None = None
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    errors: list[str] = field(default_factory=list)
 
    def __str__(self) -> str:
        status = "OK" if self.success else "FAIL"
        return f"HookedResult({status}, binary={self.binary})"


# ---------------------------------------------------------------------------
# Command builder
# ---------------------------------------------------------------------------
def _build_hooked_cmd(
        verilator_bin: Path,
        cfg: VerminatorConfig,
        layout: RunLayout,
        vlt_result: VltGenResult,
        fault_model_result: FaultModelResult,
        sim_wrapper_result: SimWrapperResult,
) -> list[str]:
    """
    Assemble the Verilator compilation command for the instrumented build.
 
    Same flags as the golden build plus:
    1. -Mdir → 03_hooked/build/
    3. --timing (if not already in verilator_flags)
    4. Generated .vlt, faultModel.cpp, sim_main.cpp
    5. driver.cpp (auto mode: from generate_cpp, cpp_driven: from config)
    """
    hw  = cfg.input.hw
    sim = cfg.simulation
 
    cmd: list[str] = [
        str(verilator_bin),
        "--cc",
        "--exe",
        "--build",
        "-Mdir", str(layout.hooked_build),
        "--top-module", hw.top_module,
    ]

    # Waveform tracing (same as golden)
    if sim.waveform.enabled:
        cmd.append(
            "--trace-fst" if sim.waveform.format.value == "fst" else "--trace"
        )
    
    # User-provided Verilator & C++flags
    cmd.extend(hw.verilator_flags)
    if hw.c_flags:
        cmd.extend(["-CFLAGS", " ".join(hw.c_flags)])

    # Add --timing if not already present in user flags
    if "--timing" not in hw.verilator_flags:
        cmd.append("--timing")

    # RTL design files (same as golden)
    for src in hw.design_files:
        cmd.append(str(src))

    # User-provided .vlt files (same as golden)
    for vlt in hw.vlt_files:
        cmd.append(str(vlt))
    
    # Generated fault_config.vlt (hooked-only addition)
    if vlt_result.vlt_file is not None:
        cmd.append(str(vlt_result.vlt_file))
 
    # Generated sim_main.cpp
    if sim_wrapper_result.cpp_file is not None:
        cmd.append(str(sim_wrapper_result.cpp_file))
 
    # driver.cpp – source depends on tb_mode
    if sim.tb_mode == TbMode.AUTO:
        # Use the generated driver.cpp template
        if sim_wrapper_result.driver_file is not None:
            cmd.append(str(sim_wrapper_result.driver_file))
 
    elif sim.tb_mode == TbMode.CPP_DRIVEN:
        # Use the user's driver.cpp
        if sim.driver_file is not None:
            cmd.append(str(sim.driver_file))
 
    # sv_driven: no driver.cpp needed

    # Generated faultModel.cpp
    if fault_model_result.cpp_file is not None:
        cmd.append(str(fault_model_result.cpp_file))
 
    return cmd

# ---------------------------------------------------------------------------
# Prerequisite checker
# ---------------------------------------------------------------------------
def _check_prerequisites(
    cfg: VerminatorConfig,
    vlt_result: VltGenResult,
    fault_model_result: FaultModelResult,
    sim_wrapper_result: SimWrapperResult,
) -> list[str]:
    """Return a list of error strings for any missing prerequisites."""
    errors: list[str] = []
 
    if not vlt_result.success:
        errors.append("VLT generation failed – cannot build hooked binary.")
    elif vlt_result.vlt_file is None:
        errors.append(
            "fault_config.vlt path is None – was generate_vlt() run with mock==True?"
        )
 
    if not fault_model_result.success:
        errors.append("faultModel.cpp generation failed – cannot build hooked binary.")
    elif fault_model_result.cpp_file is None:
        errors.append(
            "faultModel.cpp path is None – was generate_fault_model() run with mock==True?"
        )
 
    if not sim_wrapper_result.success:
        errors.append("sim_main.cpp generation failed – cannot build hooked binary.")
    elif sim_wrapper_result.cpp_file is None:
        errors.append(
            "sim_main.cpp path is None – was generate_sim_wrapper() run with mock==True?"
        )

    # cpp_driven: driver_file must exist on disk
    if cfg.simulation.tb_mode == TbMode.CPP_DRIVEN:
        if cfg.simulation.driver_file is None:
            errors.append(
                "tb_mode='cpp_driven' but driver_file is not set in config."
            )
        elif not Path(cfg.simulation.driver_file).is_file():
            errors.append(
                f"driver_file not found: {cfg.simulation.driver_file}"
            )
 
    # auto: generated driver.cpp must be present
    if cfg.simulation.tb_mode == TbMode.AUTO:
        if sim_wrapper_result.driver_file is None:
            errors.append(
                "tb_mode='auto' but driver.cpp was not generated. "
                "Was generate_sim_wrapper() run in mock mode?"
            )

    return errors

# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def build_hooked(
        cfg: VerminatorConfig,
        layout: RunLayout,
        vlt_result: VltGenResult,
        fault_model_result: FaultModelResult,
        sim_wrapper_result: SimWrapperResult,
        *,
        mock: bool = False,
) -> HookedResult:
    """
    Compile the DPI-instrumented Verilator binary.
 
    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration.
    layout:
        RunLayout – build artefacts go to ``layout.hooked_build``.
    vlt_result:
        Result from ``generate_vlt()`` – provides ``fault_config.vlt``.
    fault_model_result:
        Result from ``generate_fault_model()`` – provides ``faultModel.cpp``.
    sim_wrapper_result:
        Result from ``generae_sim_wrapper()`` – provides ``sim_main.cpp``.
    mock:
        Skip all subprocess calls and return a synthetic success.
    """
    # --- Validate prerequisites ---
    errors = _check_prerequisites(cfg, vlt_result, fault_model_result, sim_wrapper_result)
    if errors:
        return HookedResult(success=False, errors=errors)
    
    binary = (layout.hooked_build / f"V{cfg.input.hw.top_module}").resolve()

    # --- Mock mode ---
    if mock:
        print("[verminator] Mock mode - skipping hooked build.")
        return HookedResult(
            success=True,
            binary=binary,
            build_dir=layout.hooked_build,
        )
    
    # --- Resolve Verilator binary ---
    try:
        verilator_bin = resolve_verilator_binary(cfg.input.hw.verilator_path)
    except FileNotFoundError as exc:    
        return HookedResult(success=False, errors=[str(exc)])
    
    # --- Create output directory ---
    layout.create_phase("hooked")

    print(f"[verminator] Verilator binary : {verilator_bin}")
    print(f"[verminator] Hooked build dir : {layout.hooked_build}")
    print(f"[verminator] CPP mode         : {cfg.simulation.tb_mode.value}")


    # --- Build command ---
    cmd = _build_hooked_cmd(
        verilator_bin, cfg, layout,
        vlt_result, fault_model_result, sim_wrapper_result,
    )
    print(f"[verminator] Compiling: {' '.join(cmd)}")

    # --- Run Verilator ---
    result = _run_subprocess(cmd, cwd=Path.cwd())

    if result.returncode != 0:
        return HookedResult(
            success=False,
            build_dir=layout.hooked_build,
            stdout=result.stdout,
            stderr=result.stderr,
            returncode=result.returncode,
            errors=[
                f"Hooked build failed (rc={result.returncode})",
                result.stderr,
            ],
        )

    
    print(f"[verminator] Hooked binary    : {binary}")

    return HookedResult(
        success=True,
        binary=binary,
        build_dir=layout.hooked_build,
        stdout=result.stdout,
        stderr=result.stderr,
        returncode=result.returncode,
    )