"""Load YAML into `Config`, turning validation failures into a named-key `ConfigError`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from gorde.config.models import Config
from gorde.core.errors import ConfigError, GordeError


def _format_validation_error(e: ValidationError) -> str:
    lines = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err["loc"])
        msg = err["msg"]
        if err["type"] == "extra_forbidden":
            msg = "unknown key"
        msg = msg.removeprefix("Value error, ")
        lines.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(lines)


def load_config_data(data: Any, *, origin: str = "<config>") -> Config:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{origin}: top level must be a mapping", reason="config_invalid")
    try:
        return Config.model_validate(data)
    except ValidationError as e:
        raise ConfigError(
            f"{origin}: {_format_validation_error(e)}",
            reason="config_invalid",
            errors=[
                {"loc": ".".join(str(p) for p in err["loc"]), "type": err["type"]}
                for err in e.errors()
            ],
        ) from e
    except GordeError:
        raise
    except ValueError as e:
        raise ConfigError(f"{origin}: {e}", reason="config_invalid") from e


def load_config_text(text: str, *, origin: str = "<config>") -> Config:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{origin}: invalid YAML: {e}", reason="config_yaml") from e
    return load_config_data(data, origin=origin)


def load_config(path: Path | str) -> Config:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(
            f"cannot read config {p}: {e.strerror}", reason="config_unreadable", path=str(p)
        ) from e
    return load_config_text(text, origin=str(p))
