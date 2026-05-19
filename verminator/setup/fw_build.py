"""
verminator.setup.fw_build
~~~~~~~~~~~~~~~~~~~~~~~~~
Builds the firmware before simulation if ``input.sw.build_firmware = true``.
 
Build system
------------
Currently supports ``make`` as the default build system.
CMake and custom build commands are stubbed and will raise
``NotImplementedError`` until implemented.
 
Resolution order for the toolchain
------------------------------------
1. ``input.sw.toolchain_path`` from config  (explicit override)
2. Cross-compiler on ``$PATH`` via ``<crosscompile>-gcc``
 
Output
------
The firmware binary is built inside ``fw_src_dir`` by the build system.
Verminator does not prescribe a specific output path – the build system
is responsible for placing the binary. The result contains the
``fw_src_dir`` so downstream steps can locate artefacts.
 
Future extensions
-----------------
- cmake support
- Custom build command from config
- Explicit firmware binary path in config
- Copy firmware binary to ``01_golden/`` for archiving
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from verminator.config.models import VerminatorConfig

# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------
@dataclass
class FwBuildResult:
    """Outcome of the firmware build step."""
    success: bool
    fw_src_dir: Path | None = None
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0
    errors: list[str] = field(default_factory=list)
    skipped: bool = False # True when build_firmware == false

    def __str__(self) -> str:
        if self.skipped:
            return "FwBuildResult(SKIPPED)"
        status = "OK" if self.success else "FAIL"
        return f"FwBuildResult({status}, rc={self.returncode})"

# ---------------------------------------------------------------------------
# Toolchain resolution
# ---------------------------------------------------------------------------
def resolve_toolchain(toolchain_path: Path | None, crosscompile: str | None) -> Path | None:
    """
    Locate the cross-compiler and return its directory.
 
    Resolution order
    ----------------
    1. Explicit ``toolchain_path`` from config
    2. ``<crosscompile>-gcc`` on ``$PATH``
 
    Returns None if no cross-compiler is needed (native build).
 
    Raises
    ------
    FileNotFoundError
        If ``toolchain_path`` is set but does not exist, or if
        ``crosscompile`` is set but the compiler cannot be found.
    """
    if toolchain_path is not None:
        p = Path(toolchain_path)
        if not p.is_dir():
            raise FileNotFoundError(
                f"toolchain_path set in config but directory not found: {p}"
            )
        return p
    
    if crosscompile is not None:
        compiler = shutil.which(f"{crosscompile}-gcc")
        if compiler:
            return Path(compiler).parent
        raise FileNotFoundError(
            f"Cross-compiler '{crosscompile}-gcc' not found on $PATH. "
            f"Set toolchain_path in config or add the toolchain to $PATH."
        )
    
    return None # native build - no toolchain path needed

def _build_env(toolchain_dir: Path | None, crosscompile: str | None) -> dict[str, str]:
    """
    Build the environment for the build command.
 
    Prepends ``toolchain_dir`` to ``$PATH`` and sets ``CROSS_COMPILE``
    so Makefiles can pick it up automatically.
    """
    env = os.environ.copy()

    if toolchain_dir is not None:
        env["PATH"] = f"{toolchain_dir}:{env.get('PATH', '')}"
    
    if crosscompile is not None:
        env["CROSS_COMPILE"] = f"{crosscompile}-"

    return env

# ---------------------------------------------------------------------------
# Build system implementations
# ---------------------------------------------------------------------------
def _build_with_make(
        fw_src_dir: Path,
        env: dict[str, str],
        timeout: int = 300,
) -> tuple[int, str, str]:
    """
    Run ``make`` in ``fw_src_dir``.
 
    Returns
    -------
    (returncode, stdout, stderr)
    """
    cmd = ["make"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=fw_src_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", "make not found – install build-essential or equivalent."
    except subprocess.TimeoutExpired:
        return 124, "", f"Firmware build timed out after {timeout}s."
    
def _build_with_custom(
        fw_src_dir: Path,
        env: dict[str, str],
) -> tuple[int, str, str]:
    raise NotImplementedError(
        "Custom firmware build commands are not yet implemented. "
        "Use make or set build_firmware=false and build manually."
    )

# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def build_firmware(
        cfg: VerminatorConfig,
        *,
        mock: bool = False,
) -> FwBuildResult:
    """
    Build the firmware if ``input.sw.build_firmware = true``.
 
    Parameters
    ----------
    cfg:
        Fully validated Verminator configuration.
    mock:
        Skip all subprocess calls and return a synthetic success.
 
    Returns
    -------
    FwBuildResult
        ``skipped=True`` when ``build_firmware=false`` in config.
    """
    sw = cfg.input.sw

    # Nothing to do if firmware build is disabled
    if not sw.build_firmware:
        return FwBuildResult(success=True, skipped=True)
    
    fw_src_dir = Path(sw.fw_src_dir)

    if not fw_src_dir.is_dir():
        return FwBuildResult(
            success=False,
            errors=[f"fw_src_dir does not exist: {fw_src_dir}"],
        )
    
    # Resolve toolchain
    try:
        toolchain_dir = resolve_toolchain(sw.toolchain_path, sw.crosscompile)
    except FileNotFoundError as exc:
        return FwBuildResult(success=False, errors=[str(exc)])
    
    env = _build_env(toolchain_dir, sw.crosscompile)

    print(f"[verminator] Building firmware in : {fw_src_dir}")
    if sw.crosscompile:
        print(f"[verminator] Cross-compiler       : {sw.crosscompile}")
    if toolchain_dir:
        print(f"[verminator] Toolchain dir        : {toolchain_dir}")

    # Mock mode
    if mock:
        print("[verminator] Mock mode – skipping firmware build.")
        return FwBuildResult(success=True, fw_src_dir=fw_src_dir)
    
    # Build - currently only make is supported
    try:
        rc, stdout, stderr = _build_with_make(fw_src_dir, env)
    except NotImplementedError as exc:
        return FwBuildResult(success=False, errors=[str(exc)])
    
    if rc != 0:
        return FwBuildResult(
            success=False,
            fw_src_dir=fw_src_dir,
            stdout=stdout,
            stderr=stderr,
            returncode=rc,
            errors=[
                f"Firmware build failed (rc={rc})",
                stderr,
            ],
        )
    
    print(f"[verminator] Firmware build OK")
    return FwBuildResult(
        success=True,
        fw_src_dir=fw_src_dir,
        stdout=stdout,
        stderr=stderr,
        returncode=rc,
    )