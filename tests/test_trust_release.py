from __future__ import annotations

import functools
import re

import pytest
from fastapi.testclient import TestClient
from pytest_httpx import HTTPXMock

from tests.real_time_free import FakeClock, FakeTimeLoop
from trusted_router.config import Settings
from trusted_router.main import create_app
from trusted_router.routes import public
from trusted_router.services.trust_release import (
    TrustReleaseResolver,
    TrustReleaseUnavailable,
    validated_aws_metadata,
)

SOURCE_COMMIT = "5e7c096"
IMAGE_DIGEST = "sha256:" + "7f" * 32
IMAGE_REFERENCE = (
    f"us-central1-docker.pkg.dev/quill-cloud-proxy/quill/enclave-multi:gcp-release-{SOURCE_COMMIT}"
)


@pytest.fixture
def app_release_clocks_stand_still(monkeypatch: pytest.MonkeyPatch) -> None:
    """The app's own resolvers read clocks that do not move, so every request
    of a test finds the record as old as the one before did."""
    monkeypatch.setattr(public, "TrustReleaseResolver", functools.partial(
        TrustReleaseResolver, monotonic=FakeClock().monotonic, wall_clock=lambda: 1_790_000_000.0))


def release_payload() -> dict[str, object]:
    return {
        "platform": "gcp-confidential-space",
        "attestation_issuer": "https://confidentialcomputing.googleapis.com",
        "attestation_audience": "quill-cloud",
        "source_repo": "https://github.com/Lore-Hex/quill-cloud-proxy",
        "source_commit": SOURCE_COMMIT,
        "image_reference": IMAGE_REFERENCE,
        "image_digest": IMAGE_DIGEST,
    }


