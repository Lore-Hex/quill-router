"""The alerts that watch the edge's comparisons all the time
(infra/fastpath_alerts.tf; docs/design/fast-admission-terminals.md section 8.1,
"The standing comparison"), held to the lines that the Go code writes."""

import json
import re

import pytest

from tests.terraform_eval import Infra
from tests.test_fastpath_alerts import POLICIES, _read, _resource, _tf
from tests.test_logging_sampling import EXCLUSIONS, _filter, journal, matches, matches_either_way

RUNBOOK = _read("docs", "runbooks", "fastpath-alerts.md")
LOG, UNIT = "logName=\"projects/quill-cloud-proxy/logs/fastpath_journal\"", 'labels.unit="fastpath.service"'
KINDS = {"settle": "settles", "heartbeat": "heartbeats"}
LOGGED = "2026/12/24 21:30:00 "


def _joined(block: str, name: str) -> list[str]:
    """The parts of a filter as Cloud Logging gets them."""
    found = re.search(rf'{name}\s*= join\(" AND ", \[\n(.*?)\n\s+\]\)', block, re.S)
    assert found
    parts = [json.loads(line.strip().rstrip(",")) for line in found[1].splitlines()]
    return [part.replace("${local.gcp_project_id}", "quill-cloud-proxy") for part in parts]


# The edge's own test writes each of these lines (fastpath/internal/edge/lines_test.go).
LINES = json.loads(_read("fastpath", "testdata", "edge_lines_v1.json"))
# How many arrived and how many the edge answered by itself, in a minute.
COUNTS = ((0, 0), (7, 7), (12, 0), (0, 3), (1234, 56))


def _minute(
    what: str,
    ends: dict[str, int],
    counts: tuple[int, int] = (7, 7),
    diffs: dict[str, int] | None = None,
) -> str:
    """A node's minute line, by the form that the edge's own test holds it to. The
    Go logger puts the date and the time before it. For heartbeats, diffs defaults
    to empty so only real differences populate it, while reasons still holds
    differs and same when requests arrived."""
    form = LINES[f"{what}_minute"]
    assert form.startswith(f"fastpath edge {what}: ")
    assert form.count("ends=%s") == 1
    arrived, answered = counts
    if answered:
        ends = {"answered": answered, **ends, "unanswered": 1}
    said = form.replace("ends=%s", "ends=" + json.dumps(ends, separators=(",", ":")))
    said = said.replace("arrived=%d answered=%d", f"arrived={arrived} answered={answered}")
    assert "%d" not in said
    if what == "heartbeats":
        assert said.count("diffs=%s") == 1
        said = said.replace("diffs=%s", "diffs=" + json.dumps(diffs or {}, separators=(",", ":")))
    return LOGGED + said.replace("%s", '{"differs":7,"same":7}' if arrived else "{}")


