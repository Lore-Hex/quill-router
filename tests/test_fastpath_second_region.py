"""The fast path's second region (infra/fastpath_second_region.tf): its topics,
subscriptions, archives and release bucket are the first region's
(infra/fastpath.tf) but for the region and the names, which are the code's."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_fastpath_p1 import _active_terraform

ROOT = Path(__file__).resolve().parents[1]
FIRST = _active_terraform((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))
SECOND = _active_terraform((ROOT / "infra" / "fastpath_second_region.tf").read_text(encoding="utf-8"))
# What the nodes and the refill call each region's own, by tests of theirs.
NAMES = json.loads((ROOT / "fastpath" / "testdata" / "region_names_v1.json").read_text(encoding="utf-8"))
RUNBOOK = (ROOT / "docs" / "runbooks" / "fastpath-alerts.md").read_text(encoding="utf-8")
PROJECT = "quill-cloud-proxy"
BLOCK = re.compile(r"^(\S[^\n]*?) *\{[ \t]*\n(.*?)^\}[ \t]*$", re.M | re.S)

# Every block of the second region's file, and the lines in which it is not
# like the first region's: what it is called, what it is of, and how many.
TOPICS, READERS = "google_pubsub_topic.fastpath_second", "google_pubsub_subscription.fastpath_second"
ARCHIVES, RELEASES = "google_storage_bucket.fastpath_second_archive", "google_storage_bucket.fastpath_second_releases"
GRANT, OF_TOPIC, OF_READER = ("google_storage_bucket_iam_member", "google_pubsub_topic_iam_member",
                             "google_pubsub_subscription_iam_member")
OWN = {
    "google_pubsub_topic.fastpath_second": [
        'for_each = { "settle-log" = "604800s" "records" = "2678400s" }',
        'name = "${each.key}-${local.fastpath_second_region}"'],
    "google_pubsub_subscription.fastpath_second": [
        'for_each = { "auditor" = { topic = "settle-log", ordered = true } "stager" = { topic = "records", ordered = false } }',
        'name = "${each.key}-${local.fastpath_second_region}"', f"topic = {TOPICS}[each.value.topic].id"],
    "google_storage_bucket.fastpath_second_archive": [
        f"for_each = {TOPICS}", 'name = "tr-fp-${each.value.name}-${local.gcp_project_id}"'],
    f"{GRANT}.fastpath_second_archive_writer": [f"for_each = {ARCHIVES}", "bucket = each.value.name"],
    f"{GRANT}.fastpath_second_archive_bucket_reader": [f"for_each = {ARCHIVES}", "bucket = each.value.name"],
    f"{GRANT}.fastpath_second_settle_log_archive_reader": [f'bucket = {ARCHIVES}["settle-log"].name'],
    "google_pubsub_subscription.fastpath_second_archive": [
        f"for_each = {TOPICS}", 'name = "${each.key}-archive-${local.fastpath_second_region}"', "topic = each.value.id",
        f"bucket = {ARCHIVES}[each.key].name",
        # Google makes the subscription only once its own account can write there.
        f"depends_on = [ {GRANT}.fastpath_second_archive_writer, {GRANT}.fastpath_second_archive_bucket_reader, ]"],
    f"{OF_TOPIC}.fastpath_second_publisher": [f"for_each = {TOPICS}", "topic = each.value.name"],
    f"{OF_READER}.fastpath_second_subscriber": [f"for_each = {READERS}", "subscription = each.value.name"],
    f"{OF_READER}.fastpath_second_subscription_viewer": [f"for_each = {READERS}", "subscription = each.value.name"],
    "google_storage_bucket.fastpath_second_releases": [
        'name = "tr-fp-releases-${local.fastpath_second_region}-${local.gcp_project_id}"'],
    f"{GRANT}.fastpath_second_releases_writer": [f"bucket = {RELEASES}.name"],
    f"{GRANT}.fastpath_second_releases_reader": [f"bucket = {RELEASES}.name"],
}
# And the same lines of the first region's, each of which one of the second's is
# compared with: a topic's messages go to its own subscriptions and bucket.
LOG, RECORDS = "google_pubsub_topic.fastpath_settle_log", "google_pubsub_topic.fastpath_records"
FIRST_ARCHIVES, FIRST_ARCHIVE = "google_storage_bucket.fastpath_archive", "google_pubsub_subscription.fastpath_archive"
FIRST_OWN = {
    LOG: ['name = "settle-log"'],
    RECORDS: ['name = "records"'],
    "google_pubsub_subscription.fastpath_auditor": ['name = "auditor"', f"topic = {LOG}.id"],
    "google_pubsub_subscription.fastpath_stager": ['name = "stager"', f"topic = {RECORDS}.id"],
    FIRST_ARCHIVES: ['for_each = toset(["settle-log", "records"])', 'name = "tr-fastpath-archive-${each.key}-${local.gcp_project_id}"'],
    f"{GRANT}.fastpath_archive_writer": [f"for_each = {FIRST_ARCHIVES}", "bucket = each.value.name"],
    f"{GRANT}.fastpath_settle_log_archive_reader": [f'bucket = {FIRST_ARCHIVES}["settle-log"].name'],
    FIRST_ARCHIVE: [
        f'for_each = {{ "settle-log" = {{ topic = {LOG}.id, retention = "2678400s" }} '
        f'"records" = {{ topic = {RECORDS}.id, retention = "2678400s" }} }}',
        'name = "${each.key}-archive"', "topic = each.value.topic", f"bucket = {FIRST_ARCHIVES}[each.key].name",
        f"depends_on = [{GRANT}.fastpath_archive_writer]"],
    f"{OF_TOPIC}.fastpath_node_publisher": [
        f'for_each = {{ "settle-log" = {LOG}.name "records" = {RECORDS}.name }}', "topic = each.value"],
    **{f"{OF_READER}.fastpath_node_{grant}": [
        'for_each = { "auditor" = google_pubsub_subscription.fastpath_auditor.name'
        ' "stager" = google_pubsub_subscription.fastpath_stager.name }', "subscription = each.value"]
       for grant in ("subscriber", "subscription_viewer")},
    "google_storage_bucket.fastpath_releases": ["name = local.fastpath_release_bucket"],
    f"{GRANT}.fastpath_releases_writer": ["bucket = google_storage_bucket.fastpath_releases.name"],
    f"{GRANT}.fastpath_releases_reader": ["bucket = google_storage_bucket.fastpath_releases.name"],
}


def _split(tf: str, resource: str) -> tuple[list[str], list[str]]:
    """A resource's own lines, as OWN has them, and all its others."""
    kind, name = resource.split(".")
    (body,) = [body for header, body in BLOCK.findall(tf) if header == f'resource "{kind}" "{name}"']
    # A list or map over several lines is one setting.
    body = re.sub(r"^  \w+ = (?:\{[ \t]*\n.*?^  \}|\[[ \t]*\n.*?^  \])[ \t]*$", lambda m: " ".join(m[0].split()), body, flags=re.M | re.S)
    lines = [" ".join(line.split()) for line in body.splitlines() if line.strip()]
    own = [line for line in lines if re.match(r"(for_each|name|topic|bucket|subscription|depends_on) = ", line)
           and line != "for_each = each.key == \"settle-log\" ? [1] : []"]  # The retention rule's, inside.
    return own, [line for line in lines if line not in own]


