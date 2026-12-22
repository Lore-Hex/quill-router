package owner

import (
	"bytes"
	"context"
	"errors"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

func checkHold(t *testing.T, label string, got, want *HeartbeatHold) {
	t.Helper()
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("%s: hold = %+v, want %+v", label, got, want)
	}
}

// TestHeartbeatRulesAtTheirEdges checks all three shared rules at their edges
// for both heartbeats and checks, their precedence, and non-rule refusals.
func TestHeartbeatRulesAtTheirEdges(t *testing.T) {
	ctx := context.Background()
	base := record.Counts{
		CacheCreationInputTokens: 10,
		CacheReadInputTokens:     20,
		InputTokens:              30,
		OutputTokens:             40,
		PriceTierInputTokens:     50,
		ReasoningTokens:          60,
	}

	// Rule 2: a hold's first heartbeat must be sequence 1, with or without counts.
	for _, withCounts := range []bool{true, false} {
		for _, badSeq := range []int64{0, 2, 5} {
			f := newFixture(t, 1000, nil, func(c *Config) { c.RecordFullHeartbeat = true })
			a := f.admit(t, 100, true)
			hb := HeartbeatOf{GatewaySeq: badSeq, Hash: sum("bad"), Usage: 70, Running: 999}
			if withCounts {
				hb.Counts, hb.Endpoint = base.Clone(), "ep-1"
			}
			for _, check := range []bool{false, true} {
				hb.Check = check
				res, err := f.lease.HeartbeatWith(ctx, a, hb)
				if !errors.Is(err, ErrRejected) || !errors.Is(err, ErrEndpointMismatch) {
					t.Fatalf("first seq=%d withCounts=%v check=%v: err=%v, want ErrEndpointMismatch/ErrRejected", badSeq, withCounts, check, err)
				}
				checkHold(t, "first seq mismatch", res.Hold, &HeartbeatHold{Before: 0, Rule: RuleEndpointMismatch})
			}
		}
	}

	// Accept seq 1 and seq 2 with counts and endpoint, then test all edges.
	f := newFixture(t, 1000, nil, func(c *Config) { c.RecordFullHeartbeat = true })
	a := f.admit(t, 100, true)
	res1, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("h1"), Usage: 70, Running: 10, Basis: []byte("terms"),
		Counts: base.Clone(), Endpoint: "ep-1",
	})
	if err != nil {
		t.Fatalf("seq 1: %v", err)
	}
	checkHold(t, "seq 1", res1.Hold, &HeartbeatHold{Before: 0, Counts: base.Clone(), Endpoint: "ep-1"})

	// Equal counts and same endpoint pass on seq 2.
	res2, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("h2"), Usage: 70, Running: 10, Echoed: res1.Deadline,
		Counts: base.Clone(), Endpoint: "ep-1",
	})
	if err != nil {
		t.Fatalf("seq 2 equal counts: %v", err)
	}
	checkHold(t, "seq 2 equal counts", res2.Hold, &HeartbeatHold{Before: 1, Counts: base.Clone(), Endpoint: "ep-1"})

	// Rule 1: lower sequence and same sequence with another hash are stale_seq,
	// taking precedence over endpoint_mismatch and usage_regression.
	lowerCounts := record.Counts{}
	for _, tc := range []struct {
		name string
		hb   HeartbeatOf
	}{
		{"lower_seq", HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 0, Running: 999, Counts: lowerCounts.Clone(), Endpoint: "ep-2"}},
		{"zero_seq", HeartbeatOf{GatewaySeq: 0, Hash: sum("h0"), Usage: 0, Running: 999, Counts: lowerCounts.Clone(), Endpoint: "ep-2"}},
		{"same_seq_diff_hash", HeartbeatOf{GatewaySeq: 2, Hash: sum("other"), Usage: 0, Running: 999, Counts: lowerCounts.Clone(), Endpoint: "ep-2"}},
		{"same_seq_short_hash", HeartbeatOf{GatewaySeq: 2, Hash: []byte("short"), Usage: 70, Running: 10, Counts: base.Clone(), Endpoint: "ep-1"}},
	} {
		for _, check := range []bool{false, true} {
			hb := tc.hb
			hb.Check = check
			res, err := f.lease.HeartbeatWith(ctx, a, hb)
			if !errors.Is(err, ErrStale) {
				t.Fatalf("%s check=%v: err=%v, want ErrStale", tc.name, check, err)
			}
			checkHold(t, tc.name, res.Hold, &HeartbeatHold{Before: 2, Rule: RuleStaleSeq})
		}
	}

	// Rule 1 replay: same sequence and same hash is accepted.
	replayRes, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("h2"), Usage: 70, Running: 10, Echoed: res1.Deadline,
		Counts: base.Clone(), Endpoint: "ep-1",
	})
	if err != nil || !replayRes.Deadline.Equal(res2.Deadline) {
		t.Fatalf("replay heartbeat: %+v %v", replayRes, err)
	}
	checkHold(t, "replay heartbeat", replayRes.Hold, &HeartbeatHold{Before: 2, Counts: base.Clone(), Endpoint: "ep-1"})
	checkReplay, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("h2"), Usage: 70, Running: 0, Counts: base.Clone(), Endpoint: "ep-1", Check: true,
	})
	if err != nil || !checkReplay.Deadline.IsZero() {
		t.Fatalf("replay check: %+v %v", checkReplay, err)
	}
	checkHold(t, "replay check", checkReplay.Hold, &HeartbeatHold{Before: 2})

	// Rule 2: later heartbeat with another endpoint is endpoint_mismatch,
	// taking precedence over usage_regression and non-rule checks.
	for _, check := range []bool{false, true} {
		res, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
			GatewaySeq: 3, Hash: []byte("bad"), Usage: 0, Running: 999,
			Counts: lowerCounts.Clone(), Endpoint: "ep-2", Check: check,
		})
		if !errors.Is(err, ErrRejected) || !errors.Is(err, ErrEndpointMismatch) {
			t.Fatalf("endpoint mismatch check=%v: err=%v, want ErrEndpointMismatch", check, err)
		}
		checkHold(t, "endpoint mismatch", res.Hold, &HeartbeatHold{Before: 2, Rule: RuleEndpointMismatch})
	}

	// Rule 3: one lower in each of the six counts individually, or one lower in Usage,
	// is usage_regression, taking precedence over non-rule checks.
	dropCount := func(mutate func(*record.Counts)) record.Counts {
		c := base
		mutate(&c)
		return c
	}
	regressionCases := []struct {
		name   string
		usage  int64
		counts record.Counts
	}{
		{"cache_creation", 70, dropCount(func(c *record.Counts) { c.CacheCreationInputTokens-- })},
		{"cache_read", 70, dropCount(func(c *record.Counts) { c.CacheReadInputTokens-- })},
		{"input", 70, dropCount(func(c *record.Counts) { c.InputTokens-- })},
		{"output", 70, dropCount(func(c *record.Counts) { c.OutputTokens-- })},
		{"price_tier", 70, dropCount(func(c *record.Counts) { c.PriceTierInputTokens-- })},
		{"reasoning", 70, dropCount(func(c *record.Counts) { c.ReasoningTokens-- })},
		{"usage_scalar", 69, base},
	}
	for _, tc := range regressionCases {
		for _, check := range []bool{false, true} {
			res, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
				GatewaySeq: 3, Hash: []byte("bad"), Usage: tc.usage, Running: 999,
				Counts: tc.counts.Clone(), Endpoint: "ep-1", Check: check,
			})
			if !errors.Is(err, ErrRejected) || !errors.Is(err, ErrUsageRegression) {
				t.Fatalf("regression %s check=%v: err=%v, want ErrUsageRegression", tc.name, check, err)
			}
			checkHold(t, "regression "+tc.name, res.Hold, &HeartbeatHold{Before: 2, Rule: RuleUsageRegression})
		}
	}

	// Non-rule refusals on an open hold carry Hold with Before and no Rule.
	for _, tc := range []struct {
		name string
		auth string
		hb   HeartbeatOf
		want int64
	}{
		{"missing_basis", f.admit(t, 100, true), HeartbeatOf{GatewaySeq: 1, Hash: sum("b"), Usage: 1, Running: 1}, 0},
		{"charge_above_hold", a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 70, Running: 101, Echoed: res2.Deadline, Counts: base.Clone(), Endpoint: "ep-1"}, 2},
		{"short_hash", a, HeartbeatOf{GatewaySeq: 3, Hash: []byte("short"), Usage: 70, Running: 10, Echoed: res2.Deadline, Counts: base.Clone(), Endpoint: "ep-1"}, 2},
		{"missing_echo", a, HeartbeatOf{GatewaySeq: 3, Hash: sum("h3"), Usage: 70, Running: 10, Counts: base.Clone(), Endpoint: "ep-1"}, 2},
		{"non_stream", f.admit(t, 100, false), HeartbeatOf{GatewaySeq: 1, Hash: sum("ns"), Usage: 1, Running: 1, Basis: []byte("t")}, 0},
	} {
		res, err := f.lease.HeartbeatWith(ctx, tc.auth, tc.hb)
		if !errors.Is(err, ErrRejected) || errors.Is(err, ErrEndpointMismatch) || errors.Is(err, ErrUsageRegression) {
			t.Fatalf("non-rule %s: err=%v, want plain ErrRejected", tc.name, err)
		}
		checkHold(t, "non-rule "+tc.name, res.Hold, &HeartbeatHold{Before: tc.want})
	}

	// Hold without counts/endpoint and heartbeat without counts/endpoint are
	// held to the remaining rules alone.
	legacy := f.admit(t, 100, true)
	ld1, err := f.lease.HeartbeatWith(ctx, legacy, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("l1"), Usage: 20, Running: 10, Basis: []byte("terms"),
	})
	if err != nil {
		t.Fatalf("legacy seq 1: %v", err)
	}
	checkHold(t, "legacy seq 1", ld1.Hold, &HeartbeatHold{Before: 0})
	// Usage regression still applies when hold keeps no counts.
	res, err := f.lease.HeartbeatWith(ctx, legacy, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("l2"), Usage: 19, Running: 10, Echoed: ld1.Deadline,
		Counts: base.Clone(), Endpoint: "ep-any",
	})
	if !errors.Is(err, ErrUsageRegression) {
		t.Fatalf("legacy usage regression: %v", err)
	}
	checkHold(t, "legacy usage regression", res.Hold, &HeartbeatHold{Before: 1, Rule: RuleUsageRegression})
	// Populating counts/endpoint on seq 2 succeeds because hold kept none.
	ld2, err := f.lease.HeartbeatWith(ctx, legacy, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("l2"), Usage: 20, Running: 10, Echoed: ld1.Deadline,
		Counts: base.Clone(), Endpoint: "ep-any",
	})
	if err != nil {
		t.Fatalf("legacy seq 2 with counts: %v", err)
	}
	checkHold(t, "legacy seq 2 with counts", ld2.Hold, &HeartbeatHold{Before: 1, Counts: base.Clone(), Endpoint: "ep-any"})
	// Next heartbeat without counts/endpoint is held to seq and usage alone.
	res, err = f.lease.HeartbeatWith(ctx, legacy, HeartbeatOf{
		GatewaySeq: 3, Hash: sum("l3"), Usage: 19, Running: 10, Echoed: ld2.Deadline,
	})
	if !errors.Is(err, ErrUsageRegression) {
		t.Fatalf("no-counts hb usage regression: %v", err)
	}
	checkHold(t, "no-counts hb usage regression", res.Hold, &HeartbeatHold{Before: 2, Rule: RuleUsageRegression})
	ld3, err := f.lease.HeartbeatWith(ctx, legacy, HeartbeatOf{
		GatewaySeq: 3, Hash: sum("l3"), Usage: 20, Running: 10, Echoed: ld2.Deadline,
	})
	if err != nil {
		t.Fatalf("no-counts hb seq 3: %v", err)
	}
	checkHold(t, "no-counts hb seq 3", ld3.Hold, &HeartbeatHold{Before: 2})

	// Thin wrapper Heartbeat returns the same error semantics.
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
		GatewaySeq: 3, Hash: sum("w"), Usage: 70, Running: 10, Echoed: res2.Deadline,
		Counts: base.Clone(), Endpoint: "ep-wrong",
	}); !errors.Is(err, ErrRejected) {
		t.Fatalf("wrapper endpoint mismatch: %v, want ErrRejected", err)
	}
}

