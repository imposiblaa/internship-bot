"""Shared building blocks for the YAML schemas."""

from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

# Unknown keys are errors: a typo in profile.yaml must fail loudly, not be ignored.
class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


Slug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$", max_length=64)]
YearMonth = Annotated[str, Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]


# --- Sensitive-data guard (CLAUDE.md: never store passwords, SSNs, bank details) ---

_FORBIDDEN_KEY_PARTS = (
    "password", "passwd", "passphrase", "ssn", "social_security", "bank",
    "routing", "account_number", "iban", "credit_card", "card_number", "cvv",
    "secret", "api_key", "token",
)
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b|\b\d{9}\b")


class SensitiveDataError(ValueError):
    pass


def scan_for_sensitive(data: Any, path: str = "") -> None:
    """Reject any key name or value that looks like a secret, SSN or bank detail.

    Runs on the raw parsed YAML before model validation, so it also catches
    values hidden under keys the schema would reject anyway.
    """
    if isinstance(data, dict):
        for k, v in data.items():
            key = str(k).lower()
            here = f"{path}.{k}" if path else str(k)
            if any(part in key for part in _FORBIDDEN_KEY_PARTS):
                raise SensitiveDataError(
                    f"{here}: key looks like a password/SSN/bank/secret field; "
                    "these must never be stored in data files"
                )
            scan_for_sensitive(v, here)
    elif isinstance(data, list):
        for i, v in enumerate(data):
            scan_for_sensitive(v, f"{path}[{i}]")
    elif isinstance(data, str) and _SSN_RE.search(data):
        raise SensitiveDataError(f"{path}: value looks like an SSN; remove it")
