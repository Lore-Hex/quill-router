from __future__ import annotations

import copy
import json
import os
import subprocess
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.deploy import cloud_rollout as rollout
from tests.patience import HANG


class MemoryStore:
    def __init__(self):
        self.record = None
        self.generation = 0
        self.lock = threading.Lock()
        self.max_leases = 0

    def read(self):
        with self.lock:
            return copy.deepcopy(self.record), self.generation

    def write(self, record, generation):
        with self.lock:
            if generation != self.generation:
                raise rollout.Conflict()
            self.record = copy.deepcopy(record)
            self.generation += 1
            self.max_leases = max(self.max_leases, len(record["leases"]))


@pytest.fixture
def system():
    store = MemoryStore()
    health = {c: "a" * 40 for c in rollout.CLOUDS}
    clock = [1000]

    def probe(cloud):
        if health[cloud] is None:
            raise rollout.Refused("unhealthy")
        return health[cloud]

    coordinator = rollout.Coordinator(store, probe, lambda: clock[0])
    return SimpleNamespace(store=store, health=health, clock=clock, coordinator=coordinator)


def acquire(system, cloud, component="control-plane"):
    return system.coordinator.acquire(cloud, f"manual:{cloud}", component, 3600)


def test_two_distinct_clouds_allowed_and_third_forbidden(system):
    first = acquire(system, "gcp")
    second = acquire(system, "aws", "gateway")
    assert system.store.record["holdback"]["cloud"] == "azure"
    system.coordinator.check("gcp", first["operation_id"])
    system.coordinator.check("aws", second["operation_id"])
    with pytest.raises(rollout.Busy, match="third"):
        acquire(system, "azure")


@pytest.mark.parametrize("cloud", rollout.CLOUDS)
def test_same_cloud_gateway_and_control_plane_are_exclusive(system, cloud):
    acquire(system, cloud)
    with pytest.raises(rollout.Busy, match="already reserved"):
        acquire(system, cloud, "gateway")


def test_simultaneous_three_cloud_admission_never_exceeds_two(system):
    start = threading.Barrier(3)

    def request(cloud):
        start.wait(timeout=HANG)
        try:
            acquire(system, cloud)
            return True
        except rollout.Busy:
            return False

    with ThreadPoolExecutor(max_workers=3) as workers:
        outcomes = list(workers.map(request, rollout.CLOUDS))
    assert sum(outcomes) == 2
    assert system.store.max_leases == 2
    assert len(system.store.record["leases"]) == 2


def test_success_releases_only_owner_and_third_catches_up_without_24h(system):
    first = acquire(system, "gcp")
    second = acquire(system, "aws")
    system.coordinator.release("gcp", first["operation_id"], True)
    assert system.store.record["leases"]["aws"] == second
    acquire(system, "azure")
    assert set(system.store.record["leases"]) == {"aws", "azure"}
    assert system.store.record["holdback"]["cloud"] == "gcp"


def test_expiry_never_frees_a_mutating_cloud(system):
    first = acquire(system, "gcp")
    acquire(system, "aws")
    system.clock[0] += 10_000
    with pytest.raises(rollout.Busy):
        acquire(system, "azure")
    with pytest.raises(rollout.Refused, match="expired"):
        system.coordinator.check("gcp", first["operation_id"])
    assert len(system.store.record["leases"]) == 2


def test_failure_holds_slot_and_recovery_requires_stopped_writer_and_health(system):
    first = acquire(system, "gcp")
    acquire(system, "aws")
    op = first["operation_id"]
    system.coordinator.release("gcp", op, False)
    assert system.store.record["leases"]["gcp"]["state"] == "blocked"
    with pytest.raises(rollout.Busy):
        acquire(system, "azure")
    with pytest.raises(rollout.Refused, match="recovery"):
        system.coordinator.release("gcp", op, True)
    with pytest.raises(rollout.Refused, match="still be mutating"):
        system.coordinator.recover("gcp", op, lambda _: False)
    system.health["gcp"] = None
    with pytest.raises(rollout.Refused):
        system.coordinator.recover("gcp", op, lambda _: True)
    assert "gcp" in system.store.record["leases"]
    system.health["gcp"] = "b" * 40
    system.coordinator.recover("gcp", op, lambda _: True)
    assert set(system.store.record["leases"]) == {"aws"}


@pytest.mark.parametrize("command", ["check", "release", "recover"])
def test_stale_or_wrong_owner_cannot_touch_peer(system, command):
    first = acquire(system, "gcp")
    before = system.store.read()
    args = {"check": (), "release": (True,), "recover": (lambda _: True,)}[command]
    with pytest.raises(rollout.Refused, match="not owned"):
        getattr(system.coordinator, command)("aws", first["operation_id"], *args)
    assert system.store.read() == before