// TestRefusedHeartbeatChangesNothing verifies that every refusal leaves the
// hold and the lease untouched so the next valid heartbeat is accepted.
func TestRefusedHeartbeatChangesNothing(t *testing.T) {
	ctx := context.Background()
	f := newFixture(t, 1000, nil, func(c *Config) {
		c.RecordFullHeartbeat = true
		c.Overrun = func(int64) int64 { return 25 }
	})

	// Fresh hold: refused seq 2 and refused seq 1 without basis leave hold untouched.
	a := f.admit(t, 100, true)
	c1 := record.Counts{
		CacheCreationInputTokens: 2, CacheReadInputTokens: 3, InputTokens: 4,
		OutputTokens: 5, PriceTierInputTokens: 6, ReasoningTokens: 7,
	}
	if _, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("bad2"), Usage: 9, Running: 10, Basis: []byte("terms"),
		Counts: c1.Clone(), Endpoint: "ep-1",
	}); !errors.Is(err, ErrEndpointMismatch) {
		t.Fatalf("first seq 2: %v", err)
	}
	if _, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("nobasis"), Usage: 9, Running: 10,
		Counts: c1.Clone(), Endpoint: "ep-1",
	}); !errors.Is(err, ErrRejected) {
		t.Fatalf("first without basis: %v", err)
	}
	if b := f.lease.Books(); b.Buffer != 0 || b.NextSeq != 1 {
		t.Fatalf("refused first heartbeats mutated books: %+v", b)
	}
	if got := len(f.log.records(t, "lease-1")); got != 0 {
		t.Fatalf("refused first heartbeats published %d records", got)
	}

	// Next good seq 1 is accepted.
	res1, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("h1"), Usage: 9, Running: 10, Basis: []byte("terms"),
		Counts: c1.Clone(), Endpoint: "ep-1",
	})
	if err != nil {
		t.Fatalf("good seq 1: %v", err)
	}
	if b := f.lease.Books(); b.Buffer != 25 || b.NextSeq != 2 {
		t.Fatalf("after seq 1 books: %+v", b)
	}

	// Refuse by each rule and by non-rule checks; state must stay at seq 1 / c1 / ep-1.
	bad := []struct {
		name string
		hb   HeartbeatOf
		want error
	}{
		{"stale_seq", HeartbeatOf{GatewaySeq: 0, Hash: sum("s0"), Usage: 9, Running: 10, Counts: c1.Clone(), Endpoint: "ep-1"}, ErrStale},
		{"stale_hash", HeartbeatOf{GatewaySeq: 1, Hash: sum("diff"), Usage: 9, Running: 10, Counts: c1.Clone(), Endpoint: "ep-1"}, ErrStale},
		{"endpoint_mismatch", HeartbeatOf{GatewaySeq: 2, Hash: sum("e2"), Usage: 9, Running: 10, Echoed: res1.Deadline, Counts: c1.Clone(), Endpoint: "ep-2"}, ErrEndpointMismatch},
		{"usage_regression_count", HeartbeatOf{GatewaySeq: 2, Hash: sum("u2"), Usage: 9, Running: 10, Echoed: res1.Deadline, Counts: &record.Counts{CacheCreationInputTokens: 2, CacheReadInputTokens: 3, InputTokens: 3, OutputTokens: 5, PriceTierInputTokens: 6, ReasoningTokens: 7}, Endpoint: "ep-1"}, ErrUsageRegression},
		{"usage_regression_scalar", HeartbeatOf{GatewaySeq: 2, Hash: sum("u3"), Usage: 8, Running: 10, Echoed: res1.Deadline, Counts: c1.Clone(), Endpoint: "ep-1"}, ErrUsageRegression},
		{"over_bound", HeartbeatOf{GatewaySeq: 2, Hash: sum("o2"), Usage: 9, Running: 101, Echoed: res1.Deadline, Counts: c1.Clone(), Endpoint: "ep-1"}, ErrRejected},
		{"short_hash", HeartbeatOf{GatewaySeq: 2, Hash: []byte("x"), Usage: 9, Running: 10, Echoed: res1.Deadline, Counts: c1.Clone(), Endpoint: "ep-1"}, ErrRejected},
	}
	for _, tc := range bad {
		if _, err := f.lease.HeartbeatWith(ctx, a, tc.hb); !errors.Is(err, tc.want) {
			t.Fatalf("%s: err=%v, want %v", tc.name, err, tc.want)
		}
		gc, ge := holdPair(f.lease, a)
		checkPair(t, tc.name, gc, ge, &c1, "ep-1")
		f.lease.mu.Lock()
		seq, dl := f.lease.holds[a].gatewaySeq, f.lease.holds[a].deadline
		f.lease.mu.Unlock()
		if seq != 1 || !dl.Equal(res1.Deadline) {
			t.Fatalf("%s mutated hold: seq=%d deadline=%v", tc.name, seq, dl)
		}
		if len(f.log.records(t, "lease-1")) != 1 || f.lease.Books().NextSeq != 2 {
			t.Fatalf("%s published a record", tc.name)
		}
	}

	// Next good seq 2 is accepted, carrying c1's untouched state as Before: 1.
	c2 := record.Counts{
		CacheCreationInputTokens: 2, CacheReadInputTokens: 3, InputTokens: 10,
		OutputTokens: 12, PriceTierInputTokens: 6, ReasoningTokens: 7,
	}
	res2, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("h2"), Usage: 22, Running: 20, Echoed: res1.Deadline,
		Counts: c2.Clone(), Endpoint: "ep-1",
	})
	if err != nil {
		t.Fatalf("good seq 2: %v", err)
	}
	checkHold(t, "good seq 2", res2.Hold, &HeartbeatHold{Before: 1, Counts: c2.Clone(), Endpoint: "ep-1"})
}

