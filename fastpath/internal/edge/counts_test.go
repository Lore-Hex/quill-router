package edge

import (
	"context"
	"maps"
	"net/http"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/codes"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// parsedLines are the count lines of logs, parsed, each a line or the test
// fails.
func parsedLines(t *testing.T, logs *logLines) []CountsLine {
	t.Helper()
	logs.mu.Lock()
	defer logs.mu.Unlock()
	var out []CountsLine
	for _, l := range logs.lines {
		// As the service's logger writes it, its date and time first.
		line, ok, err := ParseCountsLine("2026/10/24 12:00:00 " + l)
		if err != nil {
			t.Fatalf("%q: %v", l, err)
		}
		if ok {
			out = append(out, line)
		}
	}
	return out
}

func asInt64(m map[string]int) map[string]int64 {
	out := map[string]int64{}
	for k, v := range m {
		out[k] = int64(v)
	}
	return out
}

// TestTheDecideLineReadsBackAsItsCounts: one period's decide line, read by
// ParseCountsLine, is the period's counts, each named as DecideCounts names
// it.
func TestTheDecideLineReadsBackAsItsCounts(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		h.send(t, c)
		h.rows.insert, h.rows.code = func(context.Context) store.InsertOutcome { return store.Unknown }, codes.FailedPrecondition
		h.send(t, c)
		h.rows.insert = func(context.Context) store.InsertOutcome { return store.Failed }
		h.send(t, c)
		h.edge.decider.slowAtEdge = 0
		h.rows.insert = func(context.Context) store.InsertOutcome {
			time.Sleep(time.Nanosecond)
			return store.Failed
		}
		h.send(t, c)
		h.edge.decider.flush()
		lines := parsedLines(t, h.logs)
		if len(lines) != 1 || lines[0].Of != CountsDecide || lines[0].Digest != "" {
			t.Fatalf("the lines: %+v", lines)
		}
		got, want := lines[0], h.edge.DecideCounts()
		totals := h.edge.decider.total
		if !maps.Equal(got.Counts, map[string]int64{"answered": want.Answered, "read_back": want.ReadBack,
			"unavailable": want.Unavailable, "refunded": want.Refunded, "refund_failed": want.RefundFailed,
			"ticket_call_ms_sum": totals.ticketCall.sum, "ticket_call_ms_max": totals.ticketCall.max,
			"ticket_wait_ms_sum": totals.ticketWait.sum, "ticket_wait_ms_max": totals.ticketWait.max,
			"insert_call_ms_sum": totals.insertCall.sum, "insert_call_ms_max": totals.insertCall.max,
			"enabled_unknown": want.EnabledUnknown, "mix_dropped": want.MixDropped,
			"cache_wait_ms_sum": totals.cacheWaitTime.sum, "cache_wait_ms_max": totals.cacheWaitTime.max}) ||
			!maps.Equal(got.ByName["unavailable_by_code"], want.UnavailableByCode) ||
			!maps.Equal(got.ByName["passed"], want.Passed) || !maps.Equal(got.ByName["slow"], want.Slow) ||
			!maps.Equal(got.ByName["windows"], want.Windows) ||
			!maps.Equal(got.ByName["decided_via"], want.DecidedVia) || !maps.Equal(got.ByName["tickets"], want.Tickets) ||
			!maps.Equal(got.ByName["float_at"], want.FloatAt) ||
			!maps.Equal(got.ByName["passed_enabled"], want.PassedEnabled) ||
			!maps.Equal(got.ByName["passed_unknown"], want.PassedUnknown) ||
			!maps.Equal(got.ByName["cache_miss"], want.CacheMiss) || !maps.Equal(got.ByName["cache_wait"], want.CacheWait) ||
			!maps.Equal(got.ByName["caps"], want.Caps) ||
			!maps.Equal(got.ByName["provider_choice_dropped"], want.ProviderChoiceDropped) || len(got.ByName) != 13 {
			t.Fatalf("read back %+v, counted %+v", got, want)
		}
		// The two insert passes are of the case's workspace, which the switch
		// copy enables: known from the pipeline, so neither unknown.
		if !maps.Equal(want.PassedEnabled, map[string]int64{PassInsertFailed: 2}) || want.EnabledUnknown != 0 ||
			want.MixDropped != 0 {
			t.Fatalf("the pass mix: %+v", want)
		}
		// Each answer, the 200 and the 503, by its decide row's source: the
		// workspace's own row.
		if want.Answered != 1 || want.Unavailable != 1 || want.Refunded != 2 || want.Slow["at_edge"] != 1 ||
			!maps.Equal(want.DecidedVia, map[string]int64{store.DecideViaOwn: 2}) {
			t.Fatalf("not the period's requests: %+v", want)
		}
	})
}

