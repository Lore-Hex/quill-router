"""Tell IndexNow about public model pages added to the catalog.

IndexNow notifies Bing (which grounds Copilot and ChatGPT search), Yandex,
Naver and Seznam that a URL is new, so a model page can be crawled on launch
day instead of whenever the sitemap is next read. Google does not use
IndexNow; it still finds new pages through sitemap-models.xml.

Each run reads the committed change log, takes the models added in a lagged
window, checks that each page is live (200 without a redirect, its own
canonical URL, no noindex) and submits the ready URLs in one batch. The lag
gives the rollout of the commit that added a model time to go live; a page
that is not live yet is skipped and picked up by a later run inside the
lookback. Overlapping windows can submit a URL twice, which IndexNow allows.

Only additions are submitted. Route, price and privacy changes are frequent
and change no URL, and the sitemap already covers them.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from trusted_router.model_changes import active_history, load_history

HOST = "trustedrouter.com"
# Served at https://trustedrouter.com/<key>.txt (INDEXNOW_KEY in
# src/trusted_router/routes/public.py); a test keeps the two equal.
KEY = "360a02e48445d297f9612a4c3fef878b"
ENDPOINT = "https://api.indexnow.org/indexnow"
USER_AGENT = "TrustedRouter-IndexNow/1.0"
# A normal day adds at most about a hundred models (101 on 2026-12-06). Far
# more than that means a bulk import or a bad window, not launches.
MAX_URLS = 500

_CANONICAL = re.compile(r"<link\b[^>]*\brel=[\"']canonical[\"'][^>]*>", re.IGNORECASE)
_HREF = re.compile(r"\bhref=[\"']([^\"']+)[\"']", re.IGNORECASE)
_ROBOTS = re.compile(r"<meta\b[^>]*\bname=[\"']robots[\"'][^>]*>", re.IGNORECASE)

Fetch = Callable[[str], tuple[int, str]]
Post = Callable[[str, Mapping[str, Any]], int]


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def added_models(
    events: Iterable[Mapping[str, Any]], *, now: datetime, lookback: timedelta, lag: timedelta,
) -> list[str]:
    """Models added in [now - lookback, now - lag] that are still listed now.

    The window uses effective_at: every model_added event so far has
    recorded_at equal to effective_at, and backfilled events (source
    "backfill") describe old additions, so they are left out.
    """
    start, end = now - lookback, now - lag
    latest: dict[str, tuple[tuple[str, str, str], str]] = {}
    added: set[str] = set()
    for event in events:
        kind = event["type"]
        if kind not in {"model_added", "model_removed"}:
            continue
        effective = _at(event["effective_at"])
        if effective > now:
            continue
        model = event["model"]
        order = (event["effective_at"], event.get("recorded_at") or "", event["id"])
        if model not in latest or order > latest[model][0]:
            latest[model] = (order, kind)
        if kind == "model_added" and event.get("source") != "backfill" and start <= effective <= end:
            added.add(model)
    return sorted(model for model in added if latest[model][1] == "model_added")


def model_url(model_id: str) -> str:
    return f"https://{HOST}/models/{model_id}"


def not_ready(url: str, fetch: Fetch) -> str | None:
    """Why the page should not be submitted, or None when it is ready."""
    try:
        status, body = fetch(url)
    except (OSError, urllib.error.URLError) as exc:
        return f"fetch failed: {exc}"
    if status != 200:
        return f"HTTP {status}"
    tag = _CANONICAL.search(body)
    href = _HREF.search(tag.group(0)) if tag else None
    if href is None:
        return "no canonical link"
    if html.unescape(href.group(1)) != url:
        return f"canonical is {href.group(1)}"
    robots = _ROBOTS.search(body)
    if robots and "noindex" in robots.group(0).lower():
        return "noindex"
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _https(url: str) -> str:
    if not url.startswith("https://"):
        raise ValueError(f"refusing a non-https URL: {url}")
    return url


def fetch_page(url: str) -> tuple[int, str]:
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(_https(url), headers={"User-Agent": USER_AGENT})  # noqa: S310 - https checked
    try:
        with opener.open(request, timeout=20) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""


def post_json(url: str, payload: Mapping[str, Any]) -> int:
    request = urllib.request.Request(  # noqa: S310 - https checked
        _https(url),
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - https checked
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code


def run(
    events: Iterable[Mapping[str, Any]], *, now: datetime, lookback: timedelta, lag: timedelta,
    dry_run: bool, fetch: Fetch = fetch_page, post: Post = post_json,
) -> int:
    models = added_models(events, now=now, lookback=lookback, lag=lag)
    print(f"{len(models)} models added between {now - lookback:%Y-%m-%dT%H:%MZ} and {now - lag:%Y-%m-%dT%H:%MZ}")
    if len(models) > MAX_URLS:
        print(f"::error::{len(models)} added models exceeds {MAX_URLS}; refusing to submit a bulk import")
        return 1
    urls = []
    for model in models:
        url = model_url(model)
        reason = not_ready(url, fetch)
        print(f"  {'skip' if reason else 'ready'} {url}{f' ({reason})' if reason else ''}")
        if reason is None:
            urls.append(url)
    if not urls:
        print("Nothing to submit.")
        return 0
    urls.append(f"https://{HOST}/models")
    if dry_run:
        print(f"Dry run: would submit {len(urls)} URLs.")
        return 0
    payload = {"host": HOST, "key": KEY, "keyLocation": f"https://{HOST}/{KEY}.txt", "urlList": urls}
    try:
        status = post(ENDPOINT, payload)
    except (OSError, urllib.error.URLError) as exc:
        print(f"::warning::IndexNow unreachable ({exc}); the next run resubmits inside its lookback")
        return 0
    if status in {200, 202}:
        print(f"Submitted {len(urls)} URLs (HTTP {status}).")
        return 0
    if status == 429 or status >= 500:
        print(f"::warning::IndexNow answered HTTP {status}; the next run resubmits inside its lookback")
        return 0
    # 400 malformed request, 403 key not valid, 422 URLs or key do not match the host.
    print(f"::error::IndexNow rejected the submission with HTTP {status}")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lookback-hours", type=float, default=50)
    parser.add_argument("--lag-hours", type=float, default=2)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    return run(
        active_history(load_history()),
        now=datetime.now(UTC),
        lookback=timedelta(hours=args.lookback_hours),
        lag=timedelta(hours=args.lag_hours),
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
