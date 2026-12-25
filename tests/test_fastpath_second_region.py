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


def _value(expression: str) -> str:
    """What an expression of a node's settings comes to, of the few forms that they take."""
    expression = expression.strip()
    text = FIRST + SECOND + (ROOT / "infra" / "vpc_flow_logs.tf").read_text(encoding="utf-8")
    if quoted := re.fullmatch(r'"([^"]*)"', expression):
        return re.sub(r"\$\{(.+?)\}", lambda found: _value(found[1]), quoted[1])
    if re.fullmatch(r"\d+|true|false", expression):
        return expression
    if choice := re.fullmatch(r'(local\.\w+) \? "(\w+)" : "(\w+)"', expression):
        return choice[2] if _value(choice[1]) == "true" else choice[3]
    if chosen := re.fullmatch(r"local\.flow_log_subnets\[(.+)\]", expression):
        subnets = text[text.index("  flow_log_subnets = {\n"):]
        (value,) = re.findall(rf'^ +"?{_value(chosen[1])}"? += (".+")$', subnets[:subnets.index("\n  }\n")], re.M)
        return _value(value)
    if expression == "local.gcp_project_id":
        return PROJECT
    if digest := re.fullmatch(r"local\.fastpath_release_(sha256|sums_sha256)", expression):
        return ("a" if digest[1] == "sha256" else "b") * 64
    local = re.fullmatch(r"local\.(\w+)", expression)
    assert local, expression
    (value,) = re.findall(rf"^  {local[1]} += (.+)$", text, re.M)
    return _value(value)


def _node_of(region: str) -> tuple[dict[str, str], str]:
    """A node of the region as infra/fastpath.tf makes it: its metadata, and its
    startup script, rendered."""
    node = _block(FIRST, "google_compute_instance", "fastpath_node")
    given = node[node.index("  metadata = merge({\n"):node.index("  metadata_startup_script")]
    own, _, rest = given.partition("\n  }, ")
    metadata = dict(re.findall(r"^    ([a-z0-9-]+) += (.+)$", own, re.M))
    settings, of_the_region = _cell(region)
    for name in rest.rstrip().removesuffix(")").split(", local."):
        name = name.removeprefix("local.")
        if name == "fastpath_edge_snapshot":
            start = FIRST.index("  fastpath_edge_snapshot = tomap({\n")
            metadata |= dict(re.findall(r"^    ([a-z0-9-]+) += (.+)$", FIRST[start:FIRST.index("\n  })\n", start)], re.M))
        elif name == "fastpath_zones[each.value.zone].metadata":
            metadata |= of_the_region
        elif found := re.fullmatch(r"(fastpath_\w+)_metadata(, \{.+\})?", name):
            # Given only when it is set. The node's own wait (`cache_wait`) is
            # held to the first region's below.
            if _value(f"local.{found[1]}"):
                metadata["-".join(found[1].split("_"))] = f"local.{found[1]}"
        else:
            raise AssertionError(name)
    if region == "fastpath_region":
        # As they are before the second region has a node (above).
        assert "fastpath-region-range" not in metadata
        metadata["fastpath-region-range"] = "local.flow_log_subnets[local.fastpath_region]"
    # The names of its resources, which the tests above hold to the code's.
    end = "" if region == "fastpath_region" else "-us-east4"
    script = SCRIPT
    call = node[node.index("  metadata_startup_script"):]
    variables = dict(re.findall(r"^    (\w+) += (.+)$", call[:call.index("\n  })")], re.M))
    for name, expression in variables.items():
        if name in ("topics", "subscriptions"):
            assert expression == f'join(",", local.fastpath_zones[each.value.zone].{name})'
            value = {"topics": f"settle-log{end},records{end}", "subscriptions": f"auditor{end},stager{end}"}[name]
        elif name == "release_bucket":
            assert expression == "local.fastpath_zones[each.value.zone].release_bucket"
            value = settings[name]
        elif name == "region":
            assert expression == "local.fastpath_zones[each.value.zone].region"
            value = _value(f"local.{region}")
        elif name == "key_secret":
            assert "local.fastpath" not in expression
            value = "the-key"
        else:
            value = _value(expression)
        script = value.join(re.split(rf"(?<!\$)\$\{{{name}\}}", script))
    assert not re.search(r"(?<!\$)\$\{|(?<!%)%\{", script)
    return {name: _value(value) for name, value in metadata.items()}, script.replace("$${", "${").replace("%%{", "%{")


