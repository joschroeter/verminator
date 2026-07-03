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
    RANDOM    = "random"

class RandomKind(str, Enum):
    SIGNALS = "signals"
    COMBS   = "combs"
    MIX     = "mix"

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

def _validate_bitsel(
    bit: int | None,
    bit_range: tuple[int, int] | None,
) -> None:
    """Validate a bit / bit_range selection (mutually exclusive, well-formed).

    Bound checks against the signal width are done later (in the campaign
    builder) because a combination signal may inherit its width from a target.
    """
    if bit is not None and bit_range is not None:
        raise ValueError(
            "specify either 'bit' (single bit) or 'bit_range' ([hi, lo]), not both"
        )
    if bit is not None and bit < 0:
        raise ValueError(f"bit index {bit} must be >= 0")
    if bit_range is not None:
        hi, lo = bit_range
        if lo < 0:
            raise ValueError(f"bit_range low index {lo} must be >= 0")
        if hi < lo:
            raise ValueError(
                f"bit_range must be [hi, lo] with hi >= lo, got [{hi}, {lo}]"
            )


def _validate_bitsel_bounds(
    bit: int | None,
    bit_range: tuple[int, int] | None,
    width: int,
    path: str,
) -> None:
    """Check a bit / bit_range selection fits within the signal width."""
    if bit is not None and bit >= width:
        raise ValueError(
            f"bit index {bit} out of range for signal '{path}' of width {width} "
            f"(valid: 0..{width - 1})"
        )
    if bit_range is not None:
        hi, _lo = bit_range
        if hi >= width:
            raise ValueError(
                f"bit_range high index {hi} out of range for signal '{path}' of "
                f"width {width} (valid: 0..{width - 1})"
            )


def _validate_injectable_path(path: str) -> str:
    """
    Reject top-level signals: only signals inside an instantiated submodule
    are injectable. A top-level path has just two components
    (``top_module.signal``); injectable paths are at least three deep
    (``top_module.instance.[...].signal``).

    The Verilator extension does not support injecting into top-module signals.
    """
    depth = len(path.split("."))
    if depth < 3:
        raise ValueError(
            f"signal path '{path}' is a top-level signal (depth {depth}); only "
            f"signals inside instantiated submodules are injectable "
            f"(e.g. 'top.instance.signal'). The Verilator extension does not "
            f"support injecting into top-module signals."
        )
    return path


class FaultTarget(BaseModel):
    name: str | None = Field(
        default=None,
        description="Human-readable label used in reports.",
    )
    specific_signal: bool = Field(
        default=True,
        description=(
            "RESERVED - not yet implemented. Intended: True -> inject into "
            "exactly this signal; False -> scan subtree. Currently ignored; "
            "injection always targets the exact path."
        ),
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
        description=(
            "RESERVED - not yet implemented. Intended: probability of injecting "
            "a fault each cycle (0.0-1.0). Currently ignored; injection is "
            "deterministic within the configured time_windows."
        ),
    )
    time_windows: list[TimeWindow] = Field(
        default_factory=list,
        description="Restrict injection to these cycle ranges. Empty = whole sim.",
    )
    bit: int | None = Field(
        default=None,
        description=(
            "Inject into this SINGLE bit index only (emits -bit-pos). Mutually "
            "exclusive with bit_range. Omit both to inject the whole signal."
        ),
    )
    bit_range: tuple[int, int] | None = Field(
        default=None,
        description=(
            "Inject into this [hi, lo] bit range only (emits -bit-range). "
            "Mutually exclusive with bit. Omit both to inject the whole signal."
        ),
    )

    @property
    def label(self) -> str:
        return self.name or self.path

    @field_validator("path")
    @classmethod
    def _check_injectable_path(cls, v: str) -> str:
        return _validate_injectable_path(v)

    @model_validator(mode="after")
    def _check_bitsel(self) -> FaultTarget:
        _validate_bitsel(self.bit, self.bit_range)
        _validate_bitsel_bounds(self.bit, self.bit_range, self.width, self.path)
        return self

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
    bit: int | None = Field(
        default=None,
        description=(
            "Inject into this SINGLE bit index only (emits -bit-pos). Mutually "
            "exclusive with bit_range. Omit both to inject the whole signal."
        ),
    )
    bit_range: tuple[int, int] | None = Field(
        default=None,
        description=(
            "Inject into this [hi, lo] bit range only (emits -bit-range). "
            "Mutually exclusive with bit. Omit both to inject the whole signal."
        ),
    )

    @field_validator("path")
    @classmethod
    def _check_injectable_path(cls, v: str) -> str:
        return _validate_injectable_path(v)

    @model_validator(mode="after")
    def _check_bitsel(self) -> CombinationSignal:
        # Bound check against width happens in the campaign builder, since width
        # may be inherited from a matching target.
        _validate_bitsel(self.bit, self.bit_range)
        return self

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

    @model_validator(mode="after")
    def _distinct_signal_names(self) -> FaultCombination:
        # The Verilator extension cannot inject the same signal NAME more than
        # once in a single run, even across different instances. So every
        # signal in a combination must have a distinct leaf name.
        names = [s.path.split(".")[-1] for s in self.signals]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            raise ValueError(
                f"combination contains signals that share the same name "
                f"({', '.join(dupes)}); the Verilator extension cannot inject "
                f"the same signal name twice in one run, even across instances. "
                f"Use signals with distinct names per combination."
            )
        return self