def test_unhealthy_remaining_cloud_blocks_second_admission(system):
    acquire(system, "gcp")
    system.health["azure"] = None
    before = system.store.read()
    with pytest.raises(rollout.Refused, match="no unchanged healthy"):
        acquire(system, "aws")
    assert system.store.read() == before


def test_protected_cloud_drift_or_outage_stops_forward_progress(system):
    first = acquire(system, "gcp")
    acquire(system, "aws")
    system.health["azure"] = "b" * 40
    with pytest.raises(rollout.Refused, match="release changed"):
        system.coordinator.check("gcp", first["operation_id"])
    system.health["azure"] = None
    with pytest.raises(rollout.Refused):
        system.coordinator.check("gcp", first["operation_id"])


def test_failed_final_health_does_not_release_slot(system):
    first = acquire(system, "gcp")
    system.health["gcp"] = None
    before = system.store.read()
    with pytest.raises(rollout.Refused):
        system.coordinator.release("gcp", first["operation_id"], True)
    assert system.store.read() == before


def test_last_release_leaves_versioned_empty_journal_to_block_legacy_clients(system):
    first = acquire(system, "gcp")
    system.coordinator.release("gcp", first["operation_id"], True)
    assert system.store.record == {"schema_version": 2, "leases": {}, "holdback": None}


@pytest.mark.parametrize("legacy", [
    {"owner": "legacy", "operation_id": "x", "expires_at": "2000-01-01T00:00:00Z"},
    {"owner": "legacy", "operation_id": "x", "expires_at": "2999-01-01T00:00:00Z"},
    {"schema_version": 99},
])
def test_legacy_or_unknown_record_requires_safe_migration(system, legacy):
    system.store.record = legacy
    with pytest.raises(rollout.Busy):
        acquire(system, "gcp")
    assert system.store.record == legacy


@pytest.mark.parametrize("bad", [
    {"schema_version": 2},
    {"schema_version": 2, "leases": {"other": {}}, "holdback": None},
    {"schema_version": 2, "leases": {"gcp": {}}, "holdback": None},
    {"schema_version": 2, "leases": {}, "holdback": {"cloud": "aws"}},
])
def test_malformed_journal_fails_closed(bad):
    with pytest.raises(rollout.Refused):
        rollout.state_record(bad)


def test_cas_contention_is_bounded(system, monkeypatch):
    def conflict(*_):
        raise rollout.Conflict()
    monkeypatch.setattr(system.store, "write", conflict)
    with pytest.raises(rollout.Refused, match="contention"):
        acquire(system, "gcp")
    assert system.store.record is None


def test_ambiguous_write_leaves_reservation_no_cleanup(system, monkeypatch):
    write = system.store.write

    def lost_response(record, generation):
        write(record, generation)
        raise rollout.Refused("ambiguous")

    monkeypatch.setattr(system.store, "write", lost_response)
    with pytest.raises(rollout.Refused):
        acquire(system, "gcp")
    assert "gcp" in system.store.record["leases"]


def test_output_never_exposes_journal_generation_as_legacy_delete_fence(system, capsys):
    rollout.emit(acquire(system, "gcp"))
    output = capsys.readouterr().out
    assert "TR_DEPLOY_MUTEX_GENERATION=0\n" in output
    assert "TR_DEPLOY_MUTEX_CLOUD=gcp\n" in output


@pytest.mark.parametrize("cloud", rollout.CLOUDS)
def test_health_checks_are_cloud_local_and_bracket_release(cloud, monkeypatch):
    plane, gateway = rollout.PLANES[cloud]
    calls = []

    def fetch(url):
        calls.append(url)
        if url.endswith("/health"):
            return {"status": "ok"}
        return {"release": "a" * 40, "api_base_url": f"{gateway}/v1"}

    monkeypatch.setattr(rollout, "fetch", fetch)
    assert rollout.probe_cloud(cloud) == "a" * 40
    assert calls == [f"{plane}/trust/control-plane.json", f"{plane}/health",
                     f"{gateway}/health", f"{plane}/trust/control-plane.json"]


@pytest.mark.parametrize("problem", ["unknown", "wrong-cloud", "unhealthy", "changing", "not-string"])
def test_cloud_evidence_is_fail_closed(problem, monkeypatch):
    count = 0

    def fetch(url):
        nonlocal count
        if url.endswith("/health"):
            return {"status": "down" if problem == "unhealthy" else "ok"}
        count += 1
        return {
            "release": ("unknown" if problem == "unknown" else
                        ("b" * 40 if problem == "changing" and count == 2 else "a" * 40)),
            "api_base_url": (None if problem == "not-string" else
                             "https://api-aws.trustedrouter.com/v1" if problem == "wrong-cloud"
                             else "https://api-azure.trustedrouter.com/v1"),
        }

    monkeypatch.setattr(rollout, "fetch", fetch)
    with pytest.raises(rollout.Refused):
        rollout.probe_cloud("azure")