def test_each_heartbeat_difference_pages() -> None:
    # Whatever a line says that it is of, a word that nobody has thought of too.
    forms, kinds = LINES["heartbeat_differs"], ("seq", "answer_body", "owner_answer", "any_other")
    assert len(forms) == 2 and all(form.startswith("fastpath.heartbeat_differs ") for form in forms)
    service = _read("fastpath", "internal", "service", "service.go")
    config = re.search(r"&edge\.HeartbeatConfig\{\n(.*?)\n\t\t\}", service, re.S)
    assert config and "LogDiff: func(line string) { writeError(alertOutput, line) }," in config[1]

    tf = _tf(POLICIES)
    parts = _joined(tf, "fastpath_heartbeat_differs_filter")
    assert parts[:2] == [LOG, UNIT] and len(parts) == 3
    query = " AND ".join(parts)
    for form in forms:
        for what in kinds:
            for edge, python in (("200", "200"), ("409", "200"), ("503", "200"), ("200", "409"), ("503", "0"), ("200", "0")):
                said = form.replace("what=%s", f"what={what}").replace("edge_status=%d", f"edge_status={edge}")
                said = said.replace("python_status=%d", f"python_status={python}")
                for number, word in (("2", "word"), ("0", "-"), ("1735084800123", "0af7651916cd43dd8448eb211c80319c")):
                    line = journal(said.replace("%d", number).replace("%s", word), severity="ERROR")
                    assert matches(query, line), line
                    assert not [name for name in EXCLUSIONS if matches_either_way(_filter(name), line)]
    for other in (journal(said), journal(said, unit="other.service", severity="ERROR"),
                  journal(said.replace("differs", "differs_more", 1), severity="ERROR"),
                  journal("fastpath.settle_differs authorization_id=fastpath.heartbeat_differs what=answer", severity="ERROR")):
        assert not matches(query, other), other

    # A line that a node dropped is in its minute's counts, either under ends.differs
    # or under diffs (including the four owner disagreement classes).
    for ends, counted in (({"passed": 42, "same": 3, "differs": 1}, True), ({"differs": 20}, True), ({"differs": 7, "same": 1}, True),
                          ({"passed": 42, "same": 12}, False), ({"differs": 0, "same": 1}, False), ({}, False)):
        for counts in COUNTS:
            minute = journal(_minute("heartbeats", ends, counts))
            assert matches(query, minute) is counted, (ends, counts)
            assert not [name for name in EXCLUSIONS if matches_either_way(_filter(name), minute)]

    words = json.loads(_read("fastpath", "testdata", "edge_heartbeat_words_v1.json"))
    owner_diff_classes: dict[str, str] = words["owner_diff_classes"]
    assert set(owner_diff_classes) == {"asked.accepted", "asked.stale", "asked.rejected", "asked.invalid"}
    for asked_word, diff_class in owner_diff_classes.items():
        status = asked_word.removeprefix("asked.")
        # Exact minute report shape Go writes for an owner disagreement whose diff line was dropped.
        exact = journal(
            f'{LOGGED}fastpath edge heartbeats: arrived=1 answered=0 ends={{"asked":1}} '
            f'diffs={{"{diff_class}":1}} reasons={{"{status}":1}}'
        )
        assert matches(query, exact), (asked_word, diff_class)
        assert not [name for name in EXCLUSIONS if matches_either_way(_filter(name), exact)]
        # Any count but none, by itself and beside another class, whichever comes first.
        for n in (1, 2, 9, 10, 20, 305):
            for diffs in ({diff_class: n}, {"a": 0, diff_class: n}, {diff_class: n, "z": 0}, {"a": n, diff_class: n}):
                for counts in COUNTS:
                    minute = journal(_minute("heartbeats", {"asked": n}, counts, diffs=diffs))
                    assert matches(query, minute), (diffs, counts)
        for none in ({diff_class: 0}, {diff_class: 0, "z": 0}):
            assert not matches(query, journal(_minute("heartbeats", {"asked": 1}, (1, 0), diffs=none)))

    # A normal asked pass-through (empty diffs) or zero-count diffs never pages.
    for status in ("retry", "decided", "deadline_passed"):
        normal_asked = journal(
            f'{LOGGED}fastpath edge heartbeats: arrived=1 answered=0 ends={{"asked":1}} '
            f'diffs={{}} reasons={{"{status}":1}}'
        )
        assert not matches(query, normal_asked), status
    # Nor does any other end that is no difference, by itself or beside others.
    quiet = {word.partition(".")[0] for word in words["totals"]} - {"arrived", "differs"}
    assert {"answered", "asked", "same", "row_changed", "owner_refused", "owner_retry", "retry"} < quiet
    for end in quiet:
        for ends in ({end: 4}, {end: 1, "same": 2}, {"passed": 42, end: 3}, dict.fromkeys(sorted(quiet), 5)):
            for counts in COUNTS:
                assert not matches(query, journal(_minute("heartbeats", ends, counts))), (ends, counts)
    # Nor does it beside heartbeats that an owner's answer decided, which have that
    # answer's word among the reasons too: a minute says of neither which end it is of.
    for served in words["served"]:
        for asked in sorted(set(words["asked"]) - set(owner_diff_classes)):
            for reasons in ((served, asked), (asked, served)):
                said = {word.partition(".")[2]: 3 for word in reasons}
                for ends in ({"asked": 3, "answered": 3}, {"answered": 3, "asked": 3}, {"answered": 3, "asked": 3, "passed": 12, "same": 1}):
                    mixed = journal(
                        f'{LOGGED}fastpath edge heartbeats: arrived=6 answered=3 ends={json.dumps(ends, separators=(",", ":"))} '
                        f'diffs={{}} reasons={json.dumps(said, separators=(",", ":"))}'
                    )
                    assert not matches(query, mixed), (served, asked)
    assert matches(query, journal(_minute("heartbeats", {"passed": 1}, (1, 0), diffs={"seq": 1})))
    assert not matches(query, journal(_minute("settles", {"differs": 1})))
    assert not matches(query, journal(f'{LOGGED}x fastpath edge heartbeats: arrived=1 ends={{"differs":1}} diffs={{}} reasons={{}}'))
    # The totals of a process keep a difference until it ends.
    for prefix in ("heartbeats total: metric=edge_heartbeats process=a last=1 at_ms=1", "heartbeats: arrived=1 answered=0 ends={}"):
        assert not matches(query, journal(f'{LOGGED}fastpath edge {prefix} totals={{"differs":1}} held_back={{}}'))

    # It reads its own filter, and all but the names and the words are the settle's.
    for kind in ("google_logging_metric", "google_monitoring_alert_policy"):
        block = _resource(tf, kind, "fastpath_heartbeat_differs")
        assert re.findall(r"^\s+filter\s+= (.*)$", block, re.M) == ["local.fastpath_heartbeat_differs_filter"]
    for kind in ("google_logging_metric", "google_monitoring_alert_policy"):
        mine, its = (re.sub(r'^\s+(content|description) .*\n', "", _resource(tf, kind, f"fastpath_{what}_differs"), flags=re.M)
                     for what in ("heartbeat", "settle"))
        assert "settle" not in mine and "heartbeat" not in its and "disabled" not in mine
        assert mine.replace("heartbeat", "settle").replace(" line or counted one", " line") == its


