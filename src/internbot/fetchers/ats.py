"""Public job-board APIs for Greenhouse, Lever and Ashby.

Boards list every opening at the company, so only internship-like postings
are kept (title says intern/co-op, or the ATS marks the job as an internship).
"""

from __future__ import annotations

import re
from typing import Any, Callable

import httpx

from ..models import Posting
from ..schemas.interests import WatchlistEntry
from ..text import clean_text, html_to_text
from ._util import http_url, iso_from_epoch, s

INTERN_RE = re.compile(r"\b(?:intern|internship|interns|co-?op|apprentice(?:ship)?)\b", re.I)

BOARD_URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}


def source_name(entry: WatchlistEntry) -> str:
    return f"{entry.ats}:{entry.slug.lower()}"


def is_internship(title: str, kind: str | None = None) -> bool:
    return bool(INTERN_RE.search(title) or (kind and INTERN_RE.search(kind)))


def fetch_board(client: httpx.Client, entry: WatchlistEntry) -> list[Posting]:
    r = client.get(BOARD_URLS[entry.ats].format(slug=entry.slug))
    r.raise_for_status()
    return PARSERS[entry.ats](r.json(), entry.company, source_name(entry))


def parse_greenhouse(data: Any, company: str, source: str) -> list[Posting]:
    out = []
    for j in _jobs(data, "jobs"):
        p = greenhouse_job(j, company, source)
        if p and is_internship(p.title):
            out.append(p)
    return out


def greenhouse_job(j: dict, company: str, source: str) -> Posting | None:
    ext_id, title, url = s(j.get("id"), 50), s(j.get("title")), http_url(j.get("absolute_url"))
    if not (ext_id and title and url):
        return None
    locs = []
    if isinstance(j.get("location"), dict):
        locs.append(s(j["location"].get("name"), 200))
    for o in j.get("offices") or []:
        if isinstance(o, dict):
            locs.append(s(o.get("location") or o.get("name"), 200))
    return Posting(
        source=source, external_id=ext_id, company=company, title=title, url=url,
        locations=_uniq(locs), description=html_to_text(_str(j.get("content"))),
        posted_at=s(j.get("first_published") or j.get("updated_at"), 40),
    )


def parse_lever(data: Any, company: str, source: str) -> list[Posting]:
    out = []
    for j in data if isinstance(data, list) else []:
        p = lever_job(j, company, source) if isinstance(j, dict) else None
        cats = j.get("categories") if isinstance(j, dict) else None
        kind = s(cats.get("commitment"), 100) if isinstance(cats, dict) else None
        if p and is_internship(p.title, kind):
            out.append(p)
    return out


def lever_job(j: dict, company: str, source: str) -> Posting | None:
    ext_id, title, url = s(j.get("id"), 100), s(j.get("text")), http_url(j.get("hostedUrl"))
    if not (ext_id and title and url):
        return None
    cats = j.get("categories") if isinstance(j.get("categories"), dict) else {}
    locs = [s(cats.get("location"), 200)]
    locs += [s(x, 200) for x in cats.get("allLocations") or [] if isinstance(x, str)]
    parts = [_str(j.get("descriptionPlain"))]
    for lst in j.get("lists") or []:
        if isinstance(lst, dict):
            parts += [_str(lst.get("text")), html_to_text(_str(lst.get("content")))]
    parts.append(_str(j.get("additionalPlain")))
    return Posting(
        source=source, external_id=ext_id, company=company, title=title, url=url,
        locations=_uniq(locs), description=clean_text("\n".join(p for p in parts if p)),
        posted_at=iso_from_epoch(j.get("createdAt"), millis=True),
    )


def parse_ashby(data: Any, company: str, source: str) -> list[Posting]:
    out = []
    for j in _jobs(data, "jobs"):
        if j.get("isListed") is False:
            continue
        p = ashby_job(j, company, source)
        if p and is_internship(p.title, s(j.get("employmentType"), 50)):
            out.append(p)
    return out


def ashby_job(j: dict, company: str, source: str) -> Posting | None:
    url = http_url(j.get("jobUrl"))
    ext_id, title = s(j.get("id"), 100) or url, s(j.get("title"))
    if not (ext_id and title and url):
        return None
    locs = [s(j.get("location"), 200)]
    locs += [s(x.get("location"), 200) for x in j.get("secondaryLocations") or [] if isinstance(x, dict)]
    if j.get("isRemote") is True:
        locs.append("Remote")
    desc = clean_text(_str(j.get("descriptionPlain"))) or html_to_text(_str(j.get("descriptionHtml")))
    return Posting(
        source=source, external_id=ext_id, company=company, title=title, url=url,
        locations=_uniq(locs), description=desc, posted_at=s(j.get("publishedAt"), 40),
    )


PARSERS: dict[str, Callable[[Any, str, str], list[Posting]]] = {
    "greenhouse": parse_greenhouse, "lever": parse_lever, "ashby": parse_ashby,
}


def _jobs(data: Any, key: str) -> list[dict]:
    jobs = data.get(key) if isinstance(data, dict) else None
    return [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def _uniq(xs: list[str | None]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(x for x in xs if x))