def test_redirects_are_rejected():
    with pytest.raises(rollout.Refused, match="redirect"):
        rollout.NoRedirect().redirect_request(None, None, 302, "", {}, "https://trustedrouter.com")


@pytest.mark.parametrize(("code", "retry_after", "attempts", "delays"), [
    (429, None, 3, [1, 2]), (503, "3", 3, [3, 3]),
    (403, None, 1, []), (429, "60", 1, []), (503, "invalid", 1, []),
])
def test_health_retry_is_bounded_and_respects_server_wait(monkeypatch, code, retry_after, attempts, delays):
    calls, sleeps = [], []

    def open_request(request, timeout):
        calls.append(request)
        headers = {} if retry_after is None else {"Retry-After": retry_after}
        raise urllib.error.HTTPError(request.full_url, code, "unavailable", headers, None)

    monkeypatch.setattr(rollout.urllib.request, "build_opener", lambda _: SimpleNamespace(open=open_request))
    monkeypatch.setattr(rollout.time, "sleep", sleeps.append)
    with pytest.raises(urllib.error.HTTPError):
        rollout.fetch("https://aws.trustedrouter.com/health")
    assert len(calls) == attempts
    assert sleeps == delays


def test_gcs_all_writes_are_cas_and_no_delete(monkeypatch):
    monkeypatch.setattr(rollout.shutil, "which", lambda _: "/bin/gcloud")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        assert args[:3] == ["/bin/gcloud", "storage", "cp"]
        assert json.loads(Path(args[3]).read_text())["schema_version"] == 2
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(rollout.subprocess, "run", run)
    rollout.GCSStore().write(rollout.state_record(None), 42)
    assert calls[0][-2:] == [rollout.URI, "--if-generation-match=42"]


@pytest.mark.parametrize("error,expected", [("403 denied", rollout.Refused), ("412 conditionNotMet", rollout.Conflict)])
def test_gcs_write_errors_never_unlock(monkeypatch, error, expected):
    monkeypatch.setattr(rollout.shutil, "which", lambda _: "/bin/gcloud")
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, "", error)

    monkeypatch.setattr(rollout.subprocess, "run", run)
    with pytest.raises(expected):
        rollout.GCSStore().write(rollout.state_record(None), 5)
    assert len(calls) == 1
    assert "rm" not in calls[0]


def read_answer(code, *, stdout="", stderr=""):
    """A gcloud read that answers at once."""
    def popen(args, **kwargs):
        kwargs["stdout"].write(stdout.encode())
        kwargs["stderr"].write(stderr.encode())
        return SimpleNamespace(poll=lambda: code)
    return popen


@pytest.mark.parametrize("error,missing", [("404 Not Found", True), ("403 denied", False)])
def test_gcs_read_distinguishes_absence_from_permission_failure(monkeypatch, error, missing):
    monkeypatch.setattr(rollout.shutil, "which", lambda _: "/bin/gcloud")
    monkeypatch.setattr(rollout.subprocess, "Popen", read_answer(1, stderr=error))
    if missing:
        assert rollout.GCSStore().read() == (None, 0)
    else:
        with pytest.raises(rollout.Refused, match="unreadable"):
            rollout.GCSStore().read()


@pytest.mark.parametrize("payload,allowed", [
    ({"name": "bucket"}, True),
    ({"name": "bucket", "lifecycle_config": {"rule": []}}, True),
    ({"lifecycle_config": {"rule": [{"action": {"type": "Delete"}}]}}, False),
    ({"lifecycle": {"rule": [{"action": {"type": "Delete"}}]}}, False),
    ({"lifecycle_config": "unknown"}, False),
    ({}, False),
])
def test_automatic_journal_deletion_is_refused(monkeypatch, payload, allowed):
    monkeypatch.setattr(rollout.shutil, "which", lambda _: "/bin/gcloud")
    monkeypatch.setattr(rollout.subprocess, "Popen", read_answer(0, stdout=json.dumps(payload)))
    if allowed:
        rollout.GCSStore().verify_retention()
    else:
        with pytest.raises(rollout.Refused):
            rollout.GCSStore().verify_retention()