@pytest.mark.parametrize(("kind", "what"), KINDS.items())
def test_a_minute_in_which_one_was_compared_is_counted(kind: str, what: str) -> None:
    tf = _tf(POLICIES)
    block = _resource(tf, "google_logging_metric", "fastpath_compared")
    assert re.search(r"^  for_each\s+= local\.fastpath_compared$", block, re.M)
    assert re.search(r'^  name\s+= "fastpath_\$\{each\.key\}_compared"$', block, re.M)
    assert re.search(rf'^    {kind}\s+= \{{ line = "{what}", on = local\.terminal_c1_route_enabled && local\.fastpath_edge_{kind}_weight == 100 \}}$', tf, re.M)
    assert "disabled" not in block  # it counts at every weight, and only the policy waits for 100
    parts = _joined(block, "filter")
    assert parts[:2] == [LOG, UNIT] and len(parts) == 3
    query = " AND ".join(parts).replace("${each.value.line}", what)
    for ends, counted in (({"passed": 42, "same": 1}, True), ({"differs": 2}, True), ({"same": 120}, True), ({"same": 30, "x": 1}, True),
                          ({"differs": 9}, True), ({"same": 47, "differs": 5}, True),
                          ({"passed": 42}, False), ({}, False), ({"same": 0, "undecided": 1, "failed": 2}, False),
                          # The ends of one that Python alone, or its owner, decided.
                          ({"owner_refused": 2, "owner_retry": 3, "retry": 4, "row_changed": 5, "asked": 6, "gap": 7}, False)):
        for counts in COUNTS:
            assert matches(query, journal(_minute(what, ends, counts))) is counted, (ends, counts)
    other = next(word for word in KINDS.values() if word != what)
    assert not matches(query, journal(_minute(other, {"same": 1})))
    for prefix in (f"{what} total: metric=edge_{what} process=a last=1 at_ms=1", f"{what}: arrived=1 answered=0 ends={{}}"):
        assert not matches(query, journal(f'{LOGGED}fastpath edge {prefix} totals={{"same":1,"differs":1}} held_back={{}}'))
    for before in (LOGGED + "x", "fastpath.heartbeat_differs authorization_id=a ", LOGGED + "a "):  # a caller's own text in a line
        assert not matches(query, journal(f'{before}fastpath edge {what}: arrived=1 ends={{"same":1}}'))
    line = journal(_minute(what, {"same": 1}))
    assert not [name for name in EXCLUSIONS if matches_either_way(_filter(name), line)]


