"""The answer library: answers/*.md are the source of truth; this reads and writes them.

Writes come from exactly two places, both carrying Colin's words:
- the Answer library screen, where Colin edits or adds his own text
- workflow.approve_*, after Colin approves text for a question (his own, or an
  adaptation that passed adapt_guard)

Nothing in here generates text.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from .schemas.answer import AnswerFile, AnswerMeta, parse_answer, word_count

ANSWER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
_SSN_LIKE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b|\b\d{9}\b")


class LibraryError(Exception):
    pass


def slugify(s: str, max_len: int = 40) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return out[:max_len].strip("-") or "answer"


def safe_prompt(prompt: str) -> str:
    """Prompts come from application pages. Keep them out of the SSN guard's way."""
    return _SSN_LIKE.sub("[number]", " ".join(prompt.split()))[:1000]


@dataclass
class Library:
    root: Path  # the answers/ directory

    def load(self) -> tuple[list[AnswerFile], list[str]]:
        """All parseable answers plus one error string per bad file."""
        answers, errors = [], []
        if not self.root.is_dir():
            return answers, errors
        for path in sorted(self.root.glob("*.md")):
            try:
                answers.append(parse_answer(path))
            except Exception as e:  # noqa: BLE001 - one bad file mustn't hide the rest
                errors.append(f"{path.name}: {e}")
        return answers, errors

    def path_for(self, answer_id: str) -> Path:
        if not ANSWER_ID.match(answer_id):
            raise LibraryError(f"invalid answer id: {answer_id!r}")
        return self.root / f"{answer_id}.md"

    def get(self, answer_id: str) -> AnswerFile:
        path = self.path_for(answer_id)
        if not path.is_file():
            raise LibraryError(f"no such answer: {answer_id}")
        return parse_answer(path)

    def find_by_body(self, body: str) -> AnswerFile | None:
        target = body.strip()
        for a in self.load()[0]:
            if a.body == target:
                return a
        return None

    def _write(self, path: Path, meta: AnswerMeta, body: str) -> None:
        front = yaml.safe_dump(meta.model_dump(exclude_none=True), sort_keys=False,
                               allow_unicode=True, width=1000)
        text = f"---\n{front}---\n{body.strip()}\n"
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        parse_answer(path)  # round-trip check

    def create(self, *, base_id: str, body: str, prompt: str, tags: list[str] | None = None,
               written_for: str | None = None, derived_from: str | None = None) -> str:
        body = body.strip()
        if not body:
            raise LibraryError("answer text is empty")
        meta = AnswerMeta(prompt=safe_prompt(prompt) or "(no prompt)", tags=tags or [],
                          words=word_count(body), written_for=written_for,
                          derived_from=derived_from)
        base = slugify(base_id, 80)
        answer_id, n = base, 2
        while self.path_for(answer_id).exists():
            answer_id, n = f"{base}-{n}", n + 1
        self._write(self.path_for(answer_id), meta, body)
        return answer_id

    def update(self, answer_id: str, *, body: str, prompt: str, tags: list[str],
               written_for: str | None) -> None:
        old = self.get(answer_id)
        body = body.strip()
        if not body:
            raise LibraryError("answer text is empty")
        meta = AnswerMeta(prompt=prompt.strip() or old.meta.prompt, tags=tags,
                          words=word_count(body), written_for=written_for or None,
                          derived_from=old.meta.derived_from)
        self._write(self.path_for(answer_id), meta, body)