GH_NOT_FOUND = (1, '{"status": "404", "message": "Not Found"}', "HTTP 404")
GH_EMPTY_LIST = (0, '{"total_count": 0, "workflow_runs": []}', "")
GH_IN_PROGRESS = (0, '{"status": "in_progress"}', "")


def deletion_paths(repo="quill-router"):
    other = "quill-cloud-proxy" if repo == "quill-router" else "quill-router"
    # Credential, lookup #1, probe #1 (identity, listing, other repo), lookup #2, probe #2.
    return [
        "auth token",
        f"repos/Lore-Hex/{repo}/actions/runs/123",
        f"repos/Lore-Hex/{repo}",
        f"repos/Lore-Hex/{repo}/actions/runs?per_page=100",
        f"repos/Lore-Hex/{other}/actions/runs/123",
        f"repos/Lore-Hex/{repo}/actions/runs/123",
        f"repos/Lore-Hex/{repo}",
        f"repos/Lore-Hex/{repo}/actions/runs?per_page=100",
        f"repos/Lore-Hex/{other}/actions/runs/123",
    ]


@pytest.fixture
def gh_api(monkeypatch):
    def install(run_response, probe_response=GH_EMPTY_LIST,
                repo="quill-router", repo_response=None, other_response=GH_NOT_FOUND,
                token_response=(0, "ghp_fake_token\n", "")):
        run_endpoint = f"repos/Lore-Hex/{repo}/actions/runs/123"
        probe_endpoint = f"repos/Lore-Hex/{repo}/actions/runs?per_page=100"
        responses = {"auth token": token_response}
        for full_repo, repository_id in rollout.GITHUB_REPOSITORY_IDS.items():
            responses[f"repos/{full_repo}"] = (0, json.dumps({"id": repository_id}), "")
            responses[f"repos/{full_repo}/actions/runs/123"] = other_response
        responses.update({run_endpoint: run_response, probe_endpoint: probe_response})
        if repo_response is not None:
            responses[f"repos/Lore-Hex/{repo}"] = repo_response
        calls = []

        def fake(args, **kwargs):
            expected = {"capture_output": True, "text": True, "timeout": 30, "check": False}
            if args == ["/bin/gh", "auth", "token", "--hostname", "github.com"]:
                path = "auth token"
                assert kwargs == expected
            else:
                path = args[-1]
                assert args == ["/bin/gh", "api", "--hostname", "github.com", path]
                env = kwargs["env"]
                assert isinstance(env, dict)
                assert kwargs == {**expected, "env": env}
                assert env["GH_TOKEN"] == "ghp_fake_token"  # noqa: S105 - fake test credential
                assert {k: v for k, v in env.items() if k != "GH_TOKEN"} == {
                    k: v for k, v in os.environ.items() if k != "GH_TOKEN"
                }
            calls.append(path)
            response = responses[path]
            if isinstance(response, list):
                response = response.pop(0)
            if isinstance(response, Exception):
                raise response
            return subprocess.CompletedProcess(args, *response)

        monkeypatch.setattr(rollout.shutil, "which", lambda _: "/bin/gh")
        monkeypatch.setattr(rollout.subprocess, "run", fake)
        lease = {"owner": f"https://github.com/Lore-Hex/{repo}/actions/runs/123",
                 "created_at": 1000, "expires_at": 2000}
        return lease, calls

    return install


@pytest.mark.parametrize("repo", ["quill-router", "quill-cloud-proxy"])
@pytest.mark.parametrize("status,stopped", [("completed", True), ("in_progress", False), ("queued", False)])
def test_owner_stopped_reads_exact_run_endpoint(gh_api, repo, status, stopped):
    lease, calls = gh_api((0, json.dumps({"status": status}), ""), repo=repo)
    assert rollout.owner_stopped(lease) is stopped
    assert calls == ["auth token", f"repos/Lore-Hex/{repo}/actions/runs/123"]


@pytest.mark.parametrize("now,stopped", [(1999, False), (2000, False), (2001, True)])
@pytest.mark.parametrize("repo", ["quill-router", "quill-cloud-proxy"])
def test_deleted_owner_requires_verified_actions_access_and_strict_expiry(gh_api, now, stopped, repo):
    lease, calls = gh_api(GH_NOT_FOUND, repo=repo)
    assert rollout.owner_stopped(lease, now=lambda: now) is stopped
    assert calls == (deletion_paths(repo) if stopped else deletion_paths(repo)[:2])