def _minute_exact(
    what: str,
    ends: dict[str, int],
    counts: tuple[int, int] = (7, 7),
    reasons: dict[str, int] | None = None,
) -> str:
    """A node's minute line with exact ends and independent arrived/answered counts."""
    form = LINES[f"{what}_minute"]
    arrived, answered = counts
    said = form.replace("ends=%s", "ends=" + json.dumps(ends, separators=(",", ":")))
    said = said.replace("arrived=%d answered=%d", f"arrived={arrived} answered={answered}")
    if what == "heartbeats":
        said = said.replace("diffs=%s", "diffs={}")
    if what == "settles":
        said = said.replace("wires=%s", 'wires={"async_v1":7}' if arrived else "wires={}")
    said = said.replace("reasons=%s", "reasons=" + json.dumps(reasons or {}, separators=(",", ":")))
    assert "%" not in said
    return LOGGED + said


def _extractor_pattern(value_extractor: str) -> re.Pattern[str]:
    match = re.fullmatch(r'REGEXP_EXTRACT\(jsonPayload\.MESSAGE,\s*"((?:[^"\\]|\\.)*)"\)', value_extractor)
    assert match, value_extractor
    pattern = json.loads(f'"{match.group(1)}"')
    compiled = re.compile(pattern)
    assert compiled.groups == 1, pattern
    return compiled


@pytest.mark.parametrize(("kind", "what"), KINDS.items())
def test_a_minute_in_which_one_was_answered_is_counted(kind: str, what: str) -> None:
    tf = _tf(POLICIES)
    block = _resource(tf, "google_logging_metric", "fastpath_answered")
    assert re.search(r"^  for_each\s+= local\.fastpath_compared$", block, re.M)
    assert re.search(r'^  name\s+= "fastpath_\$\{each\.key\}_answered"$', block, re.M)
    assert "disabled" not in block
    metric = Infra().of("google_logging_metric.fastpath_answered")[kind]
    assert metric.get("name") == f"fastpath_{kind}_answered"
    assert metric.get("project") == "quill-cloud-proxy"
    (descriptor,) = metric.blocks("metric_descriptor")
    assert descriptor.get("metric_kind") == "DELTA"
    assert descriptor.get("value_type") == "DISTRIBUTION"
    assert descriptor.get("unit") == "1"
    (buckets,) = metric.blocks("bucket_options")
    (exp,) = buckets.blocks("exponential_buckets")
    assert exp.get("num_finite_buckets") > 0 and exp.get("growth_factor") > 1 and exp.get("scale") > 0

    parts = _joined(block, "filter")
    assert parts[:2] == [LOG, UNIT] and len(parts) == 3
    query = " AND ".join(parts).replace("${each.value.line}", what)
    extractor = _extractor_pattern(metric.get("value_extractor"))

    for ends, expected in (
        ({"answered": 1}, "1"),
        ({"answered": 9}, "9"),
        ({"answered": 10}, "10"),
        ({"answered": 120}, "120"),
        ({"answered": 20001}, "20001"),
        ({"passed": 42, "answered": 1}, "1"),
        ({"unanswered": 5, "answered": 9, "same": 1}, "9"),
        ({"answered": 10, "unanswered": 3}, "10"),
        ({"same": 4, "answered": 120, "passed": 2}, "120"),
        ({"passed": 42}, None),
        ({}, None),
        ({"answered": 0}, None),
        ({"answered": 0, "same": 1}, None),
        ({"unanswered": 7}, None),
        ({"same": 1, "differs": 2}, None),
        ({"owner_refused": 2, "owner_retry": 3, "retry": 4, "row_changed": 5, "asked": 6, "gap": 7}, None),
    ):
        for counts in ((0, 0), (7, 7), (12, 0), (999, 56), (1234, 88)):
            for reasons in ({}, {"answered": 77}):
                message = _minute_exact(what, ends, counts, reasons=reasons)
                assert matches(query, journal(message)) is (expected is not None), (ends, counts, reasons)
                found = extractor.search(message)
                assert (found.group(1) if found else None) == expected, (ends, counts, message)

    other = next(word for word in KINDS.values() if word != what)
    assert not matches(query, journal(_minute_exact(other, {"answered": 10}, (10, 10))))
    for prefix in (f"{what} total: metric=edge_{what} process=a last=1 at_ms=1", f"{what}: arrived=1 answered=1 ends={{}}"):
        total_msg = f'{LOGGED}fastpath edge {prefix} totals={{"answered":10}} held_back={{}}'
        assert not matches(query, journal(total_msg))
        assert extractor.search(total_msg) is None
    for before in (LOGGED + "x", "fastpath.heartbeat_differs authorization_id=a ", LOGGED + "a "):
        assert not matches(query, journal(f'{before}fastpath edge {what}: arrived=1 answered=1 ends={{"answered":1}}'))
    line = journal(_minute_exact(what, {"answered": 10}, (10, 10)))
    assert not [name for name in EXCLUSIONS if matches_either_way(_filter(name), line)]


