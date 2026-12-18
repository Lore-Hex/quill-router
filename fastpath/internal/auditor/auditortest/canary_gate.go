// Package auditortest holds test-only helpers shared by auditor and service
// tests without importing package auditor (avoiding test import cycles and
// keeping production binaries unchanged).
package auditortest

import (
	"errors"
	"fmt"
	"math"
	"math/big"
	"slices"
	"strconv"
	"strings"
	"time"
)

// Tally is the parsed 34-field representation of an auditor minute summary line.
type Tally struct {
	WindowEnd              time.Time
	PeriodSeconds          int64
	Rounds                 int64
	Attempts               int64
	Successes              int64
	Failures               int64
	Skipped                int64
	FailureClasses         map[string]int64
	StatsCallbacks         int64
	StatsMissingCallbacks  int64
	StatsNil               int64
	Underestimates         int64
	LateAttempts           int64
	LateTotal              int64
	InFlight               int64
	AcceptedEntries        int64
	CommittedLeases        int64
	Refusals               int64
	Malformed              int64
	PendingCount           int64
	PendingBytes           int64
	OldestDeliveryAgeMs    int64
	MaxBatch               int64
	MaxBatchMs             int64
	MaxRoundMs             int64
	EstBytesSum            int64
	EstBytesMax            int64
	EstMutSum              int64
	EstMutMax              int64
	ActualMutSum           int64
	ActualMutMax           int64
	ShapeManifest100       int64
	ShapeChargedAccounting int64
	ShapeReturnHeavy       int64
}

// CommitTransactionTag is the fixed transaction_tag expected in
// SPANNER_SYS.TXN_STATS_TOP_10MINUTE rows for the canary gate.
const CommitTransactionTag = "fastpath-commit-v2"

// QuietWindowCap is the aligned window duration (6 buckets of 10 minutes)
// after which missing optional live traffic shapes may be recorded as
// "not observed" and cleared, provided at least one commit succeeded and no
// stop condition fired.
const QuietWindowCap = 60 * time.Minute

var tallyFieldOrder = []string{
	"window_end", "period_s", "rounds", "attempts", "successes", "failures", "skipped",
	"failure_classes", "stats_callbacks", "stats_missing_callbacks", "stats_nil", "underestimates",
	"late_attempts", "late_total", "in_flight", "accepted_entries", "committed_leases", "refusals",
	"malformed", "pending_count", "pending_bytes", "oldest_delivery_age_ms", "max_batch", "max_batch_ms",
	"max_round_ms", "est_bytes_sum", "est_bytes_max", "est_mut_sum", "est_mut_max", "actual_mut_sum",
	"actual_mut_max", "shape_manifest_100", "shape_charged_accounting", "shape_return_heavy",
}

// MinuteEnd returns the exclusive UTC 1-minute boundary containing t.
func MinuteEnd(t time.Time) time.Time {
	return t.UTC().Truncate(time.Minute).Add(time.Minute)
}

func parseStrictInt64Token(v string) (int64, error) {
	if v == "" || strings.ContainsAny(v, ".+-eE") {
		return 0, fmt.Errorf("non-canonical integer %q", v)
	}
	if len(v) > 1 && v[0] == '0' {
		return 0, fmt.Errorf("leading zero in %q", v)
	}
	return strconv.ParseInt(v, 10, 64)
}