// TestTheDecideShadowLinesReadBackAsTheirCounts: the shadow's lines of four
// periods (each request's send ends one, and the last is empty), read by
// ParseCountsLine and summed, are the counts since the start: the classes,
// fields, rows, decide gates and cohort classes of the snapshot and
// policy's lines, and the requests not followed, the evictions and the
// cache's unrefreshed, dropped and failed reads of the others. The cache
// keeps running totals; the lines log what each period added.
func TestTheDecideShadowLinesReadBackAsTheirCounts(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newFullEdge(t, f, c, nil, nil)
		h.rows.by[c.IDs.AuthorizationID] = storedRows(t, c)
		h.answer(answerWith(http.StatusOK, []byte(c.Expect.Response)))
		h.cache.grow(1, 2, 5)
		h.send(t, c)
		h.answer(answerWith(http.StatusOK, []byte(strings.Replace(c.Expect.Response, `"stage_d"`, `"stage_x"`, 1))))
		h.send(t, c)
		h.answer(answerWith(http.StatusForbidden, []byte(`{"error":{"code":403,"message":"no","type":"forbidden"}}`)))
		h.cache.grow(0, 1, 2)
		h.send(t, c)
		h.edge.WaitDecideShadow()
		lines := parsedLines(t, h.logs)
		sums := map[string]map[string]int64{}
		counts := map[string]int64{}
		digests := 0
		// distinct_keys is no period's count: a node's largest figure is its
		// count, never a sum.
		var distinct int64
		for _, l := range lines {
			if n, ok := l.Counts["distinct_keys"]; ok {
				distinct = max(distinct, n)
				delete(l.Counts, "distinct_keys")
				// When the set began, beside it on each line.
				if since := l.Counts["distinct_keys_since"]; since != h.edge.DecideShadowCounts().DistinctKeysSince.Unix() {
					t.Fatalf("distinct_keys_since %d, the set's %v", since, h.edge.DecideShadowCounts().DistinctKeysSince)
				}
				delete(l.Counts, "distinct_keys_since")
			}
			if l.Of != CountsDecideShadow {
				t.Fatalf("a line of %q", l.Of)
			}
			if l.Digest != "" {
				digests++
				if l.Digest != "snapshot=golden-snapshot policy=golden-policy" {
					t.Fatalf("the digest %q", l.Digest)
				}
			}
			for k, v := range l.Counts {
				counts[k] += v
			}
			for name, m := range l.ByName {
				if sums[name] == nil {
					sums[name] = map[string]int64{}
				}
				for k, v := range m {
					sums[name][k] += v
				}
			}
		}
		want := h.edge.DecideShadowCounts()
		if digests != 3 || len(lines) != 7 {
			t.Fatalf("the lines: %+v", lines)
		}
		would := int64(0)
		for class, n := range want.Classes {
			if strings.HasPrefix(class, ClassWouldAdmit+".") {
				would += int64(n)
			}
		}
		if !maps.Equal(sums["classes"], asInt64(want.Classes)) || !maps.Equal(sums["fields"], asInt64(want.Fields)) ||
			!maps.Equal(sums["rows"], asInt64(want.Rows)) || !maps.Equal(sums["decide"], asInt64(want.Decide)) ||
			!maps.Equal(sums["cohort"], asInt64(want.Cohort)) ||
			counts["read_back"] != int64(want.ReadBack) || counts["dropped"] != want.Dropped ||
			counts["evictions"] != want.Evictions || counts["agree_full"] != int64(want.Classes[ClassAgreeFull]) ||
			counts["differ"] != int64(want.Classes[ClassDifferAny]) || counts["would_admit_python_refused"] != would {
			t.Fatalf("read back %v %v, counted %+v", counts, sums, want)
		}
		if want.Classes[ClassAgreeFull] != 1 || want.Classes[ClassDifferAny] != 1 || would != 1 || want.Evictions == 0 {
			t.Fatalf("not the period's requests: %+v", want)
		}
		// The agree_full and the differ are one key's: one distinct key.
		if distinct != int64(want.DistinctKeys) || want.DistinctKeys != 1 {
			t.Fatalf("distinct_keys read back %d, counted %d; want 1", distinct, want.DistinctKeys)
		}
		// The cache's counts, each the sum of the periods'.
		cache := h.cache.Counters()
		if counts["cache_unrefreshed"] != cache.Unrefreshed || counts["cache_dropped"] != cache.Dropped ||
			counts["cache_read_failures"] != cache.ReadFailures || cache.ReadFailures != 7 ||
			counts["cache_read_timeouts"] != cache.ReadTimeouts || cache.ReadTimeouts != 3 {
			t.Fatalf("the cache's counts read back %v, the cache's %+v", counts, cache)
		}
		// Every request Go would decide is in the cohort, by class.
		if !maps.Equal(want.Cohort, map[string]int{ClassAgreeFull: 1, ClassDifferAny: 1,
			ClassWouldAdmit + ".403.forbidden": 1}) {
			t.Fatalf("the cohort: %v", want.Cohort)
		}
	})
}

