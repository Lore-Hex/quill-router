"""Decart's pricing page: queued video and image rates, never realtime ones.

`decart.html` is trimmed from the live page captured on 2026-09-28, when the
realtime table gained a "Fast mode" column (same five columns as the queued
video table) and still included the Image models section. `decart_2026_12_22.html`
matches the live layout after Decart retired Lucy Image 2 in December 2026 and
removed the Image models section.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from bs4 import BeautifulSoup

from scripts.pricing.base import guard_manifest_prune
from scripts.pricing.providers import decart
from trusted_router.provider_lifecycle import (
    DECART_LUCY_IMAGE_2_RETIREMENT_AT,
    LIFECYCLE_CLOCK_OVERRIDE_ENV,
)

FIXTURE = Path(__file__).parent / "fixtures" / "pricing" / "decart.html"
MANIFEST_FIXTURE = Path(__file__).parent / "fixtures" / "pricing" / "decart_manifest_2026_12_10.json"
LIVE_FIXTURE = Path(__file__).parent / "fixtures" / "pricing" / "decart_2026_12_22.html"

# Active queued video prices; decart/lucy-image-2 retired on 2026-12-10.
VIDEO_PRICES = {
    "decart/lucy-2.5": 40_000,
    "decart/lucy-vton-3.5": 40_000,
    "decart/lucy-restyle-2": 10_000,
}
PRE_RETIREMENT_PRICES = {
    **VIDEO_PRICES,
    "decart/lucy-image-2": {"480p": 10_000, "720p": 20_000},
}


def _pin_clock(monkeypatch: pytest.MonkeyPatch, *, retired: bool) -> None:
    """Pin the lifecycle clock explicitly on either side of Lucy Image 2's cutover."""
    instant = (
        DECART_LUCY_IMAGE_2_RETIREMENT_AT
        if retired
        else DECART_LUCY_IMAGE_2_RETIREMENT_AT - timedelta(seconds=1)
    )
    monkeypatch.setenv(
        LIFECYCLE_CLOCK_OVERRIDE_ENV,
        instant.isoformat().replace("+00:00", "Z"),
    )


def _page(fixture: Path = FIXTURE) -> BeautifulSoup:
    return BeautifulSoup(fixture.read_text(encoding="utf-8"), "html.parser")


def _cell(page: BeautifulSoup, section: str, upstream_id: str, column: str) -> Any:
    """The first cell under `column` in the `section` row for `upstream_id`."""
    for table in page.find_all("table"):
        if table.find_previous("h2").get("id") != section:
            continue
        rows = table.find_all("tr")
        columns = [cell.get_text(strip=True) for cell in rows[0].find_all(["th", "td"])]
        for row in rows[1:]:
            cells = row.find_all(["td", "th"])
            if cells[columns.index("ID")].get_text(strip=True) == upstream_id:
                return cells[columns.index(column)]
    raise AssertionError(f"no {upstream_id} row under {section}")


def test_the_current_live_layout_without_image_section_parses_to_video_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page(LIVE_FIXTURE)
    assert page.find("h2", id="image-models") is None
    assert _cell(page, "realtime-models", "lucy-restyle-2", "Fast mode").get_text() == "-"

    assert decart._parse_pricing(str(page)) == VIDEO_PRICES


def test_the_old_layout_ignores_the_retired_image_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    # The realtime table's Lucy Restyle 2 row still has '-' for Fast mode, and
    # the historical fixture still has the retired Lucy Image 2 row.
    assert _cell(page, "realtime-models", "lucy-restyle-2", "Fast mode").get_text() == "-"
    assert _cell(page, "image-models", "lucy-image-2", "480p").get_text() == "$0.01"

    assert decart._parse_pricing(str(page)) == VIDEO_PRICES


def test_a_realtime_rate_never_prices_a_queued_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    for upstream_id in ("lucy-2.5", "lucy-vton-3.5", "lucy-restyle-2"):
        _cell(page, "realtime-models", upstream_id, "720p").string = "$9.99/sec"
        _cell(page, "realtime-models", upstream_id, "Fast mode").string = "$9.99/sec"

    assert decart._parse_pricing(str(page)) == VIDEO_PRICES

    # Without its queued row, a non-retired video model still fails closed.
    _cell(page, "video-models", "lucy-restyle-2", "720p").find_parent("tr").decompose()
    with pytest.raises(RuntimeError, match="rows missing: decart/lucy-restyle-2$"):
        decart._parse_pricing(str(page))


