"""Defensive helpers for parsing untrusted JSON from job boards."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx

USER_AGENT = "internbot/0.1 (personal job search tool)"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def make_client(**kw) -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": USER_AGENT},
                        follow_redirects=True, **kw)


def s(v: Any, limit: int = 300) -> str | None:
    """Coerce to a bounded, stripped string, or None."""
    if v is None or isinstance(v, (dict, list)):
        return None
    out = " ".join(str(v).split())
    return out[:limit] or None


def http_url(v: Any) -> str | None:
    u = s(v, 2000)
    return u if u and u.lower().startswith(("https://", "http://")) else None


def str_list(v: Any, limit: int = 20) -> tuple[str, ...]:
    if not isinstance(v, list):
        return ()
    return tuple(x for x in (s(i, 200) for i in v[:limit]) if x)


def iso_from_epoch(v: Any, *, millis: bool = False) -> str | None:
    try:
        n = float(v) / (1000 if millis else 1)
        return datetime.fromtimestamp(n, UTC).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None