// ParseTallyLine parses the exact 34-field single-line output of Tally.Line().
func ParseTallyLine(line string) (Tally, error) {
	const prefix = "fastpath auditor: "
	if !strings.HasPrefix(line, prefix) {
		return Tally{}, fmt.Errorf("missing prefix in %q", line)
	}
	if strings.ContainsAny(line, "\r\n") {
		return Tally{}, errors.New("tally line contains newline")
	}
	parts := strings.Split(strings.TrimPrefix(line, prefix), " ")
	if len(parts) != len(tallyFieldOrder) {
		return Tally{}, fmt.Errorf("got %d fields, want %d in %q", len(parts), len(tallyFieldOrder), line)
	}
	var out Tally
	for i, part := range parts {
		k, v, ok := strings.Cut(part, "=")
		if !ok || k != tallyFieldOrder[i] {
			return Tally{}, fmt.Errorf("field %d is %q, want %s=...", i, part, tallyFieldOrder[i])
		}
		switch k {
		case "window_end":
			if !strings.HasSuffix(v, "Z") {
				return Tally{}, fmt.Errorf("window_end %q is not UTC Z", v)
			}
			ts, err := time.Parse(time.RFC3339, v)
			if err != nil {
				return Tally{}, fmt.Errorf("window_end %q: %w", v, err)
			}
			ts = ts.UTC()
			if !ts.Equal(ts.Truncate(time.Minute)) || v != ts.Format(time.RFC3339) {
				return Tally{}, fmt.Errorf("window_end %q is not minute-aligned", v)
			}
			out.WindowEnd = ts
		case "failure_classes":
			if v != "none" {
				if strings.ContainsAny(v, " \t") || v == "" {
					return Tally{}, fmt.Errorf("bad failure_classes %q", v)
				}
				entries := strings.Split(v, ",")
				out.FailureClasses = make(map[string]int64, len(entries))
				prev := ""
				for j, entry := range entries {
					ck, cv, ok := strings.Cut(entry, ":")
					if !ok || ck == "" || strings.ContainsAny(ck, " \t") {
						return Tally{}, fmt.Errorf("bad failure_classes entry %q", entry)
					}
					if j > 0 && ck <= prev {
						return Tally{}, fmt.Errorf("unsorted or duplicate failure_classes in %q", v)
					}
					prev = ck
					n, err := parseStrictInt64Token(cv)
					if err != nil || n <= 0 {
						return Tally{}, fmt.Errorf("bad failure_classes count in %q", entry)
					}
					out.FailureClasses[ck] = n
				}
			}
		default:
			n, err := parseStrictInt64Token(v)
			if err != nil {
				return Tally{}, fmt.Errorf("field %s: %w", k, err)
			}
			switch k {
			case "period_s":
				out.PeriodSeconds = n
			case "rounds":
				out.Rounds = n
			case "attempts":
				out.Attempts = n
			case "successes":
				out.Successes = n
			case "failures":
				out.Failures = n
			case "skipped":
				out.Skipped = n
			case "stats_callbacks":
				out.StatsCallbacks = n
			case "stats_missing_callbacks":
				out.StatsMissingCallbacks = n
			case "stats_nil":
				out.StatsNil = n
			case "underestimates":
				out.Underestimates = n
			case "late_attempts":
				out.LateAttempts = n
			case "late_total":
				out.LateTotal = n
			case "in_flight":
				out.InFlight = n
			case "accepted_entries":
				out.AcceptedEntries = n
			case "committed_leases":
				out.CommittedLeases = n
			case "refusals":
				out.Refusals = n
			case "malformed":
				out.Malformed = n
			case "pending_count":
				out.PendingCount = n
			case "pending_bytes":
				out.PendingBytes = n
			case "oldest_delivery_age_ms":
				out.OldestDeliveryAgeMs = n
			case "max_batch":
				out.MaxBatch = n
			case "max_batch_ms":
				out.MaxBatchMs = n
			case "max_round_ms":
				out.MaxRoundMs = n
			case "est_bytes_sum":
				out.EstBytesSum = n
			case "est_bytes_max":
				out.EstBytesMax = n
			case "est_mut_sum":
				out.EstMutSum = n
			case "est_mut_max":
				out.EstMutMax = n
			case "actual_mut_sum":
				out.ActualMutSum = n
			case "actual_mut_max":
				out.ActualMutMax = n
			case "shape_manifest_100":
				out.ShapeManifest100 = n
			case "shape_charged_accounting":
				out.ShapeChargedAccounting = n
			case "shape_return_heavy":
				out.ShapeReturnHeavy = n
			}
		}
	}
	return out, nil
}

// BucketRow represents one row returned by the canary gate's
// SPANNER_SYS.TXN_STATS_TOP_10MINUTE query. Pointer fields allow tests to
// represent NULL columns explicitly, and passing a slice allows detecting
// duplicated interval_end rows.
type BucketRow struct {
	IntervalEnd             *time.Time
	Fprint                  *int64
	TransactionTag          *string
	AttemptCount            *int64
	CommitAttemptCount      *int64
	CommitAbortCount        *int64
	CommitRetryCount        *int64
	CommitFailedPrecond     *int64
	AvgBytes                *float64
	AvgParticipants         *float64
	AvgCommitLatencySeconds *float64
}