def _said(tf: str, resource: str, **values: str) -> list[str]:
    """What a resource says besides, each.* given its values, and in the second
    region's file that region's local the first's: the first may not name it."""
    lines = _split(tf, resource)[1]
    region = {"local.fastpath_second_region": "local.fastpath_region"} if tf == SECOND else {}
    for expression, value in {**region, **values}.items():
        lines = [line.replace(expression, value) for line in lines]
    return lines


def _name(resource: str, **values: str) -> str:
    (name,) = [line for line in {**FIRST_OWN, **OWN}[resource] if line.startswith("name = ")]
    name = name.removeprefix('name = "').removesuffix('"')
    for expression, value in {"local.fastpath_second_region": "us-east4", "local.gcp_project_id": PROJECT, **values}.items():
        name = name.replace("${" + expression + "}", value)
    assert "$" not in name, name
    return name


def test_the_file_holds_these_resources_and_nothing_else() -> None:
    assert not BLOCK.sub("", SECOND).strip()
    headers = [header for header, _ in BLOCK.findall(SECOND)]
    assert sorted(headers) == sorted(["locals", *('resource "{}" "{}"'.format(*name.split(".")) for name in OWN)])
    (said,) = [body for header, body in BLOCK.findall(SECOND) if header == "locals"]
    assert re.findall(r'^  fastpath_second_region *= *(.+?) *$', said, re.M) == ['"us-east4"']
    # No resource of it names the first region: _said takes one region's local for
    # the other's. What the locals give a node: tests/test_fastpath_region_nodes.py.
    resources = SECOND.replace(said, "")
    assert "local.fastpath_region" not in resources and "us-central1" not in resources
    assert {name: _split(SECOND, name)[0] for name in OWN} == OWN


