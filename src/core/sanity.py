import os
import shutil
import subprocess
from pathlib import Path

class SanityError(Exception):
    pass

def check_verilator_path(verilator_path: str) -> None:
    """
    Returns path to verilator binary or raises SanityError
    """
    if(verilator_path):
        expanded = Path(os.path.expandvars(verilator_path)).expanduser()
        if expanded.is_file():
            return expanded.resolve()
        raise SanityError(f"Verilator binary not found at specified path: {verilator_path}")
    resolved = shutil.which("verilator")
    if resolved:
        return Path(resolved).resolve()
    raise SanityError("Verilator binary not found. Provide 'verilator_path' or add it to you PATH.")

def check_verilator_version(verilator_bin: Path, min_version="5.000"):
    result = subprocess.run([verilator_bin, "--version"], capture_output=True, text=True)
    if result.returncode != 0:
        raise SanityError("Failed to execute Verilator to get version.")
    
    version = result.stdout.strip().split()[1]
    if version < min_version:
        raise SanityError(f"Verilator version {version} < required {min_version}.")