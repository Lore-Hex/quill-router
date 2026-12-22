package auditor

import (
	"fmt"
	"math"
	"slices"
	"strings"
	"time"
)

// SustainedCommitFailurePeriods is the number of consecutive aligned 1-minute
// tally periods with non-local commit failures required before
// AlertCommitFailuresRepeated fires.
const SustainedCommitFailurePeriods = 3

const (
	canaryManifestHolds  = 100
	canaryReturnHeavyOps = 5
)

// Tally is one UTC minute bucket of auditor commit accounting and point-in-time
// gauges at emission.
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
	DrainSettleSeq0        int64
	DrainSettleSeq1        int64
	DrainSettleSeq2To9     int64
	DrainSettleSeq10Plus   int64

	nonLocalFailures int64
}

type drainSeqCounts struct {
	seq0, seq1, seq2To9, seq10Plus int64
}

func (c *drainSeqCounts) record(seq int64) {
	switch {
	case seq <= 0:
		c.seq0++
	case seq == 1:
		c.seq1++
	case seq <= 9:
		c.seq2To9++
	default:
		c.seq10Plus++
	}
}

func (c *drainSeqCounts) add(other drainSeqCounts) {
	c.seq0 += other.seq0
	c.seq1 += other.seq1
	c.seq2To9 += other.seq2To9
	c.seq10Plus += other.seq10Plus
}

type attemptRecord struct {
	attempts               int64
	successes              int64
	failures               int64
	skipped                int64
	failureClass           string
	nonLocal               bool
	statsCallbacks         int64
	statsMissingCallbacks  int64
	statsNil               int64
	underestimates         int64
	acceptedEntries        int64
	committedLeases        int64
	refusals               int64
	malformed              int64
	batchLen               int
	elapsedMs              int64
	estBytes               int64
	estMut                 int64
	actualMut              int64
	shapeManifest100       int64
	shapeChargedAccounting int64
	shapeReturnHeavy       int64
	drainSettleSeq         drainSeqCounts
}

// minuteEnd returns the exclusive UTC end boundary of the 1-minute window
// containing t.
func minuteEnd(t time.Time) time.Time {
	return t.UTC().Truncate(time.Minute).Add(time.Minute)
}

func satAdd64(a, b int64) int64 {
	if b <= 0 {
		return a
	}
	if a > math.MaxInt64-b {
		return math.MaxInt64
	}
	return a + b
}

func clampInt64(v, lo, hi int64) int64 {
	return min(hi, max(lo, v))
}

// FormatFailureClasses returns "none" when m carries no positive counts, or a
// sorted comma-separated list of Class:count entries with no spaces.
func FormatFailureClasses(m map[string]int64) string {
	if len(m) == 0 {
		return "none"
	}
	keys := make([]string, 0, len(m))
	for k, v := range m {
		if v > 0 {
			keys = append(keys, k)
		}
	}
	if len(keys) == 0 {
		return "none"
	}
	slices.Sort(keys)
	var b strings.Builder
	for i, k := range keys {
		if i > 0 {
			b.WriteByte(',')
		}
		fmt.Fprintf(&b, "%s:%d", k, m[k])
	}
	return b.String()
}

// Line formats the exact 34-field single-line auditor summary emitted to the
// process journal.
func (t Tally) Line() string {
	return fmt.Sprintf(
		"fastpath auditor: window_end=%s period_s=%d rounds=%d attempts=%d successes=%d failures=%d skipped=%d "+
			"failure_classes=%s stats_callbacks=%d stats_missing_callbacks=%d stats_nil=%d underestimates=%d "+
			"late_attempts=%d late_total=%d in_flight=%d accepted_entries=%d committed_leases=%d refusals=%d "+
			"malformed=%d pending_count=%d pending_bytes=%d oldest_delivery_age_ms=%d max_batch=%d max_batch_ms=%d "+
			"max_round_ms=%d est_bytes_sum=%d est_bytes_max=%d est_mut_sum=%d est_mut_max=%d actual_mut_sum=%d "+
			"actual_mut_max=%d shape_manifest_100=%d shape_charged_accounting=%d shape_return_heavy=%d",
		t.WindowEnd.UTC().Format(time.RFC3339), t.PeriodSeconds, t.Rounds, t.Attempts, t.Successes, t.Failures,
		t.Skipped, FormatFailureClasses(t.FailureClasses), t.StatsCallbacks, t.StatsMissingCallbacks, t.StatsNil,
		t.Underestimates, t.LateAttempts, t.LateTotal, t.InFlight, t.AcceptedEntries, t.CommittedLeases, t.Refusals,
		t.Malformed, t.PendingCount, t.PendingBytes, t.OldestDeliveryAgeMs, t.MaxBatch, t.MaxBatchMs, t.MaxRoundMs,
		t.EstBytesSum, t.EstBytesMax, t.EstMutSum, t.EstMutMax, t.ActualMutSum, t.ActualMutMax,
		t.ShapeManifest100, t.ShapeChargedAccounting, t.ShapeReturnHeavy,
	)
}

