from __future__ import annotations

import datetime as dt
import json
from typing import Any, cast

import pytest

import clickhouse.build_public_snapshots as snapshot_builder
from trusted_router import encrypted_ai
from trusted_router.catalog import MODELS, endpoints_for_model
from trusted_router.catalog_data import PRIVACY_TIER_CONFIDENTIAL
from trusted_router.catalog_privacy import endpoint_privacy_tier
from trusted_router.config import Settings
from trusted_router.encrypted_ai import (
    aggregate_encrypted_ai,
    directory,
    directory_view,
    is_confidential_route,
)

GENERATED_AT = "2026-11-03T22:00:00.000Z"


def _route(confidential: bool) -> tuple[str, str]:
    for model_id in sorted(MODELS):
        for endpoint in endpoints_for_model(model_id):
            if (endpoint_privacy_tier(endpoint) >= PRIVACY_TIER_CONFIDENTIAL) is confidential:
                return endpoint.provider, model_id
    raise AssertionError("catalog has no such route")


CONF = _route(True)
PLAIN = _route(False)


def _row(app: str, ref: str, route: tuple[str, str], *, t1: int = 0, t7: int = 0, t30: int = 0,
         categories: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "app": app, "ref": ref, "provider": route[0], "model": route[1], "categories": list(categories),
        "t1": t1, "r1": 1 if t1 else 0, "t7": t7, "r7": 2 if t7 else 0, "t30": t30, "r30": 3 if t30 else 0,
    }


def test_the_listing_data_is_well_formed() -> None:
    data = directory()
    assert len(data.listings) >= 30
    assert len({listing.slug for listing in data.listings}) == len(data.listings)
    for listing in data.listings:
        assert listing.url.startswith("https://"), listing.slug
        assert listing.verify_url is None or listing.verify_url.startswith("https://"), listing.slug
        assert listing.tier != "verified", "verified is earned on the exchange, never curated"
        assert len(listing.description) <= 160, listing.slug
        # Traffic naming the company by its name or URL domain is held out.
        assert listing.name.casefold() in listing.matches, listing.slug
    assert data.consumer_categories <= {slug for slug, _ in data.categories}


def test_confidential_routes_follow_the_catalog_privacy_tier() -> None:
    assert is_confidential_route(*CONF)
    assert not is_confidential_route(*PLAIN)
    # A retired model id counts only on a provider that is Confidential everywhere.
    assert is_confidential_route("tinfoil", "retired/model-no-longer-listed")
    assert not is_confidential_route(PLAIN[0], "retired/model-no-longer-listed")


def test_apps_rank_by_encrypted_tokens_per_window() -> None:
    rows = [
        _row("Acme", "acme.com", CONF, t1=10, t7=100, t30=1_000),
        _row("Acme Beta", "acme.com", CONF, t7=50, t30=50),  # same app: same referer domain
        _row("Acme", "acme.com", PLAIN, t7=150, t30=150),
        _row("Zed", "", CONF, t7=500, t30=500),
        _row("Plain Only", "plain.example", PLAIN, t7=9_999, t30=9_999),
        _row("attested-gateway", "", CONF, t1=7, t7=7, t30=7),  # gateway default: not an app
    ]
    snapshot = aggregate_encrypted_ai(rows, generated_at=GENERATED_AT)
    week = snapshot["windows"]["week"]
    assert [a["name"] for a in week["apps"]] == ["Zed", "Acme"]
    acme = week["apps"][1]
    assert acme["domain"] == "acme.com" and acme["encrypted_tokens"] == 150
    assert acme["encrypted_share"] == pytest.approx(150 / 300)
    assert [a["name"] for a in snapshot["windows"]["day"]["apps"]] == ["Acme"]
    # Exchange-wide encrypted tokens include untitled traffic.
    assert week["exchange_encrypted_tokens"] == 100 + 50 + 500 + 7
    assert snapshot["windows"]["month"]["apps"][0]["name"] == "Acme"


def test_hidden_apps_are_dropped_from_every_view(monkeypatch: pytest.MonkeyPatch) -> None:
    real = directory()
    monkeypatch.setattr(encrypted_ai, "directory", lambda: real.__class__(
        categories=real.categories, consumer_categories=real.consumer_categories,
        listings=real.listings, hidden=frozenset({"acme.com", "zed"}),
    ))
    snapshot = aggregate_encrypted_ai(
        [_row("Acme", "acme.com", CONF, t7=1, t30=1), _row("Zed", "", CONF, t7=1, t30=1)],
        generated_at=GENERATED_AT,
    )
    assert all(not w["apps"] for w in snapshot["windows"].values())