def test_twelve_hours_with_nothing_compared_page_while_the_route_carries_everything() -> None:
    policy = _resource(_tf(POLICIES), "google_monitoring_alert_policy", "fastpath_compared_absent")
    assert re.search(r"^  for_each\s+= local\.fastpath_compared$", policy, re.M)
    assert re.search(r"^  enabled\s+= each\.value\.on$", policy, re.M)
    condition = re.search(r"^    condition_absent \{\n(.*?)^    \}$", policy, re.M | re.S)
    assert condition and policy.count("conditions {") == 1
    assert re.sub(r"\s+", " ", re.sub(r"^\s+#.*\n", "", condition[1], flags=re.M)).strip() == (
        'filter = join(" AND ", [ "resource.type = \\"gce_instance\\"",'
        ' "metric.type = \\"logging.googleapis.com/user/${google_logging_metric.fastpath_compared[each.key].name}\\"",'
        ' "resource.labels.zone = monitoring.regex.full_match(\\"(${join("|", local.fastpath_edge_regions)})-[a-z]\\")", ])'
        ' duration = "42600s" aggregations { alignment_period = "600s" per_series_aligner = "ALIGN_SUM"'
        ' cross_series_reducer = "REDUCE_SUM" } trigger { count = 1 }'
    )
    assert "notification_channels = local.fastpath_alert_channels" in policy
    assert 'display_name = "TR Fast path: no ${each.key} compared"' in policy
    # The time that the policy, its mail and the documents give is the condition's: a point stays its ten minutes more.
    (seconds,) = re.findall(r'^      duration\s+= "(\d+)s"$', policy, re.M)
    assert int(seconds) + 600 == 12 * 3600
    # No data is the fault, so a time without data does not close the incident.
    assert re.findall(r'^    auto_close = "(\d+)s"$', policy, re.M) == ["604800"]
    (named,) = re.findall(r'^    display_name = "(No point .*)"$', policy, re.M)
    (mailed,) = re.findall(r'^    content\s+= "(.*)"$', policy, re.M)
    comment = _read("infra", "fastpath_alerts.tf").split("\n# That the two comparisons go on.")[1].split("\nlocals {")[0].replace("\n#", "")
    design = _read("docs", "design", "fast-admission-terminals.md")
    for text in (named, mailed, comment):
        assert set(re.findall(r"about (\w+) hours", text)) == {"twelve"}, text
    for text in (RUNBOOK.split("\n## Nothing compared\n")[1].split("\n## ")[0], RUNBOOK.split("\n## ")[0],
                 design.split("\n#### The standing comparison\n")[1].split("\n#### ")[0]):
        assert "about twelve hours" in " ".join(text.split()) and "about two hours" not in " ".join(text.split())


