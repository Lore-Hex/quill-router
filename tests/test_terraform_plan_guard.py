import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("actions,allowed", [
    (["no-op"], True), (["read"], True), (["create"], True), (["update"], True),
    (["delete"], False), (["delete", "create"], False), (["create", "delete"], False),
    (["unknown"], False), ([], False),
])
def test_plan_guard(actions: list[str], allowed: bool) -> None:
    plan = {"format_version": "1.2", "resource_changes": [
        {"address": "example.protected", "change": {"actions": actions}},
    ]}
    result = subprocess.run(  # noqa: S603 -- repository script with fixture input
        [sys.executable, str(ROOT / "scripts/deploy/check_terraform_plan.py")],
        input=json.dumps(plan), text=True, capture_output=True,
    )
    assert (result.returncode == 0) == allowed
    if "delete" in actions:
        assert "example.protected" in result.stderr


@pytest.mark.parametrize("payload", ["", "{}", "null", '{"format_version":"1.2","errored":true}'])
def test_plan_guard_fails_closed(payload: str) -> None:
    result = subprocess.run(  # noqa: S603 -- repository script with fixture input
        [sys.executable, str(ROOT / "scripts/deploy/check_terraform_plan.py")],
        input=payload, text=True, capture_output=True,
    )
    assert result.returncode != 0


def test_workflow_guards_the_saved_plan_before_apply() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/infra-apply.yml").read_text())
    step = next(s for s in workflow["jobs"]["apply"]["steps"] if s.get("name") == "Apply reviewed plan")
    assert step["shell"] == "bash"
    assert "if" not in step and "continue-on-error" not in step
    command = step["run"]
    assert "set -euo pipefail" in command
    assert command.index("show -json tfplan | python3 src/scripts/deploy/check_terraform_plan.py") < command.index("apply tfplan")
    assert command.index("src/infra/tools/check_nyte_404_plan.py") < command.index("apply tfplan")
    # The restricted modes come from the step before, which reads the title.
    steps = workflow["jobs"]["apply"]["steps"]
    names = [s.get("name") for s in steps]
    scope = steps[names.index("Read the release scope from the commit title")]
    assert names.index("Read the release scope from the commit title") < names.index("Apply reviewed plan")
    assert scope["run"] == 'python3 src/infra/tools/release_scope.py >> "$GITHUB_ENV"'
    assert scope["env"] == {
        "EVENT_NAME": "${{ github.event_name }}",
        "HEAD_COMMIT_MESSAGE": "${{ github.event.head_commit.message }}",
    }
    assert "head_commit" not in yaml.safe_dump(step)
    # A failed scope step must stop the job, not let the apply run unrestricted.
    assert "if" not in scope and "continue-on-error" not in scope
    for name in ("NYTE_404_ONLY", "WEBFONTS_ONLY", "STANDBY_WIF_ONLY"):
        assert name not in step.get("env", {})
        assert f"${name}" in command or f"${{{name}" in command


def release_scope(event_name: str, message: str) -> dict[str, str]:
    result = subprocess.run(  # noqa: S603 -- repository script with fixture input
        [sys.executable, str(ROOT / "infra/tools/release_scope.py")],
        env={"EVENT_NAME": event_name, "HEAD_COMMIT_MESSAGE": message},
        text=True, capture_output=True, check=True,
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


UNRESTRICTED = {"NYTE_404_ONLY": "false", "WEBFONTS_ONLY": "false", "STANDBY_WIF_ONLY": "false"}


@pytest.mark.parametrize(
    ("event_name", "message", "restricted"),
    [
        # Where past releases put the token: the start of the title, or the end.
        ("push", "[webfonts-only] Serve eight licensed fonts (#3167)", "WEBFONTS_ONLY"),
        ("push", "Serve branded 404s on the New York matcher [nyte-404-only] (#3000)", "NYTE_404_ONLY"),
        ("push", "[standby-wif-only] Retire standby access (#3372)\n\n* details", "STANDBY_WIF_ONLY"),
        # #3430's squash merge: the token only in a body. Not a restricted release.
        ("push", "New York 404 relay (#3430)\n\n* point at it in a [nyte-404-only] release.", None),
        ("push", "Plain change\n\n[webfonts-only]\n[standby-wif-only]", None),
        ("push", "", None),
        # Case does not matter, as with the contains() this replaced.
        ("push", "[NYTE-404-Only] New York 404", "NYTE_404_ONLY"),
        ("push", "[WebFonts-Only] fonts", "WEBFONTS_ONLY"),
        ("push", "[Standby-WIF-Only] access", "STANDBY_WIF_ONLY"),
        # Only a push is ever restricted.
        ("workflow_dispatch", "[nyte-404-only] anything", None),
    ],
)
def test_release_scope_reads_only_the_title(event_name: str, message: str, restricted: str | None) -> None:
    expected = dict(UNRESTRICTED)
    if restricted:
        expected[restricted] = "true"
    assert release_scope(event_name, message) == expected


@pytest.mark.parametrize("variant", ["valid", "full-link", "host", "other", "unknown", "status", "path",
                                     "service", "bucket", "old-path"])
def test_nyte_release_scope(variant: str) -> None:
    before_matchers = [{"name": "exchange-new-york"}, {"name": "exchange-global"}]
    before = {"path_matcher": before_matchers, "fingerprint": "old"}
    rule = {"match_response_codes": ["404"], "path": "/token-exchange/new-york-not-found",
            "override_response_code": 404}
    relay = "projects/quill-cloud-proxy/global/backendServices/token-exchange-not-found"
    policy = {"error_service": relay, "error_response_rule": [rule]}
    after = {"path_matcher": [dict(before_matchers[0], default_custom_error_response_policy=[policy]),
                              deepcopy(before_matchers[1])]}
    unknown = {"fingerprint": True}
    changes = [{"address": "google_compute_url_map.control", "change": {
        "actions": ["update"], "before": before, "after": after, "after_unknown": unknown,
    }}]
    if variant == "host":
        after["path_matcher"][1]["name"] = "changed"
    elif variant == "other":
        changes.append({"address": "other.resource", "change": {"actions": ["update"]}})
    elif variant == "unknown":
        unknown["default_service"] = True
    elif variant == "status":
        rule["override_response_code"] = 200
    elif variant == "full-link":
        policy["error_service"] = f"https://www.googleapis.com/compute/v1/{relay}"
    elif variant == "path":
        rule["path"] = "/404.html"
    elif variant == "service":
        policy["error_service"] = "wrong"
    elif variant == "bucket":
        # The bucket served it before it went private; no longer reviewed.
        policy["error_service"] = "projects/quill-cloud-proxy/global/backendBuckets/token-exchange-static"
    elif variant == "old-path":
        rule["path"] = "/new-york/404.html"
    result = subprocess.run(  # noqa: S603 -- repository script with fixture input
        [sys.executable, str(ROOT / "infra/tools/check_nyte_404_plan.py")],
        input=json.dumps({"format_version": "1.2", "resource_changes": changes}), text=True, capture_output=True,
    )
    assert (result.returncode == 0) == (variant in {"valid", "full-link"})
