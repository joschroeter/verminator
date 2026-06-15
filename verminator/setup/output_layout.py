"""
verminator.output_layout
~~~~~~~~~~~~~~~~~~~~~~~~
Single source of truth for Verminator's output directory structure.
 
Layout
------
    <base_dir>/
        01_golden/      – Golden simulation outputs (Verilator build, netlist JSON, ...)
        02_generate/    – Generated files (.vlt config, faultModel.cpp, ...)
        03_hooked/      – DPI-hooked Verilator build
        04_simulation/  – FI simulation run outputs (traces, logs, ...);
                          sub-directories are created by the C++ binary
 
Usage
-----
    from verminator.output_layout import RunLayout
 
    layout = RunLayout(base_dir=Path("results/my_run"))
    layout.create_all()
 
    print(layout.golden)      # results/my_run/01_golden
    print(layout.simulation)  # results/my_run/04_simulation
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

@dataclass
class RunLayout:
    """
    Represents the output directory structure for a single Verminator run.
 
    Parameters
    ----------
    base_dir:
        Root directory for this run, e.g. ``results/`` from the config.
        All sub-directories are relative to this.
    """

    base_dir: Path

    # ------------------------------------------------------------------
    # Top-level phase directories
    # ------------------------------------------------------------------
    @property
    def golden(self) -> Path:
        """01_golden/ - Golden simulation outputs"""
        return self.base_dir / "01_golden"
    
    @property
    def generate(self) -> Path:
        """02_generate/ - Generated files (.vlt config, faultModel.cpp, ...)"""
        return self.base_dir / "02_generate"
    
    @property
    def hooked(self) -> Path:
        """03_hooked/ - DPI-hooked Verilator build"""
        return self.base_dir / "03_hooked"
    
    @property
    def simulation(self) -> Path:
        """04_simulation/ - FI simulation run outputs (traces, logs, ...)"""
        return self.base_dir / "04_simulation"
    
    # ------------------------------------------------------------------
    # Sub-directories inside 01_golden/
    # ------------------------------------------------------------------
    @property
    def golden_build(self) -> Path:
        """01_golden/build/ - Verilator build outputs (e.g. obj_dir/)"""
        return self.golden / "build"

    # ------------------------------------------------------------------
    # Sub-directories inside 02_generate/
    # ------------------------------------------e------------------------
    @property
    def generate_vlt(self) -> Path:
        """02_generate/vlt/ - Generated .vlt config files"""
        return self.generate / "vlt"
    
    @property
    def generate_cpp(self) -> Path:
        """02_generate/cpp/ - Generated C++ files (e.g. faultModel.cpp)"""
        return self.generate / "cpp"
    
    # ------------------------------------------------------------------
    # Sub-directories inside 03_hooked/
    # ------------------------------------------------------------------
    @property
    def hooked_build(self) -> Path:
        """03_hooked/build/ - DPI-hooked Verilator build outputs (e.g. obj_dir/)"""
        return self.hooked / "build"
    
    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def create_all(self) -> None:
        """Create the full directory tree. Safe to call multiple times."""
        for d in self._all_dirs():
            d.mkdir(parents=True, exist_ok=True)
    
    def create_phase(self, phase: str) -> None:
        """
        Create only the directories for a specific phase.
 
        Parameters
        ----------
        phase:
            One of ``"golden"``, ``"generate"``, ``"hooked"``, ``"simulation"``.
 
        Raises
        ------
        ValueError
            If an unknown phase name is given.
        """
        phase_dirs: dict[str, list[Path]] = {
            "golden": [self.golden, self.golden_build],
            "generate": [self.generate, self.generate_vlt, self.generate_cpp],
            "hooked": [self.hooked, self.hooked_build],
            "simulation": [self.simulation],
        }
        if phase not in phase_dirs:
            raise ValueError(
                f"Unknown phase '{phase}'. "
                f"Valid phases: {list(phase_dirs.keys())}"
            )
        for d in phase_dirs[phase]:
            d.mkdir(parents=True, exist_ok=True)
    
    def waveform_file(self, filename: str) -> Path:
        """
        Return the full path for a golden waveform file inside
        ``04_simulation/golden/``.

        Example
        -------
            layout.waveform_file("golden.fst")
            # -> <base_dir>/04_simulation/golden/golden.fst
        """
        return self.simulation_golden / filename
 
    def simulation_run_dir(self, run_id: str | int) -> Path:
        """
        Return the sub-directory for a single simulation run.

        Works for both FI runs (e.g. "run_0042") and the golden run ("golden").

        Example
        -------
            layout.simulation_run_dir("run_0042")
            # → <base_dir>/04_simulation/run_0042
            layout.simulation_run_dir("golden")
            # → <base_dir>/04_simulation/golden
        """
        return self.simulation / str(run_id)

    @property
    def simulation_golden(self) -> Path:
        """04_simulation/golden/ – Golden run waveform and perf output."""
        return self.simulation / "golden"
 
    def _all_dirs(self) -> list[Path]:
        return [
            self.golden,
            self.golden_build,
            self.generate,
            self.generate_vlt,
            self.generate_cpp,
            self.hooked,
            self.hooked_build,
            self.simulation,
            self.simulation_golden,
        ]
 
    def __str__(self) -> str:
        lines = [f"RunLayout @ {self.base_dir}", ""]
        for d in self._all_dirs():
            rel = d.relative_to(self.base_dir)
            exists = "✓" if d.exists() else "·"
            lines.append(f"  {exists}  {rel}/")
        return "\n".join(lines)