// DrainSettleSeqLine formats the minute count of drain-log settles decided by
// the auditor, grouped by each hold's last gateway heartbeat sequence class.
// Its prefix omits "auditor" so prefix filters for the auditor summary line
// do not match it.
func (t Tally) DrainSettleSeqLine() string {
	return fmt.Sprintf(
		"fastpath drain_settle_seq: window_end=%s period_s=%d seq_0=%d seq_1=%d seq_2_9=%d seq_10p=%d",
		t.WindowEnd.UTC().Format(time.RFC3339), t.PeriodSeconds,
		t.DrainSettleSeq0, t.DrainSettleSeq1, t.DrainSettleSeq2To9, t.DrainSettleSeq10Plus,
	)
}

func (rt *Runtime) bucketLocked(end time.Time) *Tally {
	if rt.buckets == nil {
		rt.buckets = map[time.Time]*Tally{}
	}
	b := rt.buckets[end]
	if b == nil {
		b = &Tally{WindowEnd: end}
		rt.buckets[end] = b
	}
	return b
}

func (rt *Runtime) beginAttempt() {
	rt.tallyMu.Lock()
	rt.inFlight++
	rt.tallyMu.Unlock()
}

func (rt *Runtime) recordAttempt(wantEnd time.Time, rec attemptRecord) {
	wantEnd = wantEnd.UTC()
	rt.tallyMu.Lock()
	defer rt.tallyMu.Unlock()
	rt.inFlight--
	end := wantEnd
	late := false
	if !rt.lastEmittedEnd.IsZero() && !wantEnd.After(rt.lastEmittedEnd) {
		end = rt.lastEmittedEnd.Add(time.Minute)
		late = true
	}
	b := rt.bucketLocked(end)
	b.Attempts += rec.attempts
	b.Successes += rec.successes
	b.Failures += rec.failures
	b.Skipped += rec.skipped
	if rec.failures > 0 && rec.failureClass != "" {
		if b.FailureClasses == nil {
			b.FailureClasses = map[string]int64{}
		}
		b.FailureClasses[rec.failureClass] += rec.failures
	}
	if rec.nonLocal {
		b.nonLocalFailures += rec.failures
	}
	b.StatsCallbacks += rec.statsCallbacks
	b.StatsMissingCallbacks += rec.statsMissingCallbacks
	b.StatsNil += rec.statsNil
	b.Underestimates += rec.underestimates
	if late {
		b.LateAttempts++
		rt.lateTotal++
	}
	b.AcceptedEntries += rec.acceptedEntries
	b.CommittedLeases += rec.committedLeases
	b.Refusals += rec.refusals
	b.Malformed += rec.malformed
	b.MaxBatch = max(b.MaxBatch, int64(rec.batchLen))
	b.MaxBatchMs = max(b.MaxBatchMs, rec.elapsedMs)
	b.EstBytesSum = satAdd64(b.EstBytesSum, rec.estBytes)
	b.EstBytesMax = max(b.EstBytesMax, rec.estBytes)
	b.EstMutSum = satAdd64(b.EstMutSum, rec.estMut)
	b.EstMutMax = max(b.EstMutMax, rec.estMut)
	b.ActualMutSum = satAdd64(b.ActualMutSum, rec.actualMut)
	b.ActualMutMax = max(b.ActualMutMax, rec.actualMut)
	b.ShapeManifest100 += rec.shapeManifest100
	b.ShapeChargedAccounting += rec.shapeChargedAccounting
	b.ShapeReturnHeavy += rec.shapeReturnHeavy
	b.DrainSettleSeq0 += rec.drainSettleSeq.seq0
	b.DrainSettleSeq1 += rec.drainSettleSeq.seq1
	b.DrainSettleSeq2To9 += rec.drainSettleSeq.seq2To9
	b.DrainSettleSeq10Plus += rec.drainSettleSeq.seq10Plus
}

func (rt *Runtime) recordRound(wantEnd time.Time, tookMs int64) {
	wantEnd = wantEnd.UTC()
	rt.tallyMu.Lock()
	defer rt.tallyMu.Unlock()
	end := wantEnd
	if !rt.lastEmittedEnd.IsZero() && !wantEnd.After(rt.lastEmittedEnd) {
		end = rt.lastEmittedEnd.Add(time.Minute)
	}
	b := rt.bucketLocked(end)
	b.Rounds++
	b.MaxRoundMs = max(b.MaxRoundMs, max(0, tookMs))
}

// PendingSnapshot returns a non-destructive point-in-time snapshot of retained
// unacknowledged deliveries without locking tallyMu or any per-lease mutex.
func (rt *Runtime) PendingSnapshot(now time.Time) (count, bytes, oldestAgeMs int64) {
	count = rt.pendingCount.Load()
	bytes = rt.pendingBytes.Load()
	var oldest int64
	rt.mu.Lock()
	for _, h := range rt.leases {
		if ts := h.oldestReceivedUnixNano.Load(); ts > 0 && (oldest == 0 || ts < oldest) {
			oldest = ts
		}
	}
	rt.mu.Unlock()
	if oldest > 0 {
		oldestAgeMs = max(0, now.Sub(time.Unix(0, oldest)).Milliseconds())
	}
	return count, bytes, oldestAgeMs
}

