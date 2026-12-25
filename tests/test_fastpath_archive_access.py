"""Who may use the fast path's archives (infra/fastpath.tf).

The settle log's archive is the only way back for a lease stopped at a gap
(docs/design/fast-admission-and-batched-settlement.md section 4.8, Retention),
and a refill cannot see that an object is gone. So Pub/Sub alone writes there,
and the operators' account reads.
"""

import re
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1] / "infra"


def test_pubsub_writes_the_archives_and_the_operators_only_read_one() -> None:
    grants = {}
    for path in sorted(INFRA.glob("*.tf")):
        for name, body in re.findall(r'^resource "google_storage_bucket_iam_\w+" "(\w+)" \{\n(.*?)^\}$', path.read_text(), re.M | re.S):
            if "fastpath_archive" in body:
                fields = dict(re.findall(r"^  (\w+)\s*= (.+)$", body, re.M))
                grants[name] = (fields.get("for_each", fields["bucket"]), fields["role"], fields["member"])
    assert grants == {
        "fastpath_archive_writer": ("google_storage_bucket.fastpath_archive", '"roles/storage.admin"', "local.fastpath_pubsub_agent"),
        "fastpath_settle_log_archive_reader": (
            'google_storage_bucket.fastpath_archive["settle-log"].name', '"roles/storage.objectViewer"',
            '"serviceAccount:tr-ops-local@${local.gcp_project_id}.iam.gserviceaccount.com"'),
    }