def test_the_view_says_so_when_no_consumer_agent_verified() -> None:
    snapshot = aggregate_encrypted_ai(
        [_row("Kilo Code", "kilocode.ai", CONF, t7=10, t30=10, categories=("coding",))],
        generated_at=GENERATED_AT,
    )
    view = directory_view(snapshot)
    week = next(w for w in view["windows"] if w["name"] == "week")
    assert [a["name"] for a in week["apps"]] == ["Kilo Code"]
    assert week["consumer_count"] == 0 and week["apps"][0]["category"] == "coding"


@pytest.mark.parametrize(("title", "domain", "expected"), [
    ("Z Code@electron", "zcode.z.ai", "coding"),
    ("Cherry Studio", "www.cherry-ai.com", "workspace"),
    ("Kilo Code", "kilocode.ai", "coding"),
    ("Chub AI", "chub.ai", "roleplay"),
    ("SillyTavern", "", "roleplay"),
    ("Sophia's LoreBary", "lorebary.com", "roleplay"),
    ("Naruto RP", "", "roleplay"),
    ("Roo Code", "github.com", "coding"),
    ("Different project", "github.com", "other"),
    ("BrandonAI", "chat.brandonmercer.ca", "chat"),
    ("APIKeyFactory Gateway", "gateway.local", "gateway"),
    ("openrouter.ai", "openrouter.ai", "gateway"),
    ("ai-sdk-provider live test", "", "api-testing"),
    ("Reddit co-pilot", "reddit-copilot.local", "social"),
    ("story2video", "", "video"),
    ("Config API RP (Test)", "", "api-testing"),
    ("Argus", "argus.local", "local-client"),
    ("loki-arena", "", "other"),
    ("Fake Kilo Code", "notkilocode.ai", "other"),
])
def test_reviewed_app_categories(title: str, domain: str, expected: str) -> None:
    snapshot = aggregate_encrypted_ai(
        [_row(title, domain, CONF, t30=12)], generated_at=GENERATED_AT,
    )
    for all_privacy in (True, False):
        view = directory_view(snapshot, all_privacy=all_privacy)
        app = view["windows"][2]["apps"][0]
        assert app["category"] == expected
        if domain.endswith(".local"):
            assert not app["url"] and not app["domain"]


def test_all_routes_and_encrypted_rank_independently() -> None:
    standard = next(
        (endpoint.provider, model_id) for model_id in MODELS if model_id != CONF[1]
        for endpoint in endpoints_for_model(model_id)
        if not is_confidential_route(endpoint.provider, model_id)
    )
    rows = [
        _row("Z Code@electron", "zcode.z.ai", CONF, t7=4, t30=100, categories=("travel",)),
        _row("Mixed", "", standard, t30=500, categories=("code-gen",)),
        _row("Mixed", "", CONF, t30=10),
        _row("Only Open", "", standard, t7=2, t30=130),
        _row("attested-gateway", "", standard, t30=50),
        _row("Hidden", "sub.robotrobotandhuman.com", standard, t30=1000),
        _row("Maple AI", "impersonator.com", standard, t30=1100),
        _row("127.0.0.1", "127.0.0.1", standard, t30=1200),
        _row("person@example.com", "", standard, t30=1300),
        _row("", "", ("unknown", "non-catalog/private-model"), t30=2000),
    ]
    snapshot = aggregate_encrypted_ai(rows, generated_at=GENERATED_AT)
    enc = directory_view(snapshot)["windows"][2]
    any_ = directory_view(snapshot, all_privacy=True)["windows"]
    assert [a["name"] for a in enc["apps"]] == ["Z Code@electron", "Mixed"]
    assert [a["name"] for a in any_[2]["apps"]] == ["Mixed", "Only Open", "Z Code@electron"]
    assert [a["name"] for a in any_[1]["apps"]] == ["Z Code@electron", "Only Open"]
    assert any_[2]["apps"][0]["encrypted_share"] == pytest.approx(10 / 510)
    assert any_[2]["apps"][1]["encrypted_share"] == 0
    assert any_[2]["apps"][0]["category"] == any_[2]["apps"][2]["category"] == "coding"
    assert [m.id for m in enc["models"]] == [CONF[1]]
    assert [m.id for m in any_[2]["models"]] == [standard[1], CONF[1]]
    assert all("model" not in a and "tokens" not in a for a in any_[2]["apps"])


