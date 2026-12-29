package edge

// Streams on the fast-path lease, the edge's part
// (docs/design/fast-admission-streams.md sections 5.4, 8.1 and 8.4):
// without the edge policy's fastpath_edge_streams every stream passes as
// body.stream, composed for the shadow when nothing else passes it, and
// the shadow splits them by the Stage D reason the edge reads for them;
// with it the edge decides a stream Stage D lets in, as Python's pilot
// leases it.

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
)

// withBody is in with its body's members changed: set to a value, or
// removed when the value is nil. Numbers keep their literal form.
func withBody(t *testing.T, in DecideInputs, change map[string]any) DecideInputs {
	t.Helper()
	dec := json.NewDecoder(bytes.NewReader(in.Request.Body))
	dec.UseNumber()
	var body map[string]any
	if err := dec.Decode(&body); err != nil {
		t.Fatal(err)
	}
	for k, v := range change {
		if v == nil {
			delete(body, k)
		} else {
			body[k] = v
		}
	}
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	in.Request.Body = raw
	return in
}

func TestAStreamPassesWithTheStageDReasonTheEdgeReads(t *testing.T) {
	base, _ := baseInputs(t)
	if d := Decide(base); d.StreamStageD != "" {
		t.Fatalf("a request that does not stream has a stream reason %q", d.StreamStageD)
	}
	stream := withBody(t, base, map[string]any{"stream": true, "route_type": "chat.completions"})
	open := func(p *routingsnapshot.EdgePolicy) {
		p.StageD = routingsnapshot.StageDSetting{EligibilityEnabled: true, HeartbeatEnabled: true}
	}
	for _, c := range []struct {
		name   string
		policy func(*routingsnapshot.EdgePolicy)
		body   map[string]any
		boot   bool
		want   string
	}{
		{"every reason read lets it through", open, nil, true, StreamUnread},
		{"responses", open, map[string]any{"route_type": "responses"}, true, StreamUnread},
		{"eligibility off", func(p *routingsnapshot.EdgePolicy) {
			open(p)
			p.StageD.EligibilityEnabled = false
		}, nil, true, StreamStageDDisabled},
		{"a Stage D pilot set", func(p *routingsnapshot.EdgePolicy) {
			open(p)
			p.StageD.PilotWorkspaces = []string{"ws-other"}
		}, nil, true, StreamPilotSet},
		{"heartbeats off", func(p *routingsnapshot.EdgePolicy) {
			open(p)
			p.StageD.HeartbeatEnabled = false
		}, nil, true, StreamHeartbeatsDisabled},
		{"a boot that declared no heartbeats", open, nil, false, StreamHeartbeatUndeclared},
		{"messages", open, map[string]any{"route_type": "messages"}, true, StreamRoute},
		{"no route type", open, map[string]any{"route_type": nil}, true, StreamRoute},
		{"the priority tier", open, map[string]any{"service_tier": "priority"}, true, StreamServiceTier},
		{"the auto tier", open, map[string]any{"service_tier": "auto"}, true, StreamServiceTier},
		{"the default tier", open, map[string]any{"service_tier": "default"}, true, StreamUnread},
		{"a typed store", func(p *routingsnapshot.EdgePolicy) {
			open(p)
			p.AsyncSettle = &routingsnapshot.AsyncSettle{TypedRecords: true}
		}, nil, true, StreamUnread},
	} {
		in := stream
		if c.body != nil {
			in = withBody(t, stream, c.body)
		}
		policy := *in.Policy
		c.policy(&policy)
		in.Policy = &policy
		in.Request.Boot.Boot.DeclaresUsageHeartbeat = c.boot
		d := Decide(in)
		if _, admit := d.Admit(); d.Pass != gwauth.ReasonStream || admit ||
			(d.ForShadow() != nil && d.DecideGate != gwauth.ReasonStream) {
			t.Errorf("%s: passed %q, admitted %v, gate %q: every stream still passes", c.name, d.Pass, admit, d.DecideGate)
		}
		if d.StreamStageD != c.want {
			t.Errorf("%s: %q, want %q", c.name, d.StreamStageD, c.want)
		}
	}
	in := stream
	in.Policy = nil
	if d := Decide(in); d.Pass != gwauth.ReasonStream || d.StreamStageD != StreamPolicyUnknown {
		t.Errorf("no policy: %q %q", d.Pass, d.StreamStageD)
	}
}

