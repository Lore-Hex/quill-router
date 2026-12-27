"""Which cells of nodes a control plane asks (docs/design/fast-admission-regions.md,
section 5 rule 7), and that it is another setting than which regions admit."""

from __future__ import annotations

import functools
import os
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.terminal_corpus.async_v1_answers import _SyncFrontDoorClient
from trusted_router.config import Settings
from trusted_router.routes.internal import gateway
from trusted_router.services import fastpath_frontdoor as fd

HERE, THERE = "us-central1=10.128.0.0/20", "us-east4=10.150.0.0/20"


def _settings(**fields: Any) -> Settings:
    return Settings(_env_file=None, environment="test", service_surface="internal", **fields)


@pytest.mark.parametrize(("cells", "region", "asked", "admit"), [
    # No list: one cell, and the pilot's regions as they are.
    ("", "us-central1", [], {"us-central1", "us-east4"}),
    (" , ", "us-east4", [], {"us-central1", "us-east4"}),
    (HERE, "us-central1", ["10.128.0.0/20"], {"us-central1"}),
    # Its own cell is on trial: it admits nothing, and still asks the other.
    (HERE, "us-east4", ["10.128.0.0/20"], {"us-central1"}),
    (f"{HERE}, {THERE}", "us-central1", ["10.128.0.0/20", "10.150.0.0/20"], {"us-central1", "us-east4"}),
    (f"{HERE},{THERE}", "us-east4", ["10.150.0.0/20", "10.128.0.0/20"], {"us-central1", "us-east4"}),
    # One of no cell's region asks them as listed.
    (f"{THERE},{HERE}", "europe-west4", ["10.150.0.0/20", "10.128.0.0/20"], {"us-central1", "us-east4"}),
])
def test_its_own_regions_cell_is_asked_first(cells: str, region: str, asked: list[str], admit: set[str]) -> None:
    settings = _settings(fastpath_cells=cells, serving_region=region, fastpath_pilot_regions="us-central1,us-east4")
    assert [str(cell) for cell in settings.fastpath_cells_to_ask] == asked
    assert settings.fastpath_admission_region_ids == admit
    # What the edge's policy publishes is the other setting.
    assert settings.fastpath_pilot_region_ids == {"us-central1", "us-east4"}


def test_a_router_has_the_list_from_its_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {"TR_FASTPATH_CELLS": f"{HERE},{THERE}", "TR_SERVING_REGION": "us-east4",
                        "TR_FASTPATH_PILOT_REGIONS": "us-central1,us-east4"}.items():
        monkeypatch.setenv(name, value)
    assert [str(cell) for cell in _settings().fastpath_cells_to_ask] == ["10.150.0.0/20", "10.128.0.0/20"]
    monkeypatch.setenv("TR_FASTPATH_CELLS", HERE)
    assert _settings().fastpath_admission_region_ids == {"us-central1"}


def test_a_cell_of_a_region_outside_the_pilot_admits_nothing() -> None:
    """It is asked what a lease of its region decided, and no more."""
    settings = _settings(fastpath_cells=f"{HERE},{THERE}", serving_region="us-east4", fastpath_pilot_regions="us-central1")
    assert [str(cell) for cell in settings.fastpath_cells_to_ask] == ["10.150.0.0/20", "10.128.0.0/20"]
    assert settings.fastpath_admission_region_ids == {"us-central1"}
    # And with no region that has both, none admits.
    settings = _settings(fastpath_cells=THERE, serving_region="us-central1", fastpath_pilot_regions="us-central1")
    assert settings.fastpath_admission_region_ids == set()


@pytest.mark.parametrize("cells", [
    "us-central1", "us-central1=", "=10.128.0.0/20", "us-central1=10.128.0.0", "us-central1=10.128.0.1/20",
    "us-central1=10.128.0.0/33", "us-central1=10.128.0.0/020", "us-central1=10.128.0.0/255.255.240.0",
    "us-central1=10.128.0.0/0.0.15.255", f"{HERE}\n", "us-central1=.........", "us-central1=fd00::/64", "us-central1=0.0.0.0/0", "US=10.128.0.0/20",
    "us-central1=10.128.0.0/20=1", f"{HERE},us-central1=10.150.0.0/20", f"{HERE},us-east4=10.128.8.0/24",
    f"us-east4=10.128.8.0/24,{HERE}", f"{HERE};{THERE}",
])
def test_a_list_that_does_not_tell_its_cells_is_refused(cells: str) -> None:
    with pytest.raises(ValueError, match="fast path cell"):
        _settings(fastpath_cells=cells)


