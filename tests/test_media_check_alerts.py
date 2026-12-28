"""The alert on the media checks watches the jobs that the deploy makes."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALERT = (ROOT / "infra" / "media_check_alerts.tf").read_text(encoding="utf-8")


def test_the_alert_names_both_deployed_jobs() -> None:
    refresh = (ROOT / "scripts" / "deploy" / "synthetic_image_refresh.sh").read_text(encoding="utf-8")
    deployed = set(re.findall(r'"us-central1:(trusted-router-(?:image|video)-generation-us-central1):worker"', refresh))
    watched = set(re.findall(r'resource\.labels\.job_name=\\"([^"\\]+)\\"', ALERT))
    assert len(deployed) == 2
    assert watched == deployed


def test_the_video_job_alerts_on_a_crash_and_not_on_a_failed_video() -> None:
    image, video = ALERT[ALERT.index("media_check_failed_filter") :].split("trusted-router-video-generation", 1)
    assert "/Jobs.RunJob" in image and "severity>=ERROR" in image
    assert "Traceback (most recent call last)" in video.split("resource \"google_monitoring", 1)[0]
    assert "/Jobs.RunJob" not in video.split("resource \"google_monitoring", 1)[0]