@pytest.mark.parametrize("probe_response", [
    GH_NOT_FOUND,
    (1, '{"status": "403", "message": "Forbidden"}', "HTTP 403"),
    (0, "", ""),
    (0, "not JSON", ""),
    (0, "[]", ""),
    (0, "null", ""),
    (0, "{}", ""),
    (0, '{"total_count": null}', ""),
    (0, '{"total_count": "1"}', ""),
    (0, '{"total_count": 1.0}', ""),
    (0, '{"total_count": true}', ""),
    subprocess.TimeoutExpired("gh", 30),
    OSError("gh unavailable"),
])
def test_deleted_owner_refuses_failed_or_malformed_actions_probe(gh_api, probe_response):
    lease, calls = gh_api(GH_NOT_FOUND, probe_response)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == deletion_paths()[:4]


@pytest.mark.parametrize("repo", ["quill-router", "quill-cloud-proxy"])
@pytest.mark.parametrize("repo_response", [
    GH_NOT_FOUND,
    (1, '{"status": "403"}', "HTTP 403"),
    (0, "[]", ""),
    (0, '{"id": 999}', ""),
    (0, '{"id": "1227431177"}', ""),
    (0, '{"id": true}', ""),
])
def test_deleted_owner_requires_original_repository_identity(gh_api, repo, repo_response):
    lease, calls = gh_api(GH_NOT_FOUND, repo=repo, repo_response=repo_response)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == deletion_paths(repo)[:3]


def test_deleted_owner_refuses_contradictory_listing(gh_api, capsys):
    listing = {"total_count": 3, "workflow_runs": [None, {"id": 456},
                                                {"id": 123, "status": "in_progress"}]}
    lease, calls = gh_api(GH_NOT_FOUND, (0, json.dumps(listing), ""))
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == deletion_paths()[:4]
    assert "listing still shows run 123 (status 'in_progress'); not deleted" in capsys.readouterr().err


def test_deleted_owner_refuses_reappearing_run(gh_api, capsys):
    lease, calls = gh_api([GH_NOT_FOUND, GH_IN_PROGRESS])
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == deletion_paths()[:6]
    assert "run 123 reappeared with status 'in_progress'" in capsys.readouterr().err


@pytest.mark.parametrize("response", [
    (1, '{"status": "503"}', "HTTP 503"),
    (1, '{"status": "403"}', "HTTP 403"),
    (1, '{"status": 404}', "HTTP 404"),
    (1, "not JSON", "HTTP 404"),
    subprocess.TimeoutExpired("gh", 30),
])
def test_deleted_owner_requires_second_structured_404(gh_api, response):
    lease, calls = gh_api([GH_NOT_FOUND, response])
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == deletion_paths()[:6]


@pytest.mark.parametrize("stage,call_count", [("identity", 7), ("listing", 8), ("other", 9)])
def test_deleted_owner_requires_fresh_second_probe(gh_api, stage, call_count):
    failed = (1, '{"status": "403"}', "HTTP 403")
    kwargs = {
        "identity": {"repo_response": [(0, '{"id": 1227431177}', ""), failed]},
        "listing": {"probe_response": [GH_EMPTY_LIST, failed]},
        "other": {"other_response": [GH_NOT_FOUND, failed]},
    }[stage]
    lease, calls = gh_api(GH_NOT_FOUND, **kwargs)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == deletion_paths()[:call_count]


@pytest.mark.parametrize("repo", ["quill-router", "quill-cloud-proxy"])
def test_deleted_owner_refuses_run_in_other_repository(gh_api, capsys, repo):
    lease, calls = gh_api(GH_NOT_FOUND, repo=repo, other_response=GH_IN_PROGRESS)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == deletion_paths(repo)[:5]
    other = "quill-cloud-proxy" if repo == "quill-router" else "quill-router"
    assert f"run 123 exists in Lore-Hex/{other} with status 'in_progress'" in capsys.readouterr().err


@pytest.mark.parametrize("run_response", [
    (1, '{"status": "500", "message": "Internal Server Error"}', "HTTP 500"),
    (1, '{"status": 404}', "HTTP 404"),
    (1, "", "HTTP 404"),
    (1, "not JSON", "HTTP 404"),
    (1, "[]", "HTTP 404"),
    (0, "", ""),
    (0, "not JSON", ""),
    (0, "[]", ""),
    (0, "null", ""),
    (0, "{}", ""),
    subprocess.TimeoutExpired("gh", 30),
    OSError("gh unavailable"),
])
def test_owner_stopped_refuses_ambiguous_run_evidence_without_probing(gh_api, run_response):
    lease, calls = gh_api(run_response)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert len(calls) == 2


@pytest.mark.parametrize("expiry", [{}, {"expires_at": None}, {"expires_at": 1000.0},
                                   {"expires_at": "1000"}, {"expires_at": True}])
def test_deleted_owner_requires_integer_lease_expiry(gh_api, expiry):
    lease, calls = gh_api(GH_NOT_FOUND)
    del lease["expires_at"]
    lease.update(expiry)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert len(calls) == 2