// TestParseCountsLine: a message that is no count line is not one, the
// edge's other lines among them; a count line that does not read is an
// error, never skipped.
func TestParseCountsLine(t *testing.T) {
	for _, m := range []string{
		"2026/10/24 12:00:00 fastpath edge snapshot: poll status=304 outcome=unchanged",
		"2026/10/24 12:00:00 fastpath edge decide shadow differs: class=differ fields=differ.timing rows=none snapshot=s policy=p",
		"2026/10/24 12:00:00 fastpath edge decide shadow CRITICAL: class=would_admit_python_refused.403.forbidden s",
		"2026/10/24 12:00:00 fastpath edge decide ALERT edge_decide_unavailable: the edge answered 1",
		"2026/10/24 12:00:00 fastpath edge decide copy: read failed; the copy held ages out after 30s",
	} {
		if _, ok, err := ParseCountsLine(m); ok || err != nil {
			t.Errorf("%q: a count line (%v)", m, err)
		}
	}
	for _, m := range []string{
		"fastpath edge decide: answered=x",
		"fastpath edge decide: answered",
		`fastpath edge decide: passed={"a b":1}`,
		`fastpath edge decide shadow: snapshot=s policy=p classes={"agree_full":1`,
	} {
		if _, ok, err := ParseCountsLine(m); !ok || err == nil {
			t.Errorf("%q: read (%v, %v)", m, ok, err)
		}
	}
	line, ok, err := ParseCountsLine(`2026/10/24 12:00:00 fastpath edge decide shadow: snapshot=s policy=p agree_full=2 ` +
		`fields={"row.idempotency_fingerprint":1}`)
	if !ok || err != nil || line.Digest != "snapshot=s policy=p" || line.Counts["agree_full"] != 2 ||
		line.ByName["fields"]["row.idempotency_fingerprint"] != 1 {
		t.Fatalf("%+v %v %v", line, ok, err)
	}
	sline, ok, err := ParseCountsLine(`2026/10/24 12:00:00 fastpath edge settles: arrived=5 answered=1 ` +
		`wires={"async_v1":5,"older":2} ends={"answered":1,"differs":1,"passed":1,"same":2} reasons={"not_marked":1}`)
	if !ok || err != nil || sline.Of != CountsSettles || sline.Digest != "" ||
		sline.Counts["arrived"] != 5 || sline.Counts["answered"] != 1 ||
		!maps.Equal(sline.ByName["wires"], map[string]int64{"async_v1": 5, "older": 2}) ||
		!maps.Equal(sline.ByName["ends"], map[string]int64{"answered": 1, "differs": 1, "passed": 1, "same": 2}) ||
		!maps.Equal(sline.ByName["reasons"], map[string]int64{"not_marked": 1}) {
		t.Fatalf("settles line: %+v %v %v", sline, ok, err)
	}
	hline, ok, err := ParseCountsLine(`2026/10/24 12:00:00 fastpath edge heartbeats: arrived=6 ` +
		`ends={"differs":1,"owner_refused":1,"passed":2,"same":2} diffs={"running_micro":1} ` +
		`reasons={"no_rules":1,"not_marked":1}`)
	if !ok || err != nil || hline.Of != CountsHeartbeats || hline.Digest != "" ||
		hline.Counts["arrived"] != 6 ||
		!maps.Equal(hline.ByName["ends"], map[string]int64{"differs": 1, "owner_refused": 1, "passed": 2, "same": 2}) ||
		!maps.Equal(hline.ByName["diffs"], map[string]int64{"running_micro": 1}) ||
		!maps.Equal(hline.ByName["reasons"], map[string]int64{"no_rules": 1, "not_marked": 1}) {
		t.Fatalf("heartbeats line: %+v %v %v", hline, ok, err)
	}
	hlineAns, ok, err := ParseCountsLine(`2026/10/24 12:00:00 fastpath edge heartbeats: arrived=5 answered=2 ` +
		`ends={"answered":2,"asked":1,"same":2} diffs={} ` +
		`reasons={"accepted":1,"owner_stale_seq":1,"retry":1}`)
	if !ok || err != nil || hlineAns.Of != CountsHeartbeats || hlineAns.Digest != "" ||
		hlineAns.Counts["arrived"] != 5 || hlineAns.Counts["answered"] != 2 ||
		!maps.Equal(hlineAns.ByName["ends"], map[string]int64{"answered": 2, "asked": 1, "same": 2}) ||
		!maps.Equal(hlineAns.ByName["reasons"], map[string]int64{"accepted": 1, "owner_stale_seq": 1, "retry": 1}) {
		t.Fatalf("answered heartbeats line: %+v %v %v", hlineAns, ok, err)
	}
}
