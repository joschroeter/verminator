import json5
from jsonschema import validate, ValidationError
from pathlib import Path

SCHEMA_PATH = Path(__file__).resolve().parent.parent.parent / "schema" / "config.schema.json"

class ConfigError(Exception):
    pass

def load_config(config_path: str) -> dict:
    config_file = Path(config_path)

    if not config_file.exists():
        raise ConfigError(f"Configuration file {config_path} does not exist.")
    
    if config_file.suffix != '.json':
        raise ConfigError("Only Json configuration files are supported.")
    
    try:
        with open(config_file, 'r') as f:
            config_data = json5.load(f)
    except json5.JSONDecodeError as e:
        raise ConfigError(f"Error parsing JSON configuration file: {e}")
    
    return config_data
    
def validate_config(config: dict):
    required_section = ["input", "simulation"]

    for section in required_section:
        if section not in config:
            raise ConfigError(f"Missing required configuration section: {section}")
        
def validate_schema(cfg: dict):
    with SCHEMA_PATH.open('r', encoding='utf-8') as f:
        schema = json5.load(f)
        
    try:
        validate(instance=cfg, schema=schema)
    except ValidationError as e:
        raise ConfigError(f"Configuration schema validation failed: {e.message}") 