def test_the_first_regions_names_are_the_ones_that_the_code_gives_it() -> None:
    """And each of its archives is of the topic and in the bucket of its own name."""
    assert {name: _split(FIRST, name)[0] for name in FIRST_OWN} == FIRST_OWN
    (own,) = [case for case in NAMES["regions"] if case["region"] == "us-central1"]
    assert re.findall(r'^ *fastpath_region *= *(.+)$', FIRST, re.M) == ['"us-central1"']
    assert {key: _name(f"google_pubsub_{key}") for key in (
        "topic.fastpath_settle_log", "topic.fastpath_records", "subscription.fastpath_auditor", "subscription.fastpath_stager",
    )} == {"topic.fastpath_settle_log": own["settle_topic"], "topic.fastpath_records": own["record_topic"],
           "subscription.fastpath_auditor": own["auditor"], "subscription.fastpath_stager": own["stager"]}
    archive, bucket = ({key: _name(resource, **{"each.key": key}) for key in ("settle-log", "records")}
                       for resource in (FIRST_ARCHIVE, FIRST_ARCHIVES))
    assert archive == {"settle-log": own["archive"], "records": "records-archive"}
    assert bucket == {"settle-log": own["archive_bucket"].removesuffix("p") + PROJECT,
                      "records": f"tr-fastpath-archive-records-{PROJECT}"}


def test_the_names_are_the_ones_that_the_code_gives_the_region() -> None:
    (own,) = [case for case in NAMES["regions"] if case["region"] == "us-east4"]
    topic = {key: _name(TOPICS, **{"each.key": key}) for key in ("settle-log", "records")}
    assert topic == {"settle-log": own["settle_topic"], "records": own["record_topic"]}
    assert {key: _name(READERS, **{"each.key": key}) for key in ("auditor", "stager")} == {
        "auditor": own["auditor"], "stager": own["stager"]}
    archive, bucket = ({key: _name(resource, **{"each.key": key, "each.value.name": name}) for key, name in topic.items()}
                       for resource in ("google_pubsub_subscription.fastpath_second_archive", ARCHIVES))
    assert archive == {"settle-log": own["archive"], "records": "records-archive-us-east4"}
    assert bucket == {"settle-log": own["archive_bucket"].removesuffix("p") + PROJECT, "records": f"tr-fp-records-us-east4-{PROJECT}"}
    assert max(map(len, bucket.values())) <= 63
    assert _name(RELEASES) == f"tr-fp-releases-us-east4-{PROJECT}"


@pytest.mark.parametrize(("tf", "archives"), [
    (FIRST, "google_pubsub_subscription.fastpath_archive"), (SECOND, "google_pubsub_subscription.fastpath_second_archive"),
], ids=["us-central1", "us-east4"])
def test_an_archives_files_begin_as_the_refill_looks_for_them(tf: str, archives: str) -> None:
    (written,) = [line for line in _said(tf, archives) if line.startswith("filename_prefix = ")]
    assert {key: written.replace("${each.key}", key) for key in ("settle-log", "records")} == {
        "settle-log": f'filename_prefix = "{NAMES["archive_prefix"]}"', "records": 'filename_prefix = "records/"'}


