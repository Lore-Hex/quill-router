package edge

import (
	"bytes"
	"context"
	"maps"
	"net/http"
	"slices"
	"strings"
	"testing"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keycap"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// Leased answers (docs/design/fast-admission-e2-g15-async.md, "Leased
// answers"; docs/design/fast-admission-widening.md section 9.1): with the
// policy's async_settle.edge_leased, the edge answers an async-v1 authorize
// of a workspace Python's admission covers when it leases the request
// itself, with Python's answer to a leased authorization (the admission-off
// answer, off the overlap list).

// leasedOn is admissionOn with the leased-answer switch on and overlap
// naming the overlap list's covered workspaces (none for nil).
func leasedOn(overlap []string, workspaces ...string) func(*routingsnapshot.AsyncSettle) {
	return func(a *routingsnapshot.AsyncSettle) {
		admissionOn(workspaces...)(a)
		yes := true
		a.EdgeLeased, a.OverlapWorkspaces, a.EdgeTickets, a.EdgeTicketWorkspaces = &yes, nil, nil, nil
		if overlap != nil {
			o := slices.Clone(overlap)
			a.OverlapWorkspaces = &o
		}
	}
}

// withoutTicket is a shape C golden as Python answers the same request
// leased in a workspace off the overlap list: the ticket and its status URL
// gone, async_eligible false and, for an eligible ticket, invocation_nonce
// gone with them (shape B; unticketed).
func withoutTicket(t *testing.T, golden authorizeCase) authorizeCase {
	t.Helper()
	golden.Expect.Response = string(mutated(t, golden.Expect.Response, unticketed))
	return golden
}

// TestTheLeasedAnswerGate: with edge_leased, every answered golden's
// async-v1 request in a workspace admission covers (admission_workspaces
// absent or naming it, another excluded) is decided, a leased answer whose
// bytes are Python's admission-off 200 (its leased answer) byte for byte;
// overlap_workspaces naming the workspace passes it policy.async_admission
// with no decision, as without the member (Python tickets it leased); a
// workspace admission leaves out is decided as before, not a leased
// answer. A request without the header decides whatever the members say,
// never a leased answer.
func TestTheLeasedAnswerGate(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	leased, overlap, outside, plain := 0, 0, 0, 0
	for _, golden := range f.Cases {
		if golden.Expect.Outcome != "answer" || golden.Expect.Affinity != nil {
			continue
		}
		if golden.Expect.AsyncShape == "C" {
			golden = withoutTicket(t, golden)
		}
		ws := golden.Facts.Key.WorkspaceID
		for _, v := range []struct {
			name   string
			change func(*routingsnapshot.AsyncSettle)
			want   string // "leased", "overlap" or "outside"
		}{
			{"absent", leasedOn(nil), "leased"},
			{"naming the workspace", leasedOn(nil, "a_"+ws, ws), "leased"},
			{"absent, another on the overlap list", leasedOn([]string{"a_" + ws}), "leased"},
			{"absent, excluding another", func(a *routingsnapshot.AsyncSettle) {
				leasedOn(nil)(a)
				x := []string{"a_" + ws}
				a.AdmissionExcludedWorkspaces = &x
			}, "leased"},
			{"absent, on the overlap list", leasedOn([]string{ws}), "overlap"},
			{"naming it, on the overlap list", leasedOn([]string{ws}, ws, "z_"+ws), "overlap"},
			{"leaving it out", leasedOn(nil, "a_"+ws), "outside"},
			{"excluding it", func(a *routingsnapshot.AsyncSettle) {
				leasedOn(nil)(a)
				x := []string{ws}
				a.AdmissionExcludedWorkspaces = &x
			}, "outside"},
		} {
			c := withAsyncSettle(t, f, golden, v.change)
			in, _ := caseInputs(t, f, c)
			d := Decide(in)
			if asyncPopOf(golden) == "" {
				if d.Pass != "" || d.ForShadow() == nil || d.ForShadow().LeasedAnswer {
					t.Errorf("%s, %s: no header, passed %q", golden.Name, v.name, d.Pass)
					continue
				}
				plain++
				continue
			}
			if v.want == "overlap" {
				if d.Pass != PassAsyncAdmission || d.ForShadow() != nil {
					t.Errorf("%s, %s: passed %q (decision %v), want %q", golden.Name, v.name, d.Pass,
						d.ForShadow() != nil, PassAsyncAdmission)
					continue
				}
				overlap++
				continue
			}
			dec, ok := d.Admit()
			if !ok {
				t.Errorf("%s, %s: passed %q, want a decision", golden.Name, v.name, d.Pass)
				continue
			}
			if dec.LeasedAnswer != (v.want == "leased") || dec.Staged.Async().WantTicket {
				t.Errorf("%s, %s: leased answer %v, ticket %v", golden.Name, v.name, dec.LeasedAnswer,
					dec.Staged.Async().WantTicket)
				continue
			}
			if !checkAnswered(t, c, dec) {
				continue
			}
			if v.want == "leased" {
				leased++
			} else {
				outside++
			}
		}
	}
	t.Logf("%d leased answers, %d overlap passes, %d outside admission, %d without the header", leased, overlap,
		outside, plain)
	// 76 answered async-v1 goldens and the one without the header.
	if leased != 4*76 || overlap != 2*76 || outside != 2*76 || plain != 8 {
		t.Fatalf("leased %d, overlap %d, outside %d, plain %d: not the goldens' counts", leased, overlap, outside, plain)
	}
}

// TestTheLeasedAnswerComposeRefusesAWorkspacePythonTickets: Stage's own
// backstop, as if the admission gate were skipped. The async input for a
// covered workspace keeps admission on unless the policy's edge_leased
// says a leased authorization of it takes no ticket: without the member,
// or on the overlap list, Stage refuses it; with the member and off the
// list, Stage composes the admission-off answer. Edge tickets keep their
// own input (a ticket wanted).
func TestTheLeasedAnswerComposeRefusesAWorkspacePythonTickets(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	c := asyncCaseNamed(t, "answer:async.B:leased")
	in, _ := caseInputs(t, f, c)
	dec, ok := Decide(in).Admit()
	if !ok || !dec.LeasedAnswer {
		t.Fatal("the leased golden is not a leased answer")
	}
	ws := dec.Workspace
	yes := true
	for _, v := range []struct {
		name    string
		change  func(*routingsnapshot.AsyncSettle)
		refused bool
		ticket  bool
	}{
		{"edge_leased absent", func(a *routingsnapshot.AsyncSettle) { a.EdgeLeased = nil }, true, false},
		{"on the overlap list", func(a *routingsnapshot.AsyncSettle) {
			o := []string{ws}
			a.OverlapWorkspaces = &o
		}, true, false},
		{"edge_leased", func(*routingsnapshot.AsyncSettle) {}, false, false},
		{"edge tickets too", func(a *routingsnapshot.AsyncSettle) { a.EdgeTickets = &yes }, false, true},
	} {
		p := *policyOf(t, f, c).AsyncSettle
		v.change(&p)
		input := dec.Input
		input.Async = asyncComposeInput(input.Async.Request, p, ws)
		s, err := gwauth.Stage(input)
		if (err != nil) != v.refused {
			t.Errorf("%s: Stage error %v, want refused %v", v.name, err, v.refused)
			continue
		}
		if err == nil && s.Async().WantTicket != v.ticket {
			t.Errorf("%s: ticket wanted %v", v.name, s.Async().WantTicket)
		}
	}
}

// TestEdgeTicketsKeepTheirPathWithEdgeLeased: a workspace edge tickets
// cover is answered through the ticket path whatever edge_leased says: a
// ticket wanted, not a leased answer.
func TestEdgeTicketsKeepTheirPathWithEdgeLeased(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	c := withAsyncSettle(t, f, asyncCaseNamed(t, "answer:async.B:leased"), func(a *routingsnapshot.AsyncSettle) {
		yes := true
		a.EdgeTickets = &yes
	})
	in, _ := caseInputs(t, f, c)
	dec, ok := Decide(in).Admit()
	if !ok || dec.LeasedAnswer || !dec.Staged.Async().WantTicket {
		t.Fatalf("decision %v, leased answer %v, ticket %v", ok, dec != nil && dec.LeasedAnswer,
			dec != nil && dec.Staged.Async().WantTicket)
	}
	if _, ok := ticketRequestOf(dec); !ok {
		t.Fatal("no ticket request for an edge-ticket workspace")
	}
	// The Python-generated policy carrying edge_tickets, edge_leased and
	// overlap_workspaces together: the ticket path, Python's signed shape C
	// (TestEveryAsyncGoldenThroughThePipeline answers it byte for byte).
	golden := asyncCaseNamed(t, "answer:async.C:edge_tickets:leased:overlap_listed")
	p := policyOf(t, f, golden).AsyncSettle
	if p == nil || p.EdgeTickets == nil || p.EdgeLeased == nil || p.OverlapWorkspaces == nil {
		t.Fatalf("the golden's policy does not carry all three members: %+v", p)
	}
	in, _ = caseInputs(t, f, golden)
	dec, ok = Decide(in).Admit()
	if !ok || dec.LeasedAnswer || !dec.Staged.Async().WantTicket {
		t.Fatalf("the golden: decision %v, leased answer %v", ok, dec != nil && dec.LeasedAnswer)
	}
}

// TestALeasedAnswerMeetsEveryGate: a leased answer's request is gated as a
// workspace outside admission is, each gate passing it with its own reason
// (the counts read as for any other request): a key cap before the
// compose, with no decision; the switch copy, the decide row and the async
// switch after it, each a decision gate with a decision for the shadow.
// The control: every gate open, a decision to admit.
func TestALeasedAnswerMeetsEveryGate(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	keyCap := asyncCaseNamed(t, "pass:key.key_cap:async.C:leased")
	in, _ := caseInputs(t, f, keyCap)
	if d := Decide(in); d.Pass != PassKeyCap || d.ForShadow() != nil {
		t.Fatalf("key cap: passed %q (decision %v)", d.Pass, d.ForShadow() != nil)
	}
	c := asyncCaseNamed(t, "answer:async.B:leased")
	ws := c.Facts.Key.WorkspaceID
	for _, v := range []struct {
		name  string
		input func(*DecideInputs)
		gate  string
	}{
		{"open", func(*DecideInputs) {}, ""},
		{"not enabled", func(in *DecideInputs) { in.Enabled = func(string) bool { return false } }, PassWorkspaceNotEnabled},
		{"decide row off", func(in *DecideInputs) {
			in.Decide = DecideView{Rows: map[DecideKey]bool{}, ReadAt: in.Request.At,
				MaxAge: decideStaleness * DecideEvery}
		}, PassDecideOff},
		{"decide copy stale", func(in *DecideInputs) { in.Decide = DecideView{} }, PassCacheDecide},
		{"edge_decide false", func(in *DecideInputs) {
			p := *in.Policy
			a := *p.AsyncSettle
			a.EdgeDecide = false
			p.AsyncSettle = &a
			in.Policy = &p
		}, PassAsyncOff},
	} {
		in, _ := caseInputs(t, f, c)
		in.Enabled = func(w string) bool { return w == ws }
		v.input(&in)
		d := Decide(in)
		if d.Pass != v.gate || d.DecideGate != v.gate || d.ForShadow() == nil || !d.ForShadow().LeasedAnswer {
			t.Errorf("%s: passed %q (gate %q, decision %v), want %q", v.name, d.Pass, d.DecideGate,
				d.ForShadow() != nil, v.gate)
			continue
		}
		if _, ok := d.Admit(); ok != (v.gate == "") {
			t.Errorf("%s: admitted %v", v.name, ok)
		}
	}
}

// TestALeasedAnswerMeetsTheFactAndPolicyGates: the gates before the
// compose read a leased answer's request as any other, each passing it with
// its own reason and no decision: the credit rows (creditPass), the
// workspace's own facts, the key's, and the policy's (region, coverage,
// records). Each change's positive control is the unchanged read, a leased
// answer decided.
func TestALeasedAnswerMeetsTheFactAndPolicyGates(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	c := asyncCaseNamed(t, "answer:async.B:leased")
	ws := c.Facts.Key.WorkspaceID
	base, _ := caseInputs(t, f, c)
	if d, ok := Decide(base).Admit(); !ok || !d.LeasedAnswer {
		t.Fatalf("positive control: the leased golden is not a leased answer (%v)", ok)
	}
	for _, v := range []struct {
		name   string
		change func(*gwstate.Read)
		want   string
	}{
		{"credit stale", func(r *gwstate.Read) { r.Credit = gwstate.Stale }, PassCacheWorkspace},
		{"rows incomplete", func(r *gwstate.Read) { r.CreditRows = false }, PassWorkspaceCreditRows},
		{"row paused", func(r *gwstate.Read) { r.CreditState.Paused = true }, PassWorkspacePaused},
		{"row refuses paused", func(r *gwstate.Read) { r.CreditState.Refused = store.RefusedPaused }, PassWorkspacePaused},
		{"row in debt", func(r *gwstate.Read) { r.CreditState.InDebt = true }, PassWorkspaceInDebt},
		{"row refuses in debt", func(r *gwstate.Read) { r.CreditState.Refused = store.RefusedInDebt },
			PassWorkspaceInDebt},
		{"row latched", func(r *gwstate.Read) { r.CreditState.Latched = true }, PassWorkspaceTier},
		{"row below the tier", func(r *gwstate.Read) { r.CreditState.Refused = store.RefusedTier }, PassWorkspaceTier},
		{"row's tier has no allowance", func(r *gwstate.Read) { r.CreditState.Refused = store.RefusedTierAllowance },
			PassWorkspaceTier},
		{"row refuses otherwise", func(r *gwstate.Read) { r.CreditState.Refused = store.RefusedAllowance },
			PassWorkspaceRefused},
		{"entity paused", func(r *gwstate.Read) {
			r.Facts.Workspace.Eligible, r.Facts.Workspace.Reason = false, gwstate.ReasonWorkspacePaused
		}, PassWorkspacePaused},
		{"entity gone", func(r *gwstate.Read) {
			r.Facts.Workspace.Eligible, r.Facts.Workspace.Reason = false, gwstate.ReasonWorkspaceGone
		}, PassWorkspaceMissing},
		{"entity deleted", func(r *gwstate.Read) {
			r.Facts.Workspace.Eligible, r.Facts.Workspace.Reason = false, gwstate.ReasonWorkspaceGone
			r.Facts.Workspace.Deleted = true
		}, PassWorkspaceDeleted},
		{"entity federated", func(r *gwstate.Read) {
			r.Facts.Workspace.Eligible, r.Facts.Workspace.Reason = false, gwstate.ReasonWorkspaceFederal
		}, PassWorkspaceFederated},
		{"broadcast", func(r *gwstate.Read) { r.Facts.BroadcastDestination = true }, PassWorkspaceBroadcast},
		{"key expired", func(r *gwstate.Read) { r.Facts.Key.ExpiresAt = base.Request.At }, PassKeyExpired},
	} {
		if d := Decide(withRead(t, base, v.change)); d.Pass != v.want || d.ForShadow() != nil {
			t.Errorf("%s: passed %q (decision %v), want %q", v.name, d.Pass, d.ForShadow() != nil, v.want)
		}
	}
	for _, v := range []struct {
		name   string
		change func(*routingsnapshot.EdgePolicy)
		want   string
	}{
		{"another pilot region", func(p *routingsnapshot.EdgePolicy) { p.FastpathPilotRegions = []string{"x-region-1"} },
			PassPilotRegion},
		{"regions disagree with the snapshot", func(p *routingsnapshot.EdgePolicy) {
			p.MultiRegionEnabled = !p.MultiRegionEnabled
		}, PassRegionsMismatch},
		{"all mode excludes the workspace", func(p *routingsnapshot.EdgePolicy) {
			x := []string{ws}
			p.FastpathPilotExclude = &x
		}, PassNotPilotWorkspace},
		{"records not durable", func(p *routingsnapshot.EdgePolicy) { p.RecordsDurable = false }, PassRecordsNotDurable},
		{"an async-settle shadow workspace", func(p *routingsnapshot.EdgePolicy) {
			p.AsyncSettleShadowWorkspaces = []string{ws}
		}, PassAsyncSettleShadow},
	} {
		in := base
		p := *in.Policy
		v.change(&p)
		in.Policy = &p
		if d := Decide(in); d.Pass != v.want || d.ForShadow() != nil {
			t.Errorf("%s: passed %q (decision %v), want %q", v.name, d.Pass, d.ForShadow() != nil, v.want)
		}
	}
}

// TestALeasedAnswerMeetsTheKeyWindowsGate: the policy's
// fastpath_pilot_key_windows gates a leased answer's windowed key as any
// other (key-windows section 5): absent, a windowed key passes with its
// window reason, a decision gate with a decision for the shadow; alert covers
// an alert-only key, decided as uncapped; enforce covers an enforcing key,
// whose decision carries its window check for the decide path. A lifetime cap
// passes whatever the mode.
func TestALeasedAnswerMeetsTheKeyWindowsGate(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	c := asyncCaseNamed(t, "answer:async.B:leased")
	enforcing := map[string]any{"limit_daily_microdollars": 5000}
	alertOnly := map[string]any{"limit_weekly_microdollars": 7, "budget_alert_only": true}
	for _, v := range []struct {
		name    string
		fields  map[string]any
		mode    string
		want    string
		decided bool // a decision for the shadow
		check   bool // the decision carries a window check
	}{
		{"enforcing, mode absent", enforcing, "", PassKeyWindow, true, true},
		{"enforcing, mode alert", enforcing, routingsnapshot.KeyWindowsAlert, PassKeyWindow, true, true},
		{"enforcing, mode enforce", enforcing, routingsnapshot.KeyWindowsEnforce, "", true, true},
		{"alert only, mode absent", alertOnly, "", PassKeyWindowAlert, true, false},
		{"alert only, mode alert", alertOnly, routingsnapshot.KeyWindowsAlert, "", true, false},
		{"lifetime cap, mode enforce", map[string]any{"limit_microdollars": 5}, routingsnapshot.KeyWindowsEnforce,
			PassKeyCap, false, false},
	} {
		k := c
		body := keyBodyWith(t, k, v.fields)
		k.Key.KeyBody = &body
		in, _ := caseInputs(t, f, k)
		p := *in.Policy
		p.FastpathPilotKeyWindows = nil
		if v.mode != "" {
			mode := v.mode
			p.FastpathPilotKeyWindows = &mode
		}
		in.Policy = &p
		d := Decide(in)
		dec := d.ForShadow()
		if d.Pass != v.want || (dec != nil) != v.decided {
			t.Errorf("%s: passed %q (decision %v), want %q", v.name, d.Pass, dec != nil, v.want)
			continue
		}
		if dec == nil {
			continue
		}
		if !dec.LeasedAnswer || (dec.Windows != nil) != v.check || d.DecideGate != v.want {
			t.Errorf("%s: leased answer %v, window check %v, gate %q", v.name, dec.LeasedAnswer, dec.Windows != nil,
				d.DecideGate)
		}
	}
}

// TestALeasedAnswerIsGivenOnlyUnderTheEdgesLease: through the decide path,
// the leased golden is answered with Python's leased bytes once the front
// door admits and the insert lands; the front door refusing it passes it
// to Python (owner.busy), nothing inserted, Python's answer the caller's.
// Without edge_leased the request passes policy.async_admission and the
// owner is never asked (the switch off is today's behaviour).
func TestALeasedAnswerIsGivenOnlyUnderTheEdgesLease(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	c := asyncCaseNamed(t, "answer:async.B:leased")
	bubble.Test(t, func(t *testing.T) {
		py := newFakePython(t)
		for _, v := range []struct {
			name   string
			c      authorizeCase
			status frontdoor.Status
			pass   string
		}{
			{"admitted", c, frontdoor.Admitted, ""},
			{"busy", c, frontdoor.Busy, PassOwnerBusy},
			{"switch off", withAsyncSettle(t, f, c, func(a *routingsnapshot.AsyncSettle) { a.EdgeLeased = nil }),
				frontdoor.Admitted, PassAsyncAdmission},
		} {
			h := newDecideEdge(t, f, v.c, py)
			if v.status != frontdoor.Admitted {
				h.admitter.authorize = func(context.Context, frontdoor.AuthorizeOf) frontdoor.Authorized {
					return frontdoor.Authorized{Status: v.status}
				}
			}
			hits := py.hits.Load()
			rec := h.send(t, v.c)
			reached := py.hits.Load() - hits
			asked, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if v.pass == "" {
				if rec.Code != http.StatusOK || withGoldenTiming(rec.Body.Bytes()) != c.Expect.Response || reached != 0 ||
					len(asked) != 1 || len(h.rows.inserted()) != 1 || counts.Answered != 1 {
					t.Errorf("%s: %d %s, Python reached %d, owner asked %d", v.name, rec.Code, rec.Body.Bytes(), reached,
						len(asked))
				}
				continue
			}
			wantAsked := 1
			if v.pass == PassAsyncAdmission {
				wantAsked = 0
			}
			if rec.Code != http.StatusTeapot || reached != 1 || len(asked) != wantAsked || len(h.rows.inserted()) != 0 ||
				counts.Answered != 0 || !maps.Equal(counts.Passed, map[string]int64{v.pass: 1}) {
				t.Errorf("%s: %d, Python reached %d, owner asked %d, counts %+v", v.name, rec.Code, reached, len(asked), counts)
			}
		}
	})
}

// TestTheShadowComparesALeasedAnswerWithPythonsAnswerLessItsTicket
// (leasedUnleased): a leased answer the decide path passed, which Python
// answered with a ticket (its own pilot did not lease it), is compared with
// Python's answer less the ticket, the status URL and async_eligible's
// value: equal, agree_full, counted async_python_admitted with its async
// members not compared; Python's estimate, reservation or candidates
// otherwise, a differ naming them, never the async shape. Python's leased
// answer (shape B) agrees. The control: a decision that is not a leased
// answer still differs on Python's ticket, in its shape.
func TestTheShadowComparesALeasedAnswerWithPythonsAnswerLessItsTicket(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	c := asyncCaseNamed(t, "answer:async.B:leased")
	in, _ := caseInputs(t, f, c)
	in.Enabled = func(string) bool { return false }
	d := Decide(in)
	if d.Pass != PassWorkspaceNotEnabled || d.ForShadow() == nil || !d.ForShadow().LeasedAnswer {
		t.Fatalf("passed %q (decision %v)", d.Pass, d.ForShadow() != nil)
	}
	sh := &fullShadow{}
	// Python's shape C, async_eligible true as admission answers it: the
	// 200 then carries invocation_nonce after idempotent_replay.
	eligible := string(mutated(t, string(ticketed(t, c.Expect.Response)), func(o pyjson.Object) pyjson.Object {
		at := slices.IndexFunc(o, func(m pyjson.Member) bool { return m.Key == "idempotent_replay" })
		if at < 0 || memberOf(o, "invocation_nonce") != nil {
			t.Fatal("not a fresh 200 without the nonce member")
		}
		o = slices.Insert(o, at+1, pyjson.Member{Key: "invocation_nonce", Value: "nonce-of-the-request"})
		return setMember(o, "async_eligible", true)
	}))
	for _, pass := range []string{PassWorkspaceNotEnabled, ""} {
		r := sh.safeCompare(d, pyAnswer{status: http.StatusOK, body: []byte(eligible)}, nil, pass)
		if r.class != ClassAgreeFull || len(r.fields) != 0 || !r.decided || r.gate != PassWorkspaceNotEnabled ||
			!r.async.pythonAdmitted || r.async.compared != "" || r.async.pop != AsyncPlain || !r.rows {
			t.Fatalf("Python's ticket (decide path pass %q): %+v", pass, r)
		}
	}
	for _, v := range []struct {
		name   string
		change func(pyjson.Object) pyjson.Object
	}{
		{"estimate", func(o pyjson.Object) pyjson.Object {
			est, _ := memberOf(o, "estimated_cost_microdollars").(int64)
			return setMember(o, "estimated_cost_microdollars", est+1)
		}},
		{"candidates", func(o pyjson.Object) pyjson.Object {
			return setMember(o, "route_candidates", []any{})
		}},
		{"snapshot hash", func(o pyjson.Object) pyjson.Object {
			return setMember(o, "billing_snapshot_hash", strings.Repeat("0", 64))
		}},
	} {
		changed := mutated(t, eligible, v.change)
		r := sh.safeCompare(d, pyAnswer{status: http.StatusOK, body: changed}, nil, PassWorkspaceNotEnabled)
		if r.class != ClassDifferAny || len(r.fields) == 0 || slices.Contains(r.fields, FieldAsyncShape) ||
			!r.async.pythonAdmitted {
			t.Errorf("Python's ticket with its %s changed: %s %v", v.name, r.class, r.fields)
		}
	}
	if r := sh.safeCompare(d, pyAnswer{status: http.StatusOK, body: []byte(c.Expect.Response)}, nil,
		PassWorkspaceNotEnabled); r.class != ClassAgreeFull || r.async.compared != "agree" || r.async.pythonAdmitted {
		t.Fatalf("Python's leased answer: %s %+v", r.class, r.async)
	}
	// The control: the same request in a workspace outside admission (the
	// reserved list) is no leased answer, and Python's ticket is a differ.
	reserved := asyncCaseNamed(t, "answer:async.B:leased:reserved")
	in, _ = caseInputs(t, f, reserved)
	in.Enabled = func(string) bool { return false }
	d = Decide(in)
	if d.ForShadow() == nil || d.ForShadow().LeasedAnswer {
		t.Fatal("the reserved golden is a leased answer")
	}
	r := sh.safeCompare(d, pyAnswer{status: http.StatusOK, body: ticketed(t, reserved.Expect.Response)}, nil,
		PassWorkspaceNotEnabled)
	if r.class != ClassDifferAny || !slices.Contains(r.fields, FieldAsyncShape) {
		t.Fatalf("a ticket against a decision outside admission: %s %v", r.class, r.fields)
	}
}

// TestTheShadowComparesATicketWantedAnswerWithPythonsAnswerLessItsTicket
// (leasedUnleased, edge tickets): a decision that wants a ticket is, in the
// shadow, the answer before the splice, since the shadow asks for none. It
// is compared with Python's own ticketed 200, the goldens' bytes, less the
// ticket, the status URL, async_eligible's value and, for an eligible
// ticket, invocation_nonce: agree_full for Python's eligible ticket and for
// one that is not, fresh and for a stream, counted async_python_admitted
// with its async members not compared. Python's estimate or snapshot hash
// otherwise is a differ naming it, never the async shape, eligibility or
// nonce.
func TestTheShadowComparesATicketWantedAnswerWithPythonsAnswerLessItsTicket(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	sh := &fullShadow{}
	compared := 0
	for _, c := range f.Cases {
		if c.Expect.AsyncShape != "C" || c.Expect.Outcome != "answer" || c.Insert != "inserted" {
			continue
		}
		in, _ := caseInputs(t, f, c)
		d := Decide(in)
		dec := d.ForShadow()
		if dec == nil || dec.LeasedAnswer || !dec.Staged.Async().WantTicket {
			t.Fatalf("%s: passed %q, not a decision that wants a ticket", c.Name, d.Pass)
		}
		eligible := strings.Contains(c.Expect.Response, `"async_eligible":true`)
		if eligible != strings.Contains(c.Name, ":eligible") ||
			eligible != strings.Contains(c.Expect.Response, `"invocation_nonce":`) {
			t.Fatalf("%s: eligible %v, and the nonce member with it", c.Name, eligible)
		}
		for name, body := range map[string][]byte{
			"ticketed 200": []byte(c.Expect.Response), "one that permits an activity": permitting(t, []byte(c.Expect.Response)),
		} {
			r := sh.safeCompare(d, pyAnswer{status: http.StatusOK, body: body}, nil, "")
			if r.class != ClassAgreeFull || len(r.fields) != 0 || !r.async.pythonAdmitted || r.async.compared != "" {
				t.Errorf("%s: Python's %s: %s %v %+v", c.Name, name, r.class, r.fields, r.async)
			}
		}
		for _, v := range []struct {
			name   string
			change func(pyjson.Object) pyjson.Object
		}{
			{"estimate", func(o pyjson.Object) pyjson.Object {
				est, _ := memberOf(o, "estimated_cost_microdollars").(int64)
				return setMember(o, "estimated_cost_microdollars", est+1)
			}},
			{"snapshot hash", func(o pyjson.Object) pyjson.Object {
				return setMember(o, "billing_snapshot_hash", strings.Repeat("0", 64))
			}},
		} {
			changed := mutated(t, c.Expect.Response, v.change)
			r := sh.safeCompare(d, pyAnswer{status: http.StatusOK, body: changed}, nil, "")
			if r.class != ClassDifferAny || len(r.fields) == 0 || slices.Contains(r.fields, FieldAsyncShape) ||
				slices.Contains(r.fields, FieldAsyncEligible) || slices.Contains(r.fields, "differ.invocation_nonce") {
				t.Errorf("%s with Python's %s changed: %s %v", c.Name, v.name, r.class, r.fields)
			}
		}
		compared++
	}
	// The ticketed goldens answered from a fresh insert: five that are not
	// eligible (plain, a stream, one with a request-log id, one leased on
	// the overlap list, one with an image) and the five eligible ones (plain
	// and a stream, each without an image and with one, and a Responses
	// request with one).
	if compared != 10 {
		t.Fatalf("%d ticketed goldens compared", compared)
	}
}

// TestLeasedBytesIsTheOnlyChange: the ticket members out and async_eligible
// false, and invocation_nonce out with an eligible ticket's, is all
// leasedBytes changes, and a body that is not its own encoding is refused,
// so a re-encoding can never be what the comparison sees.
func TestLeasedBytesIsTheOnlyChange(t *testing.T) {
	c := asyncCaseNamed(t, "answer:async.B:leased")
	got, ok := leasedBytes(ticketed(t, c.Expect.Response))
	if !ok || string(got) != c.Expect.Response {
		t.Fatalf("leased bytes %v:\n got %s\nwant %s", ok, got, c.Expect.Response)
	}
	if got, ok := leasedBytes(permitting(t, ticketed(t, c.Expect.Response))); !ok || string(got) != c.Expect.Response {
		t.Fatalf("leased bytes of one that permits an activity %v:\n got %s\nwant %s", ok, got, c.Expect.Response)
	}
	// Without a ticket the permission is none of Python's shapes.
	alone := mutated(t, c.Expect.Response, func(o pyjson.Object) pyjson.Object {
		return append(o, pyjson.Member{Key: "settlement_activity", Value: true})
	})
	if was, is := pythonAsyncMembers([]byte(c.Expect.Response)).shape(), pythonAsyncMembers(alone).shape(); was != gwauth.AsyncSnapshot || is != "other" {
		t.Fatalf("a permission alone: shape %q, and %q without it", is, was)
	}
	// Python's own eligible ticket: the nonce goes with the ticket. One that
	// is not eligible has no nonce member to take, and a nonce beside
	// async_eligible false (a replay's) is kept.
	for name, nonce := range map[string]bool{"answer:async.C:edge_tickets:eligible": true, "answer:async.C:edge_tickets": false} {
		golden := asyncCaseNamed(t, name)
		if strings.Contains(golden.Expect.Response, `"invocation_nonce":`) != nonce {
			t.Fatalf("%s: the golden's nonce member", name)
		}
		got, ok := leasedBytes([]byte(golden.Expect.Response))
		want := mutated(t, golden.Expect.Response, unticketed)
		if !ok || !bytes.Equal(got, want) || bytes.Contains(got, []byte(`"invocation_nonce"`)) ||
			bytes.Contains(got, []byte(`"settlement_ticket"`)) || !bytes.Contains(got, []byte(`"async_eligible":false`)) {
			t.Fatalf("%s: leased bytes %v: %s", name, ok, got)
		}
	}
	replayed := mutated(t, string(ticketed(t, c.Expect.Response)), func(o pyjson.Object) pyjson.Object {
		at := slices.IndexFunc(o, func(m pyjson.Member) bool { return m.Key == "idempotent_replay" })
		return slices.Insert(o, at+1, pyjson.Member{Key: "invocation_nonce", Value: "kept"})
	})
	if got, ok := leasedBytes(replayed); !ok || !bytes.Contains(got, []byte(`"invocation_nonce":"kept"`)) {
		t.Fatalf("a nonce beside async_eligible false: %v %s", ok, got)
	}
	spaced := strings.Replace(string(ticketed(t, c.Expect.Response)), `{"data":{`, `{"data": {`, 1)
	if _, ok := leasedBytes([]byte(spaced)); ok {
		t.Fatal("a body that is not its own encoding was re-encoded")
	}
}

// TestTheShadowComparesAnUnleasedMessagesAnswer (messagesUnleased): only a lease
// freezes a /v1/messages request's prices, so where Python answered one without,
// its 200 carries no snapshot, though Go decides it under a lease. Such an answer
// is compared with Go's own as it is without a lease: Python's to a capped key,
// under fastpath_pilot_soft_caps shadow, agrees, whether streamed or not, and
// whether its row is read as the authorize left it or settled. Anything else in
// the 200 that differs is named, and not the async shape. A row that a lease did
// admit shows that its answer owed the snapshot. Nor does a chat request's answer
// go without one, whoever admits it.
func TestTheShadowComparesAnUnleasedMessagesAnswer(t *testing.T) {
	f := asyncAuthorizeGoldens(t)
	estimate := func(o pyjson.Object) pyjson.Object {
		est, _ := memberOf(o, "estimated_cost_microdollars").(int64)
		return setMember(o, "estimated_cost_microdollars", est+1)
	}
	falseOnly := func(o pyjson.Object) pyjson.Object {
		if memberOf(o, "billing_snapshot") == nil || memberOf(o, "async_eligible") != false {
			t.Fatal("not an answer with a snapshot and no ticket")
		}
		return slices.DeleteFunc(o, func(m pyjson.Member) bool {
			return m.Key == "billing_snapshot" || m.Key == "billing_snapshot_hash"
		})
	}
	unleased := AsyncPlain + "." + gwauth.AsyncFalseOnly + "." + gwauth.AsyncReasonRouteType
	snapshot := AsyncPlain + "." + gwauth.AsyncSnapshot
	bubble.Test(t, func(t *testing.T) {
		py := newFakePython(t)
		for _, stream := range []string{"", ":stream"} {
			capped := withSoftCapsMode(asyncCaseNamed(t, "pass:key.key_cap:async.A:messages"+stream), routingsnapshot.SoftCapsShadow)
			if capped.Expect.Shadow == nil || capped.Expect.Python.Leased {
				t.Fatal("no unleased answer recorded for the shadow")
			}
			capped.Expect = *capped.Expect.Shadow
			leased := asyncCaseNamed(t, "answer:async.B:messages"+stream)
			chat := asyncCaseNamed(t, "answer:async.B:single:openai/gpt-4.1")
			for _, v := range []struct {
				name    string
				c       authorizeCase
				change  func(pyjson.Object) pyjson.Object // of Python's 200, nil for none
				lease   bool                              // the row read has a lease
				settled bool                              // and was settled before it was read
				class   string
				rows    string
				fields  []string
				shape   string
				async   []string // the async members that differ
			}{
				{"unleased", capped, nil, false, false, ClassAgreeFull, "python_not_leased", nil, unleased, nil},
				{"unleased and settled", capped, nil, false, true, ClassAgreeFull, "moved_on", nil, unleased, nil},
				{"another estimate", capped, estimate, false, false, ClassDifferAny, "python_not_leased",
					[]string{"differ.estimate"}, unleased, nil},
				{"leased", leased, nil, true, false, ClassAgreeFull, "agree", nil, snapshot, nil},
				{"leased, its snapshot left out", leased, falseOnly, true, false, ClassAgreeFull, "differ",
					[]string{FieldAsyncShape}, unleased, nil},
				{"leased, its snapshot left out, and settled", leased, falseOnly, true, true, ClassAgreeFull, "moved_on_differ",
					[]string{FieldAsyncShape}, unleased, nil},
				{"chat, its snapshot left out", chat, falseOnly, true, false, ClassDifferAny, "agree",
					[]string{FieldAsyncShape}, snapshot, []string{FieldAsyncShape}},
			} {
				caps := &fakeCaps{read: func(context.Context) ([]keycap.Row, error) { return capRowsOf(v.c), nil }}
				h := newFullEdge(t, f, v.c, py, func(cfg *DecideShadowConfig) { cfg.Caps = caps })
				body := []byte(v.c.Expect.Response)
				if v.change != nil {
					body = mutated(t, v.c.Expect.Response, v.change)
				}
				id, _ := v.c.Expect.AuthorizationRow["authorization_id"].(string)
				row := storedRows(t, v.c)
				if !v.lease {
					row.Authorization.LeaseID = spanner.NullString{}
				}
				row.Authorization.Settled = v.settled
				h.rows.by[id] = row
				h.answer(answerWith(http.StatusOK, body))
				h.send(t, v.c)
				got := h.edge.DecideShadowCounts()
				fields, async := map[string]int{}, map[string]int{}
				for _, field := range v.fields {
					fields[field] = 1
				}
				compared := AsyncPlain + ".agree"
				for _, field := range v.async {
					async[AsyncPlain+"."+field], compared = 1, AsyncPlain+".differ"
				}
				if !maps.Equal(got.Classes, map[string]int{v.class: 1}) || !maps.Equal(got.Rows, map[string]int{v.rows: 1}) ||
					!maps.Equal(got.Fields, fields) || !asyncCountsEqual(got.Async, asyncCountsOf(map[string]int{AsyncPlain: 1},
					map[string]int{compared: 1}, async, map[string]int{v.shape: 1}, nil)) {
					t.Errorf("messages%s, %s: classes %v, rows %v, fields %v, async %v", stream, v.name, got.Classes, got.Rows,
						got.Fields, got.Async)
				}
			}
		}
	})
}