@pytest.mark.parametrize(
    ("section", "upstream_id", "column", "value"),
    [
        ("video-models", "lucy-2.5", "720p", "-"),
        ("video-models", "lucy-vton-3.5", "720p", "$0.04/min"),
        ("video-models", "lucy-2.5", "720p", "$0.04/sec*"),
    ],
    ids=["video-dash", "video-per-minute", "annotated"],
)
def test_a_needed_cell_that_is_not_a_price_in_its_unit_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    section: str,
    upstream_id: str,
    column: str,
    value: str,
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    _cell(page, section, upstream_id, column).string = value

    with pytest.raises(RuntimeError, match=f"decart/{upstream_id} {column} is not a price"):
        decart._parse_pricing(str(page))


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("480p", "-"),
        ("720p", "$0.02/sec"),
    ],
    ids=["image-dash", "image-per-second"],
)
def test_a_malformed_cell_in_a_retired_image_row_is_ignored(
    monkeypatch: pytest.MonkeyPatch, column: str, value: str
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    _cell(page, "image-models", "lucy-image-2", column).string = value

    assert decart._parse_pricing(str(page)) == VIDEO_PRICES


def test_before_cutover_the_image_row_is_required_and_priced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clock(monkeypatch, retired=False)

    assert decart._parse_pricing(str(_page())) == PRE_RETIREMENT_PRICES
    with pytest.raises(RuntimeError, match="rows missing: decart/lucy-image-2$"):
        decart._parse_pricing(str(_page(LIVE_FIXTURE)))


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("480p", "-"),
        ("720p", "$0.02/sec"),
    ],
    ids=["image-dash", "image-per-second"],
)
def test_before_cutover_a_malformed_image_cell_fails_closed(
    monkeypatch: pytest.MonkeyPatch, column: str, value: str
) -> None:
    _pin_clock(monkeypatch, retired=False)
    page = _page()
    _cell(page, "image-models", "lucy-image-2", column).string = value

    with pytest.raises(RuntimeError, match=f"decart/lucy-image-2 {column} is not a price"):
        decart._parse_pricing(str(page))