@pytest.mark.parametrize("pilot", [
    {"TR_FASTPATH_PILOT_WORKSPACES": "ws-pilot"},
    {"TR_FASTPATH_PILOT_ALL": "true", "TR_STORAGE_BACKEND": "spanner-clickhouse"},
], ids=["a list", "all"])
def test_a_pilot_in_two_regions_needs_the_list(monkeypatch: pytest.MonkeyPatch, pilot: dict[str, str]) -> None:
    """Without it a control plane would ask a cell on trial. By the environment,
    where the setting can also be missing."""
    for name in [name for name in os.environ if name.startswith("TR_")]:
        monkeypatch.delenv(name)
    environment = {**pilot, "TR_FASTPATH_PILOT_ENABLED": "true", "TR_FASTPATH_PILOT_REGIONS": "us-central1,us-east4"}
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    for none in (None, "", " ", ",", " , "):
        if none is not None:
            monkeypatch.setenv("TR_FASTPATH_CELLS", none)
        with pytest.raises(ValueError, match="several regions requires fastpath_cells"):
            _settings()
    monkeypatch.setenv("TR_FASTPATH_CELLS", HERE)
    assert _settings().fastpath_admission_region_ids == {"us-central1"}
    monkeypatch.delenv("TR_FASTPATH_CELLS")
    # One region needs none, nor does a pilot that is off.
    monkeypatch.setenv("TR_FASTPATH_PILOT_REGIONS", "us-east4")
    assert _settings().fastpath_admission_region_ids == {"us-east4"}
    monkeypatch.setenv("TR_FASTPATH_PILOT_REGIONS", "us-central1,us-east4")
    monkeypatch.setenv("TR_FASTPATH_PILOT_ENABLED", "false")
    monkeypatch.delenv("TR_FASTPATH_PILOT_ALL", raising=False)
    _settings()


@pytest.mark.parametrize(("cells", "region", "doors"), [
    *((HERE, region, ["10.128.0.2"]) for region in ("us-central1", "us-east4", "europe-west4")),
    # Its own cell first, also where the list has it last, and then the other's.
    *((cells, "us-central1", ["10.128.0.2", "10.150.0.2"]) for cells in (f"{HERE},{THERE}", f"{THERE},{HERE}")),
    *((cells, "us-east4", ["10.150.0.2", "10.128.0.2"]) for cells in (f"{HERE},{THERE}", f"{THERE},{HERE}")),
    (f"{HERE},{THERE}", "europe-west4", ["10.128.0.2", "10.150.0.2"]),
    (f"{THERE},{HERE}", "europe-west4", ["10.150.0.2", "10.128.0.2"]),
])
@pytest.mark.parametrize(("client_of", "ask"), [
    (gateway._fastpath_front_door, lambda client: client.settle(envelope="sealed", charge=1, full=b"{}", money={})),
    (gateway._fastpath_checks, lambda client: client.check_heartbeat(envelope="sealed", seq=1, digest=bytes(32), usage=0)),
], ids=["the calls", "the checks"])
def test_the_front_doors_clients_ask_the_settings_cells(
    monkeypatch: pytest.MonkeyPatch, client_of: Callable[[Settings], fd.FrontDoorClient | None],
    ask: Callable[[fd.FrontDoorClient], object], cells: str, region: str, doors: list[str],
) -> None:
    """Both of a process's clients, also where the process's own region has no
    cell in the list, and each goes on to the other cell when its own fails. The
    members have the two in the order that is not the one asked."""
    asked: list[str] = []

    def refuses(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        return httpx.Response(500)

    monkeypatch.setattr(gateway, "STORE", SimpleNamespace(_database=object()))
    monkeypatch.setattr(gateway, "_fastpath_client", None)
    monkeypatch.setattr(gateway, "_fastpath_check_client", None)
    monkeypatch.setattr(fd, "SpannerFrontDoors", lambda _database: lambda _budget: tuple(
        f"{host}:8080" for host in sorted({"10.128.0.2", "10.150.0.2"}, key=lambda host: host == doors[0])))
    # Its calls run in the test's own thread, by a clock that stands still.
    monkeypatch.setattr(fd, "FrontDoorClient", functools.partial(
        _SyncFrontDoorClient, clock=lambda: 0.0, transport=httpx.MockTransport(refuses)))
    client = client_of(_settings(fastpath_cells=cells, serving_region=region))
    assert client is not None
    try:
        with pytest.raises(fd.FrontDoorUnavailable):
            ask(client)
        assert asked == doors
    finally:
        client.close()


@pytest.mark.parametrize(("cells", "region", "copies"), [
    (HERE, "us-central1", 1), (HERE, "us-east4", 0), (f"{HERE},{THERE}", "us-east4", 1),
])
def test_the_switch_is_copied_only_where_a_request_may_be_admitted(
    monkeypatch: pytest.MonkeyPatch, cells: str, region: str, copies: int,
) -> None:
    started: list[object] = []

    class Copy:
        def __init__(self, read: object) -> None:
            pass

        def start(self) -> None:
            started.append(self)

    monkeypatch.setattr(gateway, "STORE", SimpleNamespace(_database=object()))
    monkeypatch.setattr(gateway, "_fastpath_switch", None)
    monkeypatch.setattr(fd, "EnabledWorkspaceCopy", Copy)
    settings = _settings(
        storage_backend="spanner-clickhouse", fastpath_pilot_enabled=True, fastpath_pilot_all=True,
        fastpath_cells=cells, serving_region=region, fastpath_pilot_regions="us-central1,us-east4")
    assert (gateway._fastpath_switch_copy(settings) is not None) == bool(copies)
    assert len(started) == copies
