"""SimplifyJobs internship list, read from the structured listings.json it ships."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from ..models import Posting
from ..schemas.interests import SimplifySource
from ._util import http_url, iso_from_epoch, s, str_list

log = logging.getLogger(__name__)

SOURCE = "simplify"
LISTINGS_URL = "https://raw.githubusercontent.com/{repo}/{branch}/.github/scripts/listings.json"


@dataclass
class FetchResult:
    postings: list[Posting] | None  # None = unchanged since last run (HTTP 304)
    etag: str | None


def fetch(client: httpx.Client, cfg: SimplifySource, etag: str | None) -> FetchResult:
    url = LISTINGS_URL.format(repo=cfg.repo, branch=cfg.branch)
    headers = {"If-None-Match": etag} if etag else {}
    r = client.get(url, headers=headers)
    if r.status_code == 304:
        return FetchResult(None, etag)
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        raise ValueError("listings.json: expected a JSON array")
    return FetchResult(parse(data), r.headers.get("etag"))


def parse(items: list[Any]) -> list[Posting]:
    out, bad = [], 0
    for it in items:
        p = _parse_one(it) if isinstance(it, dict) else None
        if p is None:
            bad += 1
        else:
            out.append(p)
    if bad:
        log.warning("simplify: skipped %d malformed listings", bad)
    return out


def _parse_one(it: dict) -> Posting | None:
    ext_id, company, title, url = s(it.get("id"), 100), s(it.get("company_name"), 200), \
        s(it.get("title")), http_url(it.get("url"))
    if not (ext_id and company and title and url):
        return None
    sponsorship = s(it.get("sponsorship"), 100)
    return Posting(
        source=SOURCE,
        external_id=ext_id,
        company=company,
        title=title,
        url=url,
        active=it.get("active") is True and it.get("is_visible", True) is not False,
        locations=str_list(it.get("locations")),
        terms=tuple(t for t in str_list(it.get("terms")) if t.upper() != "N/A"),
        degrees=str_list(it.get("degrees")),
        sponsorship=None if sponsorship in (None, "Other") else sponsorship,
        category=s(it.get("category"), 100),
        posted_at=iso_from_epoch(it.get("date_posted")),
    )
