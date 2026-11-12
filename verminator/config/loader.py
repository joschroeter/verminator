"""
verminator.config.loader
~~~~~~~~~~~~~~~~~~~~~~~~
Loads and validates a verminatorConfig.toml file into a VerminatorConfig.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

from pydantic import ValidationError

from .models import VerminatorConfig

def load_config(path: str | Path) -> VerminatorConfig:
    """
    Parse *path* as TOML and validate it against the VerminatorConfig.

    Raises
    ------
    FileNotFoundError
        If the config file does not exist.
    tomllib.TOMLDecodeError
        If the file is not valid TOML.
    SystemExit
        On Pydantic validation errors - prints a human-readable error summary
        and exits so the CLI gets a clean error message
    """
    config_path = Path(path)
    
    if not config_path.is_file():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    
    with config_path.open("rb") as f:
        raw = tomllib.load(f)
    
    try:
        return VerminatorConfig.model_validate(raw)
    except ValidationError as exc:
        _pretty_validation_error(exc, config_path)
        sys.exit(1)

def _pretty_validation_error(exc: ValidationError, config_path: Path) -> None:
    """Print a readable summary of Pydantic validation errors."""
    print(f"\n[VERMINATOR] Config error in '{config_path}':\n", file=sys.stderr)
    for err in exc.errors():
        loc = " -> ".join(str(p) for p in err["loc"])
        msg = err["msg"]
        print(f" • {loc}: {msg}", file=sys.stderr)
    print(file=sys.stderr)