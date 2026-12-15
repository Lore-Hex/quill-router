from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import submit_indexnow as indexnow
from trusted_router.routes import public

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
WINDOW = {"now": NOW, "lookback": timedelta(hours=50), "lag": timedelta(hours=2)}


def _event(model: str, kind: str, at: str, *, source: str = "catalog") -> dict[str, Any]:
    return {"model": model, "type": kind, "effective_at": at, "recorded_at": at,
            "source": source, "id": f"{model}-{kind}-{at}"}


def _page(url: str, *, robots: str | None = None) -> str:
    meta = f'<meta name="robots" content="{robots}">' if robots else ""
    return f'<html><head>{meta}<link rel="canonical" href="{url}"></head></html>'


def test_key_matches_the_served_key_file() -> None:
    assert indexnow.KEY == public.INDEXNOW_KEY


def test_only_models_added_inside_the_lagged_window_and_still_listed() -> None:
    events = [
        _event("lab/new", "model_added", "2026-12-14T09:00:00Z"),
        _event("lab/too-fresh", "model_added", "2026-12-15T11:00:00Z"),  # inside the lag
        _event("lab/old", "model_added", "2026-12-12T09:00:00Z"),  # before the lookback
        _event("lab/backfilled", "model_added", "2026-12-14T09:00:00Z", source="backfill"),
        _event("lab/gone", "model_added", "2026-12-14T09:00:00Z"),
        _event("lab/gone", "model_removed", "2026-12-14T20:00:00Z"),
        _event("lab/back", "model_removed", "2026-12-14T08:00:00Z"),
        _event("lab/back", "model_added", "2026-12-14T10:00:00Z"),
        # A removal scheduled for later does not hide a page that is live now.
        _event("lab/retiring", "model_added", "2026-12-14T09:00:00Z"),
        _event("lab/retiring", "model_removed", "2027-01-10T00:00:00Z"),
        _event("lab/routes", "endpoint_added", "2026-12-14T09:00:00Z"),
    ]
    assert indexnow.added_models(events, **WINDOW) == ["lab/back", "lab/new", "lab/retiring"]


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (200, _page("https://trustedrouter.com/models/lab/new"), None),
        (301, "", "HTTP 301"),
        (404, "", "HTTP 404"),
        (200, "<html></html>", "no canonical link"),
        (200, _page("https://trustedrouter.com/models/lab/other"), "canonical is https://trustedrouter.com/models/lab/other"),
        (200, _page("https://trustedrouter.com/models/lab/new", robots="noindex,follow"), "noindex"),
    ],
)
def test_a_page_is_ready_only_when_live_canonical_and_indexable(status: int, body: str, reason: str | None) -> None:
    assert indexnow.not_ready("https://trustedrouter.com/models/lab/new", lambda _: (status, body)) == reason


def test_ready_pages_are_submitted_in_one_batch_with_the_models_index() -> None:
    events = [_event("lab/new", "model_added", "2026-12-14T09:00:00Z"),
              _event("lab/pending", "model_added", "2026-12-14T09:00:00Z")]
    pages = {"https://trustedrouter.com/models/lab/new": (200, _page("https://trustedrouter.com/models/lab/new"))}
    sent: list[tuple[str, Mapping[str, Any]]] = []

    def post(url: str, payload: Mapping[str, Any]) -> int:
        sent.append((url, payload))
        return 202

    code = indexnow.run(events, **WINDOW, dry_run=False, fetch=lambda url: pages.get(url, (404, "")), post=post)

    assert code == 0
    assert sent == [("https://api.indexnow.org/indexnow", {
        "host": "trustedrouter.com",
        "key": indexnow.KEY,
        "keyLocation": f"https://trustedrouter.com/{indexnow.KEY}.txt",
        "urlList": ["https://trustedrouter.com/models/lab/new", "https://trustedrouter.com/models"],
    })]


def test_dry_run_and_empty_windows_submit_nothing() -> None:
    def post(url: str, payload: Mapping[str, Any]) -> int:
        raise AssertionError("must not submit")

    ready = lambda url: (200, _page(url))  # noqa: E731
    events = [_event("lab/new", "model_added", "2026-12-14T09:00:00Z")]
    assert indexnow.run(events, **WINDOW, dry_run=True, fetch=ready, post=post) == 0
    assert indexnow.run([], **WINDOW, dry_run=False, fetch=ready, post=post) == 0


@pytest.mark.parametrize(("status", "code"), [(200, 0), (202, 0), (429, 0), (503, 0), (400, 1), (403, 1), (422, 1)])
def test_only_a_rejected_submission_fails_the_run(status: int, code: int) -> None:
    events = [_event("lab/new", "model_added", "2026-12-14T09:00:00Z")]
    result = indexnow.run(events, **WINDOW, dry_run=False, fetch=lambda url: (200, _page(url)),
                          post=lambda url, payload: status)
    assert result == code


def test_a_bulk_import_is_refused() -> None:
    events = [_event(f"lab/m{i}", "model_added", "2026-12-14T09:00:00Z") for i in range(indexnow.MAX_URLS + 1)]
    assert indexnow.run(events, **WINDOW, dry_run=False, fetch=lambda url: (200, _page(url)),
                        post=lambda url, payload: 200) == 1


def test_workflow_runs_only_in_the_canonical_repository_with_read_access() -> None:
    path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "indexnow.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["submit"]
    assert "github.repository == 'Lore-Hex/quill-router'" in job["if"]
    assert "scripts/submit_indexnow.py" in job["steps"][-1]["run"]