// InitTally anchors the emitted minute sequence to startedAt and returns the
// startup-partial minute's window_end. Call synchronously before starting Run
// and the tally emitter goroutine.
func (rt *Runtime) InitTally(startedAt time.Time) time.Time {
	s := startedAt.UTC()
	rt.tallyMu.Lock()
	rt.lastEmittedEnd = s.Truncate(time.Minute)
	rt.tallyMu.Unlock()
	return minuteEnd(s)
}

// TakeTally atomically removes the bucket for windowEnd, advances
// lastEmittedEnd, updates the sustained non-local failure streak when
// recordStreak is true, emits AlertCommitFailuresRepeated outside tallyMu if
// triggered, and populates point-in-time pending gauges.
func (rt *Runtime) TakeTally(windowEnd, now time.Time, periodS int64, recordStreak bool) Tally {
	end := windowEnd.UTC()
	rt.tallyMu.Lock()
	var out Tally
	if b, ok := rt.buckets[end]; ok {
		out = *b
		delete(rt.buckets, end)
	}
	out.WindowEnd = end
	out.PeriodSeconds = periodS
	if rt.lastEmittedEnd.IsZero() || end.After(rt.lastEmittedEnd) {
		rt.lastEmittedEnd = end
	}
	out.LateTotal = rt.lateTotal
	out.InFlight = rt.inFlight
	var alertSubject string
	if recordStreak {
		switch {
		case out.nonLocalFailures > 0:
			rt.failStreak++
			if rt.failStreak >= SustainedCommitFailurePeriods {
				alertSubject = fmt.Sprintf("periods=%d classes=%s", rt.failStreak, FormatFailureClasses(out.FailureClasses))
			}
		case out.Successes > 0:
			rt.failStreak = 0
		}
	}
	rt.tallyMu.Unlock()
	if alertSubject != "" {
		rt.cfg.Alert(alertSubject, AlertCommitFailuresRepeated)
	}
	out.PendingCount, out.PendingBytes, out.OldestDeliveryAgeMs = rt.PendingSnapshot(now)
	return out
}

// FlushTally drains every un-emitted minute from lastEmittedEnd + 1m through
// minuteEnd(now) plus any remaining sorted bucket keys, without updating the
// sustained failure streak or acquiring any per-lease mutex.
func (rt *Runtime) FlushTally(now, startedAt time.Time) []Tally {
	nowUTC := now.UTC()
	startedUTC := startedAt.UTC()
	hasStart := !startedAt.IsZero()
	var startupEnd time.Time
	if hasStart {
		startupEnd = minuteEnd(startedUTC)
	}
	nowEnd := minuteEnd(nowUTC)

	rt.tallyMu.Lock()
	seen := map[time.Time]bool{}
	var ends []time.Time
	addEnd := func(end time.Time) {
		if !seen[end] {
			seen[end] = true
			ends = append(ends, end)
		}
	}
	switch {
	case !rt.lastEmittedEnd.IsZero():
		for end := rt.lastEmittedEnd.Add(time.Minute); !end.After(nowEnd); end = end.Add(time.Minute) {
			addEnd(end)
		}
	case hasStart:
		for end := startupEnd; !end.After(nowEnd); end = end.Add(time.Minute) {
			addEnd(end)
		}
	case !now.IsZero():
		addEnd(nowEnd)
	}
	for end := range rt.buckets {
		addEnd(end.UTC())
	}
	slices.SortFunc(ends, time.Time.Compare)

	out := make([]Tally, 0, len(ends))
	for _, end := range ends {
		var t Tally
		if b, ok := rt.buckets[end]; ok {
			t = *b
			delete(rt.buckets, end)
		}
		t.WindowEnd = end
		isStartup := hasStart && end.Equal(startupEnd)
		isTruncated := nowUTC.Before(end)
		if !isStartup && !isTruncated {
			t.PeriodSeconds = 60
		} else {
			winStart := end.Add(-time.Minute)
			if hasStart && startedUTC.After(winStart) {
				winStart = startedUTC
			}
			winEnd := end
			if nowUTC.Before(winEnd) {
				winEnd = nowUTC
			}
			t.PeriodSeconds = clampInt64(int64(winEnd.Sub(winStart).Seconds()), 0, 59)
		}
		t.LateTotal = rt.lateTotal
		t.InFlight = rt.inFlight
		if rt.lastEmittedEnd.IsZero() || end.After(rt.lastEmittedEnd) {
			rt.lastEmittedEnd = end
		}
		out = append(out, t)
	}
	rt.tallyMu.Unlock()

	count, bytes, oldestAgeMs := rt.PendingSnapshot(nowUTC)
	for i := range out {
		out[i].PendingCount = count
		out[i].PendingBytes = bytes
		out[i].OldestDeliveryAgeMs = oldestAgeMs
	}
	return out
}
