"""Keep emulator provisioning tied to the deploy scripts, without a server."""
import re
from pathlib import Path

from tests.conformance.spanner_ddl import DDL, SOURCE_DIGESTS
from tests.conformance.spanner_schema_source import assert_schema_matches


def test_spanner_ddl_matches_migrations():
    assert_schema_matches(DDL, SOURCE_DIGESTS)


def test_request_retention_policy_keeps_open_rows() -> None:
    """Request retention must expire only rows whose terminal_at was set."""
    script = Path(__file__).resolve().parents[2] / "scripts/deploy/migrate_request_retention.sh"
    uncommented = "\n".join(
        line for line in script.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    policy_fn = re.search(r"ensure_policy\(\)\s*\{(.*?)\n\}", uncommented, re.S)
    assert policy_fn is not None, "missing ensure_policy in migrate_request_retention.sh"
    ddl = re.search(
        r'ddl\s+"ALTER TABLE \$table ADD ROW DELETION POLICY \(([^"\n]+)\)"',
        policy_fn.group(1),
    )
    assert ddl is not None, "missing ROW DELETION POLICY DDL in ensure_policy"
    policy = " ".join(ddl.group(1).split())
    assert policy == "OLDER_THAN(terminal_at, INTERVAL 30 DAY)", (
        f"request retention policy {policy!r} can expire open rows; "
        "must be OLDER_THAN(terminal_at, INTERVAL 30 DAY)"
    )
    for table in ("tr_gateway_authorization", "tr_reservation"):
        assert re.search(rf"^\s*ensure_policy\s+{table}\b", uncommented, re.M), (
            f"migrate_request_retention.sh does not apply ensure_policy to {table}"
        )
