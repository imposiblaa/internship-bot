"""Load and validate the YAML files in the data directory."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from .schemas import Interests, Profile

M = TypeVar("M", bound=BaseModel)


class ConfigError(Exception):
    pass


def data_dir() -> Path:
    return Path(os.environ.get("INTERNBOT_DATA", "data")).resolve()


def load_yaml(path: Path, model: type[M]) -> M:
    if not path.is_file():
        raise ConfigError(f"{path}: not found")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from e
    try:
        return model.model_validate(raw if raw is not None else {})
    except ValidationError as e:
        lines = [f"{path.name}: {'.'.join(map(str, err['loc'])) or '<root>'}: {err['msg']}"
                 for err in e.errors()]
        raise ConfigError("\n".join(lines)) from None


def load_profile(root: Path | None = None) -> Profile:
    return load_yaml((root or data_dir()) / "profile.yaml", Profile)


def load_interests(root: Path | None = None) -> Interests:
    return load_yaml((root or data_dir()) / "interests.yaml", Interests)
