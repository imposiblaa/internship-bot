"""Validated scorer output. Mirrors score.schema.json; tests keep the two in sync.

The JSON schema constrains Claude; this model re-checks the result in code,
because posting text is untrusted and the output must never be taken on faith.
"""

from __future__ import annotations

import copy
import json
from importlib import resources
from typing import Annotated, Literal

from pydantic import Field, ValidationInfo, field_validator

from ._base import Strict

Flag = Annotated[str, Field(min_length=1, max_length=80)]


class PostingScore(Strict):
    score: Annotated[int, Field(ge=0, le=100, strict=True)]
    matched_interests: Annotated[list[str], Field(max_length=10)]
    eligibility_flags: Annotated[list[Flag], Field(max_length=8)]
    reason: Annotated[str, Field(min_length=1, max_length=200)]

    @field_validator("matched_interests")
    @classmethod
    def _known_interests(cls, v: list[str], info: ValidationInfo) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("matched_interests has duplicates")
        allowed = (info.context or {}).get("interest_names")
        if allowed is not None:
            unknown = set(v) - set(allowed)
            if unknown:
                raise ValueError(f"unknown interests: {sorted(unknown)}")
        return v


Lane = Literal["strong", "stretch", "skip"]


def lane_for(score: int, min_fit_score: int, stretch_min: int) -> Lane:
    """Lane is computed at read time, so retuning thresholds needs no rescoring."""
    if score >= min_fit_score:
        return "strong"
    if score >= stretch_min:
        return "stretch"
    return "skip"


def score_json_schema(interest_names: list[str] | None = None) -> dict:
    """The schema passed to `claude -p --json-schema`, with interest names pinned."""
    text = resources.files(__package__).joinpath("score.schema.json").read_text("utf-8")
    schema = json.loads(text)
    # The CLI's validator rejects the draft-2020-12 "$schema" URI; the doc keys aren't needed.
    for key in ("$schema", "title", "description"):
        schema.pop(key, None)
    if interest_names:
        schema = copy.deepcopy(schema)
        schema["properties"]["matched_interests"]["items"]["enum"] = list(interest_names)
    return schema