def test_each_resource_is_the_first_regions_but_for_the_region() -> None:
    for retention, first in (("604800s", "fastpath_settle_log"), ("2678400s", "fastpath_records")):
        assert _said(SECOND, TOPICS, **{"each.value": f'"{retention}"'}) == _said(FIRST, f"google_pubsub_topic.{first}")
    for ordered, first in (("true", "fastpath_auditor"), ("false", "fastpath_stager")):
        second = _said(SECOND, READERS, **{"each.value.ordered": ordered})
        # Not said for the first region's stager, whose topic has no order.
        assert [line for line in second if line != "enable_message_ordering = false"] == (
            _said(FIRST, f"google_pubsub_subscription.{first}"))
    assert _said(SECOND, "google_pubsub_subscription.fastpath_second_archive") == (
        _said(FIRST, "google_pubsub_subscription.fastpath_archive", **{"each.value.retention": '"2678400s"'}))
    assert set(re.findall(r'retention = "(\d+s)"', " ".join(_split(FIRST, "google_pubsub_subscription.fastpath_archive")[0]))) == {
        "2678400s"}
    assert _said(SECOND, ARCHIVES) == _said(FIRST, "google_storage_bucket.fastpath_archive")
    assert _said(SECOND, RELEASES) == _said(FIRST, "google_storage_bucket.fastpath_releases")


def test_each_grant_is_the_first_regions_on_the_second_regions_own() -> None:
    for grant, first in {
        f"{GRANT}.fastpath_second_settle_log_archive_reader": f"{GRANT}.fastpath_settle_log_archive_reader",
        f"{GRANT}.fastpath_second_releases_writer": f"{GRANT}.fastpath_releases_writer",
        f"{GRANT}.fastpath_second_releases_reader": f"{GRANT}.fastpath_releases_reader",
        f"{OF_TOPIC}.fastpath_second_publisher": f"{OF_TOPIC}.fastpath_node_publisher",
        f"{OF_READER}.fastpath_second_subscriber": f"{OF_READER}.fastpath_node_subscriber",
        f"{OF_READER}.fastpath_second_subscription_viewer": f"{OF_READER}.fastpath_node_subscription_viewer",
    }.items():
        assert _said(SECOND, grant) == _said(FIRST, first), grant
    # Pub/Sub's own account adds files, and deletes none. The first region's could.
    for grant, role in (("writer", "objectCreator"), ("bucket_reader", "legacyBucketReader")):
        assert _said(SECOND, f"{GRANT}.fastpath_second_archive_{grant}") == [
            f'role = "roles/storage.{role}"', "member = local.fastpath_pubsub_agent"]
    assert _said(FIRST, f"{GRANT}.fastpath_archive_writer") == ['role = "roles/storage.admin"', "member = local.fastpath_pubsub_agent"]
    assert re.findall(r"^\s*fastpath_pubsub_agent\s*=\s*(.*?)\s*$", FIRST + SECOND, re.M) == [
        '"serviceAccount:service-${local.gcp_project_number}@gcp-sa-pubsub.iam.gserviceaccount.com"']
    # A node with its region's range does not start unless it may ask what each of the two reads (settlelog.Reads).
    viewer, subscriber = (_split(FIRST, f"{OF_READER}.fastpath_node_{name}") for name in ("subscription_viewer", "subscriber"))
    assert viewer[0] == subscriber[0]
    assert [line.replace("roles/pubsub.viewer", "roles/pubsub.subscriber") for line in viewer[1]] == subscriber[1]
    assert 'role = "roles/pubsub.viewer"' in viewer[1]
    # And it is made only once it may.
    (node,) = [body for header, body in BLOCK.findall(FIRST) if header == 'resource "google_compute_instance" "fastpath_node"']
    (needs,) = re.findall(r"^  depends_on = \[(.*?)\]", node, re.M | re.S)
    assert {f"{OF_READER}.fastpath_node_{name}" for name in ("subscription_viewer", "subscriber")} <= {
        one.strip() for one in needs.split(",")}