def test_answered_without_comparison_pages_per_region_while_the_route_carries_everything() -> None:
    tf = _tf(POLICIES)
    raw = _resource(tf, "google_monitoring_alert_policy", "fastpath_answered_uncompared")
    assert re.search(r"^  for_each\s+= local\.fastpath_compared$", raw, re.M)
    assert re.search(r"^  enabled\s+= each\.value\.on$", raw, re.M)
    assert raw.count("conditions {") == 1
    assert "lifecycle" not in raw  # an ignored change would leave it off at a weight of 100
    assert "notification_channels = local.fastpath_alert_channels" in raw
    assert 'display_name = "TR Fast path: ${each.key}s answered and none compared"' in raw
    assert "google_logging_metric.fastpath_answered[each.key].name" in raw
    assert "google_logging_metric.fastpath_compared[each.key].name" in raw
    for literal in (
        "fastpath_settle_answered",
        "fastpath_heartbeat_answered",
        "fastpath_settle_compared",
        "fastpath_heartbeat_compared",
    ):
        assert literal not in raw

    # A stream's heartbeats are compared all or none, so their number is ten times the settles'.
    expected_queries = {
        kind: (
            f'sum by (region) (label_replace(increase(logging_googleapis_com:user_fastpath_{kind}_answered_sum'
            f'{{monitored_resource="gce_instance"}}[12h]), "region", "$1", "zone", "(.*)-[a-z]")) > {least} '
            "unless on (region) "
            f'sum by (region) (label_replace(increase(logging_googleapis_com:user_fastpath_{kind}_compared'
            '{monitored_resource="gce_instance"}[12h]), "region", "$1", "zone", "(.*)-[a-z]")) > 0'
        )
        for kind, least in (("settle", 2000), ("heartbeat", 20000))
    }
    everything = {"terminal_c1_route_enabled": True, "fastpath_edge_settle_weight": 100, "fastpath_edge_heartbeat_weight": 100}
    for regions in (["us-central1"], ["us-central1", "us-east4"]):
        infra = Infra(local={**everything, "fastpath_edge_regions": regions})
        policies = infra.of("google_monitoring_alert_policy.fastpath_answered_uncompared")
        absent_policies = infra.of("google_monitoring_alert_policy.fastpath_compared_absent")
        assert set(policies) == {"heartbeat", "settle"}
        for kind, expected_query in expected_queries.items():
            policy = policies[kind]
            assert policy.get("project") == "quill-cloud-proxy"
            assert policy.get("display_name") == f"TR Fast path: {kind}s answered and none compared"
            assert policy.get("combiner") == "OR"
            assert policy.get("severity") == "ERROR"
            assert policy.get("enabled") is True
            assert policy.get("notification_channels") == absent_policies[kind].get("notification_channels")
            (strategy,) = policy.blocks("alert_strategy")
            assert strategy.get("auto_close") == "21600s"
            (doc,) = policy.blocks("documentation")
            assert doc.get("mime_type") == "text/markdown"
            assert "docs/runbooks/fastpath-alerts.md" in doc.get("content")
            (cond,) = policy.blocks("conditions")
            for other in ("condition_absent", "condition_threshold", "condition_matched_log"):
                assert cond.blocks(other) == []
            (pql,) = cond.blocks("condition_prometheus_query_language")
            assert pql.get("duration") == "0s"
            assert pql.get("evaluation_interval") == "300s"
            assert " ".join(pql.get("query").split()) == expected_query
            # The mail and the condition's name say what the query asks.
            least = {"settle": "2000", "heartbeat": "20000"}[kind]
            assert f"more than {least} {kind}s" in doc.get("content")
            assert "twelve hours" in doc.get("content") and "twelve hours" in cond.get("display_name")

    for overrides, expected_enabled in (
        ({"terminal_c1_route_enabled": False}, {"settle": False, "heartbeat": False}),
        ({"fastpath_edge_settle_weight": 50}, {"settle": False, "heartbeat": True}),
        ({"fastpath_edge_heartbeat_weight": 50}, {"settle": True, "heartbeat": False}),
    ):
        alt = Infra(local={**everything, **overrides}).of("google_monitoring_alert_policy.fastpath_answered_uncompared")
        assert {kind: alt[kind].get("enabled") for kind in ("settle", "heartbeat")} == expected_enabled


def _paragraph(text: str, of: str) -> str:
    """The one paragraph, or entry of a list, that has these words, on one line."""
    (found,) = [part for part in (" ".join(part.split()) for part in re.split(r"\n\n|\n(?=[-*0-9.]+ )", text)) if of in part]
    return found


