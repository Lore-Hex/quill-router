"""The fast path's second region (infra/fastpath_second_region.tf): its topics,
subscriptions, archives and release bucket are the first region's
(infra/fastpath.tf) but for the region and the names, which are the code's. And
what a node is given by its region, of the one resource for both."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_fastpath_p1 import _active_terraform, _command_flags, _source_at

ROOT = Path(__file__).resolve().parents[1]
FIRST = _active_terraform((ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8"))
SECOND = _active_terraform((ROOT / "infra" / "fastpath_second_region.tf").read_text(encoding="utf-8"))
RULE = (ROOT / "fastpath" / "internal" / "settlelog" / "settlelog.go").read_text(encoding="utf-8")
PROJECT = "quill-cloud-proxy"
SCRIPT = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")

# The pinned-source check may fetch into the same shallow checkout.
pytestmark = pytest.mark.xdist_group("fastpath-pinned-source")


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


def _cell(region: str) -> tuple[dict[str, str], dict[str, str]]:
    """A cell of local.fastpath_cells: what it says, and its metadata."""
    start = SECOND.index(f"    (local.{region}) = {{\n")
    cell = SECOND[start:SECOND.index("\n    }\n", start)]
    settings = dict(re.findall(r"^      (\w+) += (.+)$", cell, re.M))
    return settings, dict(re.findall(r"^        ([\w-]+) += (.+)$", cell, re.M))


def test_a_node_is_given_its_own_regions_topics_readers_and_bucket() -> None:
    """The settle log and its auditor before the records and their stager, as
    the command reads them."""
    first, _ = _cell("fastpath_region")
    assert first.pop("metadata") == "{"
    assert first == {
        "release_bucket": "google_storage_bucket.fastpath_releases.name",
        "topics": "[google_pubsub_topic.fastpath_settle_log.name, google_pubsub_topic.fastpath_records.name]",
        "subscriptions": "[google_pubsub_subscription.fastpath_auditor.name, google_pubsub_subscription.fastpath_stager.name]",
    }
    second, _ = _cell("fastpath_second_region")
    assert second.pop("metadata") == "{"
    assert second == {
        "release_bucket": "google_storage_bucket.fastpath_second_releases.name",
        "topics": '[for topic in ["settle-log", "records"] : google_pubsub_topic.fastpath_second[topic].name]',
        "subscriptions": '[for reader in ["auditor", "stager"] : google_pubsub_subscription.fastpath_second[reader].name]',
    }
    assert re.search(
        r"^  fastpath_zones = merge\(\[\n"
        r"    for region, cell in local\.fastpath_cells : \{\n"
        r'      for zone in \["a", "b", "c"\] : "\$\{region\}-\$\{zone\}" => merge\(cell, \{ region = region \}\)\n'
        r"    \}\n  \]\.\.\.\)$", SECOND, re.M)


def test_the_second_regions_edge_has_its_own_control_plane() -> None:
    """Every setting of a node that names the first region or its control plane
    names the second's, and nothing else differs but the range and the audits
    (below)."""
    fleet = dict(re.findall(r'^    (fastpath-edge-[a-z-]+) += "(.*)"$', FIRST[
        FIRST.index("  fastpath_edge_snapshot = tomap({\n"):FIRST.index("\n  })\n", FIRST.index("  fastpath_edge_snapshot = tomap({\n"))], re.M))
    node = _block(FIRST, "google_compute_instance", "fastpath_node")
    given = node[node.index("  metadata = merge({\n"):node.index("  metadata_startup_script")]
    # What every node is given, of which each value that names the first region
    # is one that the second's own takes the place of.
    named = {name: value for name, value in [
        *((name, f'"{value}"') for name, value in fleet.items()),
        *re.findall(r"^    ([a-z0-9-]+) += (.+)$", given[:given.index("\n  }, ")], re.M),
    ] if re.search(r"us-central1|-uc\.|local\.fastpath_(?:region|edge_upstream)\b", value)}
    assert len(named) == 4 and named["fastpath-edge-upstream"] == "local.fastpath_edge_upstream"
    _, metadata = _cell("fastpath_second_region")
    assert metadata.pop("fastpath-region-range") == "local.flow_log_subnets[local.fastpath_second_region]"
    del metadata["fastpath-fleet-audit"], metadata["fastpath-compare-records"]
    assert metadata == {
        name: value.replace("local.fastpath_edge_upstream", "local.fastpath_second_edge_upstream")
        .replace("local.fastpath_region", "local.fastpath_second_region") for name, value in named.items()}
    # Cloud Run's address of the one service in each region.
    (here,) = re.findall(r'^  fastpath_edge_upstream += "(.+)"$', FIRST, re.M)
    (there,) = re.findall(r'^  fastpath_second_edge_upstream += "(.+)"$', SECOND, re.M)
    assert here.endswith("-uc.a.run.app") and there == here.replace("-uc.", "-uk.")
    # A region's own come last, and so stand.
    assert given.rstrip().endswith(", local.fastpath_zones[each.value.zone].metadata)")


def test_the_first_regions_nodes_have_their_range_before_the_second_has_a_node() -> None:
    """Without it they would count the second's among their own, and publish for
    leases that another log has. A release from before the flag refuses it."""
    first = SECOND[SECOND.index("    (local.fastpath_region) = {\n"):SECOND.index("    (local.fastpath_second_region) = {\n")]
    assert ("        for name, value in { fastpath-region-range = local.flow_log_subnets[local.fastpath_region] } : name => value\n"
            "        if local.fastpath_first_region_range\n") in first
    (switch,) = re.findall(r"^  fastpath_first_region_range += (true|false)$", SECOND, re.M)
    node = _block(FIRST, "google_compute_instance", "fastpath_node")
    entries = node[node.index("  for_each = {\n") + len("  for_each = {\n"):node.index("\n  }\n")].splitlines()
    zones = {}
    for entry in entries:
        found = re.fullmatch(r'    "(tr-fastpath-[0-9]+)" += \{ zone = "([a-z0-9-]+)-[a-c]", .*\}', entry)
        assert found, entry
        zones[found[1]] = found[2]
    assert "us-central1" in zones.values() and set(zones.values()) <= {"us-central1", "us-east4"}
    if "us-east4" in zones.values():
        assert switch == "true"
        # A node keeps the script that it was made with, and these are from
        # before the one that reads the range (docs/runbooks/fastpath-deploy.md,
        # "The range of a region's nodes", step 2).
        assert not {"tr-fastpath-21", "tr-fastpath-22"} & set(zones)
    line = re.search(r"^  -subscriptions \$\{subscriptions\}( \$\w+)+$", SCRIPT, re.M)
    assert line and "$cell_flags" in line.group(0).split()
    command = "fastpath/cmd/fastpath/main.go"
    assert "region-range" in _command_flags((ROOT / command).read_text(encoding="utf-8"))
    if switch == "true":
        (pinned,) = re.findall(r'^  fastpath_release += "([0-9a-f]{40})"$', FIRST, re.M)
        assert "region-range" in _command_flags(_source_at(pinned, command))


def _cell_flags(**attributes: str) -> subprocess.CompletedProcess[str]:
    start = SCRIPT.index('region_range="$(attribute fastpath-region-range)"')
    last = SCRIPT.index('case "$compare_records" in\n', start)
    block = SCRIPT[start:SCRIPT.index("\nesac\n", last) + len("\nesac\n")]
    # Rendered as it stands: the block has no template interpolation.
    assert "${" not in block and "%{" not in block
    stub = (
        "attribute() {\n"
        '  case "$1" in\n'
        '    fastpath-region-range) printf "%s" "${A_RANGE:-}" ;;\n'
        '    fastpath-compare-records) printf "%s" "${A_COMPARE:-}" ;;\n'
        "    *) return 1 ;;\n"
        "  esac\n"
        "}\n"
        "systemd-cat() { cat >&2; }\n"
    )
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(  # noqa: S603 - bash on the repository's own script
        [bash, "-c", "set -euo pipefail\n" + stub + block + 'printf "%s" "$cell_flags"'],
        capture_output=True, text=True, check=False, env={"PATH": "/usr/bin:/bin", **attributes})


def test_the_unit_passes_the_range_that_the_node_is_given() -> None:
    for attributes, flags in (
        ({}, []), ({"A_RANGE": "", "A_COMPARE": ""}, []),
        ({"A_RANGE": "10.128.0.0/20"}, ["-region-range", "10.128.0.0/20"]),
        ({"A_RANGE": "10.0.99.0/20"}, ["-region-range", "10.0.99.0/20"]),
        ({"A_RANGE": "10.255.240.0/20"}, ["-region-range", "10.255.240.0/20"]),
        ({"A_RANGE": "10.199.249.100/20"}, ["-region-range", "10.199.249.100/20"]),
        ({"A_COMPARE": "false"}, ["-compare-records=false"]),
        ({"A_RANGE": "10.150.0.0/20", "A_COMPARE": "false"}, ["-region-range", "10.150.0.0/20", "-compare-records=false"]),
    ):
        ran = _cell_flags(**attributes)
        assert (ran.returncode, ran.stdout.split()) == (0, flags), (attributes, ran.stderr)
    for value in ("us-east4", "10.150.0.0", "0.0.0.0/0", " 10.150.0.0/20", "10.150.0.0/20 -roles x",
                  "10.150.0.0/20\n-roles x", "x\n10.150.0.0/20", "fd00::/64",
                  # Wide enough for two regions' nodes, or for every address.
                  "10.150.0.0/0", "10.150.0.0/2", "10.150.0.0/8", "10.150.0.0/19", "10.150.0.0/21",
                  # What the release would not read.
                  "10.256.0.0/20", "10.150.300.0/20", "10.01.0.0/20", "10.150.0.0/020", "10.150.0.0/200", "10.150.0/20"):
        ran = _cell_flags(A_RANGE=value)
        assert ran.returncode == 1 and "fastpath-region-range is a subnet's range" in ran.stderr, (value, ran.stdout, ran.stderr)
    for value in ("true", "no", "false -roles x"):
        ran = _cell_flags(A_COMPARE=value)
        assert ran.returncode == 1 and "fastpath-compare-records is false" in ran.stderr, (value, ran.stdout, ran.stderr)


def test_the_audits_of_the_whole_database_are_the_first_regions_alone() -> None:
    first = SECOND[SECOND.index("    (local.fastpath_region) = {\n"):SECOND.index("    (local.fastpath_second_region) = {\n")]
    assert "audit" not in first.replace("fastpath_auditor", "") and "compare" not in first
    _, second = _cell("fastpath_second_region")
    assert second["fastpath-fleet-audit"] == second["fastpath-compare-records"] == '"false"'
    (pinned,) = re.findall(r'^  fastpath_release += "([0-9a-f]{40})"$', FIRST, re.M)
    assert {"fleet-audit", "compare-records"} <= _command_flags(_source_at(pinned, "fastpath/cmd/fastpath/main.go"))


def test_only_the_first_regions_nodes_are_backends() -> None:
    backend = _active_terraform((ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8"))
    assert re.search(r"^  fastpath_edge_regions = \[local\.fastpath_region\]$", backend, re.M)
    service = _block(backend, "google_compute_backend_service", "fastpath_edge")
    assert re.findall(r"^ *(?:dynamic )?\"?backend\"? \{$", service, re.M) == ['  dynamic "backend" {'], service
    assert ("      for name, group in google_compute_instance_group.fastpath_edge : name => group\n"
            "      if !contains(local.fastpath_edge_retiring, name)\n"
            "      && contains(local.fastpath_edge_regions, "
            "local.fastpath_zones[google_compute_instance.fastpath_node[name].zone].region)\n") in backend