def test_owner_stopped_refuses_missing_gh(gh_api, monkeypatch):
    lease, calls = gh_api(GH_NOT_FOUND)
    monkeypatch.setattr(rollout.shutil, "which", lambda _: None)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == []


@pytest.mark.parametrize("token_response", [
    (1, "ghp_fake_token\n", "ghp_fake_token"),
    (0, "", ""),
    (0, "   \n", ""),
])
def test_owner_stopped_refuses_missing_credential(gh_api, capsys, token_response):
    lease, calls = gh_api(GH_NOT_FOUND, token_response=token_response)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == ["auth token"]
    output = capsys.readouterr()
    assert "gh has no github.com credential" in output.err
    assert output.out == ""
    assert "ghp_fake_token" not in output.err + output.out


def test_owner_stopped_refuses_credential_timeout(gh_api, capsys):
    response = subprocess.TimeoutExpired(
        ["/bin/gh", "auth", "token", "--hostname", "github.com"], 30,
        output="ghp_fake_token", stderr="ghp_fake_token",
    )
    lease, calls = gh_api(GH_NOT_FOUND, token_response=response)
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == ["auth token"]
    output = capsys.readouterr()
    assert "GitHub API failure (" in output.err
    assert "TimeoutExpired" in output.err
    assert "retry later" in output.err
    assert output.out == ""
    assert "ghp_fake_token" not in output.err + output.out