# Each says what it was asked, a call a line with a tab after each argument, and
# answers with the number of its call, as a refusal in what a metric is asked for.
# What the real ones say of themselves, the refill's questions among it, is on
# standard error. The refill waits for what is typed, and the call of the number
# FAILS fails.
STUB = """#!/usr/bin/env bash
[ "${0##*/}/$#/$1/$2" = "gcloud/2/auth/print-access-token" ] && echo "of the token" >&2 && echo a-token && exit
{ printf '%s\\t' "${0##*/}" "$@"; echo; } >>"$ASKED"
N=$(( $(wc -l <"$ASKED") ))
echo "of call $N" >&2
case "${0##*/}" in
  curl) echo "{\\"error\\": {\\"message\\": \\"answer $N\\"}}" ;;
  fastpathctl) read -r TYPED; echo "answer $N to $TYPED" ;;
  *) echo "answer $N" ;;
esac
[ "$N" != "$FAILS" ]
"""


@pytest.mark.parametrize("region", ["us-central1", "us-east4"])
def test_a_refill_is_checked_against_its_own_regions_archive(tmp_path: Path, region: str) -> None:
    """docs/runbooks/fastpath-alerts.md: every read of step 5 asks for the
    resources of the lease's region, by their whole names: the first region's
    name is the beginning of the second's. Each command of the section runs, and
    each is compared whole."""
    section = RUNBOOK.split("\n## Refilling a lease that stopped at a gap\n")[1].split("\n## ")[0]
    blocks = [re.sub(r"^ +", "", block, flags=re.M) for block in re.findall(r"```bash\n(.*?)```", section, re.S)]
    lease, names, refill, *reads = blocks
    assert names.startswith("case REGION in\n")
    # The release that was fetched is in the folder, and an older one on the PATH.
    installed = tmp_path / "bin"
    installed.mkdir()
    for tool, does in {
        tmp_path / "fastpathctl": STUB, installed / "gcloud": STUB, installed / "curl": STUB,
        installed / "fastpathctl": "#!/usr/bin/env bash\necho of another release\n",
        installed / "date": '#!/usr/bin/env bash\n[ "$#/$1/$2" = "2/-u/+%Y-%m-%dT%H:%M:%SZ" ] && echo NOW\n',
    }.items():
        tool.write_text(does, encoding="utf-8")
        tool.chmod(0o755)
    asked = tmp_path / "asked"

    def run(script: str, fails: int = 0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=tmp_path,  # noqa: S603, S607
                              input="what a person types\nand more\n",
                              env={"PATH": f"{installed}:{os.environ['PATH']}", "ASKED": str(asked), "DB": "the database",
                                   "FAILS": str(fails), "TOPIC": "left over", "ARCHIVE": "left over", "BUCKET": "left over"})

    # As it stands, and for a region with no names, no read of step 5 goes out.
    for unnamed in (names, names.replace("REGION", "us-west1")):
        assert "stop" in run(unnamed).stdout
        assert all(run(f"{unnamed}\n{read}").returncode for read in reads)
        run(unnamed + "\n".join(reads))
    assert not asked.exists()

    topic, archive, bucket = {
        "us-central1": ("settle-log", "settle-log-archive", f"tr-fastpath-archive-settle-log-{PROJECT}"),
        "us-east4": (_name(TOPICS, **{"each.key": "settle-log"}),
                     _name("google_pubsub_subscription.fastpath_second_archive", **{"each.key": "settle-log"}),
                     _name(ARCHIVES, **{"each.value.name": "settle-log-us-east4"})),
    }[region]
    # All in the one shell, as step 1 says. Whoever runs them sees what each was
    # answered, the reason of a refusal among it, and that each went through, or
    # which one did not. Nobody but them answers what the refill asks.
    script = "".join(f"{block}\necho exit $?\n" for block in (lease, names.replace("REGION", region), refill, *reads))
    for fails in (*range(1, 13), 0):
        asked.unlink(missing_ok=True)
        done = run(script, fails)
        assert done.stderr.splitlines() == [
            line for n in range(1, 13) for line in ([*["of the token"][: n in (8, 9, 10)], f"of call {n}"])], fails
        assert done.stdout.splitlines() == [
            "answer 1", f"exit {int(fails == 1)}", "exit 0",  # The lease, and the names, which say nothing.
            "answer 2 to what a person types", f"exit {int(fails == 2)}",
            *(line for n in range(3, 8) for line in (f"answer {n}", f"exit {int(fails == n)}")),
            *(line for n, name in ((8, "subscription/seek_request_count"), (9, "subscription/config_updates_count"),
                                   (10, "topic/config_updates_count"))
              for line in (f"{name}:", f"answer {n}", *["incomplete"][: fails == n])), "exit 0",
            *(line for n in (11, 12) for line in (f"answer {n}", f"exit {int(fails == n)}")),
        ], fails
    log, of_topic, of_archive = 'logName:"cloudaudit.googleapis.com', f"projects/{PROJECT}/topics/{topic}", f"projects/{PROJECT}/subscriptions/{archive}"
    of = f"--project={PROJECT}"

    def metric(name: str, label: str, resource: str) -> list[str]:
        return ["curl", "-sS", "--fail-with-body", "-G", "-H", "Authorization: Bearer a-token",
                f"https://monitoring.googleapis.com/v3/projects/{PROJECT}/timeSeries",
                "--data-urlencode", f'filter=metric.type="pubsub.googleapis.com/{name}" AND resource.labels.{label}="{resource}"',
                "--data-urlencode", "interval.startTime=FROM", "--data-urlencode", "interval.endTime=NOW"]

    # Each call whole: an argument more can ask something else, or of someone else.
    assert [line.split("\t")[:-1] for line in asked.read_text(encoding="utf-8").splitlines()] == [
        ["gcloud", "spanner", "databases", "execute-sql", "trusted-router", "--instance=trusted-router-nam6", of,
         "--priority=low", "--timeout=15s",
         "--sql=SELECT workspace_id, region, state, gap_seq, applied_seq, boundary_seq, granted_at, CURRENT_TIMESTAMP() AS now "
         "FROM tr_lease@{FORCE_INDEX=tr_lease_by_id} WHERE lease_id='LEASE'"],
        ["fastpathctl", "-database", "the database", "-timeout", "60m", "refill", "WORKSPACE", "LEASE"],
        ["gcloud", "pubsub", "subscriptions", "describe", archive, of,
         "--format=yaml(state,topic,messageRetentionDuration,filter,messageTransforms,deadLetterPolicy,cloudStorageConfig)"],
        ["gcloud", "pubsub", "topics", "describe", topic, of, "--format=yaml(messageTransforms,schemaSettings)"],
        ["gcloud", "pubsub", "topics", "get-iam-policy", topic, of],
        ["gcloud", "logging", "read", f'{log}%2Fdata_access" AND protoPayload.serviceName="pubsub.googleapis.com" '
                                      f'AND protoPayload.resourceName="{of_topic}"',
         of, "--freshness=1h", "--limit=1", "--format=value(timestamp,protoPayload.methodName)"],
        ["gcloud", "logging", "read", f'{log}" AND protoPayload.serviceName="pubsub.googleapis.com" '
                                      f'AND protoPayload.resourceName=("{of_topic}" OR "{of_archive}") '
                                      'AND NOT protoPayload.methodName:("Get" OR "List" OR "IamPolicy") '
                                      'AND timestamp>="FROM" AND timestamp<="TO"',
         of, "--format=value(timestamp,protoPayload.methodName,protoPayload.resourceName)"],
        metric("subscription/seek_request_count", "subscription_id", archive),
        metric("subscription/config_updates_count", "subscription_id", archive),
        metric("topic/config_updates_count", "topic_id", topic),
        ["gcloud", "storage", "buckets", "describe", f"gs://{bucket}", "--format=yaml(retention_policy,versioning_enabled)"],
        ["gcloud", "logging", "read", f'{log}%2Factivity" AND protoPayload.methodName:("storage.buckets.update" OR '
                                      '"storage.buckets.delete" OR "storage.buckets.create") '
                                      f'AND protoPayload.resourceName="projects/_/buckets/{bucket}" '
                                      'AND timestamp>="FROM"',
         of, "--format=value(timestamp,protoPayload.methodName,protoPayload.resourceName)"],
    ]