// TestHeartbeatCheckChangesNothingAndAnswersLikeHeartbeat checks that Check
// logs nothing, mutates no hold or lease state, does not count in the owner's
// heartbeat tally, does not prevent first-heartbeat release, and returns Retry
// past cutoff or on a failed or handed-off lease.
func TestHeartbeatCheckChangesNothingAndAnswersLikeHeartbeat(t *testing.T) {
	ctx := context.Background()
	f, sp, _ := adoptFixture(t, func(c *Config) {
		c.RecordFullHeartbeat = true
		c.Overrun = func(int64) int64 { return 30 }
		c.FirstHeartbeat = 10 * time.Second
		c.Grace = 10 * time.Second
	})
	sp.expiry = start.Add(2 * time.Hour)
	renew(t, f)

	// Open stream with OpenHeartbeat declared: an accepted check at seq 1 must
	// not keep it from being released once FirstHeartbeat + Grace passes.
	c1 := record.Counts{InputTokens: 5, OutputTokens: 6}
	got, err := f.lease.Admit(Admission{Estimate: 100, Stream: true, Boot: boot, OpenHeartbeat: true})
	if err != nil {
		t.Fatal(err)
	}
	fresh := got.Auth
	_ = f.owner.TakeTally()
	baseRecs := len(f.log.records(t, "lease-1"))
	baseSeq := f.lease.Books().NextSeq

	// Check has no Basis and Running is not judged (0 and even above hold both pass).
	for _, running := range []int64{0, 500} {
		res, err := f.lease.HeartbeatWith(ctx, fresh, HeartbeatOf{
			GatewaySeq: 1, Hash: sum("chk1"), Usage: 11, Running: running,
			Counts: c1.Clone(), Endpoint: "ep-1", Check: true,
		})
		if err != nil || !res.Deadline.IsZero() {
			t.Fatalf("fresh check running=%d: %+v %v", running, res, err)
		}
		checkHold(t, "fresh check", res.Hold, &HeartbeatHold{Before: 0})
	}
	if got := f.owner.TakeTally().Heartbeats; got != 0 {
		t.Fatalf("checks incremented heartbeat tally to %d", got)
	}
	if b := f.lease.Books(); b.Buffer != 0 || b.NextSeq != baseSeq {
		t.Fatalf("checks changed books: %+v (want buffer 0, nextSeq %d)", b, baseSeq)
	}
	if got := len(f.log.records(t, "lease-1")); got != baseRecs {
		t.Fatalf("checks published records: %d -> %d", baseRecs, got)
	}
	f.lease.mu.Lock()
	h := f.lease.holds[fresh]
	if h.heartbeat || h.gatewaySeq != 0 || h.counts != nil || h.endpoint != "" || !h.deadline.IsZero() {
		f.lease.mu.Unlock()
		t.Fatalf("checks mutated fresh hold: %+v", h)
	}
	f.lease.mu.Unlock()

	// Advance past FirstHeartbeat + Grace: the hold must still be released.
	f.clock.advance(20 * time.Second)
	if err := f.owner.Reap(ctx); err != nil {
		t.Fatal(err)
	}
	ts := terminals(t, f)
	if len(ts) != 1 || ts[0].Auth != fresh || ts[0].Kind != record.Release {
		t.Fatalf("check prevented release: terminals=%+v", ts)
	}
	// A stream without OpenHeartbeat is still released after EndOfLife + Grace
	// even if an accepted check arrived for it.
	eolStream := f.admit(t, 100, true)
	if res, err := f.lease.HeartbeatWith(ctx, eolStream, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("eol-chk"), Usage: 1, Running: 0, Counts: c1.Clone(), Endpoint: "ep-1", Check: true,
	}); err != nil || !res.Deadline.IsZero() {
		t.Fatalf("eol stream check: %+v %v", res, err)
	}
	// Check on the now-decided hold returns ErrDecided with no Hold.
	if res, err := f.lease.HeartbeatWith(ctx, fresh, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("chk1"), Usage: 11, Check: true,
	}); !errors.Is(err, ErrDecided) || res.Hold != nil {
		t.Fatalf("check on decided hold: %+v %v", res, err)
	}

	// Check on an unknown hold returns ErrUnknownHold with no Hold.
	if res, err := f.lease.HeartbeatWith(ctx, "gwa-unknown", HeartbeatOf{
		GatewaySeq: 1, Hash: sum("u"), Usage: 1, Check: true,
	}); !errors.Is(err, ErrUnknownHold) || res.Hold != nil {
		t.Fatalf("check on unknown hold: %+v %v", res, err)
	}

	// Check on a non-stream hold returns ErrRejected with Hold{Before: 0} and no Rule.
	plain := f.admit(t, 100, false)
	if res, err := f.lease.HeartbeatWith(ctx, plain, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("p"), Usage: 1, Check: true,
	}); !errors.Is(err, ErrRejected) {
		t.Fatalf("check on non-stream: %+v %v", res, err)
	} else {
		checkHold(t, "check on non-stream", res.Hold, &HeartbeatHold{Before: 0})
	}

	// Stream with accepted seq 1: check accepted seq 2, replay seq 1, and refusals;
	// nothing on the hold, lease, log or tally may change.
	s := f.admit(t, 100, true)
	res1, err := f.lease.HeartbeatWith(ctx, s, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("s1"), Usage: 11, Running: 10, Basis: []byte("terms"),
		Counts: c1.Clone(), Endpoint: "ep-1",
	})
	if err != nil {
		t.Fatal(err)
	}
	// Mutating the returned Hold.Counts must not alias the hold's counts.
	res1.Hold.Counts.InputTokens = 99999
	gc, ge := holdPair(f.lease, s)
	checkPair(t, "hold not aliased by result", gc, ge, &c1, "ep-1")

	_ = f.owner.TakeTally()
	recsBefore := len(f.log.records(t, "lease-1"))
	booksBefore := f.lease.Books()
	f.lease.mu.Lock()
	holdBefore := *f.lease.holds[s]
	holdBefore.hash, holdBefore.boot = bytes.Clone(holdBefore.hash), bytes.Clone(holdBefore.boot)
	holdBefore.basis, holdBefore.counts = bytes.Clone(holdBefore.basis), holdBefore.counts.Clone()
	sentBefore := *holdBefore.sent
	f.lease.mu.Unlock()
	// Later than the heartbeat, so that a deadline granted anew would show.
	f.clock.advance(time.Second)
	c2 := record.Counts{InputTokens: 20, OutputTokens: 30}
	for _, c := range []struct {
		name string
		hb   HeartbeatOf
		err  error
		rule string
	}{
		{"the next", HeartbeatOf{GatewaySeq: 2, Hash: sum("s2"), Usage: 50, Counts: c2.Clone(), Endpoint: "ep-1"}, nil, ""},
		{"a replay", HeartbeatOf{GatewaySeq: 1, Hash: sum("s1"), Usage: 11, Counts: c1.Clone(), Endpoint: "ep-1"}, nil, ""},
		{"a stale one", HeartbeatOf{GatewaySeq: 1, Hash: sum("other"), Usage: 11, Counts: c1.Clone(), Endpoint: "ep-1"}, ErrStale, RuleStaleSeq},
		{"another endpoint", HeartbeatOf{GatewaySeq: 2, Hash: sum("s2"), Usage: 50, Counts: c2.Clone(), Endpoint: "ep-2"}, ErrEndpointMismatch, RuleEndpointMismatch},
		{"fewer tokens", HeartbeatOf{GatewaySeq: 2, Hash: sum("s2"), Usage: 1, Counts: c2.Clone(), Endpoint: "ep-1"}, ErrUsageRegression, RuleUsageRegression},
	} {
		c.hb.Check = true
		res, err := f.lease.HeartbeatWith(ctx, s, c.hb)
		if !errors.Is(err, c.err) || !res.Deadline.IsZero() {
			t.Fatalf("check of %s: %+v %v, want %v", c.name, res, err, c.err)
		}
		checkHold(t, "check of "+c.name, res.Hold, &HeartbeatHold{Before: 1, Rule: c.rule})
	}
	if got := f.owner.TakeTally().Heartbeats; got != 0 {
		t.Fatalf("check incremented heartbeat tally to %d", got)
	}
	if got := f.lease.Books(); got != booksBefore {
		t.Fatalf("check mutated books: %+v, want %+v", got, booksBefore)
	}
	if got := len(f.log.records(t, "lease-1")); got != recsBefore {
		t.Fatalf("check published records: %d -> %d", recsBefore, got)
	}
	gc, ge = holdPair(f.lease, s)
	checkPair(t, "check left counts intact", gc, ge, &c1, "ep-1")
	// The whole hold, with the running charge, the snapshot and the deadlines
	// that a reap of it goes by.
	f.lease.mu.Lock()
	if got := *f.lease.holds[s]; !reflect.DeepEqual(got, holdBefore) || got.running != 10 || got.gatewaySeq != 1 ||
		!got.deadline.Equal(res1.Deadline) || !reflect.DeepEqual(*got.sent, sentBefore) || !sentBefore.beforeCutoff {
		f.lease.mu.Unlock()
		t.Fatalf("a check changed the hold: %+v, was %+v", got, holdBefore)
	}
	f.lease.mu.Unlock()

	// Unadopted, failed, handed-off and past-cutoff leases all answer a check
	// with ErrRetry and no Hold, even when the check would fail a rule.
	staleCheck := HeartbeatOf{GatewaySeq: 0, Hash: sum("old"), Usage: 0, Counts: &record.Counts{}, Endpoint: "ep-2", Check: true}

	f.lease.mu.Lock()
	f.lease.unadopted = true
	f.lease.mu.Unlock()
	if res, err := f.lease.HeartbeatWith(ctx, s, staleCheck); !errors.Is(err, ErrRetry) || res.Hold != nil {
		t.Fatalf("check on unadopted lease: %+v %v", res, err)
	}
	f.lease.mu.Lock()
	f.lease.unadopted = false
	f.lease.failed = true
	f.lease.mu.Unlock()
	if res, err := f.lease.HeartbeatWith(ctx, s, staleCheck); !errors.Is(err, ErrRetry) || res.Hold != nil {
		t.Fatalf("check on failed lease: %+v %v", res, err)
	}
	f.lease.mu.Lock()
	f.lease.failed = false
	f.lease.handedOff = true
	f.lease.mu.Unlock()
	if res, err := f.lease.HeartbeatWith(ctx, s, staleCheck); !errors.Is(err, ErrRetry) || res.Hold != nil {
		t.Fatalf("check on handed-off lease: %+v %v", res, err)
	}
	f.lease.mu.Lock()
	f.lease.handedOff = false
	f.lease.mu.Unlock()

	f.clock.advance(2 * time.Hour)
	if res, err := f.lease.HeartbeatWith(ctx, s, staleCheck); !errors.Is(err, ErrRetry) || res.Hold != nil {
		t.Fatalf("check past cutoff: %+v %v", res, err)
	}
	// Renew and reap past EndOfLife + Grace: eolStream must still be released.
	sp.expiry = start.Add(4 * time.Hour)
	renew(t, f)
	if err := f.owner.Reap(ctx); err != nil {
		t.Fatal(err)
	}
	releasedEOL := false
	for _, r := range terminals(t, f) {
		if r.Auth == eolStream && r.Kind == record.Release {
			releasedEOL = true
		}
	}
	if !releasedEOL {
		t.Fatalf("check prevented end-of-life release of %s: terminals=%+v", eolStream, terminals(t, f))
	}
}

// TestHoldRulesAcrossRenewalAdoptionAndHandoff verifies that a hold's
// sequence, counts and endpoint survive renewal and drain-log adoption on its
// owner, and that a hand-off logs them for the auditor and stops the owner
// from answering further heartbeats or checks.
func TestHoldRulesAcrossRenewalAdoptionAndHandoff(t *testing.T) {
	ctx := context.Background()
	f, sp, _ := adoptFixture(t, func(c *Config) {
		c.RecordFullHeartbeat = true
		c.HeartbeatEvery = 15 * time.Minute
	})
	sp.expiry = start.Add(5 * time.Minute)
	renew(t, f)

	c1 := record.Counts{
		CacheCreationInputTokens: 1, CacheReadInputTokens: 2, InputTokens: 3,
		OutputTokens: 4, PriceTierInputTokens: 5, ReasoningTokens: 6,
	}
	adoptedAuth := f.admit(t, 100, true)
	keptAuth := f.admit(t, 100, true)
	for _, a := range []string{adoptedAuth, keptAuth} {
		if _, err := f.lease.HeartbeatWith(ctx, a, HeartbeatOf{
			GatewaySeq: 1, Hash: sum(a + "-1"), Usage: 7, Running: 10, Basis: []byte("terms"),
			Counts: c1.Clone(), Endpoint: "ep-1",
		}); err != nil {
			t.Fatal(err)
		}
	}

	// Normal renewal: the owner still enforces all three rules on keptAuth.
	sp.expiry = start.Add(10 * time.Minute)
	renew(t, f)
	if res, err := f.lease.HeartbeatWith(ctx, keptAuth, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("diff"), Usage: 7, Counts: c1.Clone(), Endpoint: "ep-1", Check: true,
	}); !errors.Is(err, ErrStale) || res.Hold == nil || res.Hold.Before != 1 || res.Hold.Rule != RuleStaleSeq {
		t.Fatalf("after renewal stale check: %+v %v", res, err)
	}
	if res, err := f.lease.HeartbeatWith(ctx, keptAuth, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("h2"), Usage: 7, Counts: c1.Clone(), Endpoint: "ep-2", Check: true,
	}); !errors.Is(err, ErrEndpointMismatch) || res.Hold == nil || res.Hold.Before != 1 || res.Hold.Rule != RuleEndpointMismatch {
		t.Fatalf("after renewal endpoint check: %+v %v", res, err)
	}
	low := c1
	low.ReasoningTokens--
	if res, err := f.lease.HeartbeatWith(ctx, keptAuth, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("h2"), Usage: 7, Counts: low.Clone(), Endpoint: "ep-1", Check: true,
	}); !errors.Is(err, ErrUsageRegression) || res.Hold == nil || res.Hold.Before != 1 || res.Hold.Rule != RuleUsageRegression {
		t.Fatalf("after renewal regression check: %+v %v", res, err)
	}

	// Advance past cutoff, renew so unadopted is set, then adopt a drain-log
	// terminal for adoptedAuth while keptAuth stays open.
	f.clock.advance(10 * time.Minute)
	f.lease.Renewed(start.Add(20 * time.Minute))
	if res, err := f.lease.HeartbeatWith(ctx, keptAuth, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("h2"), Usage: 7, Counts: c1.Clone(), Endpoint: "ep-1", Check: true,
	}); !errors.Is(err, ErrRetry) || res.Hold != nil {
		t.Fatalf("while unadopted check: %+v %v", res, err)
	}
	sp.expiry = start.Add(25 * time.Minute)
	sp.appendRow("lease-1", store.DrainRow{
		AuthorizationID: adoptedAuth,
		RecordID:        "drain-1",
		Kind:            string(record.Settle),
		Charge:          15,
		Estimate:        100,
		Digest:          sum("full-1"),
	}, f.clock.Now())
	renew(t, f)

	// adoptedAuth is now decided; keptAuth still holds seq 1, c1 and ep-1.
	if res, err := f.lease.HeartbeatWith(ctx, adoptedAuth, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("a2"), Usage: 7, Counts: c1.Clone(), Endpoint: "ep-1", Check: true,
	}); !errors.Is(err, ErrDecided) || res.Hold != nil {
		t.Fatalf("adoptedAuth after adoption: %+v %v", res, err)
	}
	if res, err := f.lease.HeartbeatWith(ctx, keptAuth, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("k2"), Usage: 7, Counts: low.Clone(), Endpoint: "ep-1", Check: true,
	}); !errors.Is(err, ErrUsageRegression) || res.Hold == nil || res.Hold.Before != 1 || res.Hold.Rule != RuleUsageRegression {
		t.Fatalf("keptAuth regression after adoption: %+v %v", res, err)
	}
	c2 := c1
	c2.OutputTokens = 10
	res2, err := f.lease.HeartbeatWith(ctx, keptAuth, HeartbeatOf{
		GatewaySeq: 2, Hash: sum("k2"), Usage: 13, Running: 15, EchoGranted: true,
		Counts: c2.Clone(), Endpoint: "ep-1",
	})
	if err != nil {
		t.Fatalf("keptAuth seq 2 after adoption: %v", err)
	}
	checkHold(t, "keptAuth seq 2 after adoption", res2.Hold, &HeartbeatHold{Before: 1, Counts: c2.Clone(), Endpoint: "ep-1"})

	// Hand-off writes seq 2, c2 and ep-1 for the auditor and releases the lease;
	// no further heartbeat or check is taken on this owner.
	if err := f.owner.Handoff(ctx); err != nil {
		t.Fatal(err)
	}
	chunks, _ := handoffRecords(t, f)
	if len(chunks) != 1 || len(chunks[0].Holds) != 1 {
		t.Fatalf("handoff chunks: %+v", chunks)
	}
	snap := chunks[0].Holds[0].Snapshot
	if snap == nil || snap.GatewaySeq != 2 || snap.Counts == nil || *snap.Counts != c2 || snap.Endpoint != "ep-1" {
		t.Fatalf("handoff snapshot: %+v", snap)
	}
	if _, ok := f.owner.Lease("lease-1"); ok {
		t.Fatal("lease still held after hand-off")
	}
	if res, err := f.lease.HeartbeatWith(ctx, keptAuth, HeartbeatOf{
		GatewaySeq: 3, Hash: sum("k3"), Usage: 13, Counts: c2.Clone(), Endpoint: "ep-1", Check: true,
	}); !errors.Is(err, ErrRetry) || res.Hold != nil {
		t.Fatalf("check after hand-off: %+v %v", res, err)
	}
}

// TestSettleEndpointCheck verifies the owner's retired-endpoint check for a
// second-marked open hold inside bubble.Test: a settle carrying an Endpoint
// that differs from the open hold's heartbeat endpoint is refused with
// ErrEndpointMismatch and decides or keeps nothing; one with no heartbeat or
// the same endpoint proceeds, and an already-decided hold answers its winner.
func TestSettleEndpointCheck(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		f := newFixture(t, 1000, nil, func(c *Config) { c.RecordFullHeartbeat = true })
		c1 := &record.Counts{InputTokens: 5, OutputTokens: 2}

		// 1. Open hold with no heartbeat: settle naming a retired endpoint is taken.
		noHb := f.admit(t, 100, true)
		out, err := f.lease.SettleWithEndpoint(ctx, noHb, 40, sum("no-hb"), record.SettleOrigin{}, "ep-retired-b")
		if err != nil || out.Kind != record.Settle || out.Charge != 40 {
			t.Fatalf("settle without heartbeat: %+v %v", out, err)
		}

		// 2. Open hold with heartbeat on ep-a: settle naming ep-retired-b is
		// refused with ErrEndpointMismatch and decides or keeps nothing.
		other := f.admit(t, 100, true)
		if _, err := f.lease.HeartbeatWith(ctx, other, HeartbeatOf{
			GatewaySeq: 1, Hash: sum("h1"), Usage: 7, Running: 10, Basis: []byte("terms"),
			Counts: c1.Clone(), Endpoint: "ep-a",
		}); err != nil {
			t.Fatalf("heartbeat ep-a: %v", err)
		}
		recordsBefore := len(f.log.records(t, "lease-1"))
		f.lease.mu.Lock()
		heldBefore, consumedBefore, nextSeqBefore := f.lease.held, f.lease.consumed, f.lease.nextSeq
		f.lease.mu.Unlock()
		_ = f.owner.TakeTally()

		if out, err := f.lease.SettleWithEndpoint(ctx, other, 55, sum("wrong-ep"), record.SettleOrigin{}, "ep-retired-b"); !errors.Is(err, ErrEndpointMismatch) {
			t.Fatalf("settle wrong endpoint: %+v %v, want ErrEndpointMismatch", out, err)
		}
		if got, decided := f.lease.Decided(ctx, other); decided {
			t.Fatalf("wrong endpoint decided hold: %+v", got)
		}
		if len(f.log.records(t, "lease-1")) != recordsBefore {
			t.Fatalf("wrong endpoint logged records: got %d, want %d", len(f.log.records(t, "lease-1")), recordsBefore)
		}
		f.lease.mu.Lock()
		stillOpen := f.lease.holds[other] != nil && f.lease.decided[other] == nil
		booksUnchanged := f.lease.held == heldBefore && f.lease.consumed == consumedBefore && f.lease.nextSeq == nextSeqBefore
		f.lease.mu.Unlock()
		if !stillOpen || !booksUnchanged {
			t.Fatalf("wrong endpoint mutated lease: stillOpen=%v booksUnchanged=%v", stillOpen, booksUnchanged)
		}
		if tl := f.owner.TakeTally(); tl.SettleSeq0 != 0 || tl.SettleSeq1 != 0 || tl.SettleSeq2To9 != 0 || tl.SettleSeq10Plus != 0 {
			t.Fatalf("wrong endpoint bumped settle tally: %+v", tl)
		}

		// Invalid UTF-8 endpoint is refused without deciding.
		if _, err := f.lease.SettleWithEndpoint(ctx, other, 55, sum("bad-ep"), record.SettleOrigin{}, "ep-\xff"); err == nil {
			t.Fatal("invalid UTF-8 endpoint accepted")
		}

		// A made-up 129-character endpoint (past heartbeat's 128-character limit)
		// and a whitespace-padded valid UTF-8 endpoint are accepted on the settle
		// path and compared byte for byte against the hold's heartbeat endpoint:
		// refused with ErrEndpointMismatch when the hold has a heartbeat endpoint,
		// taken when it has none. Heartbeats keep their 128-character limit.
		ep129 := "made-up/" + strings.Repeat("m", 106) + "@openai/prepaid"
		if len(ep129) != 129 {
			t.Fatalf("len(ep129) = %d, want 129", len(ep129))
		}
		if _, err := f.lease.HeartbeatWith(ctx, other, HeartbeatOf{
			GatewaySeq: 2, Hash: sum("h2-129"), Usage: 8, Running: 10, EchoGranted: true,
			Counts: c1.Clone(), Endpoint: ep129,
		}); err == nil {
			t.Fatal("heartbeat accepted 129-character endpoint")
		}
		for _, ep := range []string{ep129, " ep-a "} {
			if out, err := f.lease.SettleWithEndpoint(ctx, other, 55, sum("long-wrong-"+ep), record.SettleOrigin{}, ep); !errors.Is(err, ErrEndpointMismatch) {
				t.Fatalf("settle %q with heartbeat ep-a: %+v %v, want ErrEndpointMismatch", ep, out, err)
			}
			noHbExtra := f.admit(t, 100, true)
			out, err := f.lease.SettleWithEndpoint(ctx, noHbExtra, 40, sum("no-hb-"+ep), record.SettleOrigin{}, ep)
			if err != nil || out.Kind != record.Settle || out.Charge != 40 {
				t.Fatalf("settle %q without heartbeat: %+v %v", ep, out, err)
			}
		}
		if len(f.log.records(t, "lease-1")) != recordsBefore+2 {
			t.Fatalf("unexpected records logged: got %d, want %d", len(f.log.records(t, "lease-1")), recordsBefore+2)
		}

		// 3. Same open hold settled with matching endpoint ep-a is taken.
		out, err = f.lease.SettleWithEndpoint(ctx, other, 55, sum("same-ep"), record.SettleOrigin{}, "ep-a")
		if err != nil || out.Kind != record.Settle || out.Charge != 55 {
			t.Fatalf("settle matching endpoint: %+v %v", out, err)
		}

		// 4. Once decided, a later settle naming ep-retired-b answers the winner.
		out, err = f.lease.SettleWithEndpoint(ctx, other, 99, sum("late-wrong"), record.SettleOrigin{}, "ep-retired-b")
		if err != nil || out.Kind != record.Settle || out.Charge != 55 {
			t.Fatalf("already-decided settle: %+v %v", out, err)
		}

		// 5. Past cutoff, an open hold with heartbeat on ep-a still refuses
		// ep-retired-b with ErrEndpointMismatch rather than ErrPastCutoff.
		past := f.admit(t, 100, true)
		if _, err := f.lease.HeartbeatWith(ctx, past, HeartbeatOf{
			GatewaySeq: 1, Hash: sum("p1"), Usage: 7, Running: 10, Basis: []byte("terms"),
			Counts: c1.Clone(), Endpoint: "ep-a",
		}); err != nil {
			t.Fatalf("heartbeat past ep-a: %v", err)
		}
		f.clock.advance(10 * time.Minute)
		if _, err := f.lease.SettleWithEndpoint(ctx, past, 55, sum("past-wrong"), record.SettleOrigin{}, "ep-retired-b"); !errors.Is(err, ErrEndpointMismatch) {
			t.Fatalf("past cutoff wrong endpoint: %v, want ErrEndpointMismatch", err)
		}
		if _, err := f.lease.SettleWithEndpoint(ctx, past, 55, sum("past-same"), record.SettleOrigin{}, "ep-a"); !errors.Is(err, ErrPastCutoff) {
			t.Fatalf("past cutoff matching endpoint: %v, want ErrPastCutoff", err)
		}
	})
}