def test_the_documents_give_the_new_policies_numbers_and_what_a_step_of_the_weight_changes() -> None:
    design = _read("docs", "design", "fast-admission-regions.md")
    section = RUNBOOK.split("\n## Nothing compared\n")[1].split("\n## ")[0]
    for text in (_paragraph(design, "heartbeats answered and none compared`"),
                 _paragraph(RUNBOOK.split("\n## ")[0], "heartbeats answered and none compared**"),
                 _paragraph(section, "or **heartbeats answered and none compared**")):
        said = text[text.index("answered and none compared"):]
        assert re.search(r"last twelve hours\b.*\b2,000 settles\b.*\b20,000 heartbeats\b", said), text
    # The weight 100 is the policies' switch: past it, and back, the URL map and both of the settle's.
    deploy = _read("docs", "runbooks", "fastpath-deploy.md")
    for words, numbers in (("A step to 100, or away from it,", r"A step to 100, or away from it, changes two more "),
                           ("from 100 it is", r"from 100 it is `3 to change`, the other two ")):
        text = _paragraph(deploy, words)
        assert re.search(numbers, text), text
        assert "**TR Fast path: no settle compared**" in text and "**TR Fast path: settles answered and none compared**" in text


def test_the_runbook_has_each_policy_and_the_lines_to_read() -> None:
    listed = " ".join(RUNBOOK.split("\n## ")[0].split())
    for name in (
        "heartbeat_differs",
        "no settle compared",
        "no heartbeat compared",
        "settles answered and none compared",
        "heartbeats answered and none compared",
    ):
        assert f"**TR Fast path: {name}**" in listed, name
    for heading in ("Edge heartbeat differences (`heartbeat_differs`)", "Nothing compared"):
        assert RUNBOOK.count(f"\n## {heading}\n") == 1
    section = RUNBOOK.split("\n## Nothing compared\n")[1].split("\n## ")[0]
    nothing_compared = " ".join(section.split())
    assert "**settles answered and none compared**" in nothing_compared
    assert "**heartbeats answered and none compared**" in nothing_compared
    assert '(resource.labels.zone:"us-central1-" OR resource.labels.zone:"us-east4-")' in nothing_compared
    now, last = re.findall(r"^gcloud logging read '([^']*)' \\\n  (--project.*) \\$", section, re.M)
    query = now[0]
    # Only those of the region whose nodes the route goes to, as the policy has it.
    for what in KINDS.values():
        for its in (query.replace("edge settles:", f"edge {what}:"), last[0].replace("edge settles:", f"edge {what}:")):
            for zone, read in (*((f"us-central1-{one}", True) for one in "abcf"), *((f"us-east4-{one}", False) for one in "abc")):
                line = journal(_minute(what, {"same": 1}))
                line["resource"]["labels"]["zone"] = zone
                assert matches(its, line) is read, (what, zone)
    # Each node writes one line a minute, so ten minutes of all of them, whole.
    assert now[1] == "--project=quill-cloud-proxy --freshness=10m"
    # The mail comes twelve hours after the last compared minute: its line is
    # looked for well past that, and only the newest is given.
    assert last[1] == "--project=quill-cloud-proxy --freshness=3d --limit=1"
    for kind, what in KINDS.items():
        metric = " AND ".join(_joined(_resource(_tf(POLICIES), "google_logging_metric", "fastpath_compared"), "filter"))
        asked = last[0].replace("edge settles:", f"edge {what}:").replace(' AND resource.labels.zone:"us-central1-"', "", 1)
        assert asked == metric.replace("${each.value.line}", what), kind
    for what in KINDS.values():
        its = query.replace("edge settles:", f"edge {what}:")
        for ends in ({}, {"passed": 7}, {"same": 1}):
            for counts in COUNTS:
                assert matches(its, journal(_minute(what, ends, counts))), (ends, counts)
        assert not matches(its, journal(f"{LOGGED}fastpath edge {what} total: process=a last=0 at_ms=1 totals={{}} held_back={{}}"))

    # The heartbeat differences' entry sends here for its lines and their counts.
    (section,) = [part for part in RUNBOOK.split("\n## ") if "fastpath edge heartbeats( total)?: " in part]
    (command,) = [part for part in section.split("```") if "fastpath edge heartbeats( total)?: " in part and part.startswith("bash\n")]
    (query,) = re.findall(r"gcloud logging read '([^']*)'", command)
    assert "--limit" not in command
    for line in (journal("fastpath.heartbeat_differs authorization_id=gwa-1 seq=2 what=seq", severity="ERROR"),
                 journal(_minute("heartbeats", {"differs": 1})),
                 journal(f"{LOGGED}fastpath edge heartbeats total: metric=edge_heartbeats process=a last=1 at_ms=1 totals={{}} held_back={{}}")):
        assert matches(query, line), line