def _metrics_read(tmp_path: Path, answer: str, code: int = 0) -> subprocess.CompletedProcess[str]:
    (read,) = [block for block in re.findall(r"```bash\n(.*?)```", RUNBOOK, re.S) if "seek_request_count" in block]
    (tmp_path / "gcloud").write_text("#!/usr/bin/env bash\necho a-token\n", encoding="utf-8")
    (tmp_path / "curl").write_text(f"#!/usr/bin/env bash\nprintf %s \"$ANSWER\"\nexit {code}\n", encoding="utf-8")
    for tool in ("gcloud", "curl"):
        (tmp_path / tool).chmod(0o755)
    return subprocess.run(["bash", "-c", read], capture_output=True, text=True,  # noqa: S603, S607
                          env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "ANSWER": answer,
                               "TOPIC": "a-topic", "ARCHIVE": "an-archive"})


def _each_metric(said: list[str]) -> list[str]:
    return [line for name in (
        "subscription/seek_request_count", "subscription/config_updates_count", "topic/config_updates_count",
    ) for line in (f"{name}:", *said)]


def _points(newest: str, older: str = "0", **labels: str) -> dict[str, object]:
    return {"metric": {"labels": labels}, "points": [
        {"interval": {"endTime": "T2"}, "value": {"int64Value": newest}},
        {"interval": {"endTime": "T1"}, "value": {"int64Value": older}}]}