def test_old_snapshot_never_passes_for_all_traffic() -> None:
    old = aggregate_encrypted_ai([_row("Kilo Code", "", CONF, t30=2)], generated_at=GENERATED_AT)
    for window in old["windows"].values():
        del window["all_apps"], window["all_models"], window["models"]
    assert directory_view(old)["available"]
    assert not directory_view(old, all_privacy=True)["available"]


def _with_listing_data(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    import dataclasses

    real = directory()
    monkeypatch.setattr(encrypted_ai, "directory", lambda: dataclasses.replace(real, **changes))


@pytest.mark.parametrize(("title", "ref"), [
    ("Maple AI", "evil.example"),  # a curated company's name, any domain
    ("x", "muse.ai"),  # a curated company's domain, any name
    ("Fambot", "fambot.com"),  # the company itself, before it confirmed
    ("Meta Agent", "app.muse.ai"),  # a subdomain of a curated company's domain
    ("x", "www.chat.trymaple.ai"),
    ("x", "muse.ai."),  # a fully qualified host is the same host
    ("x", "app.muse.ai."),
    ("app.muse.ai", ""),  # a dotted title naming a listed domain
])
def test_traffic_naming_a_curated_company_does_not_rank_unconfirmed(title: str, ref: str) -> None:
    snapshot = aggregate_encrypted_ai([_row(title, ref, CONF, t1=9, t7=9, t30=9)], generated_at=GENERATED_AT)
    view = directory_view(snapshot)
    assert all(not w["apps"] for w in view["windows"])
    # Curated cards never move: Maple stays self-attested, Muse and Fambot on the watchlist.
    assert {"maple-ai"} <= {listing.slug for listing in view["curated"]["self_attested"]}
    assert {"muse", "fambot"} <= {listing.slug for listing in view["curated"]["watchlist"]}


def test_a_confirmed_company_ranks_under_its_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    real = directory()
    _with_listing_data(monkeypatch, listings=tuple(
        dataclasses.replace(listing, confirmed=True) if listing.slug == "fambot" else listing
        for listing in real.listings
    ))
    snapshot = aggregate_encrypted_ai([_row("Fambot", "fambot.com", CONF, t7=5, t30=5)], generated_at=GENERATED_AT)
    week = next(w for w in directory_view(snapshot)["windows"] if w["name"] == "week")
    assert week["apps"][0]["listing"].slug == "fambot" and week["consumer_count"] == 1
    assert week["apps"][0]["category"] == "family"
    # Verified now: its watchlist card ("Not verified") goes.
    assert "fambot" not in {listing.slug for listing in directory_view(snapshot)["curated"]["watchlist"]}
    # Its name from another domain still does not rank, with or without its listing.
    spoof = aggregate_encrypted_ai([_row("Fambot", "evil.example", CONF, t7=5, t30=5)], generated_at=GENERATED_AT)
    assert all(not w["apps"] for w in directory_view(spoof)["windows"])
    # Its own domain carrying another listed company's name does not rank either.
    other = aggregate_encrypted_ai([_row("Maple AI", "fambot.com", CONF, t7=5, t30=5)], generated_at=GENERATED_AT)
    assert all(not w["apps"] for w in directory_view(other)["windows"])


def test_a_lookalike_domain_is_not_a_listed_one() -> None:
    snapshot = aggregate_encrypted_ai([_row("x", "notmuse.ai", CONF, t7=1, t30=1)], generated_at=GENERATED_AT)
    week = next(w for w in directory_view(snapshot)["windows"] if w["name"] == "week")
    assert [a["domain"] for a in week["apps"]] == ["notmuse.ai"]


def test_hidden_entries_compare_like_domains(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_listing_data(monkeypatch, hidden=frozenset({encrypted_ai._domain("WWW.Acme.com")}))
    snapshot = aggregate_encrypted_ai([_row("Acme", "www.acme.com", CONF, t7=1, t30=1)], generated_at=GENERATED_AT)
    assert not snapshot["windows"]["week"]["apps"]


def test_the_page_renders_every_tier_and_never_says_not_encrypted(client: Any) -> None:
    response = client.get("/encrypted-ai")
    assert response.status_code == 200
    html = response.text
    for text in ("Encrypted AI apps by token usage", "Encrypted, self-attested", "On-device", "Watchlist",
                 "Not verified", "Claim this listing", "X-NYTE-Title", "Tinfoil Private AI"):
        assert text in html, text
    assert "not encrypted" not in html.lower().replace("not that they are unencrypted", "")


def test_the_page_headline_with_a_snapshot(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes import public as public_routes

    snapshot = aggregate_encrypted_ai(
        [_row("Kilo Code", "kilocode.ai", CONF, t7=12_345, t30=12_345)], generated_at=GENERATED_AT
    )
    monkeypatch.setattr(public_routes, "_encrypted_ai_snapshot", lambda _settings: snapshot)
    html = client.get("/encrypted-ai").text
    assert 'data-eai-window="month" aria-current="true">Last 30 days' in html
    assert 'data-eai-window-panel="month">' in html
    assert 'data-eai-window-panel="week"' not in html
    assert "Coding agents" in html and 'href="/app-rankings"' in html
    assert "kilocode.ai" in html
    # The page ranks by encrypted tokens but never prints a token count.
    assert "12,345" not in html and "12345" not in html


def test_public_all_privacy_ranking(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes import public as public_routes

    snapshot = aggregate_encrypted_ai([
        _row("Only Open", "sample.example", PLAIN, t30=987654),
        _row("Kilo Code", "kilocode.ai", CONF, t30=55),
    ], generated_at=GENERATED_AT)
    monkeypatch.setattr(public_routes, "_encrypted_ai_snapshot", lambda _settings: snapshot)
    response = client.get("/app-rankings")
    assert response.status_code == 200
    html = response.text
    assert 'href="/app-rankings" aria-current="page"' in html
    assert 'data-eai-window="month" aria-current="true"' in html
    assert 'href="/encrypted-ai"' in html and 'href="/app-rankings/models"' in html
    assert "Only Open" in html and "Only Open" not in client.get("/encrypted-ai").text
    assert "987654" not in html and "987,654" not in html
    assert "Watchlist" not in html and "Tinfoil Private AI" not in html


def test_rankings_and_filters_are_server_rendered_and_linkable(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes import public as public_routes

    snapshot = aggregate_encrypted_ai([
        _row("Cherry Studio", "cherry-ai.com", CONF, t7=100, t30=120),
        _row("Kilo Code", "kilocode.ai", CONF, t7=12, t30=546),
    ], generated_at=GENERATED_AT)
    monkeypatch.setattr(public_routes, "_encrypted_ai_snapshot", lambda _settings: snapshot)
    for base in ("/encrypted-ai", "/app-rankings"):
        html = client.get(base + "?window=week&category=coding").text
        assert 'data-eai-window-panel="week"' in html
        assert 'href="/apps/kilo-code"' in html and 'href="/apps/cherry-studio"' not in html
        assert f'href="{base}/models?window=week"' in html
        assert f'href="{base}?window=day&amp;category=coding"' in html
        assert f'rel="canonical" href="https://trustedrouter.com{base}"' in html
        models = client.get(base + "/models?window=week&category=coding").text
        assert f'rel="canonical" href="https://trustedrouter.com{base}/models"' in models
        assert f'href="{base}?window=week"' in models
        assert 'data-eai-list="models"' in models and 'data-eai-list="apps"' not in models
        assert "Top models" in models and "kilocode.ai" not in models
        assert 'data-eai-window-panel="month"' in client.get(base + "?window=old").text


def test_only_editorial_profiles_can_be_published(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes import public as public_routes

    snapshot = aggregate_encrypted_ai([
        _row("Kilo Code", "kilocode.ai", CONF, t7=12, t30=12345),
        _row("Kilo Code", "unrelated.example", CONF, t7=100, t30=20000),
        _row("Private client", "random.example", PLAIN, t30=30000),
    ], generated_at=GENERATED_AT)
    monkeypatch.setattr(public_routes, "_encrypted_ai_snapshot", lambda _settings: snapshot)
    assert 'href="/apps/kilo-code"' in client.get("/apps").text
    page = client.get("/apps/kilo-code")
    assert page.status_code == 200
    assert "Kilo Code" in page.text and "https://kilo.ai/" in page.text
    assert "<dd>#2</dd>" in page.text and "<dd>#3</dd>" in page.text
    assert "<dd>#1</dd>" not in page.text and "12345" not in page.text
    assert "Private client" not in page.text and "unrelated.example" not in page.text
    assert client.get("/apps/private-client").status_code == 404
    assert client.get("/apps/robot-robot-and-human").status_code == 404
    assert "watchlist" in client.get("/apps/muse").text
    assert "Token usage rankings" not in client.get("/apps/maple-ai").text


def test_all_ranking_pages_and_app_profiles_have_canonical_metadata(client: Any) -> None:
    from tests.test_sitemap_seo_hygiene import _SeoParser

    sitemap = client.get("/sitemap-core.xml").text
    paths = ["/encrypted-ai", "/encrypted-ai/models", "/app-rankings", "/app-rankings/models"]
    paths.extend(f"/apps/{slug}" for slug in directory().profiles)
    titles = set()
    for path in paths:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 200, path
        parser = _SeoParser()
        parser.feed(response.text)
        assert parser.canonical == f"https://trustedrouter.com{path}"
        assert f"<loc>{parser.canonical}</loc>" in sitemap, path
        assert 120 <= len(parser.description or "") <= 160, (path, parser.description)
        assert parser.title and len(parser.title) <= 60 and parser.title not in titles, path
        titles.add(parser.title)


def test_ranking_omits_known_probes_but_not_apps_with_similar_names() -> None:
    rows = [
        _row("G135-NYTE-Title", "", CONF, t30=100),
        _row("G153-App-B", "g153-b.example", PLAIN, t30=100),
        _row("g165 <b>probe</b> & test", "", PLAIN, t30=100),
        _row("G135 Studio", "", CONF, t30=10),
    ]
    snapshot = aggregate_encrypted_ai(rows, generated_at=GENERATED_AT)
    for all_privacy in (True, False):
        apps = directory_view(snapshot, all_privacy=all_privacy)["windows"][2]["apps"]
        assert [(a["rank"], a["name"]) for a in apps] == [(1, "G135 Studio")]


def test_the_shipped_directory_hides_robot_robot_and_human() -> None:
    rows = [
        _row("Robot, Robot, and Human", "robotrobotandhuman.com", CONF, t7=9_000, t30=9_000),
        _row("Robot, Robot, and Human", "", CONF, t7=9_000, t30=9_000),
        _row("Kilo Code", "kilocode.ai", CONF, t7=10, t30=10),
    ]
    week = aggregate_encrypted_ai(rows, generated_at=GENERATED_AT)["windows"]["week"]
    assert [a["domain"] for a in week["apps"]] == ["kilocode.ai"]


def _run_builder(monkeypatch: pytest.MonkeyPatch, *, age: float | None,
                 rows: Any = None) -> list[set[str]]:
    inserted: list[set[str]] = []
    monkeypatch.setenv("CH_PASSWORD", "test")
    monkeypatch.setattr(snapshot_builder, "_utcnow", lambda: dt.datetime(2026, 11, 3, 22, 7, tzinfo=dt.UTC))
    fakes: dict[str, Any] = {
        "_status_inputs": ([], []), "_leaderboard_bands": {1: [], 7: [], 30: []}, "_samples": [], "_video_samples": [],
        "_client_reliability_rows": [], "_client_reliability_signals": {},
    }
    for name, value in fakes.items():
        monkeypatch.setattr(snapshot_builder, name, lambda *_a, _v=value, **_k: _v)
    monkeypatch.setattr(snapshot_builder, "_encrypted_ai_age_seconds", lambda _p, *, now: age)

    def encrypted_rows(_password: str) -> Any:
        if isinstance(rows, Exception):
            raise rows
        return rows if rows is not None else [_row("Acme", "acme.com", CONF, t7=1, t30=1)]

    monkeypatch.setattr(snapshot_builder, "_encrypted_ai_rows", encrypted_rows)

    def fake_query(_password: str, sql: str, *, input_bytes: bytes | None = None, **_k: Any) -> str:
        assert sql.startswith("INSERT INTO public_analytics_snapshots")
        inserted.append({json.loads(line)["name"] for line in (input_bytes or b"").decode().splitlines()})
        return ""

    monkeypatch.setattr(snapshot_builder, "_query", fake_query)
    assert snapshot_builder.main() == 0
    return inserted


@pytest.mark.parametrize(("age", "built"), [(None, True), (14 * 60, True), (13 * 60, False), (-5, True)])
def test_the_builder_rebuilds_the_ranking_when_it_is_old(
    monkeypatch: pytest.MonkeyPatch, age: float | None, built: bool
) -> None:
    inserted = _run_builder(monkeypatch, age=age)
    assert "apps" in inserted[0] and "encrypted_ai" not in inserted[0]
    assert (inserted[1:] == [{"encrypted_ai"}]) is built


@pytest.mark.parametrize("failure", [RuntimeError("query"), ValueError("schema"), json.JSONDecodeError("x", "y", 0)])
def test_a_failed_ranking_build_never_stops_the_core_snapshots(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    inserted = _run_builder(monkeypatch, age=None, rows=failure)
    assert len(inserted) == 1 and "leaderboard" in inserted[0]


def test_hostile_app_titles_are_escaped(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from trusted_router.routes import public as public_routes

    snapshot = aggregate_encrypted_ai(
        [_row('<script>alert(1)</script>"', "evil.example", CONF, t7=1, t30=1)], generated_at=GENERATED_AT
    )
    monkeypatch.setattr(public_routes, "_encrypted_ai_snapshot", lambda _settings: snapshot)
    html = client.get("/encrypted-ai").text
    assert "<script>alert(1)" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_the_page_reader_backs_off_and_never_serves_a_stale_ranking(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from trusted_router.routes import public as public_routes

    clock = [1_000.0]
    reads: list[str] = []
    fresh = {"generated_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"), "windows": {}}
    stale = {"generated_at": "2020-01-01T00:00:00Z", "windows": {}}
    answers: list[Any] = [fresh, RuntimeError("down"), stale]

    def read(name: str) -> Any:
        reads.append(name)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(public_routes, "_ENCRYPTED_AI_CACHE", None)
    monkeypatch.setattr(public_routes.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(public_routes, "_precomputed_public_analytics_snapshot", read)
    settings = cast(Settings, SimpleNamespace(environment="production"))
    assert public_routes._encrypted_ai_snapshot(settings) == fresh
    assert public_routes._encrypted_ai_snapshot(settings) == fresh and len(reads) == 1  # cached
    clock[0] += 60
    assert public_routes._encrypted_ai_snapshot(settings) == fresh  # read failed: last good, still fresh
    assert public_routes._encrypted_ai_snapshot(settings) == fresh and len(reads) == 2  # no retry storm
    monkeypatch.setattr(public_routes, "_ENCRYPTED_AI_CACHE", (clock[0], stale))
    assert public_routes._encrypted_ai_snapshot(settings) is None  # too old to call "this week"


def test_the_builder_query_reads_names_and_counts_only(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_query(_password: str, sql: str, **_k: Any) -> str:
        seen.append(sql)
        return json.dumps(_row("Acme", "acme.com", CONF, t30=1)) + "\n"

    monkeypatch.setattr(snapshot_builder, "_query", fake_query)
    rows = snapshot_builder._encrypted_ai_rows("pw")
    assert rows[0]["app"] == "Acme"
    sql = seen[0]
    for forbidden in ("workspace_id", "key_id", "user", "session_id", "tenant_id"):
        assert forbidden not in sql, forbidden
    assert "INTERVAL 30 DAY" in sql and "synthetic = 0" in sql and "LIMIT" in sql
    assert "SETTINGS max_execution_time = " in sql


def test_the_listing_loader_normalizes_hidden_entries(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    raw = json.loads(encrypted_ai.LISTINGS_PATH.read_text(encoding="utf-8"))
    raw["hidden"] = ["WWW.Acme.COM", " Zed "]
    path = tmp_path / "listings.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(encrypted_ai, "LISTINGS_PATH", path)
    encrypted_ai.directory.cache_clear()
    try:
        assert directory().hidden == frozenset({"acme.com", "zed"})
    finally:
        encrypted_ai.directory.cache_clear()