# ---------------------------------------------------------------------------
# Simulation – Fault Injection – Random generation
# ---------------------------------------------------------------------------
class RandomConfig(BaseModel):
    """
    Tunables for the --random-* / --fill-* CLI flags.

    Defaults are sensible for most designs; every value can be overridden in
    [simulation.fault_injection.random].
    """
    internal_only: bool = Field(
        default=True,
        description="Only pick internal signals (direction NONE). False also allows ports.",
    )
    kind: RandomKind | None = Field(
        default=None,
        description=(
            "What to generate when depth='random': signals | combs | mix. "
            "Defaults to 'signals' if omitted. Overridden by --random-* flags."
        ),
    )
    count: Annotated[int, Field(ge=1)] | None = Field(
        default=None,
        description=(
            "How many items to generate when depth='random'. Required for "
            "depth='random' unless a --random-* flag supplies it."
        ),
    )
    fault_types: list[FaultType] = Field(
        default_factory=lambda: [
            FaultType.BIT_FLIP, FaultType.STUCK_AT_0, FaultType.STUCK_AT_1
        ],
        description="Pool of fault types a random signal is drawn from.",
    )
    min_window: Annotated[int, Field(ge=1)] = Field(
        default=1,
        description="Minimum random time-window length (cycles).",
    )
    max_window: Annotated[int, Field(ge=0)] = Field(
        default=0,
        description="Maximum random time-window length. 0 = whole simulation (timeout_cycles).",
    )
    min_combo_size: Annotated[int, Field(ge=2)] = Field(
        default=2,
        description="Minimum signals per random combination.",
    )
    max_combo_size: Annotated[int, Field(ge=2, le=4)] = Field(
        default=4,
        description="Maximum signals per random combination (capped at 4 for now).",
    )

    @model_validator(mode="after")
    def _check_ranges(self) -> RandomConfig:
        if self.max_window != 0 and self.max_window < self.min_window:
            raise ValueError(
                f"random.max_window ({self.max_window}) must be >= "
                f"min_window ({self.min_window}), or 0 for whole simulation."
            )
        if self.max_combo_size < self.min_combo_size:
            raise ValueError(
                f"random.max_combo_size ({self.max_combo_size}) must be >= "
                f"min_combo_size ({self.min_combo_size})."
            )
        return self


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
    random: RandomConfig = Field(
        default_factory=RandomConfig,
        description="Tunables for --random-* / --fill-* random generation.",
    )

    # NOTE: the "custom depth needs at least one target/combination" check is
    # enforced in build_campaign(), not here, because --random-* flags (and
    # depth='random') legitimately start from an empty targets list and inject
    # generated targets before build_campaign runs. build_campaign still runs
    # before the golden verilation in the manual path, so the error stays fast.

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