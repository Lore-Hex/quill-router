"""The hourly refresh follows Venice's video list: a video it drops leaves sale and the daily check."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.pricing.providers import venice
from trusted_router import refreshed_data, venice_videos
from trusted_router.catalog import MODEL_ENDPOINTS

ROOT = Path(__file__).resolve().parents[1]
KLING = "kling-v3-pro-text-to-video"
PIXVERSE = "pixverse-c1-text-to-video"
SOLD = {endpoint.upstream_id for endpoint in MODEL_ENDPOINTS.values() if endpoint.id.endswith("@venice/prepaid")
        and endpoint.model_id in venice_videos.VIDEO_UPSTREAM_IDS}


@pytest.fixture
def manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "venice.json"
    path.write_text(json.dumps({"provider": "venice", "models": [{"id": "z-ai/glm-5.2"}]}))
    monkeypatch.setattr(venice, "MANIFEST_PATH", path)
    monkeypatch.setattr(refreshed_data, "PROVIDER_MODELS", tmp_path)
    return path


def _round(monkeypatch: pytest.MonkeyPatch, listed: set[str], *, offline: str | None = None) -> list[str]:
    rows = [{"id": video, "model_spec": {"offline": video == offline}} for video in sorted(listed)]
    monkeypatch.setattr(venice, "fetch_json", lambda url: {"data": rows})
    return venice._count_unlisted_videos()


def test_the_videos_we_sell_are_the_ones_counted(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert {KLING, PIXVERSE} <= SOLD
    keep = PIXVERSE
    _round(monkeypatch, {keep})
    counted = set(json.loads(manifest.read_text())[venice_videos.MANIFEST_KEY])
    assert SOLD - {keep} <= counted


def test_a_video_leaves_sale_after_three_rounds_off_the_list_and_returns(
    manifest: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed = set(venice_videos.VIDEO_UPSTREAM_IDS.values())
    assert _round(monkeypatch, listed) == []
    for _ in range(2):
        assert _round(monkeypatch, listed - {KLING})
        assert venice_videos.unlisted_videos() == frozenset()
    # Listed, but marked offline, is as good as gone.
    assert _round(monkeypatch, listed, offline=KLING)
    assert venice_videos.unlisted_videos() == {KLING}
    # A longer absence changes nothing, so it makes no commit of its own.
    assert _round(monkeypatch, listed - {KLING}) == []
    assert venice_videos.unlisted_videos() == {KLING}
    assert _round(monkeypatch, listed)
    assert venice_videos.unlisted_videos() == frozenset()
    assert json.loads(manifest.read_text())["models"] == [{"id": "z-ai/glm-5.2"}]


def test_one_round_on_the_list_starts_the_count_again(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = set(venice_videos.VIDEO_UPSTREAM_IDS.values())
    for seen in (listed - {KLING}, listed - {KLING}, listed, listed - {KLING}, listed - {KLING}):
        _round(monkeypatch, seen)
    assert venice_videos.unlisted_videos() == frozenset()


@pytest.mark.parametrize("answer", [
    OSError("no route"), {"data": []}, {"data": None}, {"data": [{"id": "other", "model_spec": {}}]}, {"error": "busy"},
])
def test_a_list_that_cannot_be_right_changes_nothing(
    manifest: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: Any,
) -> None:
    def fetch(url: str) -> Any:
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(venice, "fetch_json", fetch)
    before = manifest.read_bytes()
    assert venice._count_unlisted_videos() == []
    assert manifest.read_bytes() == before
    assert "video list not read, nothing changed" in capsys.readouterr().err


def test_a_dropped_video_leaves_the_catalogue_and_the_daily_check(tmp_path: Path) -> None:
    lists = tmp_path / "provider_models"
    shutil.copytree(refreshed_data.PROVIDER_MODELS, lists)
    raw = json.loads((lists / "venice.json").read_text())
    raw[venice_videos.MANIFEST_KEY] = {KLING: venice_videos.UNLISTED_ROUNDS, PIXVERSE: venice_videos.UNLISTED_ROUNDS - 1}
    (lists / "venice.json").write_text(json.dumps(raw))
    # The catalogue is built once, at import, so this needs a process of its own.
    script = f"""
import json
from pathlib import Path
from trusted_router import refreshed_data
refreshed_data.PROVIDER_MODELS = Path({str(lists)!r})
from trusted_router.catalog import MODEL_ENDPOINTS
from trusted_router.synthetic.video_generation import daily_video_profiles
from trusted_router.routes.internal.gateway import _endpoint_for_id_compat, _model_for_authorized_endpoint
# A job that was running when its route left still finds its price and model.
left = [_endpoint_for_id_compat(route) for route in ("kling/v3-pro@venice/prepaid", "openai/sora-2@openai/prepaid")]
settles = [[route.id, route.upstream_id, _model_for_authorized_endpoint(route).id] for route in left]
print(json.dumps([sorted(MODEL_ENDPOINTS), [profile.model for profile in daily_video_profiles()], settles]))
"""
    done = subprocess.run(  # noqa: S603 - our own interpreter and script.
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, cwd=ROOT,
    )
    endpoints, checked, settles = json.loads(done.stdout.splitlines()[-1])
    assert "kling/v3-pro@venice/prepaid" not in endpoints
    assert "kling/v3-pro" not in checked
    assert "pixverse/c1@venice/prepaid" in endpoints
    assert "pixverse/c1" in checked
    assert "openai/sora-2@openai/prepaid" not in endpoints
    assert settles == [
        ["kling/v3-pro@venice/prepaid", KLING, "kling/v3-pro"],
        ["openai/sora-2@openai/prepaid", "sora-2", "openai/sora-2"],
    ]