func TestTheShadowCountsStreamsByTheirStageDReason(t *testing.T) {
	var lines []string
	sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{}},
		func(format string, args ...any) {
			if strings.HasPrefix(format, "fastpath edge decide shadow: %s") {
				lines = append(lines, format)
			}
		}, time.Now, 0)
	if err != nil {
		t.Fatal(err)
	}
	for _, reason := range []string{StreamUnread, StreamUnread, StreamRoute, ""} {
		r := compareFull(Decided{Pass: gwauth.ReasonStream, StreamStageD: reason}, pyAnswer{status: 200})
		sh.record("d", r)
	}
	sh.mu.Lock()
	got := clonedCounts(sh.totals.streams)
	sh.mu.Unlock()
	if len(got) != 2 || got[StreamUnread] != 2 || got[StreamRoute] != 1 {
		t.Fatalf("the stream counts: %v", got)
	}
	sh.flush()
	if len(lines) != 1 || !strings.Contains(lines[0], " streams=%s ") {
		t.Fatalf("the period's line: %q", lines)
	}
}

// streamsOn is in streaming, its policy letting the edge decide streams:
// Stage D open to every workspace, a typed store, fastpath_edge_streams
// true and a boot that declared heartbeats.
func streamsOn(t *testing.T, in DecideInputs, member bool) DecideInputs {
	t.Helper()
	in = withBody(t, in, map[string]any{"stream": true, "route_type": "chat.completions"})
	policy := *in.Policy
	policy.StageD = routingsnapshot.StageDSetting{EligibilityEnabled: true, HeartbeatEnabled: true}
	policy.AsyncSettle = &routingsnapshot.AsyncSettle{TypedRecords: true}
	policy.FastpathEdgeStreams = nil
	if member {
		on := true
		policy.FastpathEdgeStreams = &on
	}
	in.Policy = &policy
	in.Request.Boot.Boot.DeclaresUsageHeartbeat = true
	return in
}

// TestTheEdgeDecidesAStreamOnlyWithTheMember: a stream Stage D lets in is
// decided (its 200 eligible, its row carrying its pricing snapshot and
// heartbeat_seq 0) only when the policy carries fastpath_edge_streams;
// without it the same stream passes as body.stream, composed for the
// shadow alone.
func TestTheEdgeDecidesAStreamOnlyWithTheMember(t *testing.T) {
	base, c := baseInputs(t)
	on := Decide(streamsOn(t, base, true))
	dec, admit := on.Admit()
	if on.Pass != "" || !admit || on.StreamStageD != "" {
		t.Fatalf("with the member: passed %q, admitted %v, split %q", on.Pass, admit, on.StreamStageD)
	}
	if dec.Reservation != dec.Estimate || dec.Input.StageDReason != gwauth.StageDOK {
		t.Fatalf("reservation %d, estimate %d, Stage D %q", dec.Reservation, dec.Estimate, dec.Input.StageDReason)
	}
	composed, err := dec.Finish(c.Admitted.Envelope, endOfLifeOf(t, c))
	if err != nil {
		t.Fatal(err)
	}
	a := composed.Authorization
	if a.PricingSnapshot == nil || a.HeartbeatSeq == nil || *a.HeartbeatSeq != 0 ||
		!strings.Contains(a.Payload, `"heartbeat_seq":0`) {
		t.Fatalf("the row: pricing %v, heartbeat_seq %v", a.PricingSnapshot, a.HeartbeatSeq)
	}
	body := composed.Render(gwauth.Timing{}, false)
	for _, want := range []string{`"candidate_cost_reporting":true`, `"stage_d":{"eligible":true,"reason":"ok"}`,
		`"candidate_prices":[`, `,"cap_micro":`} {
		if !bytes.Contains(body, []byte(want)) {
			t.Errorf("the 200 lacks %s", want)
		}
	}

	off := Decide(streamsOn(t, base, false))
	if _, admit := off.Admit(); off.Pass != gwauth.ReasonStream || admit || off.ForShadow() == nil ||
		off.DecideGate != gwauth.ReasonStream || off.StreamStageD != StreamUnread {
		t.Fatalf("without the member: passed %q, admitted %v, gate %q, split %q", off.Pass, admit, off.DecideGate,
			off.StreamStageD)
	}
	// The shadow's decision is the decided one, the gate aside.
	shadow, err := off.ForShadow().Finish(c.Admitted.Envelope, endOfLifeOf(t, c))
	if err != nil {
		t.Fatal(err)
	}
	sa := shadow.Authorization
	if !bytes.Equal(shadow.Render(gwauth.Timing{}, false), body) || sa.Payload != a.Payload ||
		sa.PricingSnapshot == nil || *sa.PricingSnapshot != *a.PricingSnapshot {
		t.Fatal("the shadow's stream is not the one the member decides")
	}
}

