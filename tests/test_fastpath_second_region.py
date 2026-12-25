"""The fast path's second region (infra/fastpath_second_region.tf): its topics,
subscriptions, archives and release bucket are the first region's
(infra/fastpath.tf) but for the region and the names, which are the code's."""

import re
from pathlib import Path

from tests.test_fastpath_p1 import _active_terraform

ROOT = Path(__file__).resolve().parents[1]
FIRST = _active_terraform((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))
SECOND = _active_terraform((ROOT / "infra" / "fastpath_second_region.tf").read_text(encoding="utf-8"))
RULE = (ROOT / "fastpath" / "internal" / "settlelog" / "settlelog.go").read_text(encoding="utf-8")
PROJECT = "quill-cloud-proxy"


def _block(tf: str, kind: str, name: str) -> str:
    start = tf.index(f'resource "{kind}" "{name}" {{\n')
    return tf[start:tf.index("\n}\n", start)]


def _said(tf: str, kind: str, name: str, **values: str) -> list[str]:
    """What a resource's block says, one setting a line, but for its name and
    what it is of, with each.* and the region's local given their values."""
    block = _block(tf, kind, name)
    block = re.sub(r"^  for_each = (\{\n.*?^  \}|.*?)\n", "", block, flags=re.M | re.S)
    lines = [re.sub(r"\s+", " ", line).strip() for line in block.splitlines()[1:]]
    for expression, value in {"local.fastpath_second_region": "local.fastpath_region", **values}.items():
        lines = [line.replace(expression, value) for line in lines]
    return [line for line in lines if line and not re.match(r"(name|topic|bucket|subscription|depends_on) = ", line)]


def _name(kind: str, resource: str, **values: str) -> str:
    (name,) = re.findall(r'^  name +(?:= )"(.+)"$', _block(SECOND, kind, resource), re.M)
    for expression, value in {"local.fastpath_second_region": "us-east4", "local.gcp_project_id": PROJECT, **values}.items():
        name = name.replace("${" + expression + "}", value)
    assert "$" not in name, name
    return name


def test_the_names_are_the_ones_that_the_code_gives_the_region() -> None:
    assert re.search(r'^  fastpath_second_region = "us-east4"$', SECOND, re.M)
    topic = {key: _name("google_pubsub_topic", "fastpath_second", **{"each.key": key}) for key in ("settle-log", "records")}
    reader = {key: _name("google_pubsub_subscription", "fastpath_second", **{"each.key": key}) for key in ("auditor", "stager")}
    # settlelog.Names and settlelog.Archive, for a region that is not the first.
    assert 'return []string{"settle-log" + end, "records" + end}, []string{"auditor" + end, "stager" + end}\n' in RULE
    assert topic == {"settle-log": "settle-log-us-east4", "records": "records-us-east4"}
    assert reader == {"auditor": "auditor-us-east4", "stager": "stager-us-east4"}
    assert ('return "settle-log-archive" + nameEnd(region), "tr-fp-settle-log" + nameEnd(region) + "-" + project\n'
            in RULE) and '\treturn "-" + region\n' in RULE
    for key, name in topic.items():
        archive = _name("google_pubsub_subscription", "fastpath_second_archive", **{"each.key": key})
        assert archive == f"{key}-archive-us-east4"
        bucket = _name("google_storage_bucket", "fastpath_second_archive", **{"each.value.name": name})
        assert bucket == f"tr-fp-{key}-us-east4-{PROJECT}" and len(bucket) <= 63
    assert _name("google_storage_bucket", "fastpath_second_releases") == f"tr-fp-releases-us-east4-{PROJECT}"


def test_each_subscription_is_of_its_own_topic() -> None:
    readers = _block(SECOND, "google_pubsub_subscription", "fastpath_second")
    assert re.findall(r'^    "(\w+)" += \{ topic = "([\w-]+)", ordered = (\w+) \}$', readers, re.M) == [
        ("auditor", "settle-log", "true"), ("stager", "records", "false")]
    assert "google_pubsub_topic.fastpath_second[each.value.topic].id" in readers
    archive = _block(SECOND, "google_pubsub_subscription", "fastpath_second_archive")
    assert re.search(r"^  for_each = google_pubsub_topic\.fastpath_second$", archive, re.M)
    assert re.search(r"^  topic += each\.value\.id$", archive, re.M)
    assert re.search(r"^    bucket += google_storage_bucket\.fastpath_second_archive\[each\.key\]\.name$", archive, re.M)
    assert re.search(r"^  for_each = google_pubsub_topic\.fastpath_second$",
                     _block(SECOND, "google_storage_bucket", "fastpath_second_archive"), re.M)
    # Google makes the subscription only once its own account can write there.
    assert re.search(r"^  depends_on = \[google_storage_bucket_iam_member\.fastpath_second_archive_writer\]$", archive, re.M)