// ValidBucketRow builds a non-null BucketRow for CommitTransactionTag, of
// transactions that each committed at the first attempt.
func ValidBucketRow(intervalEnd time.Time, commitAttempts int64, avgBytes float64) BucketRow {
	end := intervalEnd.UTC()
	fprint := int64(1)
	tag := CommitTransactionTag
	attempts := commitAttempts
	commits := commitAttempts
	zero := int64(0)
	zero2 := int64(0)
	zero3 := int64(0)
	ab := avgBytes
	parts := 1.0
	lat := 0.005
	return BucketRow{
		IntervalEnd:             &end,
		Fprint:                  &fprint,
		TransactionTag:          &tag,
		AttemptCount:            &attempts,
		CommitAttemptCount:      &commits,
		CommitAbortCount:        &zero,
		CommitRetryCount:        &zero2,
		CommitFailedPrecond:     &zero3,
		AvgBytes:                &ab,
		AvgParticipants:         &parts,
		AvgCommitLatencySeconds: &lat,
	}
}

// CanaryGateInput is the evidence evaluated by the documented one-node canary
// gate (docs/runbooks/fastpath-deploy.md, steps 3 to 7).
type CanaryGateInput struct {
	ProcStart           time.Time
	StartUTC            time.Time
	EndUTC              time.Time
	CutoffEmit          time.Time
	FreezeUTC           time.Time
	DecisionUTC         time.Time
	CollectUTC          time.Time
	PriorDecUTC         time.Time
	Lines               []string
	AlertKinds          []string
	BucketRows          []BucketRow
	TruncatedSQLChunk   bool
	TruncatedLogChunk   bool
	NotObservedRecorded bool
}

// CanaryGateResult is the outcome of EvalCanaryGate.
type CanaryGateResult struct {
	Cleared           bool
	Reasons           []string
	NotObservedShapes []string
}

// HasReason reports whether any recorded hold reason contains sub.
func (r CanaryGateResult) HasReason(sub string) bool {
	return slices.ContainsFunc(r.Reasons, func(s string) bool { return strings.Contains(s, sub) })
}

func isTenMinuteAligned(t time.Time) bool {
	u := t.UTC()
	return !u.IsZero() && u.Equal(u.Truncate(10*time.Minute))
}

// EvalCanaryGate evaluates the documented one-node canary gate against minute
// summary lines, unresolved alert kinds, freeze timestamps, and raw
// SPANNER_SYS.TXN_STATS_TOP_10MINUTE rows.
// backlogGrowthSteps is how many minute-to-minute rises, with no fall, make a
// backlog gauge count as monotonically growing.
const backlogGrowthSteps = 3