def _unit_of(metadata: dict[str, str], script: str, at: Path) -> str:
    """The unit that the script writes on a node with the metadata."""
    at.mkdir()
    for name, value in metadata.items():
        (at / name).write_text(value, encoding="utf-8")
    flags = script[script.index('edge_upstream="$(attribute '):script.index("\ninstall -d /opt/fastpath\n") + 1]
    unit = script[script.index("cat > /etc/systemd/system/fastpath.service <<UNIT\n"):]
    unit = unit[:unit.index("\nUNIT\n") + len("\nUNIT\n")].replace(" > /etc/systemd/system/fastpath.service", "", 1)
    stub = (
        'attribute() { if [ -e "$NODE/$1" ]; then cat "$NODE/$1"; fi; }\n'
        "systemd-cat() { cat >&2; }\n"
        'address="10.0.0.1:8080"\nrelease="$(attribute fastpath-release)"\n'
    )
    bash = shutil.which("bash")
    assert bash
    ran = subprocess.run(  # noqa: S603 - bash on the repository's own script
        [bash, "-c", "set -euo pipefail\n" + stub + flags + unit],
        capture_output=True, text=True, check=False, env={"PATH": "/usr/bin:/bin", "NODE": str(at)})
    assert (ran.returncode, ran.stderr) == (0, ""), ran.stderr
    return ran.stdout


def _flags_of(unit: str) -> tuple[dict[str, str], str]:
    """The command's flags with their values, and the unit without its command."""
    (command,) = re.findall(r"^ExecStart=/opt/fastpath/fastpath (.+)$", unit, re.M)
    flags: dict[str, str] = {}
    name = ""
    for word in command.split():
        if word.startswith("-"):
            name, _, value = word[1:].partition("=")
            assert name not in flags, name
            flags[name] = value
        else:
            assert name and not flags[name], word
            flags[name] = word
    return flags, unit.replace(command, "")


def test_what_the_two_regions_nodes_run_differs_in_the_regions_facts_alone(tmp_path: Path) -> None:
    """The startup script is run for a node of each region, from what
    infra/fastpath.tf gives it. Both finish the packs of each other's leases, so
    a setting that one alone had would decide on the other's money."""
    first_metadata, first_script = _node_of("fastpath_region")
    second_metadata, second_script = _node_of("fastpath_second_region")
    first, first_unit = _flags_of(_unit_of(first_metadata, first_script, tmp_path / "first"))
    second, second_unit = _flags_of(_unit_of(second_metadata, second_script, tmp_path / "second"))
    assert first_unit == second_unit
    here, there = "https://trusted-router-vsjf6qu4la-uc.a.run.app", "https://trusted-router-vsjf6qu4la-uk.a.run.app"
    different = {name: (first.get(name), second.get(name)) for name in first | second if first.get(name) != second.get(name)}
    assert different == {
        "region": ("us-central1", "us-east4"),
        "topics": ("settle-log,records", "settle-log-us-east4,records-us-east4"),
        "subscriptions": ("auditor,stager", "auditor-us-east4,stager-us-east4"),
        "region-range": ("10.128.0.0/20", "10.150.0.0/20"),
        "edge-upstream": (here, there),
        "edge-snapshot-url": (f"{here}/internal/fastpath/routing-snapshot", f"{there}/internal/fastpath/routing-snapshot"),
        "edge-snapshot-plane": ("gcp/us-central1", "gcp/us-east4"),
        "edge-policy-url": (f"{here}/internal/fastpath/edge-policy", f"{there}/internal/fastpath/edge-policy"),
        # The two audits of the whole database, which one region runs.
        "fleet-audit": ("", None),
        "compare-records": (None, "false"),
    }
    # And the money's own settings are there to be compared.
    assert {"required-tier", "allowance", "floor", "allowance-tier2", "allowance-tier1", "write-settles", "edge-decide"} <= set(second)
    # The rest of the script: where the release comes from, and nothing else.
    lines = [(one, other) for one, other in zip(first_script.splitlines(), second_script.splitlines(), strict=True) if one != other]
    buckets = "google_storage_bucket.fastpath_releases.name", "google_storage_bucket.fastpath_second_releases.name"
    fetched = [(one, other) for one, other in lines if "gs://" in one]
    assert len(fetched) == 2 and all(one.replace(*buckets) == other for one, other in fetched)
    assert [one.split()[0] for one, other in lines if (one, other) not in fetched] == ["-region", "-topics", "-subscriptions"]
    # And what the script reads for more than the unit, the release and its digests.
    assert {name for name in first_metadata | second_metadata if first_metadata.get(name) != second_metadata.get(name)} == {
        f"fastpath-{name}" for name in different if name not in ("region", "topics", "subscriptions")}
    assert {"fastpath-release", "fastpath-release-sha256", "fastpath-release-sums-sha256"} <= set(second_metadata)


def test_a_second_regions_node_is_made_as_one_of_the_firsts_is() -> None:
    """The size of a node and its own wait are said for each node."""
    node = _block(FIRST, "google_compute_instance", "fastpath_node")
    entries = re.findall(r'^    "tr-fastpath-\d+" += \{ zone = "([a-z0-9-]+)-[a-c]", (.*) \}$', node, re.M)
    made = {region: {said for of, said in entries if of == region} for region in ("us-central1", "us-east4")}
    assert made["us-central1"] and made["us-east4"] <= made["us-central1"]
    # Nothing else of a node is a region's own.
    assert set(re.findall(r"each\.value\.(\w+)", node)) == {"zone", "machine_type", "cache_wait"}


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
