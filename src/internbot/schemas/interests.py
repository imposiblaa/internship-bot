"""interests.yaml: what to look for, what to drop, where to look."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from ._base import Slug, Strict, scan_for_sensitive

Keyword = Annotated[str, Field(min_length=1, max_length=80)]


class ResearchDepth(StrEnum):
    light = "light"
    standard = "standard"
    deep = "deep"


class InterestGroup(Strict):
    """A named interest. The scorer reports matches by `name`."""

    name: Slug
    keywords: Annotated[list[Keyword], Field(min_length=1)]


class Season(Strict):
    term: Literal["summer", "fall", "winter", "spring"]
    year: Annotated[int, Field(ge=2020, le=2100)]


class DealBreakers(Strict):
    """Hard filters applied in code by the prefilter. No Claude call is spent on these."""

    # Case-insensitive whole-word match against the posting title.
    title_terms: list[Keyword] = []
    # Degree levels you DON'T have; postings requiring only these are dropped.
    degree_levels: list[Literal["masters", "phd", "mba"]] = []
    # Case-insensitive substring match against every listed location.
    # A posting is dropped only if ALL of its locations are excluded.
    locations_excluded: list[Keyword] = []
    companies_excluded: list[Keyword] = []
    # Exact (case-insensitive) match on the source's category, e.g. Simplify's
    # "Product", "Quant", "AI/ML/Data". Postings without a category are kept.
    categories_excluded: list[Keyword] = []
    # Drop postings that say they don't sponsor, only if profile says you need it.
    drop_no_sponsorship_if_needed: bool = True


class Locations(Strict):
    """Soft preferences, passed to the scorer. Hard exclusions live in deal_breakers."""

    preferred: list[Keyword] = []
    allow_remote: bool = True


class Scoring(Strict):
    min_fit_score: Annotated[int, Field(ge=0, le=100)] = 60
    stretch_min: Annotated[int, Field(ge=0, le=100)] = 40
    near_miss_samples_per_week: Annotated[int, Field(ge=0, le=10)] = 3
    max_postings_per_run: Annotated[int, Field(ge=1, le=1000)] = 150
    concurrency: Annotated[int, Field(ge=1, le=8)] = 3
    model: Annotated[str, Field(pattern=r"^[A-Za-z0-9._\[\]-]+$")] | None = None  # None -> CLI default
    research_depth_default: ResearchDepth = ResearchDepth.light
    # Company research runs (web search, so they cost more) allowed per rolling 24 hours.
    research_runs_per_day: Annotated[int, Field(ge=0, le=50)] = 5

    @model_validator(mode="after")
    def _ordered(self) -> Scoring:
        if self.stretch_min >= self.min_fit_score:
            raise ValueError("stretch_min must be below min_fit_score")
        return self


class WatchlistEntry(Strict):
    company: Annotated[str, Field(min_length=1, max_length=120)]
    ats: Literal["greenhouse", "lever", "ashby"]
    # Board slug as it appears in the ATS URL; goes into a URL so it's constrained.
    slug: Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")]
    research_depth: ResearchDepth | None = None


class SimplifySource(Strict):
    enabled: bool = True
    repo: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")] = (
        "SimplifyJobs/Summer2027-Internships"
    )
    branch: Annotated[str, Field(pattern=r"^[A-Za-z0-9_./-]+$")] = "dev"


class Sources(Strict):
    simplify: SimplifySource = SimplifySource()


class Interests(Strict):
    version: int = Field(1, ge=1, le=1)
    core: Annotated[list[InterestGroup], Field(min_length=1)]
    stretch: list[InterestGroup] = []
    nice_to_have: list[Keyword] = []
    deal_breakers: DealBreakers = DealBreakers()
    locations: Locations = Locations()
    seasons: Annotated[list[Season], Field(min_length=1)]
    scoring: Scoring = Scoring()
    watchlist: list[WatchlistEntry] = []
    sources: Sources = Sources()

    @model_validator(mode="before")
    @classmethod
    def _no_sensitive_data(cls, data: Any) -> Any:
        scan_for_sensitive(data)
        return data

    @model_validator(mode="after")
    def _unique(self) -> Interests:
        names = [g.name for g in (*self.core, *self.stretch)]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"interest names must be unique across core and stretch: {sorted(dupes)}")
        boards = [(w.ats, w.slug.lower()) for w in self.watchlist]
        dupes_b = {b for b in boards if boards.count(b) > 1}
        if dupes_b:
            raise ValueError(f"duplicate watchlist boards: {sorted(dupes_b)}")
        return self

    def interest_names(self) -> list[str]:
        return [g.name for g in (*self.core, *self.stretch)]