func EvalCanaryGate(in CanaryGateInput) CanaryGateResult {
	var reasons []string
	var notObserved []string
	fail := func(msg string) { reasons = append(reasons, msg) }
	done := func() CanaryGateResult {
		return CanaryGateResult{
			Cleared:           len(reasons) == 0,
			Reasons:           reasons,
			NotObservedShapes: notObserved,
		}
	}
	if len(in.Lines) == 0 {
		fail("missing lines")
		return done()
	}
	if in.TruncatedSQLChunk {
		fail("truncated SQL chunk")
	}
	if in.TruncatedLogChunk {
		fail("truncated log chunk")
	}
	windowValid := true
	if !isTenMinuteAligned(in.StartUTC) || !isTenMinuteAligned(in.EndUTC) || !in.EndUTC.UTC().After(in.StartUTC.UTC()) {
		fail("window not aligned to 10-minute UTC boundaries")
		windowValid = false
	}
	if in.FreezeUTC.IsZero() {
		fail("missing FREEZE_UTC")
	}
	decUTC := in.DecisionUTC.UTC()
	decAligned := !in.DecisionUTC.IsZero() && decUTC.Equal(decUTC.Truncate(time.Minute))
	if !decAligned {
		fail("DECISION_UTC not minute-aligned")
	}
	if !in.DecisionUTC.IsZero() && in.CollectUTC.UTC().Before(decUTC.Add(time.Minute)) {
		fail("COLLECT_UTC before DECISION_UTC + 1m")
	}
	if !in.PriorDecUTC.IsZero() && !in.DecisionUTC.IsZero() && decUTC.Before(in.PriorDecUTC.UTC().Add(time.Minute)) {
		fail("DECISION_UTC before prior DECISION_UTC + 1m")
	}
	for _, k := range in.AlertKinds {
		fail("unresolved alert: " + k)
	}
	parsed := make([]Tally, 0, len(in.Lines))
	seen := map[time.Time]bool{}
	for _, line := range in.Lines {
		tl, err := ParseTallyLine(line)
		if err != nil {
			fail("parse error: " + err.Error())
			return done()
		}
		if seen[tl.WindowEnd] {
			fail("duplicate window_end")
			continue
		}
		seen[tl.WindowEnd] = true
		if sum, ok := sumChecked(tl.Successes, tl.Failures, tl.Skipped); !ok {
			fail("counter overflow in attempts identity")
		} else if tl.Attempts != sum {
			fail("attempts identity")
		}
		classes := make([]int64, 0, len(tl.FailureClasses))
		for _, v := range tl.FailureClasses {
			classes = append(classes, v)
		}
		if classSum, ok := sumChecked(classes...); !ok {
			fail("counter overflow in failure_classes")
		} else if classSum != tl.Failures {
			fail("failure_classes identity")
		}
		if tl.StatsCallbacks != tl.Successes {
			fail("stats_callbacks identity")
		}
		if tl.StatsMissingCallbacks != 0 || tl.StatsNil != 0 {
			fail("stats_nil or missing callback")
		}
		if sum, ok := sumChecked(tl.CommittedLeases, tl.Refusals, tl.Malformed); !ok {
			fail("counter overflow in accepted_entries identity")
		} else if tl.AcceptedEntries != sum {
			fail("accepted_entries identity")
		}
		most := new(big.Int).Mul(big.NewInt(tl.Attempts), big.NewInt(tl.EstBytesMax))
		if tl.EstBytesMax > tl.EstBytesSum || big.NewInt(tl.EstBytesSum).Cmp(most) > 0 {
			fail("est_bytes identity")
		}
		if tl.LateAttempts < 0 || tl.InFlight < 0 {
			fail("negative late or in_flight")
		}
		if tl.Underestimates > 0 || tl.Failures > 0 || tl.Malformed > 0 || tl.Skipped > 0 {
			fail("disqualifying failure")
		}
		if tl.Refusals > 0 {
			fail("conditional refusal")
		}
		parsed = append(parsed, tl)
	}
	slices.SortFunc(parsed, func(a, b Tally) int { return a.WindowEnd.Compare(b.WindowEnd) })
	l0 := parsed[0]
	if l0.PeriodSeconds < 0 || l0.PeriodSeconds > 59 {
		fail("missing startup-partial line")
	}
	startUTC := in.StartUTC.UTC()
	endUTC := in.EndUTC.UTC()
	if in.ProcStart.IsZero() {
		// The startup lower bound below is vacuous without it.
		fail("missing PROC_START_UTC")
	}
	minStart := MinuteEnd(in.ProcStart)
	if windowValid && (l0.WindowEnd.Before(minStart) || l0.WindowEnd.After(startUTC)) {
		fail("L0 window_end out of range")
	}
	// A backlog gauge that never falls across the observation and rises in at
	// least backlogGrowthSteps of its steps is a liveness regression
	// (fastpath-deploy.md, stop condition (e)), plateaus included. Flat and
	// recovering backlogs are not, and neither is one or two late upticks: a
	// delivery in flight at the last sample is work, not growth (in_flight
	// covers it). A stuck delivery still counts, since its age rises every
	// minute.
	if len(parsed) >= 3 {
		for _, g := range []struct {
			name  string
			value func(Tally) int64
		}{
			{"pending_count", func(t Tally) int64 { return t.PendingCount }},
			{"pending_bytes", func(t Tally) int64 { return t.PendingBytes }},
			{"oldest_delivery_age_ms", func(t Tally) int64 { return t.OldestDeliveryAgeMs }},
		} {
			rises, falls := 0, false
			for i := 1; i < len(parsed); i++ {
				switch prev, cur := g.value(parsed[i-1]), g.value(parsed[i]); {
				case cur > prev:
					rises++
				case cur < prev:
					falls = true
				}
			}
			if !falls && rises >= backlogGrowthSteps {
				fail("monotonically growing " + g.name)
			}
		}
	}
	byEnd := make(map[time.Time]Tally, len(parsed))
	for i, tl := range parsed {
		if i == 0 {
			if tl.LateTotal != tl.LateAttempts {
				fail("L0 late_total")
			}
		} else {
			prev := parsed[i-1]
			wantEnd := prev.WindowEnd.Add(time.Minute)
			adjacent := tl.WindowEnd.Equal(wantEnd)
			// Continuity and full periods are required through DECISION_UTC
			// (fastpath-deploy.md); a later line may arrive before the one
			// ahead of it, and is still checked for its counters below.
			if !decAligned || !tl.WindowEnd.After(decUTC) {
				if !adjacent {
					fail("unexpected window_end " + tl.WindowEnd.Format(time.RFC3339) + ", want " + wantEnd.Format(time.RFC3339))
				}
				if tl.PeriodSeconds != 60 {
					fail("non-startup period_s != 60")
				}
			}
			// Totals are non-negative (checked above), so their difference
			// cannot overflow where prev.LateTotal+tl.LateAttempts could. A gap
			// may hide late attempts of the minutes it skips.
			delta := tl.LateTotal - prev.LateTotal
			if delta < tl.LateAttempts || adjacent && delta != tl.LateAttempts {
				fail("late_total monotonicity")
			}
		}
		byEnd[tl.WindowEnd] = tl
	}
	if decAligned {
		for end := l0.WindowEnd; !end.After(decUTC); end = end.Add(time.Minute) {
			if _, ok := byEnd[end]; !ok {
				fail("missing line " + end.Format(time.RFC3339))
			}
		}
	}
	var cutoff time.Time
	lateFailed := false
	if windowValid {
		firstAfterEnd := endUTC.Add(time.Minute)
		for _, tl := range parsed {
			if !tl.WindowEnd.Before(firstAfterEnd) && tl.InFlight == 0 {
				cutoff = tl.WindowEnd
				break
			}
		}
		if cutoff.IsZero() {
			fail("missing CUTOFF_UTC")
		} else {
			if in.CutoffEmit.IsZero() {
				fail("missing cutoff_emit_timestamp")
			} else if in.CutoffEmit.UTC().Before(cutoff) {
				fail("cutoff_emit_timestamp before CUTOFF_UTC")
			}
			if !in.FreezeUTC.IsZero() {
				if in.FreezeUTC.UTC().Before(cutoff) {
					fail("FREEZE_UTC before CUTOFF_UTC")
				}
				if !in.CutoffEmit.IsZero() && in.FreezeUTC.UTC().Before(in.CutoffEmit.UTC()) {
					fail("FREEZE_UTC before cutoff_emit_timestamp")
				}
				if !in.PriorDecUTC.IsZero() && in.FreezeUTC.UTC().Before(in.PriorDecUTC.UTC()) {
					fail("FREEZE_UTC before prior DECISION_UTC")
				}
			}
			minDec := cutoff.Add(time.Minute)
			if !in.CutoffEmit.IsZero() && MinuteEnd(in.CutoffEmit).After(minDec) {
				minDec = MinuteEnd(in.CutoffEmit)
			}
			if !in.FreezeUTC.IsZero() {
				if ft := in.FreezeUTC.UTC().Truncate(time.Minute); ft.After(minDec) {
					minDec = ft
				}
			}
			if !in.DecisionUTC.IsZero() && decUTC.Before(minDec) {
				fail("DECISION_UTC below freeze/cutoff bound")
			}
			if byEnd[cutoff].LateTotal != 0 {
				fail("late_total > 0")
				lateFailed = true
			}
		}
	}
	if decAligned {
		dec, ok := byEnd[decUTC]
		if !ok {
			fail("missing DECISION_UTC line")
		} else {
			if dec.InFlight != 0 {
				fail("DECISION_UTC in_flight > 0")
			}
			if dec.LateTotal != 0 && !lateFailed {
				fail("late_total > 0")
			}
		}
	}

	rowsByEnd := make(map[time.Time][]BucketRow, len(in.BucketRows))
	for _, row := range in.BucketRows {
		if row.IntervalEnd == nil {
			fail("null bucket column: interval_end")
		}
		if row.Fprint == nil {
			fail("null bucket column: fprint")
		}
		if row.TransactionTag == nil {
			fail("null bucket column: transaction_tag")
		} else if *row.TransactionTag != CommitTransactionTag {
			fail("unexpected bucket transaction_tag: " + *row.TransactionTag)
		}
		if row.AttemptCount == nil {
			fail("null bucket column: attempt_count")
		}
		if row.CommitAttemptCount == nil {
			fail("null bucket column: commit_attempt_count")
		}
		if row.CommitAbortCount == nil {
			fail("null bucket column: commit_abort_count")
		}
		if row.CommitRetryCount == nil {
			fail("null bucket column: commit_retry_count")
		}
		if row.CommitFailedPrecond == nil {
			fail("null bucket column: commit_failed_precondition_count")
		} else if *row.CommitFailedPrecond < 0 {
			fail("invalid commit_failed_precondition_count")
		}
		if row.AvgBytes == nil {
			fail("null bucket column: avg_bytes")
		} else if math.IsNaN(*row.AvgBytes) || math.IsInf(*row.AvgBytes, 0) || *row.AvgBytes < 0 {
			fail("invalid avg_bytes")
		}
		if row.AvgParticipants == nil {
			fail("null bucket column: avg_participants")
		} else if math.IsNaN(*row.AvgParticipants) || math.IsInf(*row.AvgParticipants, 0) || *row.AvgParticipants < 0 {
			fail("invalid avg_participants")
		}
		if row.AvgCommitLatencySeconds == nil {
			fail("null bucket column: avg_commit_latency_seconds")
		} else if math.IsNaN(*row.AvgCommitLatencySeconds) || math.IsInf(*row.AvgCommitLatencySeconds, 0) || *row.AvgCommitLatencySeconds < 0 {
			fail("invalid avg_commit_latency_seconds")
		}
		if row.IntervalEnd != nil {
			k := row.IntervalEnd.UTC()
			rowsByEnd[k] = append(rowsByEnd[k], row)
		}
	}

	var totalSucc, totalTransactions, totalRetries, shapeCharged, shapeReturn int64
	// The bucket before, if one of its commits is for this one to make up.
	type openEdge struct {
		written *big.Rat
		est     int64
	}
	var open *openEdge
	if windowValid {
		for bEnd := startUTC.Add(10 * time.Minute); !bEnd.After(endUTC); bEnd = bEnd.Add(10 * time.Minute) {
			var bSucc, bInv, bEstBytes int64
			bucketComplete, exact := true, true
			add := func(total *int64, v int64) {
				if sum, ok := sumChecked(*total, v); ok {
					*total = sum
				} else {
					exact = false
				}
			}
			for end := bEnd.Add(-9 * time.Minute); !end.After(bEnd); end = end.Add(time.Minute) {
				tl, ok := byEnd[end]
				if !ok {
					bucketComplete = false
					continue
				}
				add(&bSucc, tl.Successes)
				if tl.Skipped == math.MinInt64 {
					exact = false
				} else {
					add(&bInv, tl.Attempts)
					add(&bInv, -tl.Skipped)
				}
				add(&bEstBytes, tl.EstBytesSum)
				add(&shapeCharged, tl.ShapeChargedAccounting)
				add(&shapeReturn, tl.ShapeReturnHeavy)
			}
			if !bucketComplete {
				fail("incomplete bucket " + bEnd.Format(time.RFC3339))
				continue
			}
			add(&totalSucc, bSucc)
			if !exact {
				fail("counter overflow in bucket " + bEnd.Format(time.RFC3339))
				continue
			}
			rows := rowsByEnd[bEnd]
			if len(rows) > 1 {
				fail("duplicate bucket row for " + bEnd.Format(time.RFC3339))
				continue
			}
			var attempts, commits, aborts, retries int64
			var avgBytes float64
			if len(rows) == 0 {
				if bInv > 0 {
					fail("missing bucket row for " + bEnd.Format(time.RFC3339))
					continue
				}
			} else {
				row := rows[0]
				if row.AttemptCount == nil || row.CommitAttemptCount == nil || row.CommitAbortCount == nil || row.CommitRetryCount == nil ||
					row.AvgBytes == nil || math.IsNaN(*row.AvgBytes) || math.IsInf(*row.AvgBytes, 0) {
					continue // reported above
				}
				attempts, commits, aborts, retries = *row.AttemptCount, *row.CommitAttemptCount, *row.CommitAbortCount, *row.CommitRetryCount
				avgBytes = *row.AvgBytes
			}
			// Aborts and retries balance in the bucket. So, without the retries,
			// Spanner's count is of the transactions the node asked for, and a
			// bucket with any attempts has a first one.
			if bInv < 0 || retries < 0 || attempts < retries || attempts == retries && attempts > 0 ||
				aborts != retries || commits < attempts-retries || commits > attempts {
				fail("inconsistent bucket counts for " + bEnd.Format(time.RFC3339))
				continue
			}
			transactions := attempts - retries
			add(&totalTransactions, transactions)
			add(&totalRetries, retries)
			if !exact {
				fail("counter overflow in bucket " + bEnd.Format(time.RFC3339))
				continue
			}
			if retries > max(3, transactions/20) {
				fail("retries exceed 5% of transactions in bucket " + bEnd.Format(time.RFC3339))
			}
			avg := new(big.Rat).SetFloat64(avgBytes)
			written := new(big.Rat).Mul(avg, big.NewRat(attempts, 1))
			fits := func(bytes *big.Rat, est int64) {
				if bytes.Cmp(big.NewRat(est, 1)) > 0 {
					fail("avg_bytes exceeds estimate")
				}
			}
			fits(written, bEstBytes)
			if bSucc > 0 {
				fits(avg.Mul(avg, big.NewRat(bSucc, 1)), bEstBytes)
			}
			// The node counts a commit by its commit timestamp and Spanner when it
			// completes. So one under way at an edge can be missing from its bucket
			// and extra in the next, and the two are then reconciled together.
			// Any other difference holds.
			was := open
			open = nil
			last := byEnd[bEnd]
			switch diff := transactions - bInv; {
			case was == nil && diff == 0:
			case was != nil && diff == 1 && bInv > 0:
				// Whatever that commit wrote is in this bucket's bytes, so with them
				// the bucket it left has all of its own.
				fits(was.written.Add(was.written, written), was.est)
			case was == nil && diff == -1 && last.Successes > 0 && bEnd.Before(endUTC):
				// Any of the last minute's may be the commit that left, so the rest
				// must fit without the largest estimate.
				fits(written, bEstBytes-last.EstBytesMax)
				open = &openEdge{written: written, est: bEstBytes}
			default:
				fail("bucket count mismatch at " + bEnd.Format(time.RFC3339))
			}
		}
	}
	// Healthy auditors retry under 1 commit in 200 over an hour.
	if totalRetries > totalTransactions/50 {
		fail("retries exceed 2% of transactions in the window")
	}
	if totalSucc == 0 {
		fail("zero active buckets")
	}
	var missingShapes []string
	if shapeCharged == 0 {
		missingShapes = append(missingShapes, "shape_charged_accounting")
	}
	if shapeReturn == 0 {
		missingShapes = append(missingShapes, "shape_return_heavy")
	}
	if len(missingShapes) > 0 {
		if !windowValid || endUTC.Sub(startUTC) < QuietWindowCap {
			fail("missing live-gate shape: " + strings.Join(missingShapes, ","))
		} else {
			notObserved = missingShapes
			if !in.NotObservedRecorded {
				fail("missing not observed record for " + strings.Join(missingShapes, ","))
			}
		}
	}
	return done()
}

// sumChecked adds int64 counters exactly, reporting false if any partial
// sum leaves the int64 range (Go's signed addition would wrap).
func sumChecked(vals ...int64) (int64, bool) {
	var sum int64
	for _, v := range vals {
		next := sum + v
		if (v > 0 && next < sum) || (v < 0 && next > sum) {
			return 0, false
		}
		sum = next
	}
	return sum, true
}