@pytest.mark.parametrize(("answer", "said"), [
    ({}, []),
    ({"timeSeries": [_points("0"), _points("0", operation_type="update")]}, []),
    # A seek has no such label, and a read is no change.
    ({"timeSeries": [_points("3")]}, ["T2 seek"]),
    ({"timeSeries": [_points("0", "3")]}, ["T1 seek"]),
    ({"timeSeries": [_points("3", operation_type="get"), _points("3", operation_type="get_iam_policy")]}, []),
    ({"timeSeries": [_points("3", operation_type="get"), _points("1", operation_type="update"),
                     _points("0", operation_type="delete")]}, ["T2 update"]),
    ({"timeSeries": [_points("1", "2", operation_type="update"), _points("0", "1", operation_type="delete")]},
     ["T2 update", "T1 update", "T1 delete"]),
    ({"timeSeries": [], "nextPageToken": "more"}, ["incomplete"]),
    ({"executionErrors": [{"code": 14}]}, ["incomplete"]),
    ({"unreachable": ["somewhere"], "timeSeries": [_points("1")]}, ["incomplete", "T2 seek"]),
    ({"error": {"message": "refused"}}, ["refused"]),
])
def test_the_metrics_read_names_each_change_and_each_answer_that_is_none(
    tmp_path: Path, answer: dict[str, object], said: list[str],
) -> None:
    ran = _metrics_read(tmp_path, json.dumps(answer))
    assert (ran.returncode, ran.stderr) == (0, "")
    assert ran.stdout.splitlines() == _each_metric(said)


@pytest.mark.parametrize(("answer", "code", "said"), [
    ("", 0, []), ("", 7, []),  # Nothing came, or no one was reached.
    ("[]", 0, []), ("null", 0, []), ("{}{}", 0, []), ("<html>", 0, []),
    # What a refused request has for a body, which curl gives with its own failure.
    ("{}", 22, []), ("<html>", 22, []), ('{"error": {"message": "refused"}}', 22, ["refused"]),
])
def test_the_metrics_read_takes_no_answer_for_no_change(tmp_path: Path, answer: str, code: int, said: list[str]) -> None:
    ran = _metrics_read(tmp_path, answer, code)
    assert ran.stdout.splitlines() == _each_metric([*said, "incomplete"])
