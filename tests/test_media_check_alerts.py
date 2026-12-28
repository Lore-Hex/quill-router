"""The alert on the media checks watches the jobs that the deploy makes."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def deployed_job(kind: str) -> str:
    """The name that scripts/deploy/synthetic.sh gives the job of this kind."""
    script = (ROOT / "scripts" / "deploy" / "synthetic.sh").read_text(encoding="utf-8")
    [region] = re.findall(rf'^{kind}_region="([a-z0-9-]+)"$', script, re.MULTILINE)
    [name] = re.findall(rf'^{kind}_job_name="([a-z-]+)\$\{{{kind}_region\}}"$', script, re.MULTILINE)
    assert f'gc run jobs deploy "${kind}_job_name" \\\n  --region "${kind}_region"' in script
    return f"{name}{region}"


def test_the_alert_matches_every_failed_run_of_both_deployed_jobs() -> None:
    alert = (ROOT / "infra" / "media_check_alerts.tf").read_text(encoding="utf-8")
    [terms] = re.findall(r'media_check_failed_filter = join\(" AND ", \[\n(.*?)\n  \]\)', alert, re.DOTALL)
    assert [json.loads(line.strip().removesuffix(",")) for line in terms.splitlines()] == [
        'resource.type="cloud_run_job"',
        f'resource.labels.job_name=("{deployed_job("image")}" OR "{deployed_job("video")}")',
        'protoPayload.methodName="/Jobs.RunJob"',
        "severity>=ERROR",
    ]
    used = [line.strip() for line in alert.splitlines() if line.strip().startswith("filter")]
    assert used == ["filter = local.media_check_failed_filter"]
