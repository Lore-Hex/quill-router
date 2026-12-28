package auditortest

import (
	"fmt"
	"math"
	"slices"
	"strings"
	"testing"
	"time"
)

func formatTallyLine(t Tally) string {
	classes := "none"
	if len(t.FailureClasses) > 0 {
		keys := make([]string, 0, len(t.FailureClasses))
		for k := range t.FailureClasses {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		parts := make([]string, len(keys))
		for i, k := range keys {
			parts[i] = fmt.Sprintf("%s:%d", k, t.FailureClasses[k])
		}
		classes = ""
		for i, p := range parts {
			if i > 0 {
				classes += ","
			}
			classes += p
		}
	}
	return fmt.Sprintf(
		"fastpath auditor: window_end=%s period_s=%d rounds=%d attempts=%d successes=%d failures=%d skipped=%d "+
			"failure_classes=%s stats_callbacks=%d stats_missing_callbacks=%d stats_nil=%d underestimates=%d "+
			"late_attempts=%d late_total=%d in_flight=%d accepted_entries=%d committed_leases=%d refusals=%d "+
			"malformed=%d pending_count=%d pending_bytes=%d oldest_delivery_age_ms=%d max_batch=%d max_batch_ms=%d "+
			"max_round_ms=%d est_bytes_sum=%d est_bytes_max=%d est_mut_sum=%d est_mut_max=%d actual_mut_sum=%d "+
			"actual_mut_max=%d shape_manifest_100=%d shape_charged_accounting=%d shape_return_heavy=%d",
		t.WindowEnd.UTC().Format(time.RFC3339), t.PeriodSeconds, t.Rounds, t.Attempts, t.Successes, t.Failures,
		t.Skipped, classes, t.StatsCallbacks, t.StatsMissingCallbacks, t.StatsNil, t.Underestimates,
		t.LateAttempts, t.LateTotal, t.InFlight, t.AcceptedEntries, t.CommittedLeases, t.Refusals,
		t.Malformed, t.PendingCount, t.PendingBytes, t.OldestDeliveryAgeMs, t.MaxBatch, t.MaxBatchMs,
		t.MaxRoundMs, t.EstBytesSum, t.EstBytesMax, t.EstMutSum, t.EstMutMax, t.ActualMutSum, t.ActualMutMax,
		t.ShapeManifest100, t.ShapeChargedAccounting, t.ShapeReturnHeavy,
	)
}

func makeWindowInput(buckets int, charged, ret, manifest int64, activeSucc int64) CanaryGateInput {
	procStart := time.Date(2026, 12, 16, 0, 58, 30, 0, time.UTC)
	l0End := MinuteEnd(procStart)
	startUTC := time.Date(2026, 12, 16, 1, 0, 0, 0, time.UTC)
	endUTC := startUTC.Add(time.Duration(buckets) * 10 * time.Minute)
	cutoffUTC := endUTC.Add(time.Minute)
	cutoffEmit := cutoffUTC.Add(20 * time.Second)
	freezeUTC := cutoffUTC.Add(25 * time.Second)
	decisionUTC := cutoffUTC.Add(time.Minute)
	collectUTC := decisionUTC.Add(time.Minute + 5*time.Second)
	activeMin := startUTC.Add(2 * time.Minute)

	var lines []string
	for end := l0End; !end.After(decisionUTC); end = end.Add(time.Minute) {
		tl := Tally{WindowEnd: end, PeriodSeconds: 60, Rounds: 60}
		if end.Equal(l0End) {
			tl.PeriodSeconds = 30
		}
		if end.Equal(activeMin) && activeSucc > 0 {
			tl.Attempts = activeSucc
			tl.Successes = activeSucc
			tl.StatsCallbacks = activeSucc
			tl.AcceptedEntries = activeSucc
			tl.CommittedLeases = activeSucc
			tl.EstBytesSum = 20_000 * activeSucc
			tl.EstBytesMax = 20_000
			tl.EstMutSum = 5000 * activeSucc
			tl.EstMutMax = 5000
			tl.ActualMutSum = 200 * activeSucc
			tl.ActualMutMax = 200
			tl.ShapeManifest100 = manifest
			tl.ShapeChargedAccounting = charged
			tl.ShapeReturnHeavy = ret
		}
		lines = append(lines, formatTallyLine(tl))
	}
	var rows []BucketRow
	if activeSucc > 0 {
		rows = append(rows, ValidBucketRow(startUTC.Add(10*time.Minute), activeSucc, 100))
	}
	return CanaryGateInput{
		ProcStart:   procStart,
		StartUTC:    startUTC,
		EndUTC:      endUTC,
		CutoffEmit:  cutoffEmit,
		FreezeUTC:   freezeUTC,
		DecisionUTC: decisionUTC,
		CollectUTC:  collectUTC,
		Lines:       lines,
		BucketRows:  rows,
	}
}

func TestEvalCanaryGateCutoffEmitAndSQLEvidence(t *testing.T) {
	base := makeWindowInput(1, 1, 1, 0, 1)
	if res := EvalCanaryGate(base); !res.Cleared {
		t.Fatalf("baseline did not clear: %+v", res)
	}

	// Absent cutoff_emit_timestamp must hold.
	noEmit := base
	noEmit.CutoffEmit = time.Time{}
	if res := EvalCanaryGate(noEmit); res.Cleared || !res.HasReason("missing cutoff_emit_timestamp") {
		t.Fatalf("absent CutoffEmit: %+v, want missing cutoff_emit_timestamp", res)
	}

	// Duplicated SQL bucket row on active bucket must hold.
	dupActive := base
	dupActive.BucketRows = append(slices.Clone(base.BucketRows), base.BucketRows[0])
	if res := EvalCanaryGate(dupActive); res.Cleared || !res.HasReason("duplicate bucket row") {
		t.Fatalf("duplicate active row: %+v, want duplicate bucket row", res)
	}

	// Duplicated SQL bucket row on quiet bucket must hold.
	twoBucket := makeWindowInput(2, 1, 1, 0, 1)
	quietEnd := twoBucket.StartUTC.Add(20 * time.Minute)
	twoBucket.BucketRows = append(twoBucket.BucketRows, ValidBucketRow(quietEnd, 0, 0), ValidBucketRow(quietEnd, 0, 0))
	if res := EvalCanaryGate(twoBucket); res.Cleared || !res.HasReason("duplicate bucket row") {
		t.Fatalf("duplicate quiet row: %+v, want duplicate bucket row", res)
	}

	// Quiet bucket with a transaction the node does not report must hold.
	quietNonZero := makeWindowInput(2, 1, 1, 0, 1)
	quietNonZero.BucketRows = append(quietNonZero.BucketRows, ValidBucketRow(quietEnd, 1, 10))
	if res := EvalCanaryGate(quietNonZero); res.Cleared || !res.HasReason("bucket count mismatch") {
		t.Fatalf("quiet nonzero row: %+v, want bucket count mismatch", res)
	}

	// Missing SQL bucket row on active bucket must hold.
	missingRow := base
	missingRow.BucketRows = nil
	if res := EvalCanaryGate(missingRow); res.Cleared || !res.HasReason("missing bucket row") {
		t.Fatalf("missing active row: %+v, want missing bucket row", res)
	}

	// Wrong transaction_tag must hold.
	wrongTag := base
	rowWT := ValidBucketRow(base.StartUTC.Add(10*time.Minute), 1, 100)
	oldTag := "fastpath-commit"
	rowWT.TransactionTag = &oldTag
	wrongTag.BucketRows = []BucketRow{rowWT}
	if res := EvalCanaryGate(wrongTag); res.Cleared || !res.HasReason("unexpected bucket transaction_tag") {
		t.Fatalf("wrong tag: %+v", res)
	}

	// NULL in each selected SQL column must hold.
	nullCases := []struct {
		col   string
		clear func(*BucketRow)
	}{
		{"interval_end", func(r *BucketRow) { r.IntervalEnd = nil }},
		{"fprint", func(r *BucketRow) { r.Fprint = nil }},
		{"transaction_tag", func(r *BucketRow) { r.TransactionTag = nil }},
		{"attempt_count", func(r *BucketRow) { r.AttemptCount = nil }},
		{"commit_attempt_count", func(r *BucketRow) { r.CommitAttemptCount = nil }},
		{"commit_abort_count", func(r *BucketRow) { r.CommitAbortCount = nil }},
		{"commit_retry_count", func(r *BucketRow) { r.CommitRetryCount = nil }},
		{"commit_failed_precondition_count", func(r *BucketRow) { r.CommitFailedPrecond = nil }},
		{"avg_bytes", func(r *BucketRow) { r.AvgBytes = nil }},
		{"avg_participants", func(r *BucketRow) { r.AvgParticipants = nil }},
		{"avg_commit_latency_seconds", func(r *BucketRow) { r.AvgCommitLatencySeconds = nil }},
	}
	for _, tc := range nullCases {
		t.Run("null/"+tc.col, func(t *testing.T) {
			in := base
			row := ValidBucketRow(base.StartUTC.Add(10*time.Minute), 1, 100)
			tc.clear(&row)
			in.BucketRows = []BucketRow{row}
			if res := EvalCanaryGate(in); res.Cleared || !res.HasReason("null bucket column: "+tc.col) {
				t.Fatalf("null %s: %+v", tc.col, res)
			}
		})
	}

	// Non-finite avg_bytes must hold; unrounded boundary just above estimate must hold while exact passes.
	for _, bad := range []float64{math.NaN(), math.Inf(1), -1} {
		in := base
		in.BucketRows = []BucketRow{ValidBucketRow(base.StartUTC.Add(10*time.Minute), 1, bad)}
		if res := EvalCanaryGate(in); res.Cleared || !res.HasReason("invalid avg_bytes") {
			t.Fatalf("bad avg_bytes %v: %+v", bad, res)
		}
	}
	exact := makeWindowInput(1, 1, 1, 0, 1) // EstBytesSum = 20_000
	exact.BucketRows = []BucketRow{ValidBucketRow(exact.StartUTC.Add(10*time.Minute), 1, 20_000)}
	if res := EvalCanaryGate(exact); !res.Cleared {
		t.Fatalf("exact avg_bytes failed: %+v", res)
	}
	over := exact
	over.BucketRows = []BucketRow{ValidBucketRow(exact.StartUTC.Add(10*time.Minute), 1, 20_000.0001)}
	if res := EvalCanaryGate(over); res.Cleared || !res.HasReason("avg_bytes exceeds estimate") {
		t.Fatalf("fractional over avg_bytes cleared: %+v", res)
	}

	// Truncated SQL and log chunks must hold.
	truncSQL := base
	truncSQL.TruncatedSQLChunk = true
	if res := EvalCanaryGate(truncSQL); res.Cleared || !res.HasReason("truncated SQL chunk") {
		t.Fatalf("truncated SQL: %+v", res)
	}
	truncLog := base
	truncLog.TruncatedLogChunk = true
	if res := EvalCanaryGate(truncLog); res.Cleared || !res.HasReason("truncated log chunk") {
		t.Fatalf("truncated log: %+v", res)
	}
}

func TestEvalCanaryGateQuietWindowException(t *testing.T) {
	// 50 minutes (5 buckets) with a missing shape holds even if NotObservedRecorded is true.
	short := makeWindowInput(5, 0, 1, 0, 1)
	short.NotObservedRecorded = true
	if res := EvalCanaryGate(short); res.Cleared || !res.HasReason("missing live-gate shape: shape_charged_accounting") {
		t.Fatalf("50m missing shape: %+v", res)
	}

	// 60 minutes (6 buckets) with missing shape holds until "not observed" is recorded.
	unrecorded := makeWindowInput(6, 0, 1, 0, 1)
	if res := EvalCanaryGate(unrecorded); res.Cleared || !res.HasReason("missing not observed record") ||
		!slices.Equal(res.NotObservedShapes, []string{"shape_charged_accounting"}) {
		t.Fatalf("60m unrecorded: %+v", res)
	}

	// 60 minutes with missing charged, missing return, or missing both clears once recorded.
	for _, tc := range []struct {
		name         string
		charged, ret int64
		wantShapes   []string
	}{
		{"missing charged", 0, 1, []string{"shape_charged_accounting"}},
		{"missing return", 1, 0, []string{"shape_return_heavy"}},
		{"missing both", 0, 0, []string{"shape_charged_accounting", "shape_return_heavy"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			in := makeWindowInput(6, tc.charged, tc.ret, 0, 1)
			in.NotObservedRecorded = true
			res := EvalCanaryGate(in)
			if !res.Cleared || !slices.Equal(res.NotObservedShapes, tc.wantShapes) {
				t.Fatalf("got %+v, want cleared with shapes %v", res, tc.wantShapes)
			}
		})
	}

	// 60 minutes never waives zero active buckets (sum(node_successes) == 0).
	zeroSucc := makeWindowInput(6, 0, 0, 0, 0)
	zeroSucc.NotObservedRecorded = true
	if res := EvalCanaryGate(zeroSucc); res.Cleared || !res.HasReason("zero active buckets") {
		t.Fatalf("60m zero successes: %+v", res)
	}

	// 60 minutes never waives a stop condition (e.g. unresolved alert).
	withAlert := makeWindowInput(6, 0, 0, 0, 1)
	withAlert.NotObservedRecorded = true
	withAlert.AlertKinds = []string{"audit_fault"}
	if res := EvalCanaryGate(withAlert); res.Cleared || !res.HasReason("unresolved alert: audit_fault") {
		t.Fatalf("60m with alert: %+v", res)
	}
}

func TestEvalCanaryGateCompletenessAndOrdering(t *testing.T) {
	at := func(h, m, s int) time.Time { return time.Date(2026, 12, 16, h, m, s, 0, time.UTC) }
	base := makeWindowInput(1, 1, 1, 0, 1)
	cutoff := at(1, 11, 0)

	// Direct ParseTallyLine alignment checks (nonzero seconds and fractional seconds).
	alignedLine := formatTallyLine(Tally{WindowEnd: at(1, 5, 0), PeriodSeconds: 60})
	if _, err := ParseTallyLine(alignedLine); err != nil {
		t.Fatalf("aligned line rejected: %v", err)
	}
	for _, ts := range []string{"2026-12-16T01:05:30Z", "2026-12-16T01:05:00.5Z", "2026-12-16T01:05:00.000Z"} {
		badLine := strings.Replace(alignedLine, "2026-12-16T01:05:00Z", ts, 1)
		if _, err := ParseTallyLine(badLine); err == nil || !strings.Contains(err.Error(), "not minute-aligned") {
			t.Fatalf("ParseTallyLine(%s) err = %v, want not minute-aligned", ts, err)
		}
	}

	// Positive controls: unsorted input lines and a contiguous clean post-decision line.
	reversed := base
	reversed.Lines = slices.Clone(base.Lines)
	slices.Reverse(reversed.Lines)
	if res := EvalCanaryGate(reversed); !res.Cleared {
		t.Fatalf("reversed valid lines did not clear: %+v", res)
	}
	withTrailing := base
	withTrailing.Lines = append(slices.Clone(base.Lines), formatTallyLine(Tally{WindowEnd: at(1, 13, 0), PeriodSeconds: 60}))
	if res := EvalCanaryGate(withTrailing); !res.Cleared {
		t.Fatalf("contiguous clean post-decision line did not clear: %+v", res)
	}
	// A clean post-decision line may arrive before the minute ahead of it,
	// and a post-decision partial period is examined, not refused.
	for _, late := range []Tally{
		{WindowEnd: at(1, 14, 0), PeriodSeconds: 60},
		{WindowEnd: at(1, 13, 0), PeriodSeconds: 0},
	} {
		c := base
		c.Lines = append(slices.Clone(base.Lines), formatTallyLine(late))
		if res := EvalCanaryGate(c); !res.Cleared {
			t.Fatalf("clean post-decision line %s period %d did not clear: %+v",
				late.WindowEnd.Format(time.RFC3339), late.PeriodSeconds, res)
		}
	}

	// late_total across a post-decision gap: the skipped minute may add
	// late attempts, but the total never falls, even where a sum would
	// overflow.
	var lastLate int64
	for _, line := range base.Lines {
		tl, err := ParseTallyLine(line)
		if err != nil {
			t.Fatalf("base line: %v", err)
		}
		lastLate = max(lastLate, tl.LateTotal)
	}
	withLate := func(late ...Tally) CanaryGateInput {
		c := base
		c.CollectUTC = at(1, 17, 5)
		c.Lines = slices.Clone(base.Lines)
		for _, tl := range late {
			tl.PeriodSeconds = 60
			c.Lines = append(c.Lines, formatTallyLine(tl))
		}
		return c
	}
	if res := EvalCanaryGate(withLate(Tally{WindowEnd: at(1, 14, 0), LateAttempts: 1, LateTotal: lastLate + 3})); !res.Cleared {
		t.Fatalf("late_total rising across a gap did not clear: %+v", res)
	}
	for name, in := range map[string]CanaryGateInput{
		"decrease across a gap": withLate(
			Tally{WindowEnd: at(1, 14, 0), LateAttempts: 2, LateTotal: lastLate + 2},
			Tally{WindowEnd: at(1, 16, 0), LateAttempts: 0, LateTotal: lastLate + 1},
		),
		"decrease hidden by an overflowing sum": withLate(
			Tally{WindowEnd: at(1, 14, 0), LateAttempts: 0, LateTotal: math.MaxInt64},
			Tally{WindowEnd: at(1, 16, 0), LateAttempts: 1, LateTotal: 1},
		),
	} {
		if res := EvalCanaryGate(in); res.Cleared || !res.HasReason("late_total monotonicity") {
			t.Fatalf("%s: %+v, want late_total monotonicity", name, res)
		}
	}

	// Positive boundary controls for cutoff-emission and freeze ordering.
	eqCutoff := base
	eqCutoff.CutoffEmit = cutoff
	eqCutoff.FreezeUTC = cutoff
	if res := EvalCanaryGate(eqCutoff); !res.Cleared {
		t.Fatalf("CutoffEmit == FreezeUTC == CUTOFF_UTC did not clear: %+v", res)
	}
	eqEmit := base
	eqEmit.CutoffEmit = cutoff.Add(20 * time.Second)
	eqEmit.FreezeUTC = cutoff.Add(20 * time.Second)
	if res := EvalCanaryGate(eqEmit); !res.Cleared {
		t.Fatalf("FreezeUTC == CutoffEmit did not clear: %+v", res)
	}
	eqPrior := base
	eqPrior.PriorDecUTC = at(1, 12, 0)
	eqPrior.DecisionUTC = at(1, 13, 0)
	eqPrior.CollectUTC = at(1, 14, 5)
	eqPrior.FreezeUTC = at(1, 12, 0)
	eqPrior.Lines = append(slices.Clone(base.Lines), formatTallyLine(Tally{WindowEnd: at(1, 13, 0), PeriodSeconds: 60}))
	if res := EvalCanaryGate(eqPrior); !res.Cleared {
		t.Fatalf("FreezeUTC == PriorDecUTC did not clear: %+v", res)
	}

	dropAt := func(in CanaryGateInput, ts string) CanaryGateInput {
		out := in
		out.Lines = nil
		for _, l := range in.Lines {
			if !strings.Contains(l, "window_end="+ts+" ") {
				out.Lines = append(out.Lines, l)
			}
		}
		return out
	}

	failCases := []struct {
		name  string
		in    CanaryGateInput
		wants []string
	}{
		{
			name: "off-minute quiet partial line appended",
			in: func() CanaryGateInput {
				c := base
				c.Lines = append(slices.Clone(base.Lines), formatTallyLine(Tally{WindowEnd: at(1, 5, 30), PeriodSeconds: 0}))
				return c
			}(),
			wants: []string{"not minute-aligned"},
		},
		{
			name: "fractional-second line appended",
			in: func() CanaryGateInput {
				c := base
				c.Lines = append(slices.Clone(base.Lines),
					strings.Replace(alignedLine, "2026-12-16T01:05:00Z", "2026-12-16T01:05:00.5Z", 1))
				return c
			}(),
			wants: []string{"not minute-aligned"},
		},
		{
			name: "in-window non-startup partial line",
			in: func() CanaryGateInput {
				c := dropAt(base, "2026-12-16T01:05:00Z")
				c.Lines = append(c.Lines, formatTallyLine(Tally{WindowEnd: at(1, 5, 0), PeriodSeconds: 59}))
				return c
			}(),
			wants: []string{"non-startup period_s != 60"},
		},
		{
			name: "duplicate line after the decision",
			in: func() CanaryGateInput {
				c := base
				late := formatTallyLine(Tally{WindowEnd: at(1, 13, 0), PeriodSeconds: 60})
				c.Lines = append(slices.Clone(base.Lines), late, late)
				return c
			}(),
			wants: []string{"duplicate window_end"},
		},
		{
			name: "post-decision line after a gap with a disqualifying counter",
			in: func() CanaryGateInput {
				c := base
				c.Lines = append(slices.Clone(base.Lines), formatTallyLine(Tally{WindowEnd: at(1, 14, 0), PeriodSeconds: 60, Failures: 1}))
				return c
			}(),
			wants: []string{"disqualifying failure"},
		},
		{
			name: "missing PROC_START_UTC",
			in: func() CanaryGateInput {
				c := base
				c.ProcStart = time.Time{}
				return c
			}(),
			wants: []string{"missing PROC_START_UTC"},
		},
		{
			name: "in-window sequence gap",
			in:   dropAt(base, "2026-12-16T01:05:00Z"),
			wants: []string{
				"unexpected window_end 2026-12-16T01:06:00Z, want 2026-12-16T01:05:00Z",
				"missing line 2026-12-16T01:05:00Z",
				"incomplete bucket 2026-12-16T01:10:00Z",
			},
		},
		{
			name: "incomplete bucket when DecisionUTC is zero",
			in: func() CanaryGateInput {
				c := dropAt(base, "2026-12-16T01:05:00Z")
				c.DecisionUTC = time.Time{}
				return c
			}(),
			wants: []string{"incomplete bucket 2026-12-16T01:10:00Z"},
		},
		{
			name:  "missing DECISION_UTC line at tail",
			in:    dropAt(base, "2026-12-16T01:12:00Z"),
			wants: []string{"missing DECISION_UTC line", "missing line 2026-12-16T01:12:00Z"},
		},
		{
			name: "missing DECISION_UTC line when L0 is after DECISION_UTC",
			in: func() CanaryGateInput {
				c := base
				c.Lines = []string{formatTallyLine(Tally{WindowEnd: at(1, 13, 0), PeriodSeconds: 30})}
				return c
			}(),
			wants: []string{"missing DECISION_UTC line", "L0 window_end out of range"},
		},
		{
			name: "cutoff_emit_timestamp before CUTOFF_UTC",
			in: func() CanaryGateInput {
				c := base
				c.CutoffEmit = cutoff.Add(-time.Second)
				return c
			}(),
			wants: []string{"cutoff_emit_timestamp before CUTOFF_UTC"},
		},
		{
			name: "FREEZE_UTC before CUTOFF_UTC",
			in: func() CanaryGateInput {
				c := base
				c.FreezeUTC = cutoff.Add(-time.Second)
				return c
			}(),
			wants: []string{"FREEZE_UTC before CUTOFF_UTC", "FREEZE_UTC before cutoff_emit_timestamp"},
		},
		{
			name: "both cutoff_emit_timestamp and FREEZE_UTC before CUTOFF_UTC",
			in: func() CanaryGateInput {
				c := base
				c.CutoffEmit = cutoff.Add(-10 * time.Second)
				c.FreezeUTC = cutoff.Add(-5 * time.Second)
				return c
			}(),
			wants: []string{"cutoff_emit_timestamp before CUTOFF_UTC", "FREEZE_UTC before CUTOFF_UTC"},
		},
		{
			name: "FREEZE_UTC before cutoff_emit_timestamp after CUTOFF_UTC",
			in: func() CanaryGateInput {
				c := base
				c.CutoffEmit = cutoff.Add(20 * time.Second)
				c.FreezeUTC = cutoff.Add(10 * time.Second)
				return c
			}(),
			wants: []string{"FREEZE_UTC before cutoff_emit_timestamp"},
		},
		{
			name: "FREEZE_UTC before prior DECISION_UTC",
			in: func() CanaryGateInput {
				c := eqPrior
				c.FreezeUTC = at(1, 11, 59)
				return c
			}(),
			wants: []string{"FREEZE_UTC before prior DECISION_UTC"},
		},
	}
	for _, tc := range failCases {
		t.Run(tc.name, func(t *testing.T) {
			res := EvalCanaryGate(tc.in)
			if res.Cleared {
				t.Fatalf("unexpectedly cleared: %+v", res)
			}
			for _, want := range tc.wants {
				if !res.HasReason(want) {
					t.Fatalf("reasons = %v, want substring %q", res.Reasons, want)
				}
			}
		})
	}
}

// withLines rewrites each summary line of in through edit.
func withLines(t *testing.T, in CanaryGateInput, edit func(i int, tl *Tally)) CanaryGateInput {
	t.Helper()
	out := in
	out.Lines = make([]string, len(in.Lines))
	for i, line := range in.Lines {
		tl, err := ParseTallyLine(line)
		if err != nil {
			t.Fatalf("fixture line %d: %v", i, err)
		}
		edit(i, &tl)
		out.Lines[i] = formatTallyLine(tl)
	}
	return out
}

func TestEvalCanaryGateBacklogGrowthAndCounterOverflow(t *testing.T) {
	base := makeWindowInput(1, 1, 1, 0, 1)
	gauges := map[string]func(*Tally) *int64{
		"pending_count":          func(tl *Tally) *int64 { return &tl.PendingCount },
		"pending_bytes":          func(tl *Tally) *int64 { return &tl.PendingBytes },
		"oldest_delivery_age_ms": func(tl *Tally) *int64 { return &tl.OldestDeliveryAgeMs },
	}
	n := len(base.Lines)
	for name, gauge := range gauges {
		growing := withLines(t, base, func(i int, tl *Tally) { *gauge(tl) = int64(i + 1) })
		if res := EvalCanaryGate(growing); res.Cleared || !res.HasReason("monotonically growing "+name) {
			t.Fatalf("%s rising every minute: %+v, want monotonically growing %s", name, res, name)
		}
		// Quiet first samples, then growth: never falls, ends higher.
		plateau := withLines(t, base, func(i int, tl *Tally) { *gauge(tl) = int64(max(i-1, 0)) })
		if res := EvalCanaryGate(plateau); res.Cleared || !res.HasReason("monotonically growing "+name) {
			t.Fatalf("%s growing after a plateau: %+v, want monotonically growing %s", name, res, name)
		}
		// One delivery pending at the last sample is work in flight, not growth.
		uptick := withLines(t, base, func(i int, tl *Tally) {
			if i == n-1 {
				*gauge(tl) = 1
			}
		})
		if res := EvalCanaryGate(uptick); !res.Cleared {
			t.Fatalf("%s rising only at the last sample did not clear: %+v", name, res)
		}
		flat := withLines(t, base, func(_ int, tl *Tally) { *gauge(tl) = 5 })
		if res := EvalCanaryGate(flat); !res.Cleared {
			t.Fatalf("flat %s did not clear: %+v", name, res)
		}
		recovering := withLines(t, base, func(i int, tl *Tally) { *gauge(tl) = int64(min(i, n-i) + 1) })
		if res := EvalCanaryGate(recovering); !res.Cleared {
			t.Fatalf("recovering %s did not clear: %+v", name, res)
		}
	}

	// Individually valid counts whose sum wraps int64 to the expected value:
	// MaxInt64 + MaxInt64 + 2 wraps to 0, matching failures=0 on a quiet line.
	classes := withLines(t, base, func(i int, tl *Tally) {
		if i == 3 {
			tl.FailureClasses = map[string]int64{
				"Aborted": math.MaxInt64, "DeadlineExceeded": math.MaxInt64, "Unavailable": 2,
			}
		}
	})
	if res := EvalCanaryGate(classes); res.Cleared || !res.HasReason("counter overflow in failure_classes") {
		t.Fatalf("wrapping failure_classes: %+v, want counter overflow", res)
	}
	// Bucket successes 1 (active minute) + MaxInt64 + MaxInt64 + 2 wrap to 1,
	// the SQL row's count, so a wrapping sum would clear.
	bucket := withLines(t, base, func(_ int, tl *Tally) {
		if m := tl.WindowEnd.Minute(); tl.WindowEnd.Hour() == 1 && (m == 3 || m == 4) {
			tl.Attempts, tl.Successes, tl.StatsCallbacks = math.MaxInt64, math.MaxInt64, math.MaxInt64
		}
		if tl.WindowEnd.Hour() == 1 && tl.WindowEnd.Minute() == 5 {
			tl.Attempts, tl.Successes, tl.StatsCallbacks = 2, 2, 2
		}
	})
	if res := EvalCanaryGate(bucket); res.Cleared || !res.HasReason("counter overflow in bucket 2026-12-16T01:10:00Z") {
		t.Fatalf("wrapping bucket successes: %+v, want counter overflow in bucket", res)
	}
}

func TestEvalCanaryGateImpossibleMeasurements(t *testing.T) {
	for _, tc := range []struct {
		col string
		set func(*BucketRow)
	}{
		{"commit_failed_precondition_count", func(r *BucketRow) { *r.CommitFailedPrecond = -1 }},
		{"avg_bytes", func(r *BucketRow) { *r.AvgBytes = -1 }},
		{"avg_participants", func(r *BucketRow) { *r.AvgParticipants = -1 }},
		{"avg_commit_latency_seconds", func(r *BucketRow) { *r.AvgCommitLatencySeconds = -1 }},
	} {
		in := makeWindowInput(1, 1, 1, 1, 1)
		tc.set(&in.BucketRows[0])
		if res := EvalCanaryGate(in); res.Cleared || !res.HasReason("invalid "+tc.col) {
			t.Errorf("negative %s: %+v, want invalid %s", tc.col, res, tc.col)
		}
	}
}

// The node's commits and Spanner's transactions must agree exactly, apart from
// one commit under way at an edge, which the next bucket cancels.
func TestEvalCanaryGateReconcilesBucketCounts(t *testing.T) {
	const mismatch, inconsistent, bytes = "bucket count mismatch", "inconsistent bucket counts", "avg_bytes exceeds estimate"
	// A minute of the window, where 11 to 20 is the second bucket, and the
	// estimate of each of its commits.
	type node struct {
		minute int
		est    []int64
	}
	n := func(commits int) []int64 { return slices.Repeat([]int64{10_000}, commits) }
	type row struct {
		attempts, commits, aborts, retries int64
		avgBytes                           float64
	}
	// The first bucket has the required shapes, and enough commits for a few
	// retries. The cases are about the three after it.
	for _, tc := range []struct {
		name string
		node []node
		rows [3]*row
		want string
	}{
		{"equal", []node{{12, n(5)}}, [3]*row{{5, 5, 0, 0, 10}}, ""},
		{"retries", []node{{12, n(5)}}, [3]*row{{8, 8, 3, 3, 10}}, ""},
		{"a retry aborted before its commit", []node{{12, n(5)}}, [3]*row{{6, 5, 1, 1, 10}}, ""},
		{"unreported commits beside aborts before commit", []node{{12, n(5)}}, [3]*row{{11, 8, 3, 3, 10}}, mismatch},
		{"one fewer", []node{{12, n(5)}}, [3]*row{{4, 4, 0, 0, 10}}, mismatch},
		{"one more", []node{{12, n(5)}}, [3]*row{{6, 6, 0, 0, 10}}, mismatch},

		{"finished after the edge", []node{{20, n(5)}, {22, n(5)}}, [3]*row{{4, 4, 0, 0, 10}, {6, 6, 0, 0, 10}}, ""},
		{"finished after the edge, into a quiet bucket", []node{{20, n(5)}}, [3]*row{{4, 4, 0, 0, 10}, {1, 1, 0, 0, 0}}, mismatch},
		{"aborted before the edge, retried after it", []node{{12, n(5)}, {21, n(5)}}, [3]*row{{6, 6, 1, 0, 10}, {5, 5, 0, 1, 10}}, inconsistent},
		{"one more, then one fewer", []node{{12, n(5)}, {21, n(5)}}, [3]*row{{6, 6, 0, 0, 10}, {4, 4, 0, 0, 10}}, mismatch},
		{"one fewer, none beside the edge", []node{{19, n(5)}, {22, n(5)}}, [3]*row{{4, 4, 0, 0, 10}, {6, 6, 0, 0, 10}}, mismatch},
		{"never made up", []node{{20, n(5)}, {30, n(5)}}, [3]*row{{4, 4, 0, 0, 10}, {5, 5, 0, 0, 10}}, mismatch},
		{"never made up, then quiet", []node{{20, n(5)}}, [3]*row{{4, 4, 0, 0, 10}}, mismatch},
		{"one fewer in each bucket", []node{{20, n(5)}, {30, n(5)}, {40, n(5)}}, [3]*row{{4, 4, 0, 0, 10}, {4, 4, 0, 0, 10}, {4, 4, 0, 0, 10}}, mismatch},
		{"one fewer twice, made up once", []node{{20, n(5)}, {30, n(5)}, {32, n(5)}}, [3]*row{{4, 4, 0, 0, 10}, {4, 4, 0, 0, 10}, {6, 6, 0, 0, 10}}, mismatch},
		{"two over the edge", []node{{20, n(5)}, {22, n(5)}}, [3]*row{{3, 3, 0, 0, 10}, {7, 7, 0, 0, 10}}, mismatch},
		{"two over the edge, one made up", []node{{20, n(5)}, {22, n(5)}}, [3]*row{{3, 3, 0, 0, 10}, {6, 6, 0, 0, 10}}, mismatch},
		{"one more in each bucket", []node{{20, n(5)}, {22, n(5)}}, [3]*row{{6, 6, 0, 0, 10}, {6, 6, 0, 0, 10}}, mismatch},
		{"made up twice over", []node{{20, n(5)}, {22, n(5)}}, [3]*row{{4, 4, 0, 0, 10}, {7, 7, 0, 0, 10}}, mismatch},
		{"open at the end", []node{{40, n(5)}}, [3]*row{nil, nil, {4, 4, 0, 0, 10}}, mismatch},

		{"bytes at the estimate", []node{{12, n(2)}}, [3]*row{{2, 2, 0, 0, 10_000}}, ""},
		{"bytes over the estimate", []node{{12, n(2)}}, [3]*row{{2, 2, 0, 0, 10_001}}, bytes},
		{"bytes over the estimate, averaged with an aborted attempt", []node{{12, n(1)}}, [3]*row{{2, 2, 1, 1, 5_000.5}}, bytes},
		{"bytes over the bucket's average estimate", []node{{18, n(1)}, {20, []int64{4_000}}, {22, n(1)}}, [3]*row{{1, 1, 0, 0, 7_000.5}, {2, 2, 0, 0, 10}}, bytes},

		// The bucket a commit left, and the one it finished in.
		{"bytes at the estimate that stayed", []node{{18, []int64{4_000}}, {20, n(1)}, {22, n(1)}}, [3]*row{{1, 1, 0, 0, 4_000}, {2, 2, 0, 0, 5_000}}, ""},
		{"bytes over the estimate that stayed", []node{{18, []int64{4_000}}, {20, n(1)}, {22, n(1)}}, [3]*row{{1, 1, 0, 0, 4_000.5}, {2, 2, 0, 0, 10}}, bytes},
		{"bytes over the estimate that stayed, if the largest left", []node{{20, []int64{4_000, 10_000}}, {22, n(1)}}, [3]*row{{1, 1, 0, 0, 4_000.5}, {2, 2, 0, 0, 10}}, bytes},
		{"bytes over the lesser estimate in both", []node{{20, []int64{20_000, 40_000}}, {22, n(3)}}, [3]*row{{1, 1, 0, 0, 25_000}, {4, 4, 0, 0, 6_250}}, bytes},
		{"bytes at the estimate of the bucket left", []node{{20, n(2)}, {22, n(2)}}, [3]*row{{1, 1, 0, 0, 5_000}, {3, 3, 0, 0, 5_000}}, ""},
		{"bytes over the estimate of the bucket left", []node{{20, n(2)}, {22, n(3)}}, [3]*row{{1, 1, 0, 0, 5_000}, {4, 4, 0, 0, 3_750.125}}, bytes},
		{"bytes over the next bucket's estimate", []node{{20, n(5)}, {22, n(1)}}, [3]*row{{4, 4, 0, 0, 10}, {2, 2, 0, 0, 5_000.5}}, bytes},
		{"bytes over the estimate of a commit beside the one that left", []node{{12, []int64{20_000}}, {20, []int64{20_000}}, {22, []int64{20_000}}}, [3]*row{{1, 1, 0, 0, 400}, {2, 2, 0, 0, 11_200}}, bytes},
		{"two edges in a row", []node{{20, n(3)}, {30, n(3)}, {32, n(3)}}, [3]*row{{2, 2, 0, 0, 10}, {3, 3, 0, 0, 10}, {4, 4, 0, 0, 10}}, mismatch},

		{"a retry from before the window, beside an unreported commit", []node{{12, n(1)}}, [3]*row{{2, 2, 0, 1, 10}}, inconsistent},
		{"an abort never retried", []node{{12, n(6)}}, [3]*row{{6, 6, 1, 0, 10}}, inconsistent},
		{"negative attempts", nil, [3]*row{{-1, -1, 0, 0, 10}}, inconsistent},
		{"negative retries", []node{{12, n(5)}}, [3]*row{{5, 5, math.MinInt64, math.MinInt64, 10}}, inconsistent},
		{"nothing but a retry", nil, [3]*row{{1, 1, 1, 1, 0}}, inconsistent},
		{"more retries than attempts", nil, [3]*row{{1, 1, 2, 2, 10}}, inconsistent},
		{"more commits than attempts", []node{{12, n(5)}}, [3]*row{{5, 6, 0, 0, 10}}, inconsistent},
		{"fewer commits than transactions", []node{{12, n(5)}}, [3]*row{{5, 4, 0, 0, 10}}, inconsistent},
	} {
		in := makeWindowInput(4, 1, 1, 1, 200)
		for _, n := range tc.node {
			end := in.StartUTC.Add(time.Duration(n.minute) * time.Minute)
			commits, est := int64(len(n.est)), int64(0)
			for _, b := range n.est {
				est += b
			}
			i := slices.IndexFunc(in.Lines, func(l string) bool { return strings.Contains(l, "window_end="+end.Format(time.RFC3339)) })
			in.Lines[i] = formatTallyLine(Tally{WindowEnd: end, PeriodSeconds: 60, Rounds: 60, Attempts: commits, Successes: commits,
				StatsCallbacks: commits, AcceptedEntries: commits, CommittedLeases: commits, EstBytesSum: est, EstBytesMax: slices.Max(n.est)})
		}
		for i, r := range tc.rows {
			if r != nil {
				b := ValidBucketRow(in.StartUTC.Add(time.Duration(i+2)*10*time.Minute), r.commits, r.avgBytes)
				b.AttemptCount, b.CommitAbortCount, b.CommitRetryCount = &r.attempts, &r.aborts, &r.retries
				in.BucketRows = append(in.BucketRows, b)
			}
		}
		res := EvalCanaryGate(in)
		if res.Cleared != (tc.want == "") || tc.want != "" && !res.HasReason(tc.want) {
			t.Errorf("%s: %+v, want %q", tc.name, res, tc.want)
		}
	}

	// Few retries pass, and many hold, in one bucket or over the window.
	for _, tc := range []struct {
		commits, retries [2]int64
		want             string
	}{
		{[2]int64{200, 200}, [2]int64{8, 0}, ""},
		{[2]int64{200, 200}, [2]int64{5, 4}, "in the window"},
		{[2]int64{200, 199}, [2]int64{4, 4}, "in the window"},
		{[2]int64{200, 1000}, [2]int64{10, 0}, ""},
		{[2]int64{200, 1000}, [2]int64{11, 0}, "in bucket 2026-12-16T01:10:00Z"},
		{[2]int64{1000, 200}, [2]int64{0, 11}, "in bucket 2026-12-16T01:20:00Z"},
		{[2]int64{1000, 5}, [2]int64{0, 3}, ""},
		{[2]int64{1000, 5}, [2]int64{0, 4}, "in bucket 2026-12-16T01:20:00Z"},
	} {
		in := makeWindowInput(2, 1, 1, 1, tc.commits[0])
		in.BucketRows = nil
		for i, commits := range tc.commits {
			end := in.StartUTC.Add(time.Duration(i)*10*time.Minute + 2*time.Minute)
			l := slices.IndexFunc(in.Lines, func(l string) bool { return strings.Contains(l, "window_end="+end.Format(time.RFC3339)) })
			if i > 0 {
				in.Lines[l] = formatTallyLine(Tally{WindowEnd: end, PeriodSeconds: 60, Rounds: 60, Attempts: commits, Successes: commits,
					StatsCallbacks: commits, AcceptedEntries: commits, CommittedLeases: commits, EstBytesSum: 20_000 * commits, EstBytesMax: 20_000})
			}
			b := ValidBucketRow(in.StartUTC.Add(time.Duration(i+1)*10*time.Minute), commits+tc.retries[i], 100)
			b.CommitAbortCount, b.CommitRetryCount = &tc.retries[i], &tc.retries[i]
			in.BucketRows = append(in.BucketRows, b)
		}
		res := EvalCanaryGate(in)
		if res.Cleared != (tc.want == "") || tc.want != "" && !(len(res.Reasons) == 1 && res.HasReason(tc.want)) {
			t.Errorf("%d retries of %d commits: %+v, want %q", tc.retries, tc.commits, res, tc.want)
		}
	}

	// Node counts that are inconsistent hold, however they compare.
	for _, tc := range []struct {
		want string
		edit func(*Tally)
	}{
		{"", func(*Tally) {}},
		{inconsistent, func(tl *Tally) { tl.Skipped = 5 }},
		{"conditional refusal", func(tl *Tally) { tl.Refusals, tl.AcceptedEntries = 1, 1 }},
		{"est_bytes identity", func(tl *Tally) { tl.EstBytesMax = 1 }},
		{"est_bytes identity", func(tl *Tally) { tl.EstBytesSum = 1 }},
	} {
		in := makeWindowInput(2, 1, 1, 1, 1)
		tl := Tally{WindowEnd: in.EndUTC.Add(-5 * time.Minute), PeriodSeconds: 60, Rounds: 60}
		tc.edit(&tl)
		i := slices.IndexFunc(in.Lines, func(l string) bool { return strings.Contains(l, "window_end="+tl.WindowEnd.Format(time.RFC3339)) })
		in.Lines[i] = formatTallyLine(tl)
		res := EvalCanaryGate(in)
		if res.Cleared != (tc.want == "") || tc.want != "" && !res.HasReason(tc.want) {
			t.Errorf("%+v: %+v, want %q", tl, res, tc.want)
		}
		if tc.want == "conditional refusal" && len(res.Reasons) != 1 {
			t.Errorf("a refusal alone gives %q, want one reason", res.Reasons)
		}
	}

	// A commit already counted by the node before START is not this window's.
	in := makeWindowInput(1, 1, 1, 1, 1)
	in.BucketRows = []BucketRow{ValidBucketRow(in.EndUTC, 2, 10)}
	if res := EvalCanaryGate(in); res.Cleared || !res.HasReason(mismatch) {
		t.Errorf("one more at the start: %+v, want %q", res, mismatch)
	}
}
