"""answers/*.md: front matter for Colin's own long answers.

This module only parses and validates. Nothing here writes or edits answer text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import Field, model_validator

from ._base import Slug, Strict, scan_for_sensitive

_FRONT_MATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.DOTALL)


class AnswerMeta(Strict):
    prompt: Annotated[str, Field(min_length=1)]
    tags: list[Slug] = []
    words: Annotated[int, Field(ge=0)]
    written_for: str | None = None
    derived_from: str | None = None  # id (filename stem) of the source answer

    @model_validator(mode="before")
    @classmethod
    def _no_sensitive_data(cls, data: Any) -> Any:
        scan_for_sensitive(data)
        return data


@dataclass(frozen=True)
class AnswerFile:
    id: str
    meta: AnswerMeta
    body: str
    warnings: tuple[str, ...]


def word_count(text: str) -> int:
    return len(text.split())


def parse_answer(path: Path) -> AnswerFile:
    raw = path.read_text(encoding="utf-8")
    m = _FRONT_MATTER.match(raw)
    if not m:
        raise ValueError(f"{path.name}: missing '---' front matter block")
    meta = AnswerMeta.model_validate(yaml.safe_load(m.group(1)) or {})
    body = m.group(2).strip()
    warnings = []
    actual = word_count(body)
    if actual != meta.words:
        warnings.append(f"front matter says {meta.words} words, body has {actual}")
    if meta.derived_from == path.stem:
        raise ValueError(f"{path.name}: derived_from points at itself")
    return AnswerFile(id=path.stem, meta=meta, body=body, warnings=tuple(warnings))
