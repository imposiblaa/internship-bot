"""Fill in descriptions for SimplifyJobs postings hosted on Greenhouse/Lever/Ashby/SmartRecruiters.

listings.json has no description, so scoring would see only a title. About a
fifth of listings link to one of these ATSs, whose public APIs have the text.
Only called for postings about to be scored.
"""

from __future__ import annotations

import logging
import re

import httpx

from ..models import Posting
from ..text import clean_text, html_to_text
from .ats import ashby_job, greenhouse_job, lever_job

log = logging.getLogger(__name__)

_GH = re.compile(r"^https?://(?:job-boards|boards)\.greenhouse\.io/([A-Za-z0-9._-]+)/jobs/(\d+)")
_LEVER = re.compile(r"^https?://jobs\.lever\.co/([A-Za-z0-9._-]+)/([0-9a-f-]{36})")
_ASHBY = re.compile(r"^https?://jobs\.ashbyhq\.com/([A-Za-z0-9._%-]+)/([0-9a-f-]{36})")
# /<company>/<id>, optionally followed by "-<title-slug>"
_SR = re.compile(r"^https?://(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9._-]+)/(\d+)(?![\w.])")
# jobAd.sections keys, in reading order; each is {"title": ..., "text": "<html>"}
_SR_SECTIONS = ("jobDescription", "qualifications", "additionalInformation", "companyDescription")


class Enricher:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client
        self._ashby_boards: dict[str, dict[str, dict]] = {}

    def description(self, p: Posting) -> str | None:
        try:
            return self._description(p.url)
        except (httpx.HTTPError, ValueError) as e:
            log.info("enrich failed for %s: %s", p.url, e)
            return None

    def _description(self, url: str) -> str | None:
        if m := _GH.match(url):
            r = self.client.get(f"https://boards-api.greenhouse.io/v1/boards/{m[1]}/jobs/{m[2]}")
            if r.status_code == 200 and isinstance(j := r.json(), dict):
                p = greenhouse_job(j, "", "")
                return p.description if p else None
        elif m := _LEVER.match(url):
            r = self.client.get(f"https://api.lever.co/v0/postings/{m[1]}/{m[2]}?mode=json")
            if r.status_code == 200 and isinstance(j := r.json(), dict):
                p = lever_job(j, "", "")
                return p.description if p else None
        elif m := _SR.match(url):
            r = self.client.get(f"https://api.smartrecruiters.com/v1/companies/{m[1]}/postings/{m[2]}")
            if r.status_code == 200 and isinstance(j := r.json(), dict):
                return smartrecruiters_description(j)
        elif m := _ASHBY.match(url):
            board = self._ashby_board(m[1])
            j = board.get(m[2])
            if j:
                p = ashby_job(j, "", "")
                return p.description if p else None
        return None

    def _ashby_board(self, slug: str) -> dict[str, dict]:
        if slug not in self._ashby_boards:
            jobs: dict[str, dict] = {}
            r = self.client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            if r.status_code == 200 and isinstance(d := r.json(), dict):
                for j in d.get("jobs") or []:
                    if isinstance(j, dict) and isinstance(j.get("id"), str):
                        jobs[j["id"]] = j
            self._ashby_boards[slug] = jobs
        return self._ashby_boards[slug]


def smartrecruiters_description(j: dict) -> str | None:
    ad = j.get("jobAd")
    sections = ad.get("sections") if isinstance(ad, dict) else None
    if not isinstance(sections, dict):
        return None
    parts = []
    for key in _SR_SECTIONS:
        sec = sections.get(key)
        if isinstance(sec, dict) and isinstance(sec.get("text"), str):
            if body := html_to_text(sec["text"]):
                title = sec.get("title")
                parts += [title if isinstance(title, str) else "", body]
    return clean_text("\n".join(p for p in parts if p))
