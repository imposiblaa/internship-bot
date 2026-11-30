"""profile.yaml: the ONLY source for factual application fields.

Every leaf is optional. A missing value is not an error: it means "leave the
form field blank and flag it" (CLAUDE.md rule 3). `missing_fields()` lists them.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, Field, HttpUrl, model_validator

from ._base import Slug, Strict, YearMonth, scan_for_sensitive

Email = Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
Phone = Annotated[str, Field(pattern=r"^\+?[0-9 ()./-]{7,20}$")]

# In EEO fields, this value means "pick the form's decline-to-answer option".
DECLINE = "decline"


class ClassStanding(StrEnum):
    freshman = "freshman"
    sophomore = "sophomore"
    junior = "junior"
    senior = "senior"


class MajorStatus(StrEnum):
    declared = "declared"
    intended = "intended"


class Identity(Strict):
    first_name: str | None = None
    last_name: str | None = None
    preferred_name: str | None = None
    pronouns: str | None = None
    email: Email | None = None
    phone: Phone | None = None


class Address(Strict):
    street: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None


class Education(Strict):
    school: str | None = None
    degree: str | None = None  # e.g. "BS"
    major: str | None = None  # e.g. "Electrical & Computer Engineering"
    major_status: MajorStatus | None = None
    minor: str | None = None
    class_standing: ClassStanding | None = None
    expected_graduation: YearMonth | None = None
    gpa: Annotated[float, Field(ge=0, le=5)] | None = None
    gpa_scale: Annotated[float, Field(gt=0, le=5)] | None = None

    @model_validator(mode="after")
    def _gpa_within_scale(self) -> Education:
        if self.gpa is not None and self.gpa_scale is not None and self.gpa > self.gpa_scale:
            raise ValueError("gpa is larger than gpa_scale")
        return self


class WorkAuthorization(Strict):
    us_authorized: bool | None = None
    requires_sponsorship_now: bool | None = None
    requires_sponsorship_future: bool | None = None


class Logistics(Strict):
    willing_to_relocate: bool | None = None
    earliest_start: date | None = None
    latest_end: date | None = None


class Links(Strict):
    github: HttpUrl | None = None
    linkedin: HttpUrl | None = None
    portfolio: HttpUrl | None = None


class EEO(Strict):
    """Default answers to voluntary self-ID questions.

    Free text matched against each form's options at fill time; "decline"
    selects the decline option. If no option matches, the field is left blank
    and flagged. Never guessed.
    """

    gender: str | None = None
    race_ethnicity: str | None = None
    hispanic_latino: str | None = None
    veteran_status: str | None = None
    disability_status: str | None = None
    sexual_orientation: str | None = None
    transgender: str | None = None


# Short factual answers ("how did you hear about us", etc.). Capped at 200 chars
# so this can't become a back door for long-form prose.
ShortAnswer = Annotated[str, Field(min_length=1, max_length=200)]


class Profile(Strict):
    version: int = Field(1, ge=1, le=1)
    identity: Identity = Identity()
    address: Address = Address()
    education: Education = Education()
    work_authorization: WorkAuthorization = WorkAuthorization()
    logistics: Logistics = Logistics()
    links: Links = Links()
    eeo: EEO = EEO()
    short_answers: dict[Slug, ShortAnswer | None] = {}

    @model_validator(mode="before")
    @classmethod
    def _no_sensitive_data(cls, data: Any) -> Any:
        scan_for_sensitive(data)
        return data

    def missing_fields(self) -> list[str]:
        """Dotted paths of every unset factual field (to be flagged, never guessed)."""
        return _missing(self, "")


def _missing(model: BaseModel, prefix: str) -> list[str]:
    out: list[str] = []
    for name in type(model).model_fields:
        value = getattr(model, name)
        path = f"{prefix}{name}"
        if isinstance(value, BaseModel):
            out.extend(_missing(value, path + "."))
        elif value is None:
            out.append(path)
        elif isinstance(value, dict):
            out.extend(f"{path}.{k}" for k, v in value.items() if v is None)
    return out