def test_each_resource_is_the_first_regions_but_for_the_region() -> None:
    topics = dict(re.findall(r'^    "([\w-]+)" += "(\d+s)"$', _block(SECOND, "google_pubsub_topic", "fastpath_second"), re.M))
    assert set(topics) == {"settle-log", "records"}
    for key, first in (("settle-log", "fastpath_settle_log"), ("records", "fastpath_records")):
        assert _said(SECOND, "google_pubsub_topic", "fastpath_second", **{"each.value": f'"{topics[key]}"'}) == (
            _said(FIRST, "google_pubsub_topic", first))
    # Not said for the first region's stager, whose topic has no order.
    second = _said(SECOND, "google_pubsub_subscription", "fastpath_second", **{"each.value.ordered": "true"})
    assert second == _said(FIRST, "google_pubsub_subscription", "fastpath_auditor")
    assert [line for line in second if "ordering" not in line] == (
        _said(FIRST, "google_pubsub_subscription", "fastpath_stager"))
    assert _said(SECOND, "google_pubsub_subscription", "fastpath_second_archive") == (
        _said(FIRST, "google_pubsub_subscription", "fastpath_archive", **{"each.value.retention": '"2678400s"'}))
    assert set(re.findall(r'retention = "(\d+s)"', _block(FIRST, "google_pubsub_subscription", "fastpath_archive"))) == {
        "2678400s"}
    assert _said(SECOND, "google_storage_bucket", "fastpath_second_archive") == (
        _said(FIRST, "google_storage_bucket", "fastpath_archive"))
    assert _said(SECOND, "google_storage_bucket", "fastpath_second_releases") == (
        _said(FIRST, "google_storage_bucket", "fastpath_releases"))


def test_each_grant_is_the_first_regions_on_the_second_regions_own() -> None:
    grants = {
        ("google_storage_bucket_iam_member", "archive_writer"): ("bucket", "each.value.name"),
        ("google_storage_bucket_iam_member", "settle_log_archive_reader"): (
            "bucket", 'google_storage_bucket.fastpath_second_archive["settle-log"].name'),
        ("google_storage_bucket_iam_member", "releases_writer"): ("bucket", "google_storage_bucket.fastpath_second_releases.name"),
        ("google_storage_bucket_iam_member", "releases_reader"): ("bucket", "google_storage_bucket.fastpath_second_releases.name"),
        ("google_pubsub_topic_iam_member", "publisher"): ("topic", "each.value.name"),
        ("google_pubsub_subscription_iam_member", "subscriber"): ("subscription", "each.value.name"),
        ("google_pubsub_subscription_iam_member", "subscription_viewer"): ("subscription", "each.value.name"),
    }
    first_name = {name: f"fastpath_node_{name}" for name in ("publisher", "subscriber", "subscription_viewer")}
    # And nothing else is in the file: no node, and no gateway.
    assert sorted(re.findall(r'^resource "(\w+)" "(\w+)"', SECOND, re.M)) == sorted([
        *((kind, f"fastpath_second_{name}") for kind, name in grants),
        ("google_pubsub_topic", "fastpath_second"),
        ("google_pubsub_subscription", "fastpath_second"), ("google_pubsub_subscription", "fastpath_second_archive"),
        ("google_storage_bucket", "fastpath_second_archive"), ("google_storage_bucket", "fastpath_second_releases"),
    ])
    for (kind, name), (of, value) in grants.items():
        assert _said(SECOND, kind, f"fastpath_second_{name}") == _said(FIRST, kind, first_name.get(name, f"fastpath_{name}"))
        assert re.search(rf"^  {of} += {re.escape(value)}$", _block(SECOND, kind, f"fastpath_second_{name}"), re.M), name
    # One each, or one for each of what it is of.
    each = {name: re.findall(r"^  (?:for_each|count) += (.+)$", _block(SECOND, kind, f"fastpath_second_{name}"), re.M)
            for kind, name in grants}
    assert {name: found for name, found in each.items() if found} == {
        "archive_writer": ["google_storage_bucket.fastpath_second_archive"],
        "publisher": ["google_pubsub_topic.fastpath_second"],
        "subscriber": ["google_pubsub_subscription.fastpath_second"],
        "subscription_viewer": ["google_pubsub_subscription.fastpath_second"],
    }
    # A node with its region's range does not start unless it may ask what each of the two reads (settlelog.Reads).
    viewer, subscriber = (_block(FIRST, "google_pubsub_subscription_iam_member", f"fastpath_node_{name}").split("{\n", 1)[1]
                          for name in ("subscription_viewer", "subscriber"))
    assert viewer.count("roles/pubsub.viewer") == 1
    assert viewer.replace("roles/pubsub.viewer", "roles/pubsub.subscriber") == subscriber