@pytest.mark.asyncio
async def test_live_release_is_validated_and_cached(httpx_mock: HTTPXMock) -> None:
    monotonic = [100.0]
    wall_clock = [600.0]
    httpx_mock.add_response(
        method="GET",
        url="https://trust.example/release.json?tr_cache_bucket=10",
        json=release_payload(),
    )
    resolver = TrustReleaseResolver(
        Settings(trust_gcp_release_url="https://trust.example/release.json"),
        monotonic=lambda: monotonic[0],
        wall_clock=lambda: wall_clock[0],
    )

    first = await resolver.resolve()
    second = await resolver.resolve()

    assert first.status == "live"
    assert first.metadata["image_digest"] == IMAGE_DIGEST
    assert second == first
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_release_uses_independent_validated_fallback(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(
        url="https://trust.trustedrouter.com/release.json?tr_cache_bucket=10",
        status_code=503,
    )
    httpx_mock.add_response(
        url="https://trust.backup.example/release.json?tr_cache_bucket=10",
        json=release_payload(),
    )
    resolver = TrustReleaseResolver(
        Settings(
            trust_gcp_release_url="https://trust.trustedrouter.com/release.json",
            trust_gcp_release_fallback_urls=("https://trust.backup.example/release.json"),
        ),
        monotonic=lambda: 100.0,
        wall_clock=lambda: 600.0,
    )

    release = await resolver.resolve()

    assert release.status == "live"
    assert release.metadata["image_digest"] == IMAGE_DIGEST
    assert [str(request.url) for request in httpx_mock.get_requests()] == [
        "https://trust.trustedrouter.com/release.json?tr_cache_bucket=10",
        "https://trust.backup.example/release.json?tr_cache_bucket=10",
    ]


@pytest.mark.asyncio
async def test_live_release_uses_bounded_stale_cache_on_refresh_error(
    httpx_mock: HTTPXMock,
) -> None:
    monotonic = [0.0]
    wall_clock = [600.0]
    httpx_mock.add_response(
        url="https://trust.example/release.json?tr_cache_bucket=10",
        json=release_payload(),
    )
    httpx_mock.add_response(
        url="https://trust.example/release.json?tr_cache_bucket=11",
        status_code=503,
    )
    httpx_mock.add_response(
        url="https://trust.example/release.json?tr_cache_bucket=16",
        status_code=503,
    )
    resolver = TrustReleaseResolver(
        Settings(trust_gcp_release_url="https://trust.example/release.json"),
        monotonic=lambda: monotonic[0],
        wall_clock=lambda: wall_clock[0],
    )
    assert (await resolver.resolve()).status == "live"

    monotonic[0] = 61.0
    wall_clock[0] = 660.0
    stale = await resolver.resolve()
    throttled_stale = await resolver.resolve()

    assert stale.status == "stale"
    assert stale.metadata["image_digest"] == IMAGE_DIGEST
    assert throttled_stale == stale
    assert len(httpx_mock.get_requests()) == 2

    monotonic[0] = 361.0
    wall_clock[0] = 960.0
    with pytest.raises(TrustReleaseUnavailable):
        await resolver.resolve()
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.asyncio
async def test_live_release_rejects_invalid_or_expired_metadata(
    httpx_mock: HTTPXMock,
) -> None:
    monotonic = [0.0]
    wall_clock = [600.0]
    invalid = release_payload()
    invalid["image_digest"] = "sha256:not-a-digest"
    httpx_mock.add_response(
        url="https://trust.example/invalid.json?tr_cache_bucket=10",
        json=invalid,
    )
    resolver = TrustReleaseResolver(
        Settings(trust_gcp_release_url="https://trust.example/invalid.json"),
        monotonic=lambda: monotonic[0],
        wall_clock=lambda: wall_clock[0],
    )

    with pytest.raises(TrustReleaseUnavailable):
        await resolver.resolve()
    with pytest.raises(TrustReleaseUnavailable):
        await resolver.resolve()
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_a_validator_raising_an_unforeseen_class_is_still_unavailable_not_a_crash(
    httpx_mock: HTTPXMock,
) -> None:
    """The resolver cannot know its validator's exception vocabulary.

    `validator` is a constructor parameter, so the set of exceptions it can
    raise is not knowable here — and this used to be an enumeration,
    `except (httpx.HTTPError, TypeError, ValueError)`. The enumeration was
    wrong: validated_azure_metadata was widened to parse region URLs with
    httpx.URL, which raises httpx.InvalidURL, a plain Exception outside
    httpx.HTTPError. It escaped resolve(), sailed past the route's
    `except TrustReleaseUnavailable`, and /trust/azure-release.json answered 500
    with no fallback and no backoff.

    Asserted with a validator raising a class nothing in this repo raises,
    because the point is not that InvalidURL is handled now — it is that a
    failure to produce a validated record is ONE outcome for a mirror however it
    arrives. The backoff is asserted too: an escape skips the whole failure
    path, so every subsequent request went back to the upstream.
    """

    class UnforeseenValidatorError(Exception):
        pass

    def hostile_validator(payload: object) -> dict[str, object]:
        raise UnforeseenValidatorError("a class this layer was never told about")

    httpx_mock.add_response(
        url="https://trust.example/release.json?tr_cache_bucket=10",
        json=release_payload(),
    )
    resolver = TrustReleaseResolver(
        Settings(trust_gcp_release_url="https://trust.example/release.json"),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 600.0,
        validator=hostile_validator,
    )

    with pytest.raises(TrustReleaseUnavailable) as first:
        await resolver.resolve()
    with pytest.raises(TrustReleaseUnavailable):
        await resolver.resolve()

    assert isinstance(first.value.__cause__, UnforeseenValidatorError), (
        "the cause has to travel with it, or a real bug becomes an untraceable 503"
    )
    assert len(httpx_mock.get_requests()) == 1, "the second resolve must be inside the backoff"


@pytest.mark.asyncio
async def test_live_release_rejects_oversized_response(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://trust.example/large.json?tr_cache_bucket=10",
        content=b"x" * (64 * 1024 + 1),
    )
    resolver = TrustReleaseResolver(
        Settings(trust_gcp_release_url="https://trust.example/large.json"),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 600.0,
    )

    with pytest.raises(TrustReleaseUnavailable):
        await resolver.resolve()


@pytest.mark.asyncio
async def test_empty_release_url_uses_embedded_local_metadata(
    httpx_mock: HTTPXMock,
) -> None:
    resolver = TrustReleaseResolver(
        Settings(
            trust_gcp_source_commit=SOURCE_COMMIT,
            trust_gcp_image_reference=IMAGE_REFERENCE,
            trust_gcp_image_digest=IMAGE_DIGEST,
        )
    )

    release = await resolver.resolve()

    assert release.status == "embedded"
    assert release.metadata["image_digest"] == IMAGE_DIGEST
    assert httpx_mock.get_requests() == []


@pytest.mark.usefixtures("app_release_clocks_stand_still")
def test_alias_trust_routes_render_live_release(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        method="GET",
        url=re.compile(
            r"https://trust\.trustedrouter\.com/trust/gcp-release\.json"
            r"\?tr_cache_bucket=\d+"
        ),
        json=release_payload(),
    )
    settings = Settings(
        environment="test",
        trust_gcp_release_url=("https://trust.trustedrouter.com/trust/gcp-release.json"),
        trust_gcp_source_commit="stale000",
        trust_gcp_image_reference=(
            "us-central1-docker.pkg.dev/quill-cloud-proxy/quill/enclave-multi:gcp-release-stale000"
        ),
        trust_gcp_image_digest="sha256:" + "00" * 32,
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        page = client.get("/", headers={"host": "trust.allyrouter.com"})
        digest = client.get(
            "/trust/image-digest-gcp.txt",
            headers={"host": "trust.allyrouter.com"},
        )
        release = client.get(
            "/trust/gcp-release.json",
            headers={"host": "trust.allyrouter.com"},
        )

    assert page.status_code == 200
    assert page.headers["x-trustedrouter-release-status"] == "live"
    assert IMAGE_DIGEST in page.text
    assert "https://api.allyrouter.com/attestation" in page.text
    assert digest.status_code == 200
    assert digest.text.strip() == IMAGE_DIGEST
    assert release.json()["release_metadata_status"] == "live"
    assert release.json()["api_base_urls"] == [
        "https://api.trustedrouter.com/v1",
        "https://api.allyrouter.com/v1",
        "https://api.uptimerouter.com/v1",
    ]
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.usefixtures("app_release_clocks_stand_still")
def test_alias_trust_route_fails_closed_without_live_or_cached_release(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/release\.json\?tr_cache_bucket=\d+"),
        status_code=503,
    )
    settings = Settings(
        environment="test",
        trust_gcp_release_url="https://trust.example/release.json",
        trust_gcp_image_digest="sha256:" + "00" * 32,
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        page = client.get("/", headers={"host": "trust.allyrouter.com"})
        digest = client.get(
            "/trust/image-digest-gcp.txt",
            headers={"host": "trust.allyrouter.com"},
        )

    assert page.status_code == 503
    assert page.headers["x-trustedrouter-release-status"] == "unavailable"
    assert "Live release record unavailable" in page.text
    assert "sha256:" + "00" * 32 not in page.text
    assert digest.status_code == 503
    assert digest.text.strip() == "live-release-unavailable"
    assert digest.headers["cache-control"] == "no-store"
    assert len(httpx_mock.get_requests()) == 1


# --- AWS and Azure serving planes -------------------------------------------
#
# These are deploy-time configured rather than resolved live, so the risk they
# carry is the opposite of the GCP record's: not a fetch that fails, but a
# value that quietly stops being true. The tests below pin the two behaviours
# that keep that survivable — an unconfigured plane must not render as a
# measurement, and the accepted set must always contain what should be serving.

AWS_PCR0 = "ae" + "f4" * 23 + "8a"
AWS_PCR0_PREVIOUS = "bb" + "c1" * 23 + "9d"
AZURE_HOSTDATA = "44" + "e4" * 31
AZURE_HOSTDATA_PREVIOUS = "77" + "a2" * 31


def configured_multicloud_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "environment": "test",
        "trust_aws_pcr0": AWS_PCR0,
        "trust_azure_hostdata": AZURE_HOSTDATA,
        "trust_azure_attestation_issuers": "https://trquilluaen.uaen.attest.azure.net",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_aws_and_azure_release_records_publish_configured_measurements() -> None:
    settings = configured_multicloud_settings()
    with TestClient(create_app(settings, init_observability=False)) as client:
        aws = client.get("/trust/aws-release.json")
        azure = client.get("/trust/azure-release.json")

    assert aws.status_code == 200
    assert aws.json()["platform"] == "aws-nitro-enclaves"
    assert aws.json()["pcr0"] == AWS_PCR0
    assert aws.json()["accepted_pcr0s"] == [AWS_PCR0]
    assert aws.json()["measurement_type"] == "nitro-pcr0-sha384"
    assert aws.json()["tls"]["mode"] == "acme-inside-nitro-enclave"
    assert "exporter" in aws.json()["tls"]["certificate_binding"]

    assert azure.status_code == 200
    assert azure.json()["platform"] == "azure-confidential-containers-sev-snp"
    assert azure.json()["hostdata"] == AZURE_HOSTDATA
    assert azure.json()["accepted_hostdata"] == [AZURE_HOSTDATA]
    assert azure.json()["attestation_issuers"] == ["https://trquilluaen.uaen.attest.azure.net"]
    # Same repo set as GCP, so a reader comparing planes sees one source of code.
    assert azure.json()["source_repositories"] == aws.json()["source_repositories"]


def test_unconfigured_plane_fails_closed_rather_than_publishing_a_placeholder() -> None:
    # The bug this prevents shipped once already on the Quill trust bucket: a
    # measurement file that outlived the enclave it described. Serving 200 with
    # "not-configured" would be the same mistake in a new costume — a verifier
    # scripting against this must get "no answer", not a string to compare.
    settings = Settings(environment="test")
    with TestClient(create_app(settings, init_observability=False)) as client:
        aws = client.get("/trust/aws-release.json")
        azure = client.get("/trust/azure-release.json")
        pcr0 = client.get("/trust/pcr0-aws.txt")
        hostdata = client.get("/trust/hostdata-azure.txt")

    assert aws.status_code == 503
    assert azure.status_code == 503
    assert aws.json()["release_metadata_status"] == "not-configured"
    assert azure.json()["release_metadata_status"] == "not-configured"
    assert aws.json()["accepted_pcr0s"] == []
    assert azure.json()["accepted_hostdata"] == []
    assert aws.headers["cache-control"] == "no-store"
    assert azure.headers["cache-control"] == "no-store"
    assert pcr0.status_code == 503
    assert hostdata.status_code == 503
    assert pcr0.text == ""
    assert hostdata.text == ""


def test_bind_window_publishes_both_measurements_with_the_incoming_one_primary() -> None:
    # During a rollout the released key is bound to both measurements at once,
    # so a verifier that accepts only one fails exactly while a deploy is in
    # flight. Both values must be published, and the primary must survive being
    # omitted from the accepted list — a set that rejects the enclave currently
    # answering is worse than no set at all.
    settings = configured_multicloud_settings(
        trust_aws_accepted_pcr0s=AWS_PCR0_PREVIOUS,
        trust_azure_accepted_hostdata=f"{AZURE_HOSTDATA_PREVIOUS},{AZURE_HOSTDATA}",
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        aws = client.get("/trust/aws-release.json").json()
        azure = client.get("/trust/azure-release.json").json()
        pcr0 = client.get("/trust/pcr0-aws.txt")

    assert aws["pcr0"] == AWS_PCR0
    assert aws["accepted_pcr0s"] == [AWS_PCR0, AWS_PCR0_PREVIOUS]
    assert azure["hostdata"] == AZURE_HOSTDATA
    # Configured twice (primary plus the accepted list); published once.
    assert azure["accepted_hostdata"] == [AZURE_HOSTDATA, AZURE_HOSTDATA_PREVIOUS]
    assert pcr0.status_code == 200
    assert pcr0.text.split() == [AWS_PCR0, AWS_PCR0_PREVIOUS]


def test_trust_page_shows_every_plane_and_flags_the_ones_without_a_measurement() -> None:
    configured = configured_multicloud_settings(trust_gcp_image_digest="sha256:" + "00" * 32)
    with TestClient(create_app(configured, init_observability=False)) as client:
        page = client.get("/trust").text
    assert AWS_PCR0 in page
    assert AZURE_HOSTDATA in page
    assert "aws-release.json" in page
    assert "azure-release.json" in page
    assert "No measurement is available for this plane right now" not in page

    bare = Settings(environment="test", trust_gcp_image_digest="sha256:" + "00" * 32)
    with TestClient(create_app(bare, init_observability=False)) as client:
        bare_page = client.get("/trust").text
    # Absence has to be legible on the page too, not just in the JSON.
    assert bare_page.count("No measurement is available for this plane right now") == 2


def test_trust_page_renders_the_plane_records_the_json_routes_serve(
    httpx_mock: HTTPXMock,
) -> None:
    # /trust rendered AWS and Azure from local settings while
    # /trust/aws-release.json and /trust/azure-release.json mirrored the
    # plane-owned records. A control plane with no local measurement settings
    # then served both records and printed "No measurement published" on the
    # page. The page renders the records the routes serve, on /trust and on
    # the trust hostnames.
    pcr0, hostdata = "ab" * 48, "44" * 32
    issuer = "https://trquilluaen.uaen.attest.azure.net"
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/aws\.json\?tr_cache_bucket=\d+"),
        json=_aws_upstream(pcr0, [pcr0]),
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/azure\.json\?tr_cache_bucket=\d+"),
        json=_azure_upstream(hostdata, issuer),
        is_reusable=True,
    )
    settings = Settings(
        environment="test",
        trust_gcp_image_digest="sha256:" + "00" * 32,
        trust_aws_release_url="https://trust.example/aws.json",
        trust_azure_release_url="https://trust.example/azure.json",
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        pages = [
            client.get("/trust").text,
            client.get("/", headers={"host": "trust.allyrouter.com"}).text,
        ]
        aws = client.get("/trust/aws-release.json").json()
        azure = client.get("/trust/azure-release.json").json()

    assert (aws["pcr0"], azure["hostdata"]) == (pcr0, hostdata)
    for page in pages:
        assert "No measurement is available for this plane right now" not in page
        assert aws["pcr0"] in page
        assert azure["hostdata"] in page
        assert issuer in page


def _canary_observer(**overrides: object) -> Settings:
    return Settings(
        environment="canary",
        service_surface="observer",
        observer_internal_token="observer-only-" + "o" * 32,
        **overrides,  # type: ignore[arg-type]
    )


def test_canary_planes_mirror_the_canonical_release_records() -> None:
    # The AWS and Azure control planes run as canary. The defaults applied to
    # production only, so those planes had no record URL, answered 503 for
    # /trust/aws-release.json and /trust/azure-release.json, and printed "No
    # measurement published" on their /trust pages.
    settings = _canary_observer()

    assert (
        settings.trust_gcp_release_url,
        settings.trust_aws_release_url,
        settings.trust_azure_release_url,
    ) == (
        "https://trust.trustedrouter.com/trust/gcp-release.json",
        "https://trust.trustedrouter.com/trust/aws-release.json",
        "https://trust.trustedrouter.com/trust/azure-release.json",
    )


@pytest.mark.parametrize(
    "field", ["trust_gcp_release_url", "trust_aws_release_url", "trust_azure_release_url"]
)
def test_a_deployed_plane_refuses_a_release_url_that_is_not_https(field: str) -> None:
    with pytest.raises(ValueError, match=f"TR_{field.upper()}=https://"):
        _canary_observer(**{field: "http://trust.example/record.json"})


@pytest.mark.parametrize("environment", ["local", "test"])
def test_local_and_test_environments_have_no_default_release_urls(
    environment: str, httpx_mock: HTTPXMock
) -> None:
    settings = Settings(environment=environment, trust_gcp_image_digest="sha256:" + "00" * 32)
    assert (
        settings.trust_gcp_release_url,
        settings.trust_aws_release_url,
        settings.trust_azure_release_url,
    ) == ("", "", "")
    with TestClient(create_app(settings, init_observability=False)) as client:
        for path in ("/trust", "/trust/aws-release.json", "/trust/azure-release.json"):
            client.get(path)
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("stale", ["aws", "azure"])
@pytest.mark.parametrize("fresh_seconds", [None, 1.0])
@pytest.mark.parametrize("past_expiry", [0.0, 0.1])
def test_a_stale_plane_record_is_labelled_and_keeps_the_page_out_of_caches(
    stale: str,
    fresh_seconds: float | None,
    past_expiry: float,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The mirror serves its last validated copy for a while after a refresh
    # fails, and that plane's routes mark the copy no-store. The page renders
    # the same copy, so it must not be cached publicly either. The other plane
    # stays live and cacheable, so only the stale record can make the page
    # no-store.
    from trusted_router.routes import public as public_routes
    from trusted_router.services import trust_release

    if fresh_seconds is None:
        assert trust_release._FRESH_SECONDS == 60.0
    else:
        monkeypatch.setattr(trust_release, "_FRESH_SECONDS", fresh_seconds)

    clock = FakeClock(1000.375)
    base_wall = 1_700_000_000.0
    real_resolver = TrustReleaseResolver

    def make_resolver(*args: object, **kwargs: object) -> TrustReleaseResolver:
        kwargs.setdefault("monotonic", clock.monotonic)
        kwargs.setdefault("wall_clock", lambda: base_wall + (clock.monotonic() - 1000.375))
        return real_resolver(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(public_routes, "TrustReleaseResolver", make_resolver)
    measurement = {"aws": "ab" * 48, "azure": "44" * 32}
    upstream = {
        "aws": _aws_upstream(measurement["aws"], [measurement["aws"]]),
        "azure": _azure_upstream(measurement["azure"]),
    }
    live = "azure" if stale == "aws" else "aws"
    stale_url = re.compile(rf"https://trust\.example/{stale}\.json\?tr_cache_bucket=\d+")
    httpx_mock.add_response(url=stale_url, json=upstream[stale])
    httpx_mock.add_response(url=stale_url, status_code=500)
    httpx_mock.add_response(
        url=re.compile(rf"https://trust\.example/{live}\.json\?tr_cache_bucket=\d+"),
        json=upstream[live],
        is_reusable=True,
    )
    settings = Settings(
        environment="test",
        trust_gcp_image_digest="sha256:" + "00" * 32,
        trust_aws_release_url="https://trust.example/aws.json",
        trust_azure_release_url="https://trust.example/azure.json",
    )
    text = {"aws": "/trust/pcr0-aws.txt", "azure": "/trust/hostdata-azure.txt"}
    with TestClient(create_app(settings, init_observability=False)) as client:
        first = client.get(f"/trust/{stale}-release.json")
        # Just before _FRESH_SECONDS, the cached copy is still served live.
        clock.advance(trust_release._FRESH_SECONDS - 0.125)
        still_live = client.get(f"/trust/{stale}-release.json")
        assert still_live.headers["x-trustedrouter-release-status"] == "live"
        # At the exact _FRESH_SECONDS boundary or just past it, refresh runs,
        # gets 500, and serves stale.
        clock.advance(0.125 + past_expiry)
        page = client.get("/trust")
        stale_routes = [client.get(f"/trust/{stale}-release.json"), client.get(text[stale])]
        live_routes = [client.get(f"/trust/{live}-release.json"), client.get(text[live])]
        # Well inside the stale window, not only at its start, the record is
        # still served stale.
        clock.advance(0.1)
        stale_routes += [client.get(f"/trust/{stale}-release.json"), client.get(text[stale])]

    assert first.headers["x-trustedrouter-release-status"] == "live"
    for response in stale_routes:
        assert response.status_code == 200
        assert response.headers["x-trustedrouter-release-status"] == "stale"
        assert response.headers["cache-control"] == "no-store"
    assert stale_routes[1].text == stale_routes[3].text == f"{measurement[stale]}\n"
    for response in live_routes:
        assert response.headers["x-trustedrouter-release-status"] == "live"
        assert response.headers["cache-control"] == "max-age=60, public"
    assert measurement[stale] in page.text
    assert measurement[live] in page.text
    assert page.text.count("This plane's release record could not be refreshed") == 1
    assert page.headers["cache-control"] == "no-store"
    # The page's status header is the GCP record's, embedded in this test.
    assert page.headers["x-trustedrouter-release-status"] == "embedded"


@pytest.mark.parametrize("down", ["aws", "azure"])
def test_a_plane_with_no_record_keeps_the_page_out_of_caches(
    down: str, httpx_mock: HTTPXMock
) -> None:
    # With a plane's upstream down and nothing cached, its record route has no
    # measurement to serve: 503, no-store. The page says there is none and is
    # not cached either. The other plane publishes, so the note shows once.
    measurement = {"aws": "ab" * 48, "azure": "44" * 32}
    upstream = {
        "aws": _aws_upstream(measurement["aws"], [measurement["aws"]]),
        "azure": _azure_upstream(measurement["azure"]),
    }
    up = "azure" if down == "aws" else "aws"
    httpx_mock.add_response(
        url=re.compile(rf"https://trust\.example/{down}\.json\?tr_cache_bucket=\d+"),
        status_code=500,
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=re.compile(rf"https://trust\.example/{up}\.json\?tr_cache_bucket=\d+"),
        json=upstream[up],
        is_reusable=True,
    )
    settings = Settings(
        environment="test",
        trust_gcp_image_digest="sha256:" + "00" * 32,
        trust_aws_release_url="https://trust.example/aws.json",
        trust_azure_release_url="https://trust.example/azure.json",
    )
    text = {"aws": "/trust/pcr0-aws.txt", "azure": "/trust/hostdata-azure.txt"}
    with TestClient(create_app(settings, init_observability=False)) as client:
        down_routes = [client.get(f"/trust/{down}-release.json"), client.get(text[down])]
        up_routes = [client.get(f"/trust/{up}-release.json"), client.get(text[up])]
        page = client.get("/trust")

    for response in down_routes:
        assert (response.status_code, response.headers["cache-control"]) == (503, "no-store")
        assert response.headers["x-trustedrouter-release-status"] == "unavailable"
    for response in up_routes:
        assert (response.status_code, response.headers["x-trustedrouter-release-status"]) == (
            200,
            "live",
        )
    assert up_routes[1].text == f"{measurement[up]}\n"
    assert page.status_code == 200
    assert measurement[up] in page.text
    assert page.text.count("No measurement is available for this plane right now") == 1
    assert page.headers["cache-control"] == "no-store"


# --- A mirror serves a record; it does not rewrite it ------------------------


def test_gcp_record_describes_the_gcp_plane_from_every_deployment() -> None:
    # Shipped live for some time: the AWS- and Azure-hosted control planes each
    # served a gcp-confidential-space record, Google issuer and audience intact,
    # whose api_base_url pointed at their OWN gateway — because api_base_url came
    # from per-deployment settings. Verified on production 2026-08-15:
    # aws.trustedrouter.com advertised https://api-aws.trustedrouter.com/v1.
    #
    # A verifier following that record fetches COSE_Sign1 CBOR over a self-signed
    # certificate while expecting a Confidential Space JWT, and correctly
    # concludes the running code does not match the published measurement. The
    # accusation of tampering is manufactured entirely by us, which makes this
    # worse than serving nothing.
    from trusted_router.trust import gcp_release

    canonical = Settings(environment="test", trust_gcp_image_digest="sha256:" + "11" * 32)
    aws_hosted = Settings(
        environment="test",
        trust_gcp_image_digest="sha256:" + "11" * 32,
        api_base_url="https://api-aws.trustedrouter.com/v1",
    )
    azure_hosted = Settings(
        environment="test",
        trust_gcp_image_digest="sha256:" + "11" * 32,
        api_base_url="https://api-azure.trustedrouter.com/v1",
    )

    for settings in (canonical, aws_hosted, azure_hosted):
        record = gcp_release(settings)
        assert record["platform"] == "gcp-confidential-space"
        assert record["api_base_url"] == "https://api.trustedrouter.com/v1", (
            "a GCP record must name the GCP plane no matter which deployment mirrors it"
        )
        assert record["tls"]["hostname"] == "api.trustedrouter.com"
        # The two fields must never disagree about which host terminates the
        # prompt path; that disagreement is what makes the record unverifiable.
        assert record["api_base_url"] == f"https://{record['tls']['hostname']}/v1"
        # The PLURAL had the same leak and kept it after the scalar was fixed:
        # api_base_urls was built with api_base_url_for_domain(), which returns
        # settings.api_base_url for the canonical domain — per-deployment — so
        # entry 0 of a gcp-confidential-space record served from the AWS-hosted
        # control plane named api-aws.trustedrouter.com. Every entry is a
        # property of the GCP plane, and must pair with tls.hostnames entry for
        # entry.
        assert record["api_base_urls"] == [
            f"https://{hostname}/v1" for hostname in record["tls"]["hostnames"]
        ]
        assert record["api_base_urls"][0] == record["api_base_url"]
        assert not any("api-aws" in url or "api-azure" in url for url in record["api_base_urls"])


def test_gcp_endpoint_fields_are_derived_from_the_domain_not_hardcoded() -> None:
    # Without this case the assertions above pass against a hardcoded
    # "api.trustedrouter.com", because the default domain makes the literal and
    # the derived value identical. Exercising a different canonical domain is
    # what proves the value is computed rather than coincidentally right — the
    # difference matters the day the record is served under another domain.
    from trusted_router.trust import gcp_release

    settings = Settings(
        environment="test",
        trusted_domain="allyrouter.com",
        trust_gcp_image_digest="sha256:" + "22" * 32,
    )
    record = gcp_release(settings)
    assert record["tls"]["hostname"] == "api.allyrouter.com"
    assert record["api_base_url"] == "https://api.allyrouter.com/v1"


def test_every_plane_record_is_self_consistent_about_its_own_endpoint() -> None:
    from trusted_router.trust import aws_release, azure_release, gcp_release

    settings = configured_multicloud_settings(
        trust_gcp_image_digest="sha256:" + "11" * 32,
        api_base_url="https://api-aws.trustedrouter.com/v1",
    )
    for record in (gcp_release(settings), aws_release(settings), azure_release(settings)):
        assert record["api_base_url"] == f"https://{record['tls']['hostname']}/v1", (
            f"{record['platform']} points a verifier at {record['api_base_url']} while "
            f"claiming TLS terminates at {record['tls']['hostname']}"
        )


def test_rolling_accepted_set_survives_the_mirror(httpx_mock: HTTPXMock) -> None:
    # Live on 2026-08-15: trust.trustedrouter.com correctly published BOTH
    # digests mid-roll, and trustedrouter.com republished only the incoming one
    # because the resolver kept just three scalar fields. The fleet was still
    # serving the outgoing digest, so anyone verifying against the control
    # plane's copy would have concluded the enclave did not match its published
    # measurement. Narrowing a pin in transit turns a mirror into an author.
    outgoing = "sha256:" + "a7" * 32
    incoming = "sha256:" + "7a" * 32
    payload = release_payload()
    payload["image_digest"] = incoming
    payload["accepted_image_digests"] = [outgoing, incoming]
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/release\.json\?tr_cache_bucket=\d+"),
        json=payload,
    )
    settings = Settings(
        environment="test", trust_gcp_release_url="https://trust.example/release.json"
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        record = client.get("/trust/gcp-release.json").json()

    assert record["image_digest"] == incoming
    assert outgoing in record["accepted_image_digests"], (
        "the still-serving digest was dropped; a verifier hitting an enclave that "
        "has not rolled yet would read this record as a measurement mismatch"
    )
    assert record["release_state"] == "rolling"


def test_primary_digest_is_always_in_its_own_accepted_set(httpx_mock: HTTPXMock) -> None:
    # An upstream record whose accepted set omits its own current digest must
    # not produce a published set that rejects the running enclave.
    payload = release_payload()
    payload["accepted_image_digests"] = ["sha256:" + "cc" * 32]
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/release\.json\?tr_cache_bucket=\d+"),
        json=payload,
    )
    settings = Settings(
        environment="test", trust_gcp_release_url="https://trust.example/release.json"
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        record = client.get("/trust/gcp-release.json").json()
    assert record["image_digest"] in record["accepted_image_digests"]


# --- The control plane mirrors; it does not author ---------------------------


def _aws_upstream(pcr0: str, accepted: list[str]) -> dict[str, object]:
    return {"platform": "aws-nitro-enclaves", "pcr0": pcr0, "accepted_pcr0s": accepted}


def _azure_upstream(
    hostdata: str, issuer: str = "https://trquilluaen.uaen.attest.azure.net"
) -> dict[str, object]:
    return {
        "platform": "azure-confidential-containers-sev-snp",
        "hostdata": hostdata,
        "accepted_hostdata": [hostdata],
        "attestation_issuers": [issuer],
        "regions": [
            {
                "attestation_url": "https://api-azure.trustedrouter.com/attestation",
                "hostdata": hostdata,
                "attestation_issuer": issuer,
            }
        ],
    }


def test_aws_record_is_mirrored_from_the_plane_not_control_plane_config(
    httpx_mock: HTTPXMock,
) -> None:
    # The point of the change: what the AWS enclave runs is published by AWS's
    # own pipeline. If the control plane computed it from its own settings, one
    # deployment would be the authority for three independent planes — a single
    # place to falsify and a single place to fail.
    upstream = "ab" * 48
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/aws\.json\?tr_cache_bucket=\d+"),
        json=_aws_upstream(upstream, [upstream]),
    )
    settings = Settings(
        environment="test",
        trust_aws_release_url="https://trust.example/aws.json",
        trust_aws_pcr0="cd" * 48,  # stale local config, deliberately different
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        record = client.get("/trust/aws-release.json").json()

    assert record["pcr0"] == upstream, "the mirrored record must win over local config"
    assert record["accepted_pcr0s"] == [upstream]


def test_aws_release_metadata_is_validated_and_mirrored(httpx_mock: HTTPXMock) -> None:
    upstream = "ab" * 48
    payload = _aws_upstream(upstream, [upstream])
    payload.update(
        {
            "release_state": "current",
            "source_commit": "445d68c",
            "source_commit_provenance": "operator-asserted",
            "unexpected": "must not pass through",
        }
    )
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/aws\.json\?tr_cache_bucket=\d+"),
        json=payload,
    )
    settings = Settings(
        environment="test", trust_aws_release_url="https://trust.example/aws.json"
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        record = client.get("/trust/aws-release.json").json()

    assert record["release_state"] == "current"
    assert record["source_commit"] == "445d68c"
    assert record["source_commit_provenance"] == "operator-asserted"
    assert "unexpected" not in record


@pytest.mark.parametrize(
    ("field", "value"),
    [("release_state", "bogus"), ("source_commit", "zzz")],
)
def test_aws_release_metadata_refuses_invalid_new_fields(field: str, value: str) -> None:
    upstream = "ab" * 48
    payload = _aws_upstream(upstream, [upstream])
    payload[field] = value

    with pytest.raises(ValueError):
        validated_aws_metadata(payload)


@pytest.mark.parametrize(
    ("configured_commit", "expected_commit"),
    [(None, "not-configured"), ("1234567", "1234567")],
)
def test_aws_release_without_new_metadata_uses_source_commit_fallback(
    httpx_mock: HTTPXMock,
    configured_commit: str | None,
    expected_commit: str,
) -> None:
    upstream = "ab" * 48
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/aws\.json\?tr_cache_bucket=\d+"),
        json=_aws_upstream(upstream, [upstream]),
    )
    settings = Settings(
        environment="test",
        trust_aws_release_url="https://trust.example/aws.json",
        trust_aws_source_commit=configured_commit,
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        record = client.get("/trust/aws-release.json").json()

    assert "release_state" not in record
    assert record["source_commit"] == expected_commit
    assert "source_commit_provenance" not in record


def test_unreachable_upstream_falls_back_without_claiming_it_is_live(
    httpx_mock: HTTPXMock,
) -> None:
    # An upstream outage should degrade to a stale-but-verified measurement
    # rather than to none — but the response must not imply it was just
    # confirmed from the source.
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/aws\.json\?tr_cache_bucket=\d+"), status_code=503
    )
    configured = "ef" * 48
    settings = Settings(
        environment="test",
        trust_aws_release_url="https://trust.example/aws.json",
        trust_aws_pcr0=configured,
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        response = client.get("/trust/aws-release.json")

    assert response.status_code == 200
    assert response.json()["pcr0"] == configured
    assert response.headers["x-trustedrouter-release-status"] == "embedded"


def test_a_poisoned_upstream_record_is_rejected_not_republished(
    httpx_mock: HTTPXMock,
) -> None:
    # Mirroring must not mean repeating whatever arrives. A record whose
    # accepted set excludes its own current measurement would have a verifier
    # reject the very enclave answering them, so it is refused and the verified
    # local fallback is served instead.
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/aws\.json\?tr_cache_bucket=\d+"),
        json=_aws_upstream("ab" * 48, ["cd" * 48]),
    )
    configured = "ef" * 48
    settings = Settings(
        environment="test",
        trust_aws_release_url="https://trust.example/aws.json",
        trust_aws_pcr0=configured,
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        record = client.get("/trust/aws-release.json").json()

    assert record["pcr0"] == configured, "a self-inconsistent upstream record was republished"


def test_azure_mirror_requires_an_issuer_and_carries_every_region(
    httpx_mock: HTTPXMock,
) -> None:
    uaen, syd = "44" * 32, "26" * 32
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/azure\.json\?tr_cache_bucket=\d+"),
        json={
            "platform": "azure-confidential-containers-sev-snp",
            "hostdata": uaen,
            "accepted_hostdata": [uaen, syd],
            "attestation_issuers": [
                "https://trquilluaen.uaen.attest.azure.net",
                "https://trquillsyd.eau.attest.azure.net",
            ],
            "regions": [
                {
                    "attestation_url": "https://api-azure.trustedrouter.com/attestation",
                    "hostdata": uaen,
                    "attestation_issuer": "https://trquilluaen.uaen.attest.azure.net",
                },
                {
                    "attestation_url": "https://api-azure-syd.trustedrouter.com/attestation",
                    "hostdata": syd,
                    "attestation_issuer": "https://trquillsyd.eau.attest.azure.net",
                },
            ],
        },
    )
    settings = Settings(
        environment="test", trust_azure_release_url="https://trust.example/azure.json"
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        record = client.get("/trust/azure-release.json").json()

    # Both regions run different CCE policies, so both hostdata values are
    # permanently correct. Dropping either makes a verifier routed to that
    # region conclude tampering.
    assert record["accepted_hostdata"] == [uaen, syd]
    assert len(record["attestation_issuers"]) == 2
    # ...and WHERE each of them answers has to survive the trip too. This
    # assertion used to be absent while the test's name promised it: the
    # validator whitelisted three scalar keys, so the array never reached
    # trust.azure_release and the drift check had one endpoint to enumerate.
    assert [region["attestation_url"] for region in record["regions"]] == [
        "https://api-azure.trustedrouter.com/attestation",
        "https://api-azure-syd.trustedrouter.com/attestation",
    ]
    assert record["regions"][1]["hostdata"] == syd


def test_azure_record_without_an_issuer_is_rejected(httpx_mock: HTTPXMock) -> None:
    # An MAA record naming no issuer is unverifiable: the reader has no way to
    # know which attestation service's signature to trust, so "hostdata is X"
    # is an unsupported assertion. Republishing it would look like a measurement
    # while carrying none of the evidence that makes one meaningful.
    httpx_mock.add_response(
        url=re.compile(r"https://trust\.example/azure\.json\?tr_cache_bucket=\d+"),
        json={
            "platform": "azure-confidential-containers-sev-snp",
            "hostdata": "44" * 32,
            "accepted_hostdata": ["44" * 32],
            "attestation_issuers": [],
        },
    )
    configured = "99" * 32
    settings = Settings(
        environment="test",
        trust_azure_release_url="https://trust.example/azure.json",
        trust_azure_hostdata=configured,
        trust_azure_attestation_issuers="https://trquilluaen.uaen.attest.azure.net",
    )
    with TestClient(create_app(settings, init_observability=False)) as client:
        record = client.get("/trust/azure-release.json").json()

    assert record["hostdata"] == configured, "an issuer-less upstream record was republished"
    assert record["attestation_issuers"] == ["https://trquilluaen.uaen.attest.azure.net"]


def test_trust_page_fetches_the_plane_records_concurrently(httpx_mock: HTTPXMock) -> None:
    # QUILL-ROUTER-FT: the page awaited the GCP, AWS and Azure records one
    # after another, so a cold cache paid every fetch in series. Each upstream
    # here answers only once the other has also been asked: fetched in
    # series, the first waits out the barrier and fails, and the page shows
    # no measurement for that plane.
    import asyncio

    import httpx

    pcr0, hostdata = "ab" * 48, "44" * 32
    arrived: set[str] = set()

    def answering_after_both(plane: str, body: dict[str, object], both: asyncio.Event):
        async def callback(request):  # type: ignore[no-untyped-def]
            arrived.add(plane)
            if len(arrived) == 2:
                both.set()
            try:
                await asyncio.wait_for(both.wait(), timeout=3.0)
            except TimeoutError:
                return httpx.Response(503, request=request)
            return httpx.Response(200, request=request, json=body)
        return callback

    settings = Settings(
        environment="test",
        trust_gcp_image_digest="sha256:" + "00" * 32,
        trust_aws_release_url="https://trust.example/aws.json",
        trust_azure_release_url="https://trust.example/azure.json",
    )
    app = create_app(settings, init_observability=False)

    async def scenario() -> tuple[httpx.Response, float]:
        loop = asyncio.get_running_loop()
        both = asyncio.Event()
        httpx_mock.add_callback(
            answering_after_both("aws", _aws_upstream(pcr0, [pcr0]), both),
            url=re.compile(r"https://trust\.example/aws\.json\?tr_cache_bucket=\d+"),
        )
        httpx_mock.add_callback(
            answering_after_both("azure", _azure_upstream(hostdata), both),
            url=re.compile(r"https://trust\.example/azure\.json\?tr_cache_bucket=\d+"),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            began = loop.time()
            response = await client.get("/trust")
            return response, loop.time() - began

    page, took = asyncio.run(scenario(), loop_factory=FakeTimeLoop)

    assert took == 0
    assert arrived == {"aws", "azure"}
    assert pcr0 in page.text
    assert hostdata in page.text
    assert "No measurement is available for this plane right now" not in page.text