@pytest.mark.parametrize("variable", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_deleted_owner_pins_credential_without_changing_parent_environment(gh_api, monkeypatch, variable):
    monkeypatch.setenv(variable, "inherited_token")
    lease, calls = gh_api(GH_NOT_FOUND)
    assert rollout.owner_stopped(lease, now=lambda: 2001)
    assert calls == deletion_paths()
    assert os.environ[variable] == "inherited_token"


def test_recovery_authorization_404_after_expiry_preserves_live_owner_lease(system, gh_api):
    owner, calls = gh_api(GH_NOT_FOUND, GH_NOT_FOUND)
    lease = system.coordinator.acquire("aws", owner["owner"], "control-plane", 60)
    system.clock[0] = 1059
    system.coordinator.check("aws", lease["operation_id"])
    system.clock[0] = 1061
    before = system.store.read()
    with pytest.raises(rollout.Refused, match="still be mutating"):
        system.coordinator.recover(
            "aws", lease["operation_id"],
            lambda lease: rollout.owner_stopped(lease, now=lambda: system.clock[0]),
        )
    assert system.store.read() == before
    assert system.store.record["leases"]["aws"] == lease
    with pytest.raises(rollout.Busy, match="already reserved"):
        acquire(system, "aws")
    assert calls == deletion_paths()[:4]


@pytest.mark.parametrize("evidence,call_count", [
    ("contradictory_listing", 4), ("reused_name", 3), ("wrong_repository", 5),
])
def test_recovery_contradictory_owner_evidence_preserves_lease(system, gh_api, evidence, call_count):
    # P1-A: access becomes effective after the first 404. P1-B: the old name is
    # reused after a rename, or the owner URL pairs a run with the wrong repo.
    kwargs = {
        "contradictory_listing": {"probe_response": (
            0, '{"total_count": 1, "workflow_runs": [{"id": 123, "status": "in_progress"}]}', "")},
        "reused_name": {"repo_response": (0, '{"id": 999}', "")},
        "wrong_repository": {"other_response": GH_IN_PROGRESS},
    }[evidence]
    owner, calls = gh_api(GH_NOT_FOUND, **kwargs)
    lease = system.coordinator.acquire("aws", owner["owner"], "control-plane", 60)
    system.clock[0] = 1059
    system.coordinator.check("aws", lease["operation_id"])
    system.clock[0] = 1061
    before = system.store.read()
    with pytest.raises(rollout.Refused, match="still be mutating"):
        system.coordinator.recover(
            "aws", lease["operation_id"],
            lambda lease: rollout.owner_stopped(lease, now=lambda: system.clock[0]),
        )
    assert system.store.read() == before
    assert system.store.record["leases"]["aws"] == lease
    with pytest.raises(rollout.Busy, match="already reserved"):
        acquire(system, "aws")
    assert calls == deletion_paths()[:call_count]


def test_recovery_verified_deleted_owner_after_expiry_releases_lease(system, gh_api):
    owner, calls = gh_api(GH_NOT_FOUND)
    lease = system.coordinator.acquire("aws", owner["owner"], "control-plane", 60)
    system.clock[0] = 1061
    system.coordinator.recover(
        "aws", lease["operation_id"],
        lambda lease: rollout.owner_stopped(lease, now=lambda: system.clock[0]),
    )
    assert system.store.record["leases"] == {}
    assert system.store.record["holdback"] is None
    assert calls == deletion_paths()


def test_owner_check_refusals_name_the_failed_condition(gh_api, capsys):
    def diagnostic():
        output = capsys.readouterr()
        assert "ghp_fake_token" not in output.err + output.out
        assert output.out == ""
        return output.err

    # The operator must learn whether to fix the gh credential or wait for the TTL.
    lease, _ = gh_api(GH_NOT_FOUND, (1, '{"status": "403"}', "HTTP 403"))
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert "give gh a credential with actions:read and retry" in diagnostic()
    for response in [(1, '{"status": "503"}', "HTTP 503"),
                     subprocess.TimeoutExpired("gh", 30), (0, "not JSON", ""), OSError("offline")]:
        lease, _ = gh_api(GH_NOT_FOUND, response)
        assert not rollout.owner_stopped(lease, now=lambda: 2001)
        message = diagnostic()
        assert "GitHub API failure (" in message
        assert "retry later" in message
        assert "credential" not in message
    lease, _ = gh_api(GH_NOT_FOUND)
    assert not rollout.owner_stopped(lease, now=lambda: 1999)
    assert "expires_at=2000 has not elapsed (now=1999)" in diagnostic()
    lease, _ = gh_api((0, '{"status": "in_progress"}', ""))
    assert not rollout.owner_stopped(lease)
    assert "status='in_progress'; the owner run has not completed" in diagnostic()
    lease, _ = gh_api((1, '{"status": "500", "message": "Internal Server Error"}', "HTTP 500"))
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert "GitHub API failure (" in diagnostic()
    lease, _ = gh_api(GH_NOT_FOUND, repo_response=(0, '{"id": 999}', ""))
    assert not rollout.owner_stopped(lease, now=lambda: 2001)
    assert ("/Lore-Hex/quill-router now resolves to a different repository (id 999),"
            " not the allowlisted one") in diagnostic()
    for response in [GH_NOT_FOUND, (0, '{"status": "completed"}', "")]:
        lease, _ = gh_api(response)
        assert rollout.owner_stopped(lease, now=lambda: 2001)
        output = capsys.readouterr()
        assert output.err == output.out == ""


def test_short_lived_acquire_is_not_assumed_to_be_manual_owner(system, monkeypatch):
    monkeypatch.delenv("TR_DEPLOY_OWNER_PID", raising=False)
    lease = acquire(system, "gcp")
    assert lease["pid"] == 0
    assert not rollout.owner_stopped(lease)


# 2026-11-21: run 44870524111 had shipped gcp when azure's only replica was
# rescheduled (about 07:44-07:48Z). Two lease re-checks timed out reading azure's
# evidence within a minute and the gcp lease went blocked. A holdback that gives
# no answer is now re-probed for a bounded time; an answer that shows it
# unhealthy, wrong or changing still refuses at once.
def _holdback_fetch(failures):
    """A fetch for azure that raises each of FAILURES once, then answers healthy."""
    _, gateway = rollout.PLANES["azure"]
    pending = list(failures)
    calls = []

    def fetch(url):
        calls.append(url)
        if pending:
            failure = pending.pop(0)
            if failure is not None:
                raise failure
        if url.endswith("/health"):
            return {"status": "ok"}
        return {"release": "a" * 40, "api_base_url": f"{gateway}/v1"}

    return fetch, calls


@pytest.mark.parametrize("exc", [
    TimeoutError("The read operation timed out"),
    ConnectionResetError("reset"),
    urllib.error.URLError(TimeoutError("timed out")),
    urllib.error.URLError(ConnectionRefusedError("refused")),
    urllib.error.HTTPError("https://azure.trustedrouter.com/health", 503, "Unavailable", None, None),
    urllib.error.HTTPError("https://azure.trustedrouter.com/health", 504, "Timeout", None, None),
], ids=["read-timeout", "reset", "connect-timeout", "refused", "503", "504"])
def test_a_holdback_that_gives_no_answer_is_unreachable(exc, monkeypatch):
    fetch, _ = _holdback_fetch([exc])
    monkeypatch.setattr(rollout, "fetch", fetch)
    with pytest.raises(rollout.Unreachable, match=r"^azure is not a verified healthy holdback \(control-plane evidence: "):
        rollout.probe_cloud("azure")


@pytest.mark.parametrize("exc", [
    urllib.error.HTTPError("https://azure.trustedrouter.com/health", 500, "Error", None, None),
    urllib.error.HTTPError("https://azure.trustedrouter.com/health", 404, "Not Found", None, None),
    urllib.error.URLError(rollout.ssl.SSLCertVerificationError("certificate verify failed")),
    rollout.Redirected("cloud-local health must not redirect to another cloud"),
    ValueError("not json"),
], ids=["500", "404", "bad-certificate", "redirect", "not-json"])
def test_a_holdback_that_answers_badly_is_refused_not_unreachable(exc, monkeypatch):
    fetch, _ = _holdback_fetch([exc])
    monkeypatch.setattr(rollout, "fetch", fetch)
    with pytest.raises(rollout.Refused) as caught:
        rollout.probe_cloud("azure")
    assert not isinstance(caught.value, rollout.Unreachable)


@pytest.mark.parametrize("problem", ["unknown", "wrong-cloud", "unhealthy", "changing", "not-string"])
def test_fail_closed_evidence_is_never_unreachable(problem, monkeypatch):
    count = 0

    def fetch(url):
        nonlocal count
        if url.endswith("/health"):
            return {"status": "down" if problem == "unhealthy" else "ok"}
        count += 1
        return {
            "release": ("unknown" if problem == "unknown" else
                        ("b" * 40 if problem == "changing" and count == 2 else "a" * 40)),
            "api_base_url": (None if problem == "not-string" else
                             "https://api-aws.trustedrouter.com/v1" if problem == "wrong-cloud"
                             else "https://api-azure.trustedrouter.com/v1"),
        }

    monkeypatch.setattr(rollout, "fetch", fetch)
    with pytest.raises(rollout.Refused) as caught:
        rollout.probe_cloud("azure")
    assert not isinstance(caught.value, rollout.Unreachable)


def _coordinator_holding_gcp(monkeypatch, probe):
    sleeps = []
    monkeypatch.setattr(rollout.time, "sleep", sleeps.append)
    store = MemoryStore()
    clock = [1000]
    healthy = rollout.Coordinator(store, lambda cloud: "a" * 40, lambda: clock[0])
    lease = healthy.acquire("gcp", "manual:gcp", "control-plane", 3600)
    holdback = store.record["holdback"]["cloud"]
    return rollout.Coordinator(store, probe, lambda: clock[0]), lease, holdback, sleeps, clock


def test_check_waits_out_a_holdback_that_briefly_gives_no_answer(monkeypatch):
    # The real probe_cloud over a fetch that times out three whole probes running.
    timeout = TimeoutError("The read operation timed out")
    fetch, _ = _holdback_fetch([timeout, timeout, timeout])
    monkeypatch.setattr(rollout, "fetch", fetch)
    coordinator, lease, _, sleeps, _ = _coordinator_holding_gcp(
        monkeypatch, lambda cloud: rollout.probe_cloud("azure"))
    assert coordinator.check("gcp", lease["operation_id"])["operation_id"] == lease["operation_id"]
    assert sleeps == list(rollout.HOLDBACK_UNREACHABLE_WAITS[:3])


def test_check_refuses_a_holdback_that_never_answers_and_says_so(monkeypatch):
    def probe(cloud):
        raise rollout.Unreachable(f"{cloud} is not a verified healthy holdback "
                                  "(control-plane evidence: TimeoutError: timed out)")

    coordinator, lease, _, sleeps, _ = _coordinator_holding_gcp(monkeypatch, probe)
    with pytest.raises(rollout.Unreachable, match=r"no answer on 5 tries over 195 s of waits$"):
        coordinator.check("gcp", lease["operation_id"])
    assert sleeps == list(rollout.HOLDBACK_UNREACHABLE_WAITS)


def test_check_refuses_an_unhealthy_holdback_at_once(monkeypatch):
    calls = []

    def probe(cloud):
        calls.append(cloud)
        raise rollout.Refused(f"{cloud} is not a verified healthy holdback "
                              "(gateway health: gateway unhealthy (status 'down'))")

    coordinator, lease, _, sleeps, _ = _coordinator_holding_gcp(monkeypatch, probe)
    with pytest.raises(rollout.Refused, match=r"gateway unhealthy"):
        coordinator.check("gcp", lease["operation_id"])
    assert len(calls) == 1 and sleeps == []


def test_check_refuses_a_lease_that_expired_while_the_holdback_was_awaited(monkeypatch):
    clock_box = []

    def probe(cloud):
        clock_box[0][0] += 4000  # past the 3600 s lease
        return "a" * 40

    coordinator, lease, _, _, clock = _coordinator_holding_gcp(monkeypatch, probe)
    clock_box.append(clock)
    with pytest.raises(rollout.Refused, match="lease expired while the holdback was checked"):
        coordinator.check("gcp", lease["operation_id"])
