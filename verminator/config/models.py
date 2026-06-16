"""
verminator.config.models
~~~~~~~~~~~~~~~~~~~~~~~~
Pydantic models mirroring verminator.toml.
All fields map 1-to-1 to the TOML keys so that
`model_validate(toml.load(...))` just works.
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, field_validator, model_validator

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class WaveformFormat(str, Enum):
    FST = "fst"
    VCD = "vcd"

class FaultDepth(str, Enum):
    MINIMAL   = "minimal"
    MEDIUM    = "medium"
    LONG      = "long"
    EXTENSIVE = "extensive"
    CUSTOM    = "custom"

class FaultType(str, Enum):
    BIT_FLIP   = "bit_flip"
    STUCK_AT_0 = "stuck_at_0"
    STUCK_AT_1 = "stuck_at_1"
    RANDOM     = "random"

class SVType(str, Enum):
    LOGIC   = "logic"
    REG     = "reg"
    WIRE    = "wire"
    INT     = "int"
    BIT     = "bit"
    BYTE    = "byte"
    SHORTINT = "shortint"
    LONGINT = "longint"

class TbMode(str, Enum):
    AUTO       = "auto"        # Verminator generates driver.cpp template + sim_main.cpp
    CPP_DRIVEN = "cpp_driven"  # User writes driver.cpp with drive_simulation()
    SV_DRIVEN  = "sv_driven"   # SV TB drives everything, no driver.cpp needed

class LogLevel(str, Enum):
    DEBUG = "debug"
    INFO  = "info"
    WARN  = "warn"
    ERROR = "error"

class ReportFormat(str, Enum):
    JSON = "json"
    CSV  = "csv"

# ---------------------------------------------------------------------------
# Input – HW
# ---------------------------------------------------------------------------
class HWInput(BaseModel):
    design_files: list[Path] = Field(
        ...,
        description="RTL source files passed to Verilator.",
    )
    top_module: str = Field(
        ...,
        description="Top-level SystemVerilog module name.",
    )
    sim_files: list[Path] = Field(
        default_factory=list,
        description="Additional C++ files for Verilator (e.g. legacy wrappers).",
    )
    vlt_files: list[Path] = Field(
        default_factory=list,
        description=".vlt Verilator configuration files.",
    )
    verilator_path: Path | None = Field(
        default=None,
        description="Absolute path to the Verilator binary. Uses $PATH when None.",
    )
    verilator_flags: list[str] = Field(
        default_factory=list,
        description="Extra flags forwarded verbatim to the Verilator invocation.",
    )
    c_flags: list[str] = Field(
        default_factory=list,
        description="Extra flags forwarded verbatim to the C++ compiler for the Verilator build.",
    )
 
    @field_validator("design_files", "sim_files", "vlt_files", mode="before")
    @classmethod
    def _coerce_paths(cls, v: list) -> list[Path]:
        return [Path(p) for p in v]

# ---------------------------------------------------------------------------
# Input – SW
# ---------------------------------------------------------------------------
class SWInput(BaseModel):
    build_firmware: bool = Field(
        default=False,
        description="Whether to compile the firmware before simulation.",
    )
    fw_src_dir: Path | None = Field(
        default=None,
        description="Root directory of the firmware source tree.",
    )
    toolchain_path: Path | None = Field(
        default=None,
        description="Directory that contains the cross-compiler binaries.",
    )
    crosscompile: str | None = Field(
        default=None,
        description="Toolchain prefix, e.g. 'riscv32-unknown-elf'.",
    )
 
    @model_validator(mode="after")
    def _fw_fields_required_when_enabled(self) -> SWInput:
        if self.build_firmware:
            missing = [
                f for f in ("fw_src_dir", "toolchain_path", "crosscompile")
                if getattr(self, f) is None
            ]
            if missing:
                raise ValueError(
                    f"build_firmware=true requires: {', '.join(missing)}"
                )
        return self

# ---------------------------------------------------------------------------
# Input (combined)
# ---------------------------------------------------------------------------
class InputConfig(BaseModel):
    hw: HWInput
    sw: SWInput = Field(default_factory=SWInput)

# ---------------------------------------------------------------------------
# Simulation – Waveform
# ---------------------------------------------------------------------------
class WaveformConfig(BaseModel):
    enabled: bool = False
    format: WaveformFormat = WaveformFormat.FST
    output_file: Path = Path("waves/sim.fst")

# ---------------------------------------------------------------------------
# Simulation – Fault Injection – Target
# ---------------------------------------------------------------------------
class TimeWindow(BaseModel):
    begin: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(ge=0)]
 
    @model_validator(mode="after")
    def _end_after_begin(self) -> TimeWindow:
        if self.end <= self.begin:
            raise ValueError(
                f"time_window end ({self.end}) must be greater than begin ({self.begin})"
            )
        return self

class FaultTarget(BaseModel):
    name: str | None = Field(
        default=None,
        description="Human-readable label used in reports.",
    )
    specific_signal: bool = Field(
        default=True,
        description="True → inject into exactly this signal. False → scan subtree.",
    )
    path: str = Field(
        ...,
        description="Hierarchical DUT path, e.g. 'core_top.alu_i.result[0]'.",
    )
    sv_type: SVType = SVType.LOGIC
    width: Annotated[int, Field(ge=1)] = 1
    fault_types: list[FaultType] = Field(
        default_factory=lambda: [FaultType.BIT_FLIP],
    )
    injection_rate: Annotated[float, Field(ge=0.0, le=1.0)] = Field(
        default=0.1,
        description="Probability of injecting a fault each cycle (0.0–1.0).",
    )
    time_windows: list[TimeWindow] = Field(
        default_factory=list,
        description="Restrict injection to these cycle ranges. Empty = whole sim.",
    )

    @property
    def label(self) -> str:
        return self.name or self.path

# ---------------------------------------------------------------------------
# Simulation – Fault Injection – Combination (multi-signal)
# ---------------------------------------------------------------------------
class CombinationSignal(BaseModel):
    """One signal inside a multi-signal fault injection target combination."""
    path: str = Field(
        ...,
        description="Hierarchical DUT path of the signal.",
    )
    fault_type: FaultType = Field(
        ...,
        description="Fault type to inject into this signal in the combination.",
    )
    width: Annotated[int, Field(ge=1)] | None = Field(
        default=None,
        description="Bit width. Inherited from a matching target if omitted.",
    )
    sv_type: SVType | None = Field(
        default=None,
        description="SV type. Inherited from a matching target if omitted.",
    )
    time_windows: list[TimeWindow] = Field(
        default_factory=list,
        description="Restrict injection to these cycle ranges. Empty = whole sim.",
    )

class FaultCombination(BaseModel):
    """
    A multi-signal fault: two or more signals injected simultaneously
    in a single run, each with its own fault_type.
    """
    name: str | None = Field(
        default=None,
        description="Human-readable label used in reports.",
    )
    signals: list[CombinationSignal] = Field(
        ...,
        min_length=2,
        description="Two or more signals injected simultaneously in one run.",
    )
    time_windows: list[TimeWindow] = Field(
        default_factory=list,
        description=(
            "Default time windows for the whole combination. Applied to every "
            "signal that does not define its own time_windows. A signal's own "
            "time_windows always take precedence. Empty here = whole sim "
            "(unless a signal overrides it)."
        ),
    )

    @property
    def label(self) -> str:
        if self.name:
            return self.name
        return "+".join(s.path.split(".")[-1] for s in self.signals)

# ---------------------------------------------------------------------------
# Simulation – Fault Injection
# ---------------------------------------------------------------------------
class FaultInjectionConfig(BaseModel):
    depth: FaultDepth = FaultDepth.MINIMAL
    targets: list[FaultTarget] = Field(default_factory=list)
    combinations: list[FaultCombination] = Field(
        default_factory=list,
        description="Multi-signal fault combinations (custom depth only).",
    )
 
    @model_validator(mode="after")
    def _targets_required_for_custom(self) -> FaultInjectionConfig:
        if self.depth == FaultDepth.CUSTOM and not self.targets and not self.combinations:
            raise ValueError(
                "depth='custom' requires at least one "
                "[[simulation.fault_injection.targets]] or "
                "[[simulation.fault_injection.combinations]] entry."
            )
        return self

# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------
class SimulationConfig(BaseModel):
    tb_mode: TbMode = TbMode.CPP_DRIVEN
    driver_file: Path | None = Field(
        default=None,
        description=(
            "Path to the user's driver.cpp containing drive_simulation(). "
            "Required when tb_mode='cpp_driven'. "
            "Ignored for 'sv_driven' and 'auto'."
        ),
    )
    timeout_cycles: int = Field(
        default=100_000,
        ge=1,
        description="Maximum simulation cycles (cpp_driven/auto) or time units (sv_driven).",
    )
    seed: int = Field(
        default=42,
        description="Base RNG seed – each FI run gets seed + run_index.",
    )
    waveform: WaveformConfig = Field(default_factory=WaveformConfig)
    fault_injection: FaultInjectionConfig = Field(
        default_factory=FaultInjectionConfig
    )

    @model_validator(mode="after")
    def _driver_file_required_for_cpp_driven(self) -> SimulationConfig:
        if self.tb_mode == TbMode.CPP_DRIVEN and self.driver_file is None:
            raise ValueError(
                "tbmode='cpp_driven' requires driver_file to be set. "
                "Point it to your driver.cpp containing drive_simulation()."
            )
        return self

# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
class OutputConfig(BaseModel):
    results_dir: Path = Path("results/")
    log_level: LogLevel = LogLevel.INFO
    report_format: ReportFormat = ReportFormat.JSON

# ---------------------------------------------------------------------------
# Root config
# ---------------------------------------------------------------------------
class VerminatorConfig(BaseModel):
    """
    Root model – load with:
 
        import tomllib
        from verminator.config.models import VerminatorConfig
 
        with open("verminator.toml", "rb") as f:
            cfg = VerminatorConfig.model_validate(tomllib.load(f))
    """
    input: InputConfig
    simulation: SimulationConfig = Field(default_factory=SimulationConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)