// TestAStreamThePilotWouldNotLeasePasses: with the member, each condition
// of section 5.1 the edge reads passes the stream with Python's pilot
// reason; without it every one is body.stream, and a stream whose body
// names api_key_hash passes as that, the one reason before body.stream.
func TestAStreamThePilotWouldNotLeasePasses(t *testing.T) {
	base, _ := baseInputs(t)
	for _, c := range []struct {
		name   string
		change func(*DecideInputs)
		want   string
	}{
		{"eligibility off", func(in *DecideInputs) { in.Policy.StageD.EligibilityEnabled = false },
			PassStreamStageD + "stage_d_disabled"},
		{"not a Stage D pilot", func(in *DecideInputs) { in.Policy.StageD.PilotWorkspaces = []string{"ws-other"} },
			PassStreamStageD + "workspace_not_pilot"},
		{"heartbeats off", func(in *DecideInputs) { in.Policy.StageD.HeartbeatEnabled = false },
			PassStreamStageD + "heartbeats_disabled"},
		{"a declaration required", func(in *DecideInputs) {
			in.Policy.StageD.RequireHeartbeatDeclaration = true
			in.Request.Boot.Boot.DeclaresUsageHeartbeat = false
		}, PassStreamStageD + "heartbeat_undeclared"},
		{"a boot that declared none", func(in *DecideInputs) { in.Request.Boot.Boot.DeclaresUsageHeartbeat = false },
			PassStreamUndeclared},
		{"messages", func(in *DecideInputs) {
			*in = withBody(t, *in, map[string]any{"route_type": "messages"})
		}, PassStreamStageD + "route"},
		{"no async_settle object", func(in *DecideInputs) { in.Policy.AsyncSettle = nil },
			PassStreamStageD + "settlement_backend"},
		{"legacy records", func(in *DecideInputs) { in.Policy.AsyncSettle = &routingsnapshot.AsyncSettle{} },
			PassStreamStageD + "settlement_backend"},
	} {
		for _, member := range []bool{true, false} {
			in := streamsOn(t, base, member)
			c.change(&in)
			d := Decide(in)
			want := c.want
			if !member {
				want = gwauth.ReasonStream
			}
			if d.Pass != want || d.ForShadow() != nil {
				t.Errorf("%s (member %v): passed %q, decided %v; want %q", c.name, member, d.Pass,
					d.ForShadow() != nil, want)
			}
		}
	}
	for _, member := range []bool{true, false} {
		in := streamsOn(t, base, member)
		in = withBody(t, in, map[string]any{"api_key_hash": "key_e2_cohort", "api_key_lookup_hash": nil})
		if d := Decide(in); d.Pass != gwauth.ReasonAPIKeyHash || d.StreamStageD != "" {
			t.Errorf("api_key_hash (member %v): passed %q, split %q", member, d.Pass, d.StreamStageD)
		}
	}
}

// TestTheHoldTripwire: a stream whose reservation is not its estimate (a
// lowered stream reservation, which the lease would cut the stream at)
// passes as stream.hold; one whose hold is its ceiling goes on. With the
// policy's fastpath_stream_ceiling a reservation below the estimate goes on
// too, and one above it still passes: no ceiling is sent below a hold.
func TestTheHoldTripwire(t *testing.T) {
	equal := routingsnapshot.Result{ModelEstimate: 10, Reservation: 10}
	below := routingsnapshot.Result{ModelEstimate: 10, Reservation: 9}
	above := routingsnapshot.Result{ModelEstimate: 10, Reservation: 11}
	for _, ceiling := range []bool{false, true} {
		if got := streamGate(gwauth.StageDOK, true, equal, ceiling); got != "" {
			t.Fatalf("a hold at its ceiling (ceiling %v): %q", ceiling, got)
		}
		if got := streamGate(gwauth.StageDOK, true, above, ceiling); got != PassStreamHold {
			t.Errorf("a reservation above the estimate (ceiling %v): %q", ceiling, got)
		}
		// The gates before it name their own reason first.
		if got := streamGate("route", false, below, ceiling); got != PassStreamStageD+"route" {
			t.Errorf("Stage D first (ceiling %v): %q", ceiling, got)
		}
		if got := streamGate(gwauth.StageDOK, false, below, ceiling); got != PassStreamUndeclared {
			t.Errorf("the declaration before the hold (ceiling %v): %q", ceiling, got)
		}
	}
	if got := streamGate(gwauth.StageDOK, true, below, false); got != PassStreamHold {
		t.Errorf("a reservation below the estimate, no ceiling: %q", got)
	}
	if got := streamGate(gwauth.StageDOK, true, below, true); got != "" {
		t.Errorf("a reservation below the estimate, the ceiling on: %q", got)
	}
}

// TestTheCeilingIsTheEstimateOnlyForAStreamBelowIt: streamCeiling, Python's
// stream_ceiling, is the estimate only for a stream whose reservation is
// below it with the policy's member on, and zero, which sends nothing, for
// every other combination.
func TestTheCeilingIsTheEstimateOnlyForAStreamBelowIt(t *testing.T) {
	below := routingsnapshot.Result{ModelEstimate: 10, Reservation: 9}
	equal := routingsnapshot.Result{ModelEstimate: 10, Reservation: 10}
	above := routingsnapshot.Result{ModelEstimate: 10, Reservation: 11}
	for _, c := range []struct {
		stream, on bool
		res        routingsnapshot.Result
		want       int64
	}{
		{true, true, below, 10},
		{true, false, below, 0},
		{false, true, below, 0},
		{true, true, equal, 0},
		{true, true, above, 0},
		{false, false, equal, 0},
	} {
		if got := streamCeiling(c.stream, c.res, c.on); got != c.want {
			t.Errorf("stream %v, on %v, reservation %d, estimate %d: %d, want %d", c.stream, c.on,
				c.res.Reservation, c.res.ModelEstimate, got, c.want)
		}
	}
}

// TestTheMemberLetsAStreamPastItsHoldWithItsCeiling: a stream whose output
// budget passes HoldOutputTokens, decided with fastpath_edge_streams,
// passes as stream.hold without fastpath_stream_ceiling, and with it is
// decided with the estimate as its Ceiling and the reservation as its hold
// (the goldens hold its rows and 200 to Python's). A stream within the bound
// is decided with no Ceiling either way.
func TestTheMemberLetsAStreamPastItsHoldWithItsCeiling(t *testing.T) {
	base, _ := baseInputs(t)
	withCeiling := func(in DecideInputs, on bool) DecideInputs {
		policy := *in.Policy
		policy.FastpathStreamCeiling = nil
		if on {
			yes := true
			policy.FastpathStreamCeiling = &yes
		}
		in.Policy = &policy
		return in
	}
	long := withBody(t, streamsOn(t, base, true), map[string]any{"max_output_tokens": json.Number("131072")})
	if d := Decide(withCeiling(long, false)); d.Pass != PassStreamHold || d.ForShadow() != nil {
		t.Fatalf("without the ceiling: passed %q, decided %v", d.Pass, d.ForShadow() != nil)
	}
	got := Decide(withCeiling(long, true))
	dec, admit := got.Admit()
	if got.Pass != "" || !admit {
		t.Fatalf("with the ceiling: passed %q, admitted %v", got.Pass, admit)
	}
	if dec.Reservation >= dec.Estimate || dec.Ceiling != dec.Estimate || !dec.Stream {
		t.Fatalf("reservation %d, estimate %d, ceiling %d, stream %v", dec.Reservation, dec.Estimate, dec.Ceiling,
			dec.Stream)
	}
	short := streamsOn(t, base, true)
	for _, on := range []bool{false, true} {
		d, admit := Decide(withCeiling(short, on)).Admit()
		if !admit || d.Ceiling != 0 || d.Reservation != d.Estimate {
			t.Errorf("within the bound (ceiling %v): admitted %v, ceiling %d, reservation %d, estimate %d", on, admit,
				d.Ceiling, d.Reservation, d.Estimate)
		}
	}
	// Without the edge's streams member the stream is dark whatever the
	// ceiling says: body.stream, composed for the shadow alone.
	dark := withBody(t, streamsOn(t, base, false), map[string]any{"max_output_tokens": json.Number("131072")})
	if d := Decide(withCeiling(dark, true)); d.Pass != gwauth.ReasonStream {
		t.Errorf("dark with the ceiling: passed %q", d.Pass)
	}
}

// TestMessagesStreamAdmittedWithStreamFalseAndNoCeiling verifies step 15 on the
// edge decide path:
//   - With fastpath_messages_percent off, a messages stream passes stream.stage_d:route.
//   - With fastpath_messages_percent on and fastpath_edge_streams on, a messages
//     stream skips streamGate, admits with Decision.Stream=false and Ceiling=0
//     (even with fastpath_stream_ceiling on and max_output_tokens > 16384),
//     composes with StageDLeasedMessages, keeps stage_d reason "route" in the
//     200 answer, and stays unaffected by Stage D settings or boot declaration.
//   - Without fastpath_edge_streams, the request cohort's body.stream rule stays.
//   - Each exclusion (additional_cost, inference_receipt, service_tier) stays out.
func TestMessagesStreamAdmittedWithStreamFalseAndNoCeiling(t *testing.T) {
	base, _ := baseInputs(t)
	withMessages := func(in DecideInputs, pct int64, edgeStreams, ceiling bool) DecideInputs {
		in = streamsOn(t, in, edgeStreams)
		in = withBody(t, in, map[string]any{"route_type": "messages", "stream": true})
		policy := *in.Policy
		if pct > 0 {
			settlePct := int64(100)
			policy.FastpathSettleMarkPercent = &settlePct
			p := pct
			policy.FastpathMessagesPercent = &p
		} else {
			policy.FastpathMessagesPercent = nil
		}
		if ceiling {
			yes := true
			policy.FastpathStreamCeiling = &yes
		} else {
			policy.FastpathStreamCeiling = nil
		}
		in.Policy = &policy
		return in
	}

	// Off: messages stream passes stream.stage_d:route.
	if d := Decide(withMessages(base, 0, true, false)); d.Pass != PassStreamStageD+"route" || d.ForShadow() != nil {
		t.Fatalf("percent 0: Pass=%q ForShadow=%v, want %q", d.Pass, d.ForShadow() != nil, PassStreamStageD+"route")
	}

	// Baseline on: admitted with Stream=false, Ceiling=0, LeasedSnapshotReason=leased_messages, StageDReason="route".
	admittedIn := withMessages(base, 100, true, true)
	admittedIn = withBody(t, admittedIn, map[string]any{"max_output_tokens": json.Number("131072")})
	got := Decide(admittedIn)
	dec, ok := got.Admit()
	if got.Pass != "" || !ok {
		t.Fatalf("covered messages stream: Pass=%q Admit=%v", got.Pass, ok)
	}
	if dec.Stream || dec.Ceiling != 0 {
		t.Fatalf("covered messages stream: Stream=%v Ceiling=%d, want false and 0", dec.Stream, dec.Ceiling)
	}
	if dec.Input.StageDReason != "route" || dec.Input.LeasedSnapshotReason != gwauth.StageDLeasedMessages {
		t.Fatalf("StageDReason=%q LeasedSnapshotReason=%q, want route and leased_messages",
			dec.Input.StageDReason, dec.Input.LeasedSnapshotReason)
	}
	// Stage D settings and heartbeat declaration are not asked for covered messages streams.
	noStageD := admittedIn
	polNoStageD := *noStageD.Policy
	polNoStageD.StageD.EligibilityEnabled = false
	polNoStageD.StageD.HeartbeatEnabled = false
	polNoStageD.StageD.RequireHeartbeatDeclaration = true
	noStageD.Policy = &polNoStageD
	noStageD.Request.Boot.Boot.DeclaresUsageHeartbeat = false
	if d2, ok2 := Decide(noStageD).Admit(); !ok2 || d2.Stream || d2.Ceiling != 0 || d2.Input.LeasedSnapshotReason != gwauth.StageDLeasedMessages {
		t.Fatalf("stage_d off: Admit=%v Stream=%v Ceiling=%d Reason=%q", ok2, d2.Stream, d2.Ceiling, d2.Input.LeasedSnapshotReason)
	}

	// Policy fastpath_edge_streams off keeps body.stream even when messages percent is 100.
	if dDark := Decide(withMessages(base, 100, false, false)); dDark.Pass != gwauth.ReasonStream {
		t.Fatalf("edge_streams off: Pass=%q, want %q", dDark.Pass, gwauth.ReasonStream)
	}

	// Single-condition refusals from the admitted baseline: web search extra cost, receipt, service tier.
	for _, tc := range []struct {
		name   string
		change map[string]any
		want   string
	}{
		{"web_search_extra_cost", map[string]any{"additional_cost_reservation_microdollars": json.Number("5000")}, gwauth.ReasonPricedExtra},
		{"inference_receipt", map[string]any{"inference_receipt": true}, gwauth.ReasonPricedExtra},
		{"service_tier", map[string]any{"service_tier": "priority"}, gwauth.ReasonServiceTier},
	} {
		t.Run(tc.name, func(t *testing.T) {
			in := withBody(t, admittedIn, tc.change)
			if d := Decide(in); d.Pass != tc.want || d.ForShadow() != nil {
				t.Errorf("%s: Pass=%q ForShadow=%v, want %q", tc.name, d.Pass, d.ForShadow() != nil, tc.want)
			}
		})
	}
}
