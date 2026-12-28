"""The deploy ramp's revision ordering (scripts/deploy/_revision_ordinal.sh)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/deploy/_revision_ordinal.sh"


def _ordinal(tmp_path: Path, revision: str, region: str, label: str | None) -> subprocess.CompletedProcess[str]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    log = tmp_path / "gcloud.log"
    gcloud = fake_bin / "gcloud"
    answer = "exit 3" if label is None else f"printf '%s\\n' {label!r}"
    gcloud.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$*\" >>{str(log)!r}\n"
        f"{answer}\n",
        encoding="utf-8",
    )
    gcloud.chmod(0o755)
    return subprocess.run(  # noqa: S603 - repository helper under a fake CLI PATH.
        ["/bin/bash", "-c", f'source "{HELPER}"; revision_ordinal "$1" "$2"', "_", revision, region],
        text=True,
        capture_output=True,
        env={**os.environ, "PATH": f"{fake_bin}:/bin:/usr/bin", "PROJECT_ID": "harness-project"},
        check=False,
    )


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "gcloud.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def test_auto_named_revision_is_read_from_its_name_without_a_cloud_call(tmp_path: Path) -> None:
    result = _ordinal(tmp_path, "trusted-router-02069-m7x", "us-central1", label=None)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "2069"
    assert _calls(tmp_path) == []


def test_operator_named_revision_falls_back_to_the_generation_label(tmp_path: Path) -> None:
    result = _ordinal(
        tmp_path, "trusted-router-turnstile-enforce-20261203210646", "us-central1", label="2068"
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "2068"
    [call] = _calls(tmp_path)
    assert "run revisions describe trusted-router-turnstile-enforce-20261203210646" in call
    assert "--region=us-central1" in call
    assert "--project=harness-project" in call
    assert 'serving.knative.dev/configurationGeneration' in call


@pytest.mark.parametrize("label", [None, "", "not-a-number", "12; rm -rf /"])
def test_unreadable_order_is_an_error_never_a_guess(tmp_path: Path, label: str | None) -> None:
    result = _ordinal(tmp_path, "trusted-router-signup-off-20261203-1", "us-east4", label=label)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "cannot parse Cloud Run revision ordinal from trusted-router-signup-off-20261203-1" in result.stderr


def test_operator_named_revision_without_a_region_is_refused_without_a_call(tmp_path: Path) -> None:
    result = _ordinal(tmp_path, "trusted-router-turnstile-enforce-1", "", label="7")

    assert result.returncode == 1
    assert _calls(tmp_path) == []


def test_both_ramps_use_the_shared_ordering() -> None:
    workflow = (ROOT / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8")
    start = workflow.index("- name: Resolve primary ramp baseline")
    primary = workflow[start : workflow.index("- name: Stage traffic 10/50/100 (us-central1)", start)]
    secondaries = (ROOT / "scripts/deploy/ramp_secondaries.sh").read_text(encoding="utf-8")

    assert "source scripts/deploy/_revision_ordinal.sh" in primary
    assert 'revision_ordinal "${current_revision}" us-central1' in primary
    assert 'revision_ordinal "${NEW_REVISION}" us-central1' in primary
    assert 'source "${SCRIPT_DIR}/_revision_ordinal.sh"' in secondaries
    assert secondaries.count('revision_ordinal "') == secondaries.count('" "$region")')
    # One definition only: a private copy of the old name-only regex would
    # bring the 2026-12-03 failure back.
    for text in (primary, secondaries):
        assert "revision_ordinal() {" not in text
        assert "([0-9]{5})" not in text