@pytest.mark.parametrize("fixture", [LIVE_FIXTURE, FIXTURE], ids=["live-2026-12-22", "with-image-row"])
def test_fetch_skips_retired_image_model_during_resolve_and_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fixture: Path
) -> None:
    _pin_clock(monkeypatch, retired=True)
    manifest = tmp_path / "decart.json"
    manifest.write_text(MANIFEST_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("DECART_API_KEY", "test-key")
    monkeypatch.setattr(decart, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(decart, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(decart, "fetch_html", lambda _url: fixture.read_text(encoding="utf-8"))

    resolved: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/models/resolve"
        model = json.loads(request.content)["model"]
        resolved.append(model)
        return httpx.Response(200, json={"model_id": model, "model_ids": None})

    client_cls = httpx.Client
    monkeypatch.setattr(
        decart.httpx,
        "Client",
        lambda **kwargs: client_cls(transport=httpx.MockTransport(handler), **kwargs),
    )

    result = decart.fetch()

    assert resolved == ["lucy-2.5", "lucy-vton-3.5", "lucy-restyle-2"]
    assert "lucy-image-2" not in resolved
    assert set(result.prices) == set(VIDEO_PRICES)
    assert set(decart._DISCOVERED_ROWS) == set(VIDEO_PRICES)
    assert decart.IMAGE_MODEL_ID not in decart._DISCOVERED_ROWS


@pytest.mark.parametrize(
    "answer",
    [
        {"model_id": "lucy-2.5-different", "model_ids": None},
        {"model_id": None, "model_ids": ["lucy-2.5"]},
        {"detail": "lucy-2.5"},
        ["lucy-2.5"],
    ],
    ids=["similar-id", "listed-not-resolved", "id-only-in-text", "not-an-object"],
)
def test_fetch_fails_closed_unless_the_resolver_returns_the_exact_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: object
) -> None:
    _pin_clock(monkeypatch, retired=True)
    manifest = tmp_path / "decart.json"
    manifest.write_text(MANIFEST_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("DECART_API_KEY", "test-key")
    monkeypatch.setattr(decart, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(decart, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(decart, "fetch_html", lambda _url: LIVE_FIXTURE.read_text(encoding="utf-8"))

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        if model == "lucy-2.5":
            return httpx.Response(200, json=answer)
        return httpx.Response(200, json={"model_id": model, "model_ids": None})

    client_cls = httpx.Client
    monkeypatch.setattr(
        decart.httpx,
        "Client",
        lambda **kwargs: client_cls(transport=httpx.MockTransport(handler), **kwargs),
    )

    with pytest.raises(RuntimeError, match="resolver did not return lucy-2.5$"):
        decart.fetch()
    assert decart._DISCOVERED_ROWS == {}


def test_refresh_writes_manifest_and_tombstones_retired_image_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _pin_clock(monkeypatch, retired=True)
    # The four-row manifest as committed on 2026-12-10, before the retirement,
    # kept as a fixture so later hourly refreshes of decart.json (or operator
    # holds on it) cannot change what this test starts from.
    committed = json.loads(MANIFEST_FIXTURE.read_text(encoding="utf-8"))
    before_generated_at = "2026-12-10T14:28:42Z"
    committed["generated_at"] = before_generated_at
    for row in committed["models"]:
        if row["id"] == decart.IMAGE_MODEL_ID:
            row["routable"] = True
            row.pop("routable_reason", None)
            row.pop("missing_since", None)
    before_rows = [dict(row) for row in committed["models"]]

    manifest = tmp_path / "decart.json"
    manifest.write_text(json.dumps(committed, indent=2) + "\n", encoding="utf-8")
    monkeypatch.setenv("DECART_API_KEY", "test-key")
    monkeypatch.setattr(decart, "MANIFEST_PATH", manifest)
    monkeypatch.setattr(decart, "_DISCOVERED_ROWS", {})
    monkeypatch.setattr(decart, "fetch_html", lambda _url: LIVE_FIXTURE.read_text(encoding="utf-8"))

    resolved: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/models/resolve"
        model = json.loads(request.content)["model"]
        resolved.append(model)
        return httpx.Response(200, json={"model_id": model, "model_ids": None})

    client_cls = httpx.Client
    monkeypatch.setattr(
        decart.httpx,
        "Client",
        lambda **kwargs: client_cls(transport=httpx.MockTransport(handler), **kwargs),
    )

    # First refresh: stamps missing_since on the retired image row (two-miss
    # grace in the manifest; runtime routing is already cut off by
    # provider_lifecycle), keeps the three video rows priced and routable,
    # passes the mass-prune guard, and advances generated_at.
    first_result = decart.fetch()
    first_notes = decart.write_provider_manifest(first_result)
    assert resolved == ["lucy-2.5", "lucy-vton-3.5", "lucy-restyle-2"]
    assert "lucy-image-2" not in resolved
    assert not any("mass-prune" in note for note in first_notes)
    assert first_notes == ["decart: refreshed provider_models/decart.json (3 priced rows)"]

    first = json.loads(manifest.read_text(encoding="utf-8"))
    assert guard_manifest_prune(before_rows, first["models"], provider_slug=decart.SLUG) is first["models"]
    assert first["generated_at"] > before_generated_at
    assert first["model_count"] == 4
    first_rows = {row["id"]: row for row in first["models"]}
    first_image = first_rows[decart.IMAGE_MODEL_ID]
    assert isinstance(first_image.get("missing_since"), str) and first_image["missing_since"]
    assert first_image["routable"] is True
    assert "routable_reason" not in first_image
    assert decart.provider_model_retired(decart.SLUG, decart.IMAGE_MODEL_ID, decart.IMAGE_UPSTREAM_ID)
    for model_id, expected_price in VIDEO_PRICES.items():
        assert first_rows[model_id]["routable"] is True
        assert "routable_reason" not in first_rows[model_id]
        assert "missing_since" not in first_rows[model_id]
        assert first_rows[model_id]["fixed_output_price_per_second_microdollars"] == expected_price

    # Second refresh: tombstones the retired image row in place (routable=False,
    # routable_reason="delisted-upstream", same missing_since) instead of
    # dropping it. Disabling 1 of 4 baseline routes is below the 50% prune
    # guard threshold, so the refresh writes cleanly and is no longer held.
    resolved.clear()
    second_result = decart.fetch()
    second_notes = decart.write_provider_manifest(second_result)
    assert resolved == ["lucy-2.5", "lucy-vton-3.5", "lucy-restyle-2"]
    assert not any("mass-prune" in note for note in second_notes)
    assert second_notes == [
        "decart: refreshed provider_models/decart.json (3 priced rows, tombstoned 1 unavailable)"
    ]

    second = json.loads(manifest.read_text(encoding="utf-8"))
    assert guard_manifest_prune(first["models"], second["models"], provider_slug=decart.SLUG) is second["models"]
    assert second["generated_at"] >= first["generated_at"]
    assert second["generated_at"] > before_generated_at
    assert second["model_count"] == 4
    second_rows = {row["id"]: row for row in second["models"]}
    second_image = second_rows[decart.IMAGE_MODEL_ID]
    assert second_image["routable"] is False
    assert second_image["routable_reason"] == "delisted-upstream"
    assert second_image["missing_since"] == first_image["missing_since"]
    for model_id, expected_price in VIDEO_PRICES.items():
        assert second_rows[model_id]["routable"] is True
        assert "routable_reason" not in second_rows[model_id]
        assert "missing_since" not in second_rows[model_id]
        assert second_rows[model_id]["fixed_output_price_per_second_microdollars"] == expected_price


def _video_table(page: BeautifulSoup) -> Any:
    return _cell(page, "video-models", "lucy-2.5", "720p").find_parent("table")


def _rename_header(table: Any, old: str, new: str) -> None:
    header = table.find("tr").find_all(["th", "td"])
    next(cell for cell in header if cell.get_text(strip=True) == old).string = new


def _realtime_table_under_the_video_heading(page: BeautifulSoup) -> None:
    # The only Lucy Restyle 2 row sits in a realtime-shaped table (no 480p
    # column), at exactly the rate decart.json bills.
    _cell(page, "video-models", "lucy-restyle-2", "720p").find_parent("tr").decompose()
    realtime = BeautifulSoup(
        "<table><thead><tr><th>Model</th><th>ID</th><th>720p</th><th>Fast mode</th>"
        "<th>Best for</th></tr></thead><tbody><tr><td>Lucy Restyle 2</td>"
        "<td>lucy-restyle-2</td><td>$0.01/sec</td><td>-</td><td>Realtime</td></tr>"
        "</tbody></table>",
        "html.parser",
    ).table
    _video_table(page).insert_before(realtime)


def _heading_before_the_video_table(level: str) -> Callable[[BeautifulSoup], None]:
    def edit(page: BeautifulSoup) -> None:
        heading = page.new_tag(level)
        heading.string = "Realtime models"
        _video_table(page).insert_before(heading)

    return edit


def _set_cell(section: str, upstream_id: str, column: str, **attrs: str) -> Callable[..., None]:
    def edit(page: BeautifulSoup) -> None:
        cell = _cell(page, section, upstream_id, column)
        text = attrs.pop("text", None)
        if text is not None:
            cell.string = text
        for name, value in attrs.items():
            cell[name] = value

    return edit


def _longer_row(page: BeautifulSoup) -> None:
    _cell(page, "video-models", "lucy-2.5", "720p").find_parent("tr").append(page.new_tag("td"))


@pytest.mark.parametrize(
    ("edit", "error"),
    [
        (_realtime_table_under_the_video_heading, "lucy-restyle-2 needs exactly one 480p column"),
        (lambda page: _rename_header(_video_table(page), "Best for", "720p"),
         "lucy-2.5 needs exactly one 720p column"),
        (lambda page: _rename_header(_video_table(page), "720p", "HD"),
         "lucy-2.5 needs exactly one 720p column"),
        (lambda page: _rename_header(_video_table(page), "ID", "Model ID"),
         "a video models table needs exactly one ID column"),
        (_heading_before_the_video_table("h3"), "rows missing: decart/lucy-2.5, "),
        (_heading_before_the_video_table("h5"), "rows missing: decart/lucy-2.5, "),
        (_longer_row, "a video models row does not match its header"),
        (_set_cell("video-models", "lucy-2.5", "720p", colspan="2"), "lucy-2.5's table spans cells"),
        (_set_cell("video-models", "lucy-2.5", "720p", text="$0.0400009/sec"),
         "0.0400009 is not a whole number of microdollars"),
        # 34 significant digits: beyond Decimal's default 28-digit context.
        (_set_cell("video-models", "lucy-2.5", "720p",
                   text="$0.0400000000000000000000000000000001/sec"),
         "is not a whole number of microdollars"),
    ],
    ids=[
        "realtime-shaped-table",
        "duplicate-column",
        "renamed-column",
        "no-id-column",
        "nested-h3-heading",
        "nested-h5-heading",
        "row-longer-than-header",
        "spanned-cell",
        "fractional-microdollars",
        "fraction-beyond-decimal-precision",
    ],
)
def test_a_table_outside_the_queued_shape_fails_closed(
    monkeypatch: pytest.MonkeyPatch, edit: Callable[[BeautifulSoup], None], error: str
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    edit(page)

    with pytest.raises(RuntimeError, match=re.escape(error)):
        decart._parse_pricing(str(page))


def test_columns_are_read_by_header_in_any_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    table = _video_table(page)
    for row in table.find_all("tr"):
        cells = row.find_all(["th", "td"])
        cells[2].insert_before(cells[3].extract())  # 720p moves ahead of 480p

    header = [cell.get_text(strip=True) for cell in table.find("tr").find_all("th")]
    assert header[2:4] == ["720p", "480p"]
    assert decart._parse_pricing(str(page)) == VIDEO_PRICES


def test_one_model_in_two_tables_at_one_price_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    row = _cell(page, "video-models", "lucy-2.5", "720p").find_parent("tr")
    previous_generation = _cell(page, "video-models", "lucy-clip", "720p").find_parent("table")
    previous_generation.find("tbody").append(BeautifulSoup(str(row), "html.parser").find("tr"))

    assert decart._parse_pricing(str(page)) == VIDEO_PRICES


def test_rows_outside_the_video_and_image_sections_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    page.main.append(
        BeautifulSoup(
            "<h2>Cost examples</h2><table><tr><th>Model</th><th>ID</th><th>480p</th>"
            "<th>720p</th></tr><tr><td>Lucy 2.5</td><td>lucy-2.5</td><td>-</td>"
            "<td>$9.99/sec</td></tr></table>",
            "html.parser",
        )
    )

    assert decart._parse_pricing(str(page)) == VIDEO_PRICES


def test_a_heading_with_a_zero_width_space_inside_a_word_still_names_its_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    heading = _video_table(page).find_previous("h2")
    heading.string = "Vid\u200beo models"

    assert decart._parse_pricing(str(page)) == VIDEO_PRICES


def test_one_model_at_two_queued_prices_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _pin_clock(monkeypatch, retired=True)
    page = _page()
    row = _cell(page, "video-models", "lucy-2.5", "720p").find_parent("tr")
    duplicate = BeautifulSoup(str(row), "html.parser").find("tr")
    duplicate.find_all("td")[3].string = "$0.05/sec"
    row.insert_after(duplicate)

    with pytest.raises(RuntimeError, match="decart/lucy-2.5 is listed at two prices"):
        decart._parse_pricing(str(page))


def test_tables_without_their_section_headings_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pin_clock(monkeypatch, retired=True)
    # The heading-less fixture this file replaced was parsed by column count.
    page = _page()
    for heading in page.find_all("h2"):
        heading.decompose()

    with pytest.raises(RuntimeError, match="official pricing rows missing"):
        decart._parse_pricing(str(page))
