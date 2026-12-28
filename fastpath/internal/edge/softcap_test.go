package edge

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math"
	"net/http"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keycap"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// The soft cap rule (docs/design/fast-admission-e2-soft-caps.md): the mode
// as a gate of the pipeline, the cap check of the decide path, the goldens
// Python's own route answered for capped keys, and the shadow's counts.

// capRowCase is one of a golden case's key_cap_rows: a tr_key_limit row in
// the columns store.ReadKeyCap reads, NULL as null.
type capRowCase struct {
	Shard        int64  `json:"shard"`
	Limit        *int64 `json:"limit_micro"`
	Usage        *int64 `json:"usage"`
	BYOKUsage    *int64 `json:"byok_usage"`
	Reserved     *int64 `json:"reserved"`
	IncludeBYOK  *bool  `json:"include_byok"`
	DayUsage     *int64 `json:"day_usage"`
	DayStartUS   *int64 `json:"day_start_us"`
	DayLimit     *int64 `json:"day_limit_micro"`
	WeekUsage    *int64 `json:"week_usage"`
	WeekStartUS  *int64 `json:"week_start_us"`
	WeekLimit    *int64 `json:"week_limit_micro"`
	MonthUsage   *int64 `json:"month_usage"`
	MonthStartUS *int64 `json:"month_start_us"`
	MonthLimit   *int64 `json:"month_limit_micro"`
}

func capInt(p *int64) spanner.NullInt64 {
	if p == nil {
		return spanner.NullInt64{}
	}
	return spanner.NullInt64{Int64: *p, Valid: true}
}

func capTime(us *int64) spanner.NullTime {
	if us == nil {
		return spanner.NullTime{}
	}
	return spanner.NullTime{Time: time.UnixMicro(*us).UTC(), Valid: true}
}

func (r capRowCase) row() keycap.Row {
	out := keycap.Row{Shard: r.Shard, Limit: capInt(r.Limit), Usage: capInt(r.Usage), BYOKUsage: capInt(r.BYOKUsage),
		Reserved: capInt(r.Reserved), Windows: keywindow.Row{Shard: r.Shard,
			DayUsage: capInt(r.DayUsage), DayStart: capTime(r.DayStartUS), DayLimit: capInt(r.DayLimit),
			WeekUsage: capInt(r.WeekUsage), WeekStart: capTime(r.WeekStartUS), WeekLimit: capInt(r.WeekLimit),
			MonthUsage: capInt(r.MonthUsage), MonthStart: capTime(r.MonthStartUS), MonthLimit: capInt(r.MonthLimit)}}
	if r.IncludeBYOK != nil {
		out.IncludeBYOK = spanner.NullBool{Bool: *r.IncludeBYOK, Valid: true}
	}
	return out
}

// capRowsOf are a golden case's key_cap_rows as the store reads them.
func capRowsOf(c authorizeCase) []keycap.Row {
	rows := make([]keycap.Row, len(c.KeyCapRows))
	for i, r := range c.KeyCapRows {
		rows[i] = r.row()
	}
	return rows
}

// capRow is a capped key's row with a limit and usage, nothing else spent
// or held, BYOK counted.
func capRow(shard, limit, usage int64) keycap.Row {
	valid := func(v int64) spanner.NullInt64 { return spanner.NullInt64{Int64: v, Valid: true} }
	return keycap.Row{Shard: shard, Limit: valid(limit), Usage: valid(usage), BYOKUsage: valid(0), Reserved: valid(0),
		IncludeBYOK: spanner.NullBool{Bool: true, Valid: true},
		Windows:     keywindow.Row{Shard: shard, DayUsage: valid(0), WeekUsage: valid(0), MonthUsage: valid(0)}}
}

// fakeCaps is a KeyCapReader: what it answers, and each read's key and
// deadline.
type fakeCaps struct {
	mu    sync.Mutex
	read  func(ctx context.Context) ([]keycap.Row, error)
	calls []windowCall
}

func (f *fakeCaps) ReadKeyCap(ctx context.Context, keyHash string) ([]keycap.Row, error) {
	deadline, _ := ctx.Deadline()
	f.mu.Lock()
	f.calls = append(f.calls, windowCall{keyHash: keyHash, deadline: deadline})
	read := f.read
	f.mu.Unlock()
	return read(ctx)
}

func (f *fakeCaps) seen() []windowCall {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.calls)
}

// withSoftCapsMode is the case with the edge policy's
// fastpath_pilot_soft_caps at mode, "" for absent.
func withSoftCapsMode(c authorizeCase, mode string) authorizeCase {
	patch := map[string]json.RawMessage{}
	for k, v := range c.PolicyPatch {
		patch[k] = v
	}
	delete(patch, "fastpath_pilot_soft_caps")
	if mode != "" {
		patch["fastpath_pilot_soft_caps"] = json.RawMessage(`"` + mode + `"`)
	}
	c.PolicyPatch = patch
	return c
}

// softCapInputs is the base case with its key's body changed by fields, the
// policy's fastpath_pilot_soft_caps at mode and fastpath_pilot_key_windows
// at windows ("" for absent).
func softCapInputs(t *testing.T, fields map[string]any, mode, windows string) DecideInputs {
	t.Helper()
	in := windowedInputs(t, fields, windows)
	p := *in.Policy
	p.FastpathPilotSoftCaps = nil
	if mode != "" {
		p.FastpathPilotSoftCaps = &mode
	}
	in.Policy = &p
	return in
}

// TestTheSoftCapsModeGatesACappedKey (docs/design/
// fast-admission-e2-soft-caps.md section 5): a key with a lifetime cap that
// is not strict passes as key.key_cap with the policy's
// fastpath_pilot_soft_caps absent (today's answer, composed for no shadow);
// under shadow it is composed and passed with the mode as its decision gate,
// every later pass reading key.key_cap; under enforce the pipeline hands it
// out with its cap check. A cap with windows needs the key windows' mode
// too. A strict key with a cap, and a cap Go does not read exactly, pass as
// before, whatever the mode.
func TestTheSoftCapsModeGatesACappedKey(t *testing.T) {
	capped := map[string]any{"limit_microdollars": 9_000_000}
	sharded := map[string]any{"limit_microdollars": 9_000_000, "usage_shard_count": 4}
	windowed := map[string]any{"limit_microdollars": 9_000_000, "limit_daily_microdollars": 5000}
	alertOnly := map[string]any{"limit_microdollars": 9_000_000, "limit_daily_microdollars": 5000,
		"budget_alert_only": true}
	shadow, enforce := routingsnapshot.SoftCapsShadow, routingsnapshot.SoftCapsEnforce
	windowsOn := routingsnapshot.KeyWindowsEnforce
	paused := func(r *gwstate.Read) { r.CreditState.Paused = true }
	stale := func(r *gwstate.Read) { r.Credit = gwstate.Stale }
	for _, v := range []struct {
		name    string
		fields  map[string]any
		mode    string
		windows string
		change  func(*gwstate.Read)
		pass    string
		gate    string
		decided bool
		shards  int
		checked bool // the decision carries a window check too
	}{
		{"absent", capped, "", "", nil, PassKeyCap, "", false, 0, false},
		{"absent, key windows enforce", capped, "", windowsOn, nil, PassKeyCap, "", false, 0, false},
		{"absent, a cap and a window", windowed, "", windowsOn, nil, PassKeyCap, "", false, 0, false},
		{"absent, four shards", sharded, "", "", nil, PassKeyCap, "", false, 0, false},
		{"shadow", capped, shadow, "", nil, PassKeyCap, PassKeyCap, true, 1, false},
		{"shadow, four shards", sharded, shadow, "", nil, PassKeyCap, PassKeyCap, true, 4, false},
		{"enforce", capped, enforce, "", nil, "", "", true, 1, false},
		{"enforce, four shards", sharded, enforce, "", nil, "", "", true, 4, false},
		// A later gate: its own reason under enforce, the mode's under
		// shadow, and today's before any of it under off.
		{"absent, paused", capped, "", "", paused, PassKeyCap, "", false, 0, false},
		{"shadow, paused", capped, shadow, "", paused, PassKeyCap, "", false, 0, false},
		{"enforce, paused", capped, enforce, "", paused, PassWorkspacePaused, "", false, 0, false},
		{"absent, credit stale", capped, "", "", stale, PassKeyCap, "", false, 0, false},
		{"shadow, credit stale", capped, shadow, "", stale, PassKeyCap, "", false, 0, false},
		{"enforce, credit stale", capped, enforce, "", stale, PassCacheWorkspace, "", false, 0, false},
		// A cap with enforcing windows must pass both modes' gates: the
		// cap's reason first, then the windows'.
		{"windows, both absent", windowed, "", "", nil, PassKeyCap, "", false, 0, false},
		{"windows, shadow, windows absent", windowed, shadow, "", nil, PassKeyCap, PassKeyCap, true, 1, true},
		{"windows, shadow, windows enforce", windowed, shadow, windowsOn, nil, PassKeyCap, PassKeyCap, true, 1, true},
		{"windows, enforce, windows absent", windowed, enforce, "", nil, PassKeyWindow, PassKeyWindow, true, 1, true},
		{"windows, enforce, windows alert", windowed, enforce, routingsnapshot.KeyWindowsAlert, nil, PassKeyWindow,
			PassKeyWindow, true, 1, true},
		{"windows, both enforce", windowed, enforce, windowsOn, nil, "", "", true, 1, true},
		// Alert-only windows are never checked, as on an uncapped key.
		{"alert only, enforce, windows absent", alertOnly, enforce, "", nil, PassKeyWindowAlert, PassKeyWindowAlert,
			true, 1, false},
		{"alert only, enforce, windows alert", alertOnly, enforce, routingsnapshot.KeyWindowsAlert, nil, "", "", true,
			1, false},
		{"alert only, both enforce", alertOnly, enforce, windowsOn, nil, "", "", true, 1, false},
		// Strict keys with a cap, and caps Go does not read exactly, pass as
		// before, whatever the mode.
		{"strict, enforce", map[string]any{"limit_microdollars": 9_000_000, "budget_strict": true}, enforce,
			windowsOn, nil, PassKeyCap, "", false, 0, false},
		{"strict, shadow", map[string]any{"limit_microdollars": 9_000_000, "budget_strict": true}, shadow, "", nil,
			PassKeyCap, "", false, 0, false},
		{"a float cap, enforce", map[string]any{"limit_microdollars": 9.5}, enforce, "", nil, PassKeyCap, "", false, 0,
			false},
		{"a string cap, enforce", map[string]any{"limit_microdollars": "9"}, enforce, "", nil, PassKeyCap, "", false,
			0, false},
		{"a float window, enforce", map[string]any{"limit_microdollars": 9, "limit_daily_microdollars": 5.5},
			enforce, windowsOn, nil, PassKeyCap, "", false, 0, false},
		// No cap: the mode changes nothing.
		{"no cap, enforce", map[string]any{"limit_microdollars": nil}, enforce, "", nil, "", "", true, 0, false},
	} {
		in := softCapInputs(t, v.fields, v.mode, v.windows)
		if v.change != nil {
			in = withRead(t, in, v.change)
		}
		d := Decide(in)
		if d.Pass != v.pass || d.DecideGate != v.gate || (d.ForShadow() != nil) != v.decided {
			t.Errorf("%s: passed %q gate %q decision %v, want %q %q %v", v.name, d.Pass, d.DecideGate,
				d.ForShadow() != nil, v.pass, v.gate, v.decided)
			continue
		}
		if _, ok := d.Admit(); ok != (v.pass == "") {
			t.Errorf("%s: Admit %v", v.name, ok)
		}
		dec := d.ForShadow()
		if dec == nil {
			continue
		}
		if v.shards == 0 {
			if dec.Cap != nil {
				t.Errorf("%s: an uncapped key's decision carries a cap check %+v", v.name, dec.Cap)
			}
			continue
		}
		if dec.Cap == nil || *dec.Cap != (CapCheck{Limit: 9_000_000, Shards: v.shards}) {
			t.Errorf("%s: cap check %+v", v.name, dec.Cap)
		}
		if (dec.Windows != nil) != v.checked || dec.StrictLimitless {
			t.Errorf("%s: window check %+v, strict %v", v.name, dec.Windows, dec.StrictLimitless)
		}
		// Composed as an uncapped key's: Stage D as for any key.
		if got := dec.Input.StageDReason; got != "not_streaming" {
			t.Errorf("%s: Stage D %q", v.name, got)
		}
	}
	// Under enforce the decide row is still a decision gate; under shadow
	// the mode comes before it.
	in := softCapInputs(t, capped, enforce, "")
	in.Decide = DecideView{}
	if d := Decide(in); d.Pass != PassCacheDecide || d.ForShadow() == nil {
		t.Errorf("decide copy stale, enforce: passed %q", d.Pass)
	}
	in = softCapInputs(t, capped, shadow, "")
	in.Decide = DecideView{}
	if d := Decide(in); d.Pass != PassKeyCap || d.DecideGate != PassKeyCap {
		t.Errorf("decide copy stale, shadow: passed %q gate %q", d.Pass, d.DecideGate)
	}
	// An unknown mode, which the policy's parser refuses, is off.
	unknown := "alert"
	in = softCapInputs(t, capped, "", "")
	p := *in.Policy
	p.FastpathPilotSoftCaps = &unknown
	in.Policy = &p
	if d := Decide(in); d.Pass != PassKeyCap || d.ForShadow() != nil {
		t.Errorf("an unknown mode: passed %q", d.Pass)
	}
	// An expired capped key is expired first, under every mode.
	for _, mode := range []string{"", shadow, enforce} {
		in := softCapInputs(t, map[string]any{"limit_microdollars": 9, "expires_at": "2026-01-01T00:00:00Z"}, mode, "")
		if d := Decide(in); d.Pass != PassKeyExpired || d.ForShadow() != nil {
			t.Errorf("expired under %q: passed %q", mode, d.Pass)
		}
	}
}

// TestSoftCapsOffIsTheDecisionOfBefore: the proof that off changes nothing
// the edge decides or says. With fastpath_pilot_soft_caps absent:
//
//   - every golden case Python's route answered still comes to the pass or
//     the decision the goldens record (TestEveryGoldenCaseThroughTheDecidePath
//     runs them all; here, the capped ones by name, each key.key_cap with no
//     decision composed);
//   - a capped key passes key.key_cap whatever the other two key modes are,
//     whatever its rows would say, and whatever a later gate would say;
//   - and for every golden case whose key has no cap the edge could read,
//     shadow and enforce decide exactly what absent decides: the same pass,
//     gate and decision, so the member moves nothing but capped keys.
func TestSoftCapsOffIsTheDecisionOfBefore(t *testing.T) {
	f := authorizeGoldens(t)
	capped := 0
	for _, c := range f.Cases {
		if !strings.HasPrefix(c.Name, "pass:key.key_cap") {
			continue
		}
		capped++
		in, _ := caseInputs(t, f, c)
		if in.Policy.FastpathPilotSoftCaps != nil {
			t.Fatalf("%s: the goldens' policy carries the member", c.Name)
		}
		if d := Decide(in); d.Pass != PassKeyCap || d.ForShadow() != nil || d.DecideGate != "" {
			t.Errorf("%s: off passed %q gate %q decision %v", c.Name, d.Pass, d.DecideGate, d.ForShadow() != nil)
		}
	}
	if capped < 12 {
		t.Fatalf("only %d capped goldens", capped)
	}
	for _, fields := range []map[string]any{
		{"limit_microdollars": 5},
		{"limit_microdollars": 0},
		{"limit_microdollars": 5, "usage_shard_count": 16},
		{"limit_microdollars": 5, "limit_daily_microdollars": 5},
		{"limit_microdollars": 5, "limit_monthly_microdollars": 5, "budget_alert_only": true},
		{"limit_microdollars": 5, "budget_strict": true},
		{"limit_microdollars": 5, "include_byok_in_limit": false},
		{"limit_microdollars": 5.5},
	} {
		for _, windows := range []string{"", routingsnapshot.KeyWindowsAlert, routingsnapshot.KeyWindowsEnforce} {
			for _, strict := range []string{"", routingsnapshot.StrictKeysShadow, routingsnapshot.StrictKeysEnforce} {
				in := softCapInputs(t, fields, "", windows)
				if strict != "" {
					p := *in.Policy
					p.FastpathPilotStrictKeys = &strict
					in.Policy = &p
				}
				for name, change := range map[string]func(*gwstate.Read){
					"as read": func(*gwstate.Read) {},
					"paused":  func(r *gwstate.Read) { r.CreditState.Paused = true },
					"in debt": func(r *gwstate.Read) { r.CreditState.InDebt = true },
					"stale":   func(r *gwstate.Read) { r.Credit = gwstate.Stale },
					"no rows": func(r *gwstate.Read) { r.CreditRows = false },
				} {
					d := Decide(withRead(t, in, change))
					if d.Pass != PassKeyCap || d.ForShadow() != nil || d.DecideGate != "" {
						t.Errorf("%v, windows %q strict %q, %s: passed %q gate %q decision %v", fields, windows, strict,
							name, d.Pass, d.DecideGate, d.ForShadow() != nil)
					}
				}
			}
		}
	}
	// Every other key: the member moves nothing.
	others := 0
	for _, c := range f.Cases {
		if len(c.KeyCapRows) > 0 || c.Key.KeyBody == nil || strings.HasPrefix(c.Name, "pass:key.key_cap") {
			continue
		}
		others++
		off, _ := caseInputs(t, f, c)
		want := Decide(off)
		for _, mode := range []string{routingsnapshot.SoftCapsShadow, routingsnapshot.SoftCapsEnforce} {
			in, _ := caseInputs(t, f, withSoftCapsMode(c, mode))
			got := Decide(in)
			if got.Pass != want.Pass || got.DecideGate != want.DecideGate ||
				(got.ForShadow() != nil) != (want.ForShadow() != nil) {
				t.Errorf("%s under %s: passed %q gate %q decision %v; absent: %q %q %v", c.Name, mode, got.Pass,
					got.DecideGate, got.ForShadow() != nil, want.Pass, want.DecideGate, want.ForShadow() != nil)
				continue
			}
			if g, w := got.ForShadow(), want.ForShadow(); g != nil && (g.Cap != nil || g.Estimate != w.Estimate ||
				g.Reservation != w.Reservation || !reflect.DeepEqual(g.Input, w.Input)) {
				t.Errorf("%s under %s: another decision", c.Name, mode)
			}
		}
	}
	if others < 350 {
		t.Fatalf("only %d other goldens compared", others)
	}
}

// softCapDecideEdge is a decide edge over the plain answered case with its
// key's body changed by fields, the policy's soft caps mode set (absent for
// ""), and cap reads answered by read. Its process started more than
// CapPendingWindow ago (seasonCaps), so it tracks what it answers on the
// key; freshCapDecideEdge is the same edge as New makes it, just started.
func softCapDecideEdge(t *testing.T, fields map[string]any, mode string,
	read func(context.Context) ([]keycap.Row, error)) (*decideEdge, authorizeCase, *fakeCaps) {
	t.Helper()
	h, c, caps := freshCapDecideEdge(t, fields, mode, read)
	seasonCaps(h)
	return h, c, caps
}

func freshCapDecideEdge(t *testing.T, fields map[string]any, mode string,
	read func(context.Context) ([]keycap.Row, error)) (*decideEdge, authorizeCase, *fakeCaps) {
	t.Helper()
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	body := keyBodyWith(t, c, fields)
	c.Key.KeyBody = &body
	h := newDecideEdge(t, f, c, nil)
	if mode != "" {
		h.policy.FastpathPilotSoftCaps = &mode
	}
	caps := &fakeCaps{read: read}
	h.edge.decider.cfg.Caps = caps
	return h, c, caps
}

// TestTheCapCheckDecidesACappedKey (docs/design/
// fast-admission-e2-soft-caps.md sections 4.1 to 4.4): under enforce the
// decide path reads the key's rows once, by its key hash, within
// WindowReadBudget, and admits only with room for ten of the request's
// holds on every row, its 200 counting the read among its Spanner calls and
// the lease holding the reservation as for any key; every other verdict
// passes with its key_cap.* reason before the owner is asked. Under shadow
// and off the rows are never read.
func TestTheCapCheckDecidesACappedKey(t *testing.T) {
	const limit = int64(10_000_000)
	const hold = int64(2640) // the base case's estimate
	capped := map[string]any{"limit_microdollars": limit, "usage_shard_count": 2}
	half := limit / 2
	failed := errors.New("synthetic read failure")
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name string
			rows func() ([]keycap.Row, error)
			pass string
		}{
			{"fresh", func() ([]keycap.Row, error) { return []keycap.Row{capRow(0, half, 0), capRow(1, half, 0)}, nil }, ""},
			{"ten holds on the low row", func() ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, half, 0), capRow(1, half, half-10*hold)}, nil
			}, ""},
			{"one under ten holds on one row", func() ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, half, 0), capRow(1, half, half-10*hold+1)}, nil
			}, keycap.PassNear},
			{"one row spent", func() ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, half, 0), capRow(1, half, half)}, nil
			}, keycap.PassNear},
			{"past the cap", func() ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, half, limit), capRow(1, half, 0)}, nil
			}, keycap.PassNear},
			{"the cap was lowered", func() ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, half/2, 0), capRow(1, half/2, 0)}, nil
			}, keycap.PassConfigDrift},
			{"a row uncapped", func() ([]keycap.Row, error) {
				r := capRow(1, half, 0)
				r.Limit = spanner.NullInt64{}
				return []keycap.Row{capRow(0, half, 0), r}, nil
			}, keycap.PassConfigDrift},
			{"no rows", func() ([]keycap.Row, error) { return nil, nil }, keycap.PassRows},
			{"a shard missing", func() ([]keycap.Row, error) { return []keycap.Row{capRow(0, limit, 0)}, nil },
				keycap.PassRows},
			{"the key's shards grew", func() ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, half, 0), capRow(1, half/2, 0), capRow(2, half/2, 0)}, nil
			}, keycap.PassRows},
			{"a null counter", func() ([]keycap.Row, error) {
				r := capRow(1, half, 0)
				r.Reserved = spanner.NullInt64{}
				return []keycap.Row{capRow(0, half, 0), r}, nil
			}, keycap.PassRows},
			{"read failed", func() ([]keycap.Row, error) { return nil, failed }, keycap.PassUnread},
		} {
			h, c, caps := softCapDecideEdge(t, capped, routingsnapshot.SoftCapsEnforce,
				func(context.Context) ([]keycap.Row, error) { return v.rows() })
			before := time.Now()
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			calls := caps.seen()
			if len(calls) != 1 || calls[0].keyHash != c.Facts.Key.Hash ||
				!calls[0].deadline.Equal(before.Add(WindowReadBudget)) {
				t.Errorf("%s: reads %+v", v.name, calls)
			}
			counts := h.edge.DecideCounts()
			outcome := "verdict.admit"
			if v.pass != "" {
				outcome = "verdict." + v.pass
			}
			if counts.Caps["reads"] != 1 || counts.Caps[outcome] != 1 || len(counts.Windows) != 0 {
				t.Errorf("%s: cap counts %v, window counts %v", v.name, counts.Caps, counts.Windows)
			}
			if (counts.Caps["unread"] == 1) != (v.pass == keycap.PassUnread) {
				t.Errorf("%s: unread %d", v.name, counts.Caps["unread"])
			}
			if v.pass != "" {
				if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[v.pass] != 1 ||
					len(h.rows.inserted()) != 0 {
					t.Errorf("%s: %d, %d admits, passed %v; want %q", v.name, rec.Code, len(admits), counts.Passed, v.pass)
				}
				continue
			}
			// Answered: the lease holds the reservation, the rows are the
			// uncapped key's, and the read is one of the 200's three Spanner calls
			// (cap read, lease read, commit).
			inserted := h.rows.inserted()
			if rec.Code != http.StatusOK || len(admits) != 1 || counts.Answered != 1 || len(inserted) != 1 ||
				admits[0].Estimate != hold || inserted[0].Reservation.KeyHash != c.Facts.Key.Hash ||
				!bytes.Contains(rec.Body.Bytes(), []byte(`"spanner_rpcs":3,`)) {
				t.Errorf("%s: %d, %d admits, passed %v: %s", v.name, rec.Code, len(admits), counts.Passed, rec.Body.Bytes())
			}
		}
		// Under shadow and off the pipeline passes the key, and nothing is read.
		for _, mode := range []string{"", routingsnapshot.SoftCapsShadow} {
			h, c, caps := softCapDecideEdge(t, capped, mode, func(context.Context) ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, half, 0), capRow(1, half, 0)}, nil
			})
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if rec.Code != http.StatusTeapot || len(admits) != 0 || len(caps.seen()) != 0 || len(counts.Caps) != 0 ||
				counts.Passed[PassKeyCap] != 1 || len(counts.Passed) != 1 {
				t.Errorf("mode %q: %d, %d admits, %d reads, passed %v, caps %v", mode, rec.Code, len(admits),
					len(caps.seen()), counts.Passed, counts.Caps)
			}
		}
	})
}

// TestACappedKeyIsNeverAdmittedUnread: under enforce, a decide path with no
// cap reader passes every capped key (key_cap.unread) without asking the
// owner, and a read that does not answer ends at WindowReadBudget and passes
// the same way, well inside the decide budget.
func TestACappedKeyIsNeverAdmittedUnread(t *testing.T) {
	capped := map[string]any{"limit_microdollars": 10_000_000}
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	body := keyBodyWith(t, c, capped)
	c.Key.KeyBody = &body
	bubble.Test(t, func(t *testing.T) {
		makeEdge := func(read func(context.Context) ([]keycap.Row, error)) (*decideEdge, *fakeCaps) {
			h := newDecideEdge(t, f, c, nil)
			mode := routingsnapshot.SoftCapsEnforce
			h.policy.FastpathPilotSoftCaps = &mode
			caps := &fakeCaps{read: read}
			h.edge.decider.cfg.Caps = caps
			seasonCaps(h)
			return h, caps
		}
		h, _ := makeEdge(nil)
		h.edge.decider.cfg.Caps = nil
		rec := h.send(t, c)
		admits, _, _ := h.admitter.seen()
		counts := h.edge.DecideCounts()
		if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[keycap.PassUnread] != 1 ||
			counts.Caps["reads"] != 0 || counts.Caps["unread"] != 1 {
			t.Fatalf("no reader: %d, %d admits, passed %v, caps %v", rec.Code, len(admits), counts.Passed, counts.Caps)
		}
		h, caps := makeEdge(func(ctx context.Context) ([]keycap.Row, error) {
			<-ctx.Done()
			return nil, ctx.Err()
		})
		start := time.Now()
		rec = h.send(t, c)
		took := time.Since(start)
		admits, _, _ = h.admitter.seen()
		if rec.Code != http.StatusTeapot || len(admits) != 0 || len(caps.seen()) != 1 ||
			h.edge.DecideCounts().Passed[keycap.PassUnread] != 1 {
			t.Fatalf("a slow read: %d, %d admits, passed %v", rec.Code, len(admits), h.edge.DecideCounts().Passed)
		}
		if took != WindowReadBudget {
			t.Fatalf("the pass came %v after the request, want %v", took, WindowReadBudget)
		}
		if WindowReadBudget >= DecideBudget {
			t.Fatal("the cap read's budget must end inside the decide budget")
		}
		took, rec = lateIn(t, f, c, h, WindowReadBudget/2)
		if took != DecideBudget {
			t.Fatalf("a late cap read: the pass came %v after the request, want %v", took, DecideBudget)
		}
		admits, _, _ = h.admitter.seen()
		if rec.Code != http.StatusTeapot || len(admits) != 0 || len(caps.seen()) != 2 ||
			h.edge.DecideCounts().Passed[keycap.PassUnread] != 2 {
			t.Fatalf("a late cap read: %d, %d admits, passed %v", rec.Code, len(admits), h.edge.DecideCounts().Passed)
		}
		// A third within the period is no longer a slow read or two: it is told.
		a := &alerts{}
		h.edge.decider.cfg.Alert = a.raise
		h.send(t, c)
		h.edge.decider.flush()
		if raised := a.taken(); len(raised[AlertCapUnread]) != 1 {
			t.Fatalf("three reads that failed: raised %v, want %s once", raised, AlertCapUnread)
		}
	})
}

// TestTheCapCheckIsAgainstTheEstimate (section 4.1): Python holds the model
// estimate on the key, never the reservation the lease holds, which the
// output hold cap makes smaller. With room for ten reservations but not ten
// estimates, the key passes key_cap.near; with ten estimates it is answered,
// the lease still holding the reservation.
func TestTheCapCheckIsAgainstTheEstimate(t *testing.T) {
	const name = "answer:estimate:hold_cap:deepseek/deepseek-v4-flash:1000+131072"
	const limit = int64(1_000_000_000_000)
	fields := map[string]any{"limit_microdollars": limit}
	f := authorizeGoldens(t)
	base := authorizeCaseNamed(t, name)
	body := keyBodyWith(t, base, fields)
	base.Key.KeyBody = &body
	in, _ := caseInputs(t, f, withSoftCapsMode(base, routingsnapshot.SoftCapsEnforce))
	dec := Decide(in).ForShadow()
	if dec == nil || dec.Cap == nil || dec.Reservation >= dec.Estimate {
		t.Fatalf("the case must hold a reservation below its estimate: %+v", dec)
	}
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			room int64
			pass string
		}{
			{10 * dec.Reservation, keycap.PassNear},
			{10*dec.Estimate - 1, keycap.PassNear},
			{10 * dec.Estimate, ""},
		} {
			c := base
			h := newDecideEdge(t, f, c, nil)
			seasonCaps(h)
			mode := routingsnapshot.SoftCapsEnforce
			h.policy.FastpathPilotSoftCaps = &mode
			h.edge.decider.cfg.Caps = &fakeCaps{read: func(context.Context) ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, limit, limit-v.room)}, nil
			}}
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if v.pass != "" {
				if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[v.pass] != 1 {
					t.Errorf("room %d: %d, %d admits, passed %v; want %q", v.room, rec.Code, len(admits), counts.Passed,
						v.pass)
				}
				continue
			}
			if rec.Code != http.StatusOK || len(admits) != 1 || admits[0].Estimate != dec.Reservation {
				t.Errorf("room %d: %d, %d admits, passed %v", v.room, rec.Code, len(admits), counts.Passed)
			}
		}
		// The pending sum is in estimates too (section 4.5): what the first
		// answer leaves pending is its estimate, and the second request needs
		// ten of its own estimates beside it. With room for eleven estimates
		// less one microdollar the first is answered and the second is busy. A
		// charge of the reservation, or a second check of ten reservations,
		// would leave room and answer it.
		h := newDecideEdge(t, f, base, nil)
		seasonCaps(h)
		mode := routingsnapshot.SoftCapsEnforce
		h.policy.FastpathPilotSoftCaps = &mode
		h.edge.decider.cfg.Mint = Mint{}
		room := 11*dec.Estimate - 1
		h.edge.decider.cfg.Caps = &fakeCaps{read: func(context.Context) ([]keycap.Row, error) {
			return []keycap.Row{capRow(0, limit, limit-room)}, nil
		}}
		if rec := h.send(t, base); rec.Code != http.StatusOK {
			t.Fatalf("the first of two against eleven estimates: %d, passed %v", rec.Code, h.edge.DecideCounts().Passed)
		}
		if got, _ := pendingOf(h.edge.decider.capPending, base.Facts.Key.Hash); got != dec.Estimate {
			t.Errorf("pending after the first answer %d, want the estimate %d (the reservation is %d)", got, dec.Estimate,
				dec.Reservation)
		}
		rec := h.send(t, base)
		admits, _, _ := h.admitter.seen()
		if rec.Code != http.StatusTeapot || len(admits) != 1 || h.edge.DecideCounts().Passed[keycap.PassBusy] != 1 {
			t.Errorf("the second against eleven estimates less one: %d, %d admits, passed %v; want busy", rec.Code, len(admits),
				h.edge.DecideCounts().Passed)
		}
	})
}

// TestACapAndWindowsAreCheckedOnOneRead (section 4.3): a key with a
// lifetime cap and an enforcing window is admitted only when both checks
// admit, on the cap's one read (the window reader is never asked), the cap
// first: its reason when both would pass the request, the window's when the
// cap has room; and the window verdict is counted with the window checks.
func TestACapAndWindowsAreCheckedOnOneRead(t *testing.T) {
	const limit, daily = int64(10_000_000), int64(1_000_000)
	fields := map[string]any{"limit_microdollars": limit, "limit_daily_microdollars": daily}
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name            string
			usage, dayUsage int64
			dayLimit        int64
			pass, window    string
		}{
			{"room under both", 0, 0, daily, "", "verdict.admit"},
			{"the window spent", 0, daily, daily, keywindow.PassExceeded, "verdict." + keywindow.PassExceeded},
			{"the window's mirror drifted", 0, 0, daily * 2, keywindow.PassConfigDrift,
				"verdict." + keywindow.PassConfigDrift},
			{"the cap near, the window with room", limit - 100, 0, daily, keycap.PassNear, ""},
			{"both spent", limit, daily, daily, keycap.PassNear, ""},
		} {
			var at time.Time
			h, c, caps := softCapDecideEdge(t, fields, routingsnapshot.SoftCapsEnforce,
				func(context.Context) ([]keycap.Row, error) {
					day, _, _ := keywindow.Floors(at)
					r := capRow(0, limit, v.usage)
					r.Windows.DayUsage = spanner.NullInt64{Int64: v.dayUsage, Valid: true}
					r.Windows.DayStart = spanner.NullTime{Time: day, Valid: true}
					r.Windows.DayLimit = spanner.NullInt64{Int64: v.dayLimit, Valid: true}
					return []keycap.Row{r}, nil
				})
			at = c.at()
			windowsMode := routingsnapshot.KeyWindowsEnforce
			h.policy.FastpathPilotKeyWindows = &windowsMode
			windows := &fakeWindows{read: func(context.Context) ([]keywindow.Row, error) {
				t.Errorf("%s: the window reader was asked", v.name)
				return nil, nil
			}}
			h.edge.decider.cfg.Windows = windows
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if len(caps.seen()) != 1 || len(windows.seen()) != 0 || counts.Caps["reads"] != 1 ||
				counts.Windows["reads"] != 0 {
				t.Errorf("%s: %d cap reads, %d window reads, counts %v %v", v.name, len(caps.seen()), len(windows.seen()),
					counts.Caps, counts.Windows)
			}
			if (v.window == "" && len(counts.Windows) != 0) || (v.window != "" && counts.Windows[v.window] != 1) {
				t.Errorf("%s: window counts %v, want %q", v.name, counts.Windows, v.window)
			}
			if v.pass != "" {
				if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[v.pass] != 1 {
					t.Errorf("%s: %d, %d admits, passed %v; want %q", v.name, rec.Code, len(admits), counts.Passed, v.pass)
				}
				continue
			}
			if rec.Code != http.StatusOK || len(admits) != 1 || !bytes.Contains(rec.Body.Bytes(), []byte(`"spanner_rpcs":3,`)) {
				t.Errorf("%s: %d, %d admits, passed %v", v.name, rec.Code, len(admits), counts.Passed)
			}
		}
	})
}

// softCapGoldens are the goldens of capped keys that are not strict, each
// with what the cap check makes of its rows (docs/design/
// fast-admission-e2-soft-caps.md section 7).
var softCapGoldens = []struct {
	name    string
	verdict string // "" admits
	windows bool   // the decision carries a window check
}{
	{"pass:key.key_cap", "", false},
	{"pass:key.key_cap:ten_holds", "", false},
	{"pass:key.key_cap:under_ten_holds", keycap.PassNear, false},
	{"pass:key.key_cap:one_hold", keycap.PassNear, false},
	{"pass:key.key_cap:under_one_hold", keycap.PassNear, false},
	{"pass:key.key_cap:held", keycap.PassNear, false},
	{"pass:key.key_cap:byok_counted", keycap.PassNear, false},
	{"pass:key.key_cap:byok_excluded", "", false},
	{"pass:key.key_cap:no_row", keycap.PassRows, false},
	{"pass:key.key_cap:row_uncapped", keycap.PassConfigDrift, false},
	{"pass:key.key_cap:row_limit_differs", keycap.PassConfigDrift, false},
	{"pass:key.key_cap:two_shards", "", false},
	{"pass:key.key_cap:two_shards:one_spent", keycap.PassNear, false},
	{"pass:key.key_cap:windows", "", true},
	{"pass:key.key_cap:alert_only", "", false},
}

// TestTheSoftCapGoldensUnderEachMode (docs/design/
// fast-admission-e2-soft-caps.md section 7): the golden cases Python's own
// route answered for capped keys, under each mode of the edge policy's
// fastpath_pilot_soft_caps. Each passes as key.key_cap with the member
// absent. Under shadow and enforce Go composes it, and its 200, staged
// under Python's ids, is Python's own 200 byte for byte (the same estimate,
// reservation, fingerprint and scope), while Python's reservation row holds
// the estimate on the key and Go's holds nothing on it. The cap check over
// the rows Python's world held admits only where Python answered 200, and
// passes every key Python refused; a strict key with a cap passes as before
// under every mode.
func TestTheSoftCapGoldensUnderEachMode(t *testing.T) {
	f := authorizeGoldens(t)
	shadow, enforce := routingsnapshot.SoftCapsShadow, routingsnapshot.SoftCapsEnforce
	windowsOn := json.RawMessage(`"` + routingsnapshot.KeyWindowsEnforce + `"`)
	admitted, refused := 0, 0
	for _, g := range softCapGoldens {
		base := authorizeCaseNamed(t, g.name)
		if base.KeyCapRows == nil {
			t.Fatalf("%s: the golden records no key_cap_rows", g.name)
		}
		for _, mode := range []string{"", shadow, enforce} {
			c := withSoftCapsMode(base, mode)
			// The key windows' mode as production holds it.
			c.PolicyPatch["fastpath_pilot_key_windows"] = windowsOn
			label := g.name + "@" + mode
			in, _ := caseInputs(t, f, c)
			d := Decide(in)
			wantPass := map[string]string{"": PassKeyCap, shadow: PassKeyCap, enforce: ""}[mode]
			if d.Pass != wantPass || (d.ForShadow() != nil) != (mode != "") {
				t.Errorf("%s: passed %q decision %v, want %q", label, d.Pass, d.ForShadow() != nil, wantPass)
				continue
			}
			dec := d.ForShadow()
			if dec == nil {
				continue
			}
			if dec.Cap == nil || (dec.Windows != nil) != g.windows || len(base.KeyCapRows) > dec.Cap.Shards {
				t.Errorf("%s: cap %+v windows %+v over %d rows", label, dec.Cap, dec.Windows, len(base.KeyCapRows))
			}
			// The check, over the rows as Python's world held them.
			check := readCap(context.Background(), &fakeCaps{read: func(context.Context) ([]keycap.Row, error) {
				return capRowsOf(base), nil
			}}, dec, c.at(), time.Now().Add(time.Second))
			if check.verdict.Pass != g.verdict || check.verdict.Admit() != (g.verdict == "") {
				t.Errorf("%s: the cap check %+v, want %q", label, check.verdict, g.verdict)
			}
			if g.windows && (check.windows == nil || !check.windows.verdict.Admit()) {
				t.Errorf("%s: the window check on the same rows: %+v", label, check.windows)
			}
			python := base.Expect.Python
			if check.pass() == "" && python.Status != http.StatusOK {
				t.Errorf("%s: Go admits what Python answered %d", label, python.Status)
			}
			if python.Status != http.StatusOK {
				if mode == enforce {
					refused++
				}
				if base.Expect.Shadow != nil || python.Status != http.StatusPaymentRequired {
					t.Errorf("%s: Python's refusal %+v", label, python)
				}
				continue
			}
			s := base.Expect.Shadow
			if s == nil || python.Leased {
				t.Fatalf("%s: the golden holds no unleased 200 of Python's", label)
			}
			if dec.Estimate != s.Estimate || dec.Reservation != s.Reservation || dec.Identity.Fingerprint != s.Fingerprint ||
				dec.Identity.Scope != s.IdempotencyScope {
				t.Errorf("%s: estimate %d reservation %d fingerprint %s scope %s, Python's %d %d %s %s", label,
					dec.Estimate, dec.Reservation, dec.Identity.Fingerprint, dec.Identity.Scope, s.Estimate, s.Reservation,
					s.Fingerprint, s.IdempotencyScope)
			}
			authorization, _ := s.AuthorizationRow["authorization_id"].(string)
			reservation, _ := s.ReservationRow["reservation_id"].(string)
			staged, err := dec.Restage(authorization, reservation, dec.Input.IdempotencyKey, dec.Input.At)
			if err != nil {
				t.Fatalf("%s: %v", label, err)
			}
			composed, err := staged.Finish(c.Admitted.Envelope, endOfLifeOf(t, c))
			if err != nil {
				t.Fatalf("%s: %v", label, err)
			}
			if got := composed.Render(s.timing(), false); string(got) != s.Response {
				t.Errorf("%s: the 200 differs from Python's\n got %s\nwant %s", label, got, s.Response)
			}
			// The one money difference, by design: Python holds the estimate
			// on the key (none where the row carries no limit); the edge
			// holds nothing on it.
			held, _ := s.ReservationRow["key_reserved_micro"].(float64)
			if want := map[bool]int64{true: 0, false: s.Estimate}[g.name == "pass:key.key_cap:row_uncapped"]; int64(held) != want {
				t.Errorf("%s: Python's key hold %v, want %d", label, held, want)
			}
			if composed.Reservation.KeyHash != dec.KeyHash {
				t.Errorf("%s: the reservation names key %q", label, composed.Reservation.KeyHash)
			}
			if mode == enforce && check.pass() == "" {
				admitted++
			}
		}
	}
	if admitted < 6 || refused < 2 {
		t.Fatalf("%d goldens admitted under enforce, %d Python refused", admitted, refused)
	}
	// A strict key with a cap: key.key_cap, whatever the mode, never
	// composed.
	for _, mode := range []string{"", shadow, enforce} {
		in, _ := caseInputs(t, f, withSoftCapsMode(authorizeCaseNamed(t, "pass:key.key_cap:strict"), mode))
		if d := Decide(in); d.Pass != PassKeyCap || d.ForShadow() != nil {
			t.Errorf("the strict capped key under %q: passed %q", mode, d.Pass)
		}
	}
}

// TestTheSoftCapGoldensThroughTheDecidePath: under enforce, each golden
// through the edge with its rows as Python's world held them. The ones with
// ten holds of room are answered, the lease holding the reservation and
// nothing held on the key; every other passes to Python with its key_cap.*
// reason, the owner never asked; and none Python refused is answered.
func TestTheSoftCapGoldensThroughTheDecidePath(t *testing.T) {
	f := authorizeGoldens(t)
	bubble.Test(t, func(t *testing.T) {
		for _, g := range softCapGoldens {
			c := withSoftCapsMode(authorizeCaseNamed(t, g.name), routingsnapshot.SoftCapsEnforce)
			c.PolicyPatch["fastpath_pilot_key_windows"] = json.RawMessage(`"` + routingsnapshot.KeyWindowsEnforce + `"`)
			h := newDecideEdge(t, f, c, nil)
			seasonCaps(h)
			rows := capRowsOf(c)
			caps := &fakeCaps{read: func(context.Context) ([]keycap.Row, error) { return rows, nil }}
			h.edge.decider.cfg.Caps = caps
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if len(caps.seen()) != 1 {
				t.Errorf("%s: %d cap reads", g.name, len(caps.seen()))
			}
			if g.verdict != "" {
				if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[g.verdict] != 1 ||
					len(h.rows.inserted()) != 0 {
					t.Errorf("%s: %d, %d admits, passed %v; want %q", g.name, rec.Code, len(admits), counts.Passed, g.verdict)
				}
				continue
			}
			s := c.Expect.Shadow
			if c.Expect.Python.Status != http.StatusOK || s == nil {
				t.Fatalf("%s: answered where Python did not", g.name)
			}
			inserted := h.rows.inserted()
			if rec.Code != http.StatusOK || len(admits) != 1 || len(inserted) != 1 || admits[0].Estimate != s.Reservation ||
				admits[0].Workspace != c.Facts.Key.WorkspaceID {
				t.Errorf("%s: %d, %d admits, passed %v", g.name, rec.Code, len(admits), counts.Passed)
				continue
			}
			// Go's rows for it are a leased authorization's, as for any key.
			if a := inserted[0].Authorization; a.EstimatedMicrodollars != s.Estimate || a.KeyHash != c.Facts.Key.Hash {
				t.Errorf("%s: the authorization row %+v", g.name, a)
			}
		}
	})
}

// softCapShadowEdge is a full-shadow edge over the golden case named, under
// the soft caps' mode, its cap reads answered with the golden's rows.
func softCapShadowEdge(t *testing.T, name, mode string) (*fullEdge, authorizeCase, *fakeCaps) {
	t.Helper()
	f := authorizeGoldens(t)
	c := withSoftCapsMode(authorizeCaseNamed(t, name), mode)
	c.PolicyPatch["fastpath_pilot_key_windows"] = json.RawMessage(`"` + routingsnapshot.KeyWindowsEnforce + `"`)
	rows := capRowsOf(c)
	caps := &fakeCaps{read: func(context.Context) ([]keycap.Row, error) { return rows, nil }}
	h := newFullEdge(t, f, c, newFakePython(t), func(cfg *DecideShadowConfig) { cfg.Caps = caps })
	return h, c, caps
}

// TestTheSoftCapGoldensThroughTheShadow (section 6): under shadow, the full
// shadow follows each capped key the edge passes, makes the cap check off
// the request path, and compares. Where Go would admit, Python's 200 agrees
// with Go's composition byte for byte, its rows today's path's
// (python_not_leased). Where Go would pass, Python's 200 is
// python_answered_go_passed by the cap's reason and its 402 passed by it.
// Every class is counted in the soft_cap map, the reads in caps; nothing
// pages.
func TestTheSoftCapGoldensThroughTheShadow(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		for _, g := range softCapGoldens {
			h, c, caps := softCapShadowEdge(t, g.name, routingsnapshot.SoftCapsShadow)
			var alerts []string
			h.edge.full.cfg.Alert = func(kind, _, what string) { alerts = append(alerts, kind+": "+what) }
			s := c.Expect.Shadow
			if s != nil {
				answered := c
				answered.Expect = *s
				id, _ := s.AuthorizationRow["authorization_id"].(string)
				h.rows.by[id] = storedRows(t, answered)
				h.answer(answerWith(http.StatusOK, []byte(s.Response)))
			} else {
				h.answer(answerWith(c.Expect.Python.Status, errorBody(c.Expect.Python.Status, capRefusal,
					"API key spend limit exceeded")))
			}
			h.send(t, c)
			want := ClassAgreeFull
			switch {
			case g.verdict != "" && s != nil:
				want = ClassPythonAnsweredGoPassed + "." + g.verdict
			case g.verdict != "":
				want = ClassGoPassed + "." + g.verdict
			}
			got := h.edge.DecideShadowCounts()
			if got.Classes[want] != 1 || len(got.Classes) != 1 {
				t.Errorf("%s: classes %v (fields %v), want %s", g.name, got.Classes, got.Fields, want)
			}
			if got.SoftCap[want] != 1 || len(got.SoftCap) != 1 {
				t.Errorf("%s: soft_cap %v, want %s", g.name, got.SoftCap, want)
			}
			outcome := "verdict.admit"
			if g.verdict != "" {
				outcome = "verdict." + g.verdict
			}
			if len(caps.seen()) != 1 || got.Caps["read.made"] != 1 || got.Caps[outcome] != 1 {
				t.Errorf("%s: %d cap reads, caps %v", g.name, len(caps.seen()), got.Caps)
			}
			if got.Decide[PassKeyCap] != 1 {
				t.Errorf("%s: the decision gate %v", g.name, got.Decide)
			}
			if want == ClassAgreeFull && got.Rows["python_not_leased"] != 1 {
				t.Errorf("%s: rows %v", g.name, got.Rows)
			}
			if g.windows != (got.Windows["read.made"] == 1) {
				t.Errorf("%s: window counts %v", g.name, got.Windows)
			}
			if len(alerts) != 0 {
				t.Errorf("%s: alerts %q", g.name, alerts)
			}
			// The gate's floor counts the key of a request Go passed as near
			// and Python refused for the cap, and no other.
			floor := map[bool]int{true: 1, false: 0}[g.verdict == keycap.PassNear && s == nil]
			if got.SoftCapNearRefusedKeys != floor || got.Caps["near.cap_refused"] != floor {
				t.Errorf("%s: %d keys and %d comparisons counted for the floor, want %d", g.name, got.SoftCapNearRefusedKeys,
					got.Caps["near.cap_refused"], floor)
			}
		}
	})
}

// softCapDecided is a capped key's decision under mode.
func softCapDecided(t *testing.T, mode string) (Decided, DecideInputs) {
	t.Helper()
	in := softCapInputs(t, map[string]any{"limit_microdollars": 10_000_000}, mode, "")
	d := Decide(in)
	if d.ForShadow() == nil || d.ForShadow().Cap == nil {
		t.Fatalf("%s: no capped decision: %q", mode, d.Pass)
	}
	return d, in
}

// TestTheShadowCountsACappedKeysComparisonsApart (section 6): the classes
// of a capped key's decisions go to the soft_cap map as well. With a cap
// verdict that admits, Python's 200 that is Go's answer agrees, and its 402
// of the cap is a cap race candidate, unconfirmed until its re-read
// (TestOnlyAReReadWithNoRoomConfirmsACapRace) and paged with the room and
// the need Go read. With one that passes, Python's 200 is
// python_answered_go_passed and its refusal passed, by the cap's reason,
// neither paged. With no verdict (no read), Python's refusal that says it is
// the cap's is cap_unchecked, never paged, while any other refusal stays
// the would-admit: a credit refusal, and a 402 whose body was not read,
// which may be one. A decision of an uncapped key is never counted there,
// and its 402 of a cap stays the would-admit.
//
// The caps map also counts what the gate's floors read: admit.answered, a
// check that admits whose answer from Python arrived, and near.cap_refused,
// a check that passed as key_cap.near where Python answered the cap's 402.
func TestTheShadowCountsACappedKeysComparisonsApart(t *testing.T) {
	var lines []string
	var alerts []string
	sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{},
		Alert: func(kind, _, what string) { alerts = append(alerts, kind+": "+what) }},
		func(format string, args ...any) {
			if strings.HasPrefix(format, "fastpath edge decide shadow: %s") {
				lines = append(lines, format)
			}
		}, time.Now, 0)
	if err != nil {
		t.Fatal(err)
	}
	shadow, shadowIn := softCapDecided(t, routingsnapshot.SoftCapsShadow)
	enforce, _ := softCapDecided(t, routingsnapshot.SoftCapsEnforce)
	plain := Decide(softCapInputs(t, map[string]any{"limit_microdollars": nil}, routingsnapshot.SoftCapsEnforce, ""))
	if plain.ForShadow() == nil || plain.ForShadow().Cap != nil {
		t.Fatalf("the control is no uncapped decision: %q", plain.Pass)
	}
	admit := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: 500_000, Need: 26_400}}
	near := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: 9_000, Need: 26_400, Pass: keycap.PassNear}}
	unread := &capRead{made: true, verdict: keycap.Verdict{Pass: keycap.PassUnread}}
	rowsInDoubt := &capRead{made: true, verdict: keycap.Verdict{Pass: keycap.PassRows}}
	capped := pyAnswer{status: http.StatusPaymentRequired,
		body: errorBody(http.StatusPaymentRequired, capRefusal, "API key spend limit exceeded")}
	credits := pyAnswer{status: http.StatusPaymentRequired,
		body: errorBody(http.StatusPaymentRequired, "insufficient_credits", "Insufficient credits")}
	ok := pyAnswer{status: http.StatusOK, body: goAnswer(t, shadow, shadowIn)}
	unavailable := pyAnswer{status: http.StatusServiceUnavailable,
		body: errorBody(http.StatusServiceUnavailable, "service_unavailable", "Persistent storage is temporarily unavailable; retry.")}
	busyKey := pyAnswer{status: http.StatusTooManyRequests,
		body: errorBody(http.StatusTooManyRequests, inFlightRefusal, inFlightMessage)}
	replay := pyAnswer{status: http.StatusOK, body: []byte(`{"data":{"idempotent_replay":true}}`)}
	for _, v := range []struct {
		name    string
		d       Decided
		a       pyAnswer
		c       *capRead
		class   string
		softCap bool
	}{
		{"agree", shadow, ok, admit, ClassAgreeFull, true},
		{"agree, no read", shadow, ok, nil, ClassAgreeFull, true},
		{"near, Python answered", shadow, ok, near, ClassPythonAnsweredGoPassed + "." + keycap.PassNear, true},
		{"unread, Python answered", enforce, ok, unread, ClassPythonAnsweredGoPassed + "." + keycap.PassUnread, true},
		{"near, Python refused the cap", shadow, capped, near, ClassGoPassed + "." + keycap.PassNear, true},
		{"near, Python refused credit", shadow, credits, near, ClassGoPassed + "." + keycap.PassNear, true},
		{"admit, Python refused the cap", shadow, capped, admit, ClassCapRaceUnconfirmed + ".402." + capRefusal, true},
		{"admit, Python refused credit", enforce, credits, admit, ClassWouldAdmit + ".402.insufficient_credits", true},
		{"admit, an unread 402", shadow, pyAnswer{status: http.StatusPaymentRequired, why: "bound"}, admit,
			ClassWouldAdmit + ".402.unread", true},
		{"admit, no answer from Python", shadow, pyAnswer{why: "wait"}, admit, ClassUnread + ".wait", true},
		// Answers that never reached Python's cap check say nothing of it.
		{"admit, a 503", shadow, unavailable, admit, ClassPythonError + ".503", true},
		{"admit, the in-flight gate's 429", shadow, busyKey, admit, ClassInFlightUnchecked + "." + inFlightNotDecided, true},
		{"admit, an idempotent replay", shadow, replay, admit, ClassPythonAnsweredGoPassed + ".insert.scope_taken", true},
		{"admit, a 200 not read", shadow, pyAnswer{status: http.StatusOK, why: "bound"}, admit, ClassUnread + ".bound", true},
		// Python's cap refusal beside a pass of Go's that is not near: the
		// floor counts none of them.
		{"rows in doubt, Python refused the cap", shadow, capped, rowsInDoubt, ClassGoPassed + "." + keycap.PassRows, true},
		{"unread, Python refused the cap", shadow, capped, unread, ClassGoPassed + "." + keycap.PassUnread, true},
		{"no read, Python refused the cap", shadow, capped, nil, ClassCapUnchecked + ".402." + capRefusal, true},
		{"no read, an unread 402", shadow, pyAnswer{status: http.StatusPaymentRequired, why: "bound"}, nil,
			ClassWouldAdmit + ".402.unread", true},
		{"no read, Python refused credit", shadow, credits, nil, ClassWouldAdmit + ".402.insufficient_credits", true},
		{"a 503", shadow, unavailable, near, ClassPythonError + ".503", true},
		{"not capped, Python refused a cap", plain, capped, nil, ClassWouldAdmit + ".402." + capRefusal, false},
		{"not capped, a verdict nobody made", plain, ok, near, ClassAgreeFull, false},
	} {
		r := sh.safeCompareCapped(v.d, v.a, nil, v.c, "")
		if r.class != v.class || r.softCap != v.softCap {
			t.Errorf("%s: class %q soft cap %v (fields %v), want %q %v", v.name, r.class, r.softCap, r.fields, v.class,
				v.softCap)
		}
		// Only Python's cap refusal of a check that admits is a race
		// candidate, and only its refusal of a check that passed as near
		// feeds the floor.
		if (r.capRace != nil) != (v.name == "admit, Python refused the cap") {
			t.Errorf("%s: cap race candidate %+v", v.name, r.capRace)
		}
		if r.nearCapRefused != (v.name == "near, Python refused the cap") ||
			r.nearCapRefused != slices.Contains(r.caps, "near.cap_refused") {
			t.Errorf("%s: counted for the floor %v, caps %v", v.name, r.nearCapRefused, r.caps)
		}
		sh.record("d", r)
	}
	sh.mu.Lock()
	counted, caps := clonedCounts(sh.totals.softCap), clonedCounts(sh.totals.caps)
	sh.mu.Unlock()
	want := map[string]int{ClassAgreeFull: 2, ClassPythonAnsweredGoPassed + "." + keycap.PassNear: 1,
		ClassPythonAnsweredGoPassed + "." + keycap.PassUnread: 1, ClassGoPassed + "." + keycap.PassNear: 2,
		ClassGoPassed + "." + keycap.PassRows: 1, ClassGoPassed + "." + keycap.PassUnread: 1,
		ClassCapRaceUnconfirmed + ".402." + capRefusal: 1, ClassWouldAdmit + ".402.insufficient_credits": 2,
		ClassWouldAdmit + ".402.unread": 2, ClassUnread + ".wait": 1, ClassUnread + ".bound": 1,
		ClassInFlightUnchecked + "." + inFlightNotDecided: 1, ClassPythonAnsweredGoPassed + ".insert.scope_taken": 1,
		ClassCapUnchecked + ".402." + capRefusal: 1, ClassPythonError + ".503": 2}
	if len(counted) != len(want) {
		t.Fatalf("the soft_cap counts %v, want %v", counted, want)
	}
	for class, n := range want {
		if counted[class] != n {
			t.Errorf("soft_cap %s: %d, want %d (%v)", class, counted[class], n, counted)
		}
	}
	if caps["read.made"] != 16 || caps["read.none"] != 4 || caps["verdict.admit"] != 9 ||
		caps["verdict."+keycap.PassNear] != 4 || caps["verdict."+keycap.PassUnread] != 2 ||
		caps["verdict."+keycap.PassRows] != 1 {
		t.Errorf("the caps counts %v", caps)
	}
	// The gate's floors. Two of the nine checks that admit were answered by
	// Python's own cap check: the 200 it authorized afresh and the 402 that
	// names the cap. Its credit refusal, the 402 and the 200 not read, the
	// answer that never came, the 503, the in-flight gate's 429 and the
	// replay never reached that check. And one check met Python's cap
	// refusal as near: not the near beside a credit refusal, a 200 or a
	// 503, and not the cap refusal beside rows in doubt or an unread check.
	if caps["admit.answered"] != 2 || caps["near.cap_refused"] != 1 {
		t.Errorf("the gate's counts: %v", caps)
	}
	// A check whose cap admits and whose window does not is no admit: Go
	// would pass the request.
	windowed := &capRead{made: true, verdict: admit.verdict, windows: &windowRead{made: true,
		verdict: keywindow.Verdict{Decided: true, Pass: keywindow.PassExceeded}}}
	if r := compareCapped(fullResult{class: ClassAgreeFull}, shadow, ok, windowed); slices.Contains(r.caps, "admit.answered") ||
		!slices.Contains(r.caps, "verdict.admit") {
		t.Errorf("a cap that admits beside a window that does not: %v", r.caps)
	}
	if r := compareCapped(fullResult{class: ClassAgreeFull}, shadow, ok, admit); !slices.Contains(r.caps, "admit.answered") {
		t.Errorf("a check that admits, answered: %v", r.caps)
	}
	// The narrowed in-flight gate's 429 is classed as the first message is
	// and never reaches Python's cap check; an unknown 429 rate_limited
	// message stays a paging would-admit.
	busyKeyReserve := pyAnswer{status: http.StatusTooManyRequests,
		body: errorBody(http.StatusTooManyRequests, inFlightRefusal, inFlightReserveMessage)}
	if r := sh.safeCompareCapped(shadow, busyKeyReserve, nil, admit, ""); r.class != ClassInFlightUnchecked+"."+inFlightNotDecided ||
		!r.softCap || r.capRace != nil || slices.Contains(r.caps, "admit.answered") {
		t.Errorf("narrowed in-flight gate 429 on a capped key: %+v", r)
	}
	unknownRateLimited := pyAnswer{status: http.StatusTooManyRequests,
		body: errorBody(http.StatusTooManyRequests, inFlightRefusal, "Too many concurrent writes for this API key")}
	if r := sh.safeCompareCapped(shadow, unknownRateLimited, nil, admit, ""); r.class != ClassWouldAdmit+".429."+inFlightRefusal ||
		!r.softCap {
		t.Errorf("unknown rate_limited 429 on a capped key: %+v", r)
	}
	// The would-admits page (four of a capped key's, one of the control's)
	// and so does the unconfirmed cap race; the checks that admitted carry
	// the room and the need Go read. Nothing else pages.
	if len(alerts) != 6 {
		t.Fatalf("alerts %q, want the five would-admits and the unconfirmed race", alerts)
	}
	noted, races := 0, 0
	for _, a := range alerts {
		if !strings.HasPrefix(a, AlertWouldAdmit+": ") || strings.Contains(a, ClassCapUnchecked) {
			t.Errorf("alert %q", a)
		}
		if strings.Contains(a, " room=500000 need=26400") {
			noted++
		}
		if strings.Contains(a, ClassCapRaceUnconfirmed+".402."+capRefusal) {
			races++
		}
	}
	if noted != 3 || races != 1 {
		t.Errorf("%d alerts carry the room and the need, %d the unconfirmed race: %q", noted, races, alerts)
	}
	sh.flush()
	if len(lines) != 1 || !strings.HasSuffix(lines[0], " strict=%s soft_cap=%s caps=%s") {
		t.Fatalf("the period's line: %q", lines)
	}
	counts := (&Edge{full: sh}).DecideShadowCounts()
	if counts.SoftCap == nil || counts.Caps == nil {
		t.Fatal("DecideShadowCounts has no soft_cap or caps map")
	}
}

// TestTheSoftCapCountsReadBack: the shadow's line, soft_cap and caps maps
// included, and the decide path's with its caps map, are ones the count
// reader reads (counts.go), so fastpathwatch sums them.
func TestTheSoftCapCountsReadBack(t *testing.T) {
	var lines []string
	sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{}},
		func(format string, args ...any) {
			if strings.HasPrefix(format, "fastpath edge decide shadow: %s") {
				lines = append(lines, fmt.Sprintf(format, args...))
			}
		}, time.Now, 0)
	if err != nil {
		t.Fatal(err)
	}
	d, in := softCapDecided(t, routingsnapshot.SoftCapsShadow)
	ok := pyAnswer{status: http.StatusOK, body: goAnswer(t, d, in)}
	admit := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: 1000, Need: 10}}
	near := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: 5, Need: 10, Pass: keycap.PassNear}}
	sh.record("snapshot=s policy=p", sh.safeCompareCapped(d, ok, nil, admit, ""))
	sh.record("snapshot=s policy=p", sh.safeCompareCapped(d, ok, nil, near, ""))
	sh.flush()
	if len(lines) != 1 {
		t.Fatalf("lines %q", lines)
	}
	l, parsed, err := ParseCountsLine(lines[0])
	if err != nil || !parsed {
		t.Fatalf("%v %v: %s", parsed, err, lines[0])
	}
	nearClass := ClassPythonAnsweredGoPassed + "." + keycap.PassNear
	if s := l.ByName["soft_cap"]; s[ClassAgreeFull] != 1 || s[nearClass] != 1 || len(s) != 2 {
		t.Fatalf("the soft_cap map read back: %v", s)
	}
	if c := l.ByName["caps"]; c["read.made"] != 2 || c["verdict.admit"] != 1 || c["verdict."+keycap.PassNear] != 1 ||
		c["admit.answered"] != 1 {
		t.Fatalf("the caps map read back: %v", c)
	}
	// The decide path's line.
	bubble.Test(t, func(t *testing.T) {
		h, c, _ := softCapDecideEdge(t, map[string]any{"limit_microdollars": 10_000_000}, routingsnapshot.SoftCapsEnforce,
			func(context.Context) ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, 10_000_000, 9_999_999)}, nil
			})
		h.send(t, c)
		h.edge.decider.flush()
		decide := parsedLines(t, h.logs)
		if len(decide) != 1 || decide[0].ByName["caps"]["reads"] != 1 ||
			decide[0].ByName["caps"]["verdict."+keycap.PassNear] != 1 || decide[0].ByName["passed"][keycap.PassNear] != 1 {
			t.Fatalf("the decide line read back: %+v", decide)
		}
	})
}

// TestTheShadowReadsACappedKeysRowsOnceForBothChecks: for a key with a cap
// and an enforcing window the shadow makes the cap's read alone (its window
// reader is never asked) and counts the window check from the same rows;
// and with the cap checks' limiter spent it makes none, the comparison then
// unchecked. Python's cap refusal of the check that admits is re-read once
// (confirmCapRace): the rows still hold the room, so it is the would-admit.
func TestTheShadowReadsACappedKeysRowsOnceForBothChecks(t *testing.T) {
	f := authorizeGoldens(t)
	c := withSoftCapsMode(authorizeCaseNamed(t, "pass:key.key_cap:windows"), routingsnapshot.SoftCapsShadow)
	c.PolicyPatch["fastpath_pilot_key_windows"] = json.RawMessage(`"` + routingsnapshot.KeyWindowsEnforce + `"`)
	rows := capRowsOf(c)
	bubble.Test(t, func(t *testing.T) {
		for _, limited := range []bool{false, true} {
			caps := &fakeCaps{read: func(context.Context) ([]keycap.Row, error) { return rows, nil }}
			windows := &fakeWindows{read: func(context.Context) ([]keywindow.Row, error) {
				t.Error("the window reader was asked for a capped key")
				return nil, nil
			}}
			h := newFullEdge(t, f, c, newFakePython(t), func(cfg *DecideShadowConfig) {
				cfg.Caps, cfg.Windows = caps, windows
			})
			if limited {
				h.edge.full.capLimiter.Lock()
				h.edge.full.capLimiter.tokens, h.edge.full.capLimiter.at = 0, time.Now().Add(time.Hour)
				h.edge.full.capLimiter.Unlock()
			}
			h.answer(answerWith(http.StatusPaymentRequired, errorBody(http.StatusPaymentRequired, capRefusal,
				"API key spend limit exceeded")))
			h.send(t, c)
			got := h.edge.DecideShadowCounts()
			if limited {
				if len(caps.seen()) != 0 || got.Caps["read.none"] != 1 || got.Windows["read.none"] != 1 ||
					got.Classes[ClassCapUnchecked+".402."+capRefusal] != 1 {
					t.Errorf("limited: %d reads, caps %v, windows %v, classes %v", len(caps.seen()), got.Caps, got.Windows,
						got.Classes)
				}
				continue
			}
			// Room under both and Python's 402: the would-admit, after the
			// re-read that found the room still there.
			if len(caps.seen()) != 2 || len(windows.seen()) != 0 || got.Caps["verdict.admit"] != 1 ||
				got.Caps["race.refuted"] != 1 || got.Caps["read.made"] != 1 ||
				got.Windows["verdict.admit"] != 1 || got.Classes[ClassWouldAdmit+".402."+capRefusal] != 1 {
				t.Errorf("%d cap reads, %d window reads, caps %v, windows %v, classes %v", len(caps.seen()),
					len(windows.seen()), got.Caps, got.Windows, got.Classes)
			}
		}
	})
}

// TestOnlyAReReadWithNoRoomConfirmsACapRace (section 6): Python's cap
// refusal of a request Go read ten holds of room for is a race candidate,
// settled by one strong read more of the key's rows. Only rows that are
// still the cached cap's, whole, with no room for the request's hold on any
// row nor on all together confirm it (cap_race, counted in soft_cap, never
// paged): Python's own reserve refuses the request on those rows. Rows that
// still take the hold refute it (the would-admit). No re-read (no reader,
// the limiter, a failed or late read) and rows that are not the cached
// cap's leave it unconfirmed, a class of its own, and paged.
//
// Each candidate leaves one line to read, whatever became of it: its class,
// the key hash's first characters, the hold, the room and the need of Go's
// first read, the re-read's largest row room and pooled room (none where
// its rows gave no rooms), and why. A page carries the same.
func TestOnlyAReReadWithNoRoomConfirmsACapRace(t *testing.T) {
	const limit = int64(10_000_000)
	failed := errors.New("synthetic re-read failure")
	valid := func(v int64) spanner.NullInt64 { return spanner.NullInt64{Int64: v, Valid: true} }
	held := func(reserved int64) keycap.Row {
		r := capRow(0, limit, 0)
		r.Reserved = valid(reserved)
		return r
	}
	rows := func(rows ...keycap.Row) func(context.Context) ([]keycap.Row, error) {
		return func(context.Context) ([]keycap.Row, error) { return rows, nil }
	}
	uncapped := capRow(0, limit, limit)
	uncapped.Limit = spanner.NullInt64{}
	overflowing := capRow(0, limit, math.MaxInt64)
	overflowing.Reserved = valid(math.MaxInt64)
	capped := pyAnswer{status: http.StatusPaymentRequired,
		body: errorBody(http.StatusPaymentRequired, capRefusal, "API key spend limit exceeded")}
	for _, v := range []struct {
		name    string
		shards  int
		reread  func(hold int64) func(context.Context) ([]keycap.Row, error)
		noToken bool
		class   string
		count   string
		reads   int
	}{
		{"one under the hold is left", 1, func(hold int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit, limit-hold+1))
		}, false, ClassCapRace, "race.confirmed", 1},
		{"the key is spent", 1, func(int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit, limit))
		}, false, ClassCapRace, "race.confirmed", 1},
		{"the key is past its cap", 1, func(int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit, limit+5))
		}, false, ClassCapRace, "race.confirmed", 1},
		{"Python's holds took the room", 1, func(hold int64) func(context.Context) ([]keycap.Row, error) {
			return rows(held(limit - hold + 1))
		}, false, ClassCapRace, "race.confirmed", 1},
		{"two rows, neither with the hold nor both together", 2, func(hold int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit/2, limit/2-hold/2+1), capRow(1, limit/2, limit/2-hold/2+1))
		}, false, ClassCapRace, "race.confirmed", 1},
		// Rows that still take the hold: Python refused what they hold.
		{"exactly the hold is left", 1, func(hold int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit, limit-hold))
		}, false, ClassWouldAdmit, "race.refuted", 1},
		{"the rows of the first read", 1, func(int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit, 0))
		}, false, ClassWouldAdmit, "race.refuted", 1},
		{"two rows, the hold on both together", 2, func(hold int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit/2, limit/2-hold/2), capRow(1, limit/2, limit/2-hold/2))
		}, false, ClassWouldAdmit, "race.refuted", 1},
		{"two rows, the hold on one", 2, func(hold int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit/2, limit/2+hold), capRow(1, limit/2, limit/2-hold))
		}, false, ClassWouldAdmit, "race.refuted", 1},
		// Nothing the re-read can say.
		{"the re-read failed", 1, func(int64) func(context.Context) ([]keycap.Row, error) {
			return func(context.Context) ([]keycap.Row, error) { return nil, failed }
		}, false, ClassCapRaceUnconfirmed, "race.unconfirmed.unread", 1},
		{"the re-read ran late", 1, func(int64) func(context.Context) ([]keycap.Row, error) {
			return func(ctx context.Context) ([]keycap.Row, error) {
				<-ctx.Done()
				return nil, ctx.Err()
			}
		}, false, ClassCapRaceUnconfirmed, "race.unconfirmed.unread", 1},
		{"the limiter refused the re-read", 1, func(int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit, limit))
		}, true, ClassCapRaceUnconfirmed, "race.unconfirmed.limiter", 0},
		{"no rows", 1, func(int64) func(context.Context) ([]keycap.Row, error) { return rows() }, false,
			ClassCapRaceUnconfirmed, "race.unconfirmed.rows", 1},
		{"the key's shards grew", 1, func(int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit/2, limit/2), capRow(1, limit/2, limit/2))
		}, false, ClassCapRaceUnconfirmed, "race.unconfirmed.rows", 1},
		{"a shard is missing", 2, func(int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit, limit))
		}, false, ClassCapRaceUnconfirmed, "race.unconfirmed.rows", 1},
		{"the cap was lowered", 1, func(int64) func(context.Context) ([]keycap.Row, error) {
			return rows(capRow(0, limit/2, limit/2))
		}, false, ClassCapRaceUnconfirmed, "race.unconfirmed.drift", 1},
		{"the cap was removed", 1, func(int64) func(context.Context) ([]keycap.Row, error) { return rows(uncapped) },
			false, ClassCapRaceUnconfirmed, "race.unconfirmed.drift", 1},
		{"a sum past int64", 1, func(int64) func(context.Context) ([]keycap.Row, error) { return rows(overflowing) },
			false, ClassCapRaceUnconfirmed, "race.unconfirmed.overflow", 1},
	} {
		fields := map[string]any{"limit_microdollars": limit, "usage_shard_count": v.shards}
		in := softCapInputs(t, fields, routingsnapshot.SoftCapsShadow, "")
		d := Decide(in)
		dec := d.ForShadow()
		if dec == nil || dec.Cap == nil || dec.Cap.Shards != v.shards {
			t.Fatalf("%s: no capped decision: %q", v.name, d.Pass)
		}
		// Go's first read: the whole cap on every row.
		first := make([]keycap.Row, v.shards)
		for i := range first {
			first[i] = capRow(int64(i), limit/int64(v.shards), 0)
		}
		admit := &capRead{made: true, verdict: keycap.Check(limit, v.shards, first, dec.Estimate, 0)}
		if !admit.verdict.Admit() {
			t.Fatalf("%s: the first read does not admit: %+v", v.name, admit.verdict)
		}
		caps := &fakeCaps{read: v.reread(dec.Estimate)}
		raised := &alerts{}
		var raceLines []string
		sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{},
			Caps: caps, ReadsPerSecond: 1e9, Alert: raised.raise}, func(format string, args ...any) {
			if strings.HasPrefix(format, "fastpath edge decide shadow cap race: ") {
				raceLines = append(raceLines, fmt.Sprintf(format, args...))
			}
		}, time.Now, time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		if v.noToken {
			sh.cfg.ReadsPerSecond, sh.capRaceLimiter.tokens = 1e-9, 0
		}
		r := sh.safeCompareCapped(d, capped, nil, admit, "")
		if r.capRace == nil || r.class != ClassCapRaceUnconfirmed+".402."+capRefusal {
			t.Fatalf("%s: no race candidate: %s", v.name, r.class)
		}
		before := time.Now()
		sh.confirmCapRace(dec, &r)
		calls := caps.seen()
		if r.class != v.class+".402."+capRefusal || !slices.Contains(r.caps, v.count) || !r.softCap {
			t.Errorf("%s: %s %v, want %s and %s", v.name, r.class, r.caps, v.class, v.count)
		}
		if len(calls) != v.reads {
			t.Errorf("%s: %d re-reads, want %d", v.name, len(calls), v.reads)
		}
		for _, call := range calls {
			// A strong read of the key's rows, within the read budget.
			if call.keyHash != dec.KeyHash || call.deadline.Before(before) ||
				call.deadline.After(time.Now().Add(WindowReadBudget)) {
				t.Errorf("%s: a re-read of %s ending %s", v.name, call.keyHash, call.deadline)
			}
		}
		sh.record("digest-1", r)
		paged := raised.taken()[AlertWouldAdmit]
		if want := map[bool]int{true: 0, false: 1}[v.class == ClassCapRace]; len(paged) != want {
			t.Errorf("%s: %d pages, want %d", v.name, len(paged), want)
		}
		sh.mu.Lock()
		counted, caps2 := sh.totals.softCap[r.class], sh.totals.caps[v.count]
		sh.mu.Unlock()
		if counted != 1 || caps2 != 1 {
			t.Errorf("%s: soft_cap counts the class %d times, caps %s %d times", v.name, counted, v.count, caps2)
		}
		// The candidate's line: what Go read first, what the re-read found,
		// and why. A confirmed race is "confirmed.no_room", a refuted one
		// "refuted.room", an unconfirmed one its reason.
		why := strings.TrimPrefix(v.count, "race.")
		switch why {
		case "confirmed":
			why += ".no_room"
		case "refuted":
			why += ".room"
		}
		rooms := "reread_most=none reread_pooled=none"
		if got := keycap.Refuses(limit, v.shards, rereadRows(t, v.reread(dec.Estimate)), dec.Estimate); got.Measured &&
			v.reads == 1 {
			rooms = fmt.Sprintf("reread_most=%d reread_pooled=%d", got.Most, got.Pooled)
		}
		if strings.HasPrefix(why, "confirmed") || strings.HasPrefix(why, "refuted") {
			if rooms == "reread_most=none reread_pooled=none" {
				t.Errorf("%s: a settled race with no rooms to show", v.name)
			}
		}
		line := fmt.Sprintf("fastpath edge decide shadow cap race: class=%s key=%s hold=%d room=%d need=%d %s why=%s digest-1",
			r.class, dec.KeyHash[:keyHashPrefixLen], dec.Estimate, admit.verdict.Room, admit.verdict.Need, rooms, why)
		if len(raceLines) != 1 || raceLines[0] != line {
			t.Errorf("%s: the race's line\n got %q\nwant %q", v.name, raceLines, line)
		}
		if len(dec.KeyHash) <= keyHashPrefixLen || (len(raceLines) == 1 && strings.Contains(raceLines[0], dec.KeyHash)) {
			t.Errorf("%s: the line carries the key's whole hash", v.name)
		}
		// The page says what the line says of the re-read, beside the first
		// read's room and need.
		for _, page := range paged {
			if !strings.Contains(page, " "+rooms+" why="+why) ||
				!strings.Contains(page, fmt.Sprintf(" room=%d need=%d", admit.verdict.Room, admit.verdict.Need)) {
				t.Errorf("%s: the page %q lacks the re-read (%s why=%s)", v.name, page, rooms, why)
			}
		}
	}
	// Three of those lines, word for word: a confirmed race, a refuted one
	// and an unconfirmed one (TestACapRacesLineIsWhatAReaderNeeds).
	// With no reader there is no re-read either; and a comparison that is no
	// candidate is left as it is.
	d, _ := softCapDecided(t, routingsnapshot.SoftCapsShadow)
	sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{}},
		func(string, ...any) {}, time.Now, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	admit := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: limit, Need: 1}}
	r := sh.safeCompareCapped(d, capped, nil, admit, "")
	if sh.confirmCapRace(d.ForShadow(), &r); r.class != ClassCapRaceUnconfirmed+".402."+capRefusal ||
		!slices.Contains(r.caps, "race.unconfirmed.limiter") {
		t.Errorf("no reader: %s %v", r.class, r.caps)
	}
	credits := pyAnswer{status: http.StatusPaymentRequired,
		body: errorBody(http.StatusPaymentRequired, "insufficient_credits", "Insufficient credits")}
	r = sh.safeCompareCapped(d, credits, nil, admit, "")
	was := r.class
	if sh.confirmCapRace(d.ForShadow(), &r); r.capRace != nil || r.class != was {
		t.Errorf("a credit refusal was re-read as a cap race: %s", r.class)
	}
}

// rereadRows are the rows a test's re-read answers, nil when it fails.
func rereadRows(t *testing.T, read func(context.Context) ([]keycap.Row, error)) []keycap.Row {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	rows, err := read(ctx)
	if err != nil {
		return nil
	}
	return rows
}

// TestACapRacesLineIsWhatAReaderNeeds (section 6): the gate asks that every
// cap race is read, so each candidate writes one line, the confirmed race
// too, which pages nobody. Here the three outcomes word for word, with the
// figures a reader checks: the hold against the first read's room and need,
// and against the re-read's largest row room and the rows' rooms together.
func TestACapRacesLineIsWhatAReaderNeeds(t *testing.T) {
	const limit = int64(10_000_000)
	d, _ := softCapDecided(t, routingsnapshot.SoftCapsShadow)
	dec := d.ForShadow()
	hold := dec.Estimate
	key := dec.KeyHash[:keyHashPrefixLen]
	capped := pyAnswer{status: http.StatusPaymentRequired,
		body: errorBody(http.StatusPaymentRequired, capRefusal, "API key spend limit exceeded")}
	failed := errors.New("synthetic re-read failure")
	for _, v := range []struct {
		name   string
		reread func(context.Context) ([]keycap.Row, error)
		line   string
		pages  bool
	}{
		{"confirmed", func(context.Context) ([]keycap.Row, error) {
			return []keycap.Row{capRow(0, limit, limit-hold+1)}, nil
		}, fmt.Sprintf("fastpath edge decide shadow cap race: class=cap_race.402.key_limit_exceeded key=%s hold=%d "+
			"room=10000000 need=%d reread_most=%d reread_pooled=%d why=confirmed.no_room snapshot=s policy=p", key, hold,
			10*hold, hold-1, hold-1), false},
		{"refuted", func(context.Context) ([]keycap.Row, error) {
			return []keycap.Row{capRow(0, limit, limit-hold)}, nil
		}, fmt.Sprintf("fastpath edge decide shadow cap race: class=would_admit_python_refused.402.key_limit_exceeded "+
			"key=%s hold=%d room=10000000 need=%d reread_most=%d reread_pooled=%d why=refuted.room snapshot=s policy=p",
			key, hold, 10*hold, hold, hold), true},
		{"unconfirmed, the re-read failed", func(context.Context) ([]keycap.Row, error) { return nil, failed },
			fmt.Sprintf("fastpath edge decide shadow cap race: class=cap_race_unconfirmed.402.key_limit_exceeded key=%s "+
				"hold=%d room=10000000 need=%d reread_most=none reread_pooled=none why=unconfirmed.unread snapshot=s policy=p",
				key, hold, 10*hold), true},
		{"unconfirmed, the cap was lowered", func(context.Context) ([]keycap.Row, error) {
			return []keycap.Row{capRow(0, limit/2, limit/2)}, nil
		}, fmt.Sprintf("fastpath edge decide shadow cap race: class=cap_race_unconfirmed.402.key_limit_exceeded key=%s "+
			"hold=%d room=10000000 need=%d reread_most=none reread_pooled=none why=unconfirmed.drift snapshot=s policy=p",
			key, hold, 10*hold), true},
	} {
		var lines []string
		raised := &alerts{}
		sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{},
			Caps: &fakeCaps{read: v.reread}, ReadsPerSecond: 1e9, Alert: raised.raise},
			func(format string, args ...any) {
				if strings.Contains(format, "cap race") {
					lines = append(lines, fmt.Sprintf(format, args...))
				}
			}, time.Now, time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		admit := &capRead{made: true, verdict: keycap.Check(limit, 1, []keycap.Row{capRow(0, limit, 0)}, hold, 0)}
		r := sh.safeCompareCapped(d, capped, nil, admit, "")
		sh.confirmCapRace(dec, &r)
		sh.record("snapshot=s policy=p", r)
		if len(lines) != 1 || lines[0] != v.line {
			t.Errorf("%s:\n got %q\nwant %q", v.name, lines, v.line)
		}
		paged := raised.taken()[AlertWouldAdmit]
		if (len(paged) == 1) != v.pages {
			t.Errorf("%s: pages %q", v.name, paged)
		}
		// The page ends as the line does, from the re-read's rooms on.
		tail := v.line[strings.Index(v.line, " reread_most="):strings.Index(v.line, " snapshot=")]
		for _, page := range paged {
			if !strings.HasSuffix(page, tail) {
				t.Errorf("%s: the page %q does not end %q", v.name, page, tail)
			}
		}
	}
	// The lines are bounded a period, as the window races' are: past the
	// bound the counts still carry each race.
	sh, lines := raceLineShadow(t)
	admit := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: limit, Need: 10 * hold}}
	for i := 0; i < maxDifferLogs+5; i++ {
		sh.record("d", sh.safeCompareCapped(d, capped, nil, admit, ""))
	}
	if len(*lines) != maxDifferLogs || !strings.HasSuffix((*lines)[0], " reread_most=none reread_pooled=none why=unsettled d") {
		t.Fatalf("%d lines in a period, want %d: %q", len(*lines), maxDifferLogs, (*lines)[:1])
	}
	sh.flush()
	sh.record("d", sh.safeCompareCapped(d, capped, nil, admit, ""))
	if len(*lines) != maxDifferLogs+1 {
		t.Fatalf("%d lines after the period turned, want one more", len(*lines))
	}
}

// raceLineShadow is a shadow with no cap reader whose cap race lines the
// test reads.
func raceLineShadow(t *testing.T) (*fullShadow, *[]string) {
	t.Helper()
	var lines []string
	sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{},
		Alert: func(string, string, string) {}}, func(format string, args ...any) {
		if strings.Contains(format, "cap race") {
			lines = append(lines, fmt.Sprintf(format, args...))
		}
	}, time.Now, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	return sh, &lines
}

// TestAReReadingTheShadowDoesNotKnowConfirmsNoRace (section 6): a cap race
// is confirmed only by a reading that says, of rows it measured, that
// Python's reserve refuses the hold. A reason the shadow does not list, no
// reason at all, and a refusal with no rows measured confirm nothing: each
// is unconfirmed (other), its own class, and pages. The confirmed case is
// never what an empty or unknown reason comes to.
func TestAReReadingTheShadowDoesNotKnowConfirmsNoRace(t *testing.T) {
	for _, v := range []struct {
		name    string
		reading keycap.Refusal
		outcome string
		why     string
	}{
		{"a reason not listed", keycap.Refusal{Why: "key_cap.a_reason_added_later"}, capRaceUnconfirmed, "other"},
		{"a reason not listed, rows measured", keycap.Refusal{Why: "key_cap.a_reason_added_later", Measured: true},
			capRaceUnconfirmed, "other"},
		{"no reason at all", keycap.Refusal{}, capRaceUnconfirmed, "other"},
		{"no reason, rows measured", keycap.Refusal{Measured: true, Most: -5, Pooled: -5}, capRaceUnconfirmed, "other"},
		{"a refusal with no rows measured", keycap.Refusal{Refuses: true}, capRaceUnconfirmed, "other"},
		{"a refusal that names a reason", keycap.Refusal{Refuses: true, Measured: true, Why: keycap.RefusesRoom},
			capRaceUnconfirmed, "other"},
		{"room on rows not measured", keycap.Refusal{Why: keycap.RefusesRoom}, capRaceUnconfirmed, "other"},
		{"rows in doubt", keycap.Refusal{Why: keycap.PassRows}, capRaceUnconfirmed, "rows"},
		{"drift", keycap.Refusal{Why: keycap.PassConfigDrift}, capRaceUnconfirmed, "drift"},
		{"an overflow", keycap.Refusal{Why: keycap.PassOverflow}, capRaceUnconfirmed, "overflow"},
		// The two readings that do settle a candidate.
		{"refuses, on rows measured", keycap.Refusal{Refuses: true, Measured: true, Most: -5, Pooled: -5},
			capRaceConfirmed, "no_room"},
		{"room, on rows measured", keycap.Refusal{Measured: true, Why: keycap.RefusesRoom, Most: 9, Pooled: 9},
			capRaceRefuted, "room"},
	} {
		if outcome, why := capRaceOutcome(v.reading); outcome != v.outcome || why != v.why {
			t.Errorf("%s: %s %s, want %s %s", v.name, outcome, why, v.outcome, v.why)
		}
		// Through the shadow: its class, its count and its page.
		d, _ := softCapDecided(t, routingsnapshot.SoftCapsShadow)
		raised := &alerts{}
		sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{},
			Caps:           &fakeCaps{read: func(context.Context) ([]keycap.Row, error) { return nil, nil }},
			ReadsPerSecond: 1e9, Alert: raised.raise}, func(string, ...any) {}, time.Now, time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		sh.capRefuses = func(int64, int, []keycap.Row, int64) keycap.Refusal { return v.reading }
		capped := pyAnswer{status: http.StatusPaymentRequired,
			body: errorBody(http.StatusPaymentRequired, capRefusal, "API key spend limit exceeded")}
		admit := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: 1_000_000, Need: 10}}
		r := sh.safeCompareCapped(d, capped, nil, admit, "")
		sh.confirmCapRace(d.ForShadow(), &r)
		sh.record("d", r)
		class := map[string]string{capRaceConfirmed: ClassCapRace, capRaceRefuted: ClassWouldAdmit,
			capRaceUnconfirmed: ClassCapRaceUnconfirmed}[v.outcome] + ".402." + capRefusal
		count := "race." + v.outcome
		if v.outcome == capRaceUnconfirmed {
			count += "." + v.why
		}
		pages := len(raised.taken()[AlertWouldAdmit])
		if r.class != class || !slices.Contains(r.caps, count) || (pages == 1) != (v.outcome != capRaceConfirmed) {
			t.Errorf("%s: class %s, caps %v, %d pages; want %s and %s", v.name, r.class, r.caps, pages, class, count)
		}
	}
	// The shadow New builds reads the rows with keycap.Refuses itself.
	sh, _ := raceLineShadow(t)
	rows := []keycap.Row{capRow(0, 1000, 1000)}
	if got := sh.capRefuses(1000, 1, rows, 1); got != keycap.Refuses(1000, 1, rows, 1) || !got.Refuses {
		t.Fatalf("the shadow's reading of spent rows: %+v", got)
	}
}

// TestTheFloorCountsTheKeysOfPythonsCapRefusals (section 6): the gate's
// floor asks for Python's cap refusals on several keys, since one spent key
// retried would meet any count alone. The shadow keeps the distinct lookup
// hashes of the comparisons counted near.cap_refused, bounded and since it
// started as distinct_keys is, and logs their number only, never a key.
func TestTheFloorCountsTheKeysOfPythonsCapRefusals(t *testing.T) {
	var lines []string
	sh, err := newFullShadow(DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{}, Rows: &fakeRows{},
		Alert: func(string, string, string) {}}, func(format string, args ...any) {
		if strings.HasPrefix(format, "fastpath edge decide shadow: dropped=") {
			lines = append(lines, fmt.Sprintf(format, args...))
		}
	}, time.Now, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	d, in := softCapDecided(t, routingsnapshot.SoftCapsShadow)
	near := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: 9, Need: 10, Pass: keycap.PassNear}}
	admit := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: 1000, Need: 10}}
	rowsInDoubt := &capRead{made: true, verdict: keycap.Verdict{Pass: keycap.PassRows}}
	capped := pyAnswer{status: http.StatusPaymentRequired,
		body: errorBody(http.StatusPaymentRequired, capRefusal, "API key spend limit exceeded")}
	credits := pyAnswer{status: http.StatusPaymentRequired,
		body: errorBody(http.StatusPaymentRequired, "insufficient_credits", "Insufficient credits")}
	ok := pyAnswer{status: http.StatusOK, body: goAnswer(t, d, in)}
	seen := func(key string, a pyAnswer, c *capRead) {
		r := sh.safeCompareCapped(d, a, nil, c, "")
		r.key = key
		sh.record("d", r)
	}
	// One key refused five times is one key; a second key makes two.
	for i := 0; i < 5; i++ {
		seen("lookup-hash-of-key-one", capped, near)
	}
	seen("lookup-hash-of-key-two", capped, near)
	// None of these is a cap refusal Go passed as near, whatever its key.
	seen("lookup-hash-of-key-three", credits, near)
	seen("lookup-hash-of-key-four", ok, near)
	seen("lookup-hash-of-key-five", capped, admit)
	seen("lookup-hash-of-key-six", capped, rowsInDoubt)
	seen("lookup-hash-of-key-seven", capped, nil)
	// A comparison with no key to name counts for none.
	seen("", capped, near)
	counts := (&Edge{full: sh}).DecideShadowCounts()
	if counts.SoftCapNearRefusedKeys != 2 || counts.Caps["near.cap_refused"] != 7 {
		t.Fatalf("%d keys over %d comparisons, want 2 over 7", counts.SoftCapNearRefusedKeys, counts.Caps["near.cap_refused"])
	}
	sh.flush()
	if len(lines) != 1 || !strings.HasSuffix(lines[0], " soft_cap_near_refused_keys=2") ||
		strings.Contains(lines[0], "lookup-hash") {
		t.Fatalf("the counts line: %q", lines)
	}
	l, parsed, err := ParseCountsLine(lines[0])
	if err != nil || !parsed || l.Counts["soft_cap_near_refused_keys"] != 2 {
		t.Fatalf("read back %+v %v %v", l, parsed, err)
	}
	// The set is the node's since it started, not a period's: after the
	// flush the two keys are still counted, and a third adds one.
	seen("lookup-hash-of-key-eight", capped, near)
	seen("lookup-hash-of-key-one", capped, near)
	if got := (&Edge{full: sh}).DecideShadowCounts().SoftCapNearRefusedKeys; got != 3 {
		t.Fatalf("%d keys after the period turned, want 3", got)
	}
	// And bounded.
	for i := 0; i < maxDistinctKeys+10; i++ {
		seen(fmt.Sprintf("lookup-hash-%d", i), capped, near)
	}
	if got := (&Edge{full: sh}).DecideShadowCounts().SoftCapNearRefusedKeys; got != maxDistinctKeys {
		t.Fatalf("%d keys, want the bound %d", got, maxDistinctKeys)
	}
}

// TestTheShadowConfirmsACapRaceThroughTheEdge: the request followed end to
// end. Go's read at the hand-off finds ten holds of room, Python refuses the
// cap, and the shadow's one read more finds the key spent: cap_race, counted
// among the key's soft_cap classes and nowhere paged.
func TestTheShadowConfirmsACapRaceThroughTheEdge(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c, caps := softCapShadowEdge(t, "pass:key.key_cap:ten_holds", routingsnapshot.SoftCapsShadow)
		first := capRowsOf(c)
		spent := slices.Clone(first)
		for i := range spent {
			spent[i].Usage = spent[i].Limit
		}
		var reads int
		caps.mu.Lock()
		caps.read = func(context.Context) ([]keycap.Row, error) {
			// The fake's own lock is not held here: reads come one at a time.
			reads++
			if reads == 1 {
				return first, nil
			}
			return spent, nil
		}
		caps.mu.Unlock()
		var raised []string
		h.edge.full.cfg.Alert = func(kind, _, what string) { raised = append(raised, kind+": "+what) }
		h.answer(answerWith(http.StatusPaymentRequired, errorBody(http.StatusPaymentRequired, capRefusal,
			"API key spend limit exceeded")))
		h.send(t, c)
		got := h.edge.DecideShadowCounts()
		class := ClassCapRace + ".402." + capRefusal
		if len(caps.seen()) != 2 || got.Classes[class] != 1 || len(got.Classes) != 1 || got.SoftCap[class] != 1 ||
			got.Caps["race.confirmed"] != 1 || got.Caps["verdict.admit"] != 1 || got.Caps["admit.answered"] != 1 ||
			got.Caps["read.made"] != 1 {
			t.Fatalf("%d reads, classes %v, soft_cap %v, caps %v", len(caps.seen()), got.Classes, got.SoftCap, got.Caps)
		}
		if len(raised) != 0 {
			t.Fatalf("a confirmed race paged: %q", raised)
		}
	})
}

// TestCapReadsAndWindowReadsDrawOnLimitersOfTheirOwn (section 6): the cap
// checks' reads, the cap races' re-reads and the window reads are bounded
// apart, each by a bucket of its own. A capped key's traffic that has used
// up the cap checks' bucket takes nothing from a window race's
// confirmation, nor from a cap race's; and with the window reads' bucket
// empty a capped key is still checked and its race still settled.
func TestCapReadsAndWindowReadsDrawOnLimitersOfTheirOwn(t *testing.T) {
	const limit = int64(10_000_000)
	allowed, admit, _ := windowCase(t, 400_000)
	at := admit.at
	pyAt := at.Add(150*time.Millisecond + 7)
	windowRefused := readAt(windowRefusal429("daily", admit.verdict.Limit, 100_000, admit.verdict.ResetSeconds), pyAt)
	capRefused := pyAnswer{status: http.StatusPaymentRequired,
		body: errorBody(http.StatusPaymentRequired, capRefusal, "API key spend limit exceeded")}
	capped, _ := softCapDecided(t, routingsnapshot.SoftCapsShadow)
	capAdmit := &capRead{made: true, verdict: keycap.Verdict{Decided: true, Room: limit, Need: 1}}
	// A shadow whose buckets each hold what the test gives them and do not
	// refill while it runs.
	shadowWith := func(window, capChecks, capRaces float64) (*fullShadow, *fakeCaps) {
		windows := &fakeWindows{read: func(context.Context) ([]keywindow.Row, error) {
			return dailyRows(at, 1_000_000, 0, 1), nil
		}, readAt: func(context.Context, time.Time) ([]keywindow.Row, error) {
			return dailyRows(at, 1_000_000, 900_000, 1), nil
		}}
		caps := &fakeCaps{read: func(context.Context) ([]keycap.Row, error) {
			return []keycap.Row{capRow(0, limit, limit)}, nil
		}}
		sh, _, _ := raceShadow(t, windows, func() time.Time { return at })
		sh.cfg.Caps, sh.cfg.ReadsPerSecond = caps, 1e-9
		sh.windowLimiter.tokens, sh.capLimiter.tokens, sh.capRaceLimiter.tokens = window, capChecks, capRaces
		return sh, caps
	}
	windowRace := func(sh *fullShadow) string {
		r := compareWindowed(allowed, windowRefused, admit)
		if r.race == nil {
			t.Fatalf("no window race candidate: %s", r.class)
		}
		sh.confirmRace(allowed.ForShadow(), admit, &r)
		return r.class
	}
	capRace := func(sh *fullShadow) string {
		r := sh.safeCompareCapped(capped, capRefused, nil, capAdmit, "")
		sh.confirmCapRace(capped.ForShadow(), &r)
		return r.class
	}

	// One read in each bucket. The capped key's check takes the cap checks'
	// one, and the next finds that bucket empty.
	sh, caps := shadowWith(1, 1, 1)
	if sh.checkCap(capped, at) == nil || sh.checkCap(capped, at) != nil || len(caps.seen()) != 1 {
		t.Fatalf("the cap checks' bucket of one: %d reads", len(caps.seen()))
	}
	// The window race's confirmation still has its read.
	if got := windowRace(sh); got != ClassWindowRace+".429."+windowRefusal {
		t.Errorf("with the cap checks' bucket empty, the window race is %s", got)
	}
	// And the cap race's re-read is not the cap checks' bucket either.
	if got := capRace(sh); got != ClassCapRace+".402."+capRefusal || len(caps.seen()) != 2 {
		t.Errorf("with the cap checks' bucket empty, the cap race is %s after %d reads", got, len(caps.seen()))
	}
	// Each of those took its bucket's one read: a second of each is refused.
	if got := windowRace(sh); got != ClassWindowRaceUnconfirmed+".429."+windowRefusal {
		t.Errorf("a second window race with its bucket empty: %s", got)
	}
	if got := capRace(sh); got != ClassCapRaceUnconfirmed+".402."+capRefusal {
		t.Errorf("a second cap race with its bucket empty: %s", got)
	}

	// The reverse: the window reads' bucket empty. No window is read, and
	// the capped key is checked and its race settled all the same.
	sh, caps = shadowWith(0, 1, 1)
	if sh.checkWindows(allowed, at) != nil {
		t.Fatal("a window read from an empty bucket")
	}
	if got := windowRace(sh); got != ClassWindowRaceUnconfirmed+".429."+windowRefusal {
		t.Errorf("a window race with its bucket empty: %s", got)
	}
	if sh.checkCap(capped, at) == nil {
		t.Error("with the window reads' bucket empty, the capped key was not checked")
	}
	if got := capRace(sh); got != ClassCapRace+".402."+capRefusal || len(caps.seen()) != 2 {
		t.Errorf("with the window reads' bucket empty, the cap race is %s after %d reads", got, len(caps.seen()))
	}

	// The cap races' bucket empty: the check is made, the race unconfirmed.
	sh, caps = shadowWith(1, 1, 0)
	if sh.checkCap(capped, at) == nil || capRace(sh) != ClassCapRaceUnconfirmed+".402."+capRefusal || len(caps.seen()) != 1 {
		t.Errorf("with the cap races' bucket empty: %d reads", len(caps.seen()))
	}
}

// TestTheStoreIsTheCapReader: the store's ReadKeyCap is the reader both the
// decide path and its shadow take.
func TestTheStoreIsTheCapReader(t *testing.T) {
	var _ KeyCapReader = (*store.Store)(nil)
}

// TestAKeyPythonAdmitsIsPassedUnderEveryMode: a key carrying
// python_admission_only true is passed as key.key_cap under every
// fastpath_pilot_soft_caps mode, an unknown one included, with the key
// windows' and strict keys' modes at enforce too: never admitted, no
// decision composed for the shadow, and its rows never read, through the
// decide path as through Decide. A value Go cannot read is passed the same
// way (key_shape). Without the field the same key is admitted under
// enforce, so the field alone keeps it out.
func TestAKeyPythonAdmitsIsPassedUnderEveryMode(t *testing.T) {
	const limit = int64(10_000_000)
	half := limit / 2
	rows := func(context.Context) ([]keycap.Row, error) {
		return []keycap.Row{capRow(0, half, 0), capRow(1, half, 0)}, nil
	}
	capped := map[string]any{"limit_microdollars": limit, "usage_shard_count": 2}
	with := func(extra map[string]any) map[string]any {
		out := map[string]any{}
		for k, v := range capped {
			out[k] = v
		}
		for k, v := range extra {
			out[k] = v
		}
		return out
	}
	modes := []string{"", routingsnapshot.SoftCapsShadow, routingsnapshot.SoftCapsEnforce, "alert"}
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name   string
			fields map[string]any
			pass   string
		}{
			{"a cap", with(map[string]any{"python_admission_only": true}), PassKeyCap},
			{"no cap", map[string]any{"python_admission_only": true}, PassKeyCap},
			{"a cap and a window", with(map[string]any{"python_admission_only": true, "limit_daily_microdollars": 5000}),
				PassKeyCap},
			{"strict, no limit", map[string]any{"python_admission_only": true, "budget_strict": true}, PassKeyCap},
			{"a string", with(map[string]any{"python_admission_only": "true"}), PassKeyShape},
			{"a number", with(map[string]any{"python_admission_only": 1}), PassKeyShape},
			{"null", with(map[string]any{"python_admission_only": nil}), PassKeyShape},
		} {
			for _, mode := range modes {
				in := softCapInputs(t, v.fields, mode, routingsnapshot.KeyWindowsEnforce)
				p := *in.Policy
				strict := routingsnapshot.StrictKeysEnforce
				p.FastpathPilotStrictKeys = &strict
				in.Policy = &p
				d := Decide(in)
				if _, ok := d.Admit(); ok || d.Pass != v.pass || d.ForShadow() != nil {
					t.Errorf("%s under %q: admitted %v, passed %q, decision %v; want %q", v.name, mode, ok, d.Pass,
						d.ForShadow() != nil, v.pass)
				}
				if mode == "alert" {
					continue // the policy's parser refuses it; Decide reads it as off
				}
				h, c, caps := softCapDecideEdge(t, v.fields, mode, rows)
				rec := h.send(t, c)
				admits, _, _ := h.admitter.seen()
				counts := h.edge.DecideCounts()
				if rec.Code != http.StatusTeapot || len(admits) != 0 || len(caps.seen()) != 0 || len(counts.Caps) != 0 ||
					counts.Passed[v.pass] != 1 || len(h.rows.inserted()) != 0 {
					t.Errorf("%s under %q through the decide path: %d, %d admits, %d reads, passed %v, caps %v", v.name,
						mode, rec.Code, len(admits), len(caps.seen()), counts.Passed, counts.Caps)
				}
			}
		}
		// The control: the same capped key without the field, or with it false,
		// is admitted under enforce on the same rows.
		for _, fields := range []map[string]any{capped, with(map[string]any{"python_admission_only": false})} {
			h, c, caps := softCapDecideEdge(t, fields, routingsnapshot.SoftCapsEnforce, rows)
			rec := h.send(t, c)
			if admits, _, _ := h.admitter.seen(); rec.Code != http.StatusOK || len(admits) != 1 || len(caps.seen()) != 1 {
				t.Errorf("control %v: %d, %d admits, %d reads", fields, rec.Code, len(admits), len(caps.seen()))
			}
		}
	})
}

// TestATicketIsAskedForOnlyOnceTheKeysChecksAdmit: with edge tickets on, the
// edge asks the control plane for an async ticket only for a request it may
// answer. A capped key's request the cap check passes (key_cap.untracked for
// a window after the process started, key_cap.near, key_cap.busy), and an
// enforcing windowed key's the window check passes, asks for none: each is
// Python's, which would discard the ticket. A capped key the check admits
// asks for its ticket, and its 200 carries it.
func TestATicketIsAskedForOnlyOnceTheKeysChecksAdmit(t *testing.T) {
	const limit = int64(10_000_000)
	f := asyncAuthorizeGoldens(t)
	base := asyncCaseNamed(t, "answer:async.B:invocation_nonce")
	good := ticketAnswerOf(t, string(ticketed(t, base.Expect.Response)))
	enabled := enableTickets(t, f, base)
	withKey := func(fields map[string]any) authorizeCase {
		c := enabled
		body := keyBodyWith(t, c, fields)
		c.Key.KeyBody = &body
		return c
	}
	capped := withKey(map[string]any{"limit_microdollars": limit})
	windowed := withKey(map[string]any{"limit_daily_microdollars": 5000})
	failed := errors.New("synthetic read failure")
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name     string
			c        authorizeCase
			seasoned bool
			usage    int64 // the cap row's usage: the room is limit - usage
			pending  int64 // charged to the key's pending sum before the request
			windows  bool  // an enforcing windowed key, whose window read fails
			pass     string
		}{
			{"untracked, the process just started", capped, false, 0, 0, false, keycap.PassUntracked},
			{"near, under ten holds of room", capped, true, limit, 0, false, keycap.PassNear},
			{"busy, the room taken by answers pending", capped, true, 0, limit, false, keycap.PassBusy},
			{"a window check that does not admit", windowed, false, 0, 0, true, keywindow.PassUnread},
			{"admitted", capped, true, 0, 0, false, ""},
		} {
			var asked atomic.Int64
			h := ticketEdge(t, f, v.c, ticketTransport(func(r *http.Request) (*http.Response, error) {
				if r.URL.Path != ticketPath {
					return ticketResponse(http.StatusTeapot, `{"python":true}`), nil
				}
				asked.Add(1)
				return ticketResponse(http.StatusOK, good), nil
			}))
			caps := &fakeCaps{read: func(context.Context) ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, limit, v.usage)}, nil
			}}
			h.edge.decider.cfg.Caps = caps
			if v.windows {
				mode := routingsnapshot.KeyWindowsEnforce
				h.policy.FastpathPilotKeyWindows = &mode
				h.edge.decider.cfg.Windows = &fakeWindows{read: func(context.Context) ([]keywindow.Row, error) {
					return nil, failed
				}}
			} else {
				mode := routingsnapshot.SoftCapsEnforce
				h.policy.FastpathPilotSoftCaps = &mode
			}
			if v.seasoned {
				seasonCaps(h)
			}
			if v.pending > 0 {
				h.edge.decider.capPending.admit(v.c.Facts.Key.Hash, v.pending, yes)
			}
			rec := h.send(t, v.c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if v.pass != "" {
				if rec.Code != http.StatusTeapot || counts.Passed[v.pass] != 1 || len(admits) != 0 {
					t.Errorf("%s: %d, %d admits, passed %v; want %q", v.name, rec.Code, len(admits), counts.Passed, v.pass)
				}
				if asked.Load() != 0 || len(counts.Tickets) != 0 {
					t.Errorf("%s: %d ticket calls for a request the edge passed, ticket counts %v", v.name, asked.Load(),
						counts.Tickets)
				}
				continue
			}
			if rec.Code != http.StatusOK || len(admits) != 1 || len(caps.seen()) != 1 ||
				!strings.Contains(rec.Body.String(), "settlement_ticket") {
				t.Errorf("%s: %d, %d admits, %d cap reads, passed %v: %s", v.name, rec.Code, len(admits), len(caps.seen()),
					counts.Passed, rec.Body.Bytes())
			}
			if asked.Load() != 1 || counts.Tickets["asked"] != 1 || counts.Tickets["spliced"] != 1 ||
				counts.Tickets["discarded"] != 0 {
				t.Errorf("%s: %d ticket calls, ticket counts %v", v.name, asked.Load(), counts.Tickets)
			}
		}
	})
}

// TestACapRefusalEvictsTheKeyAlone: a capped key at its cap retries, the
// decide path passes it (key_cap.near) and Python answers its 402 for the
// key's own lifetime limit. With the decide path and its shadow both on, as
// production runs them on one cache, each evicts the key alone: the cap is
// read from the key's rows on every request, so the refusal says nothing
// stale of the workspace, and a retrying key must not empty its workspace's
// other keys and credit entry on every retry. Python's credit refusal of the
// same request still evicts the key with its workspace, from both.
//
// The two read Python's answer once, from the answer as it came, so they
// never evict differently: not when the shadow's copy of it was over its
// byte budget (the key alone from both), and not for an answer the decide
// path does not read (encoded, gzip or identity, or longer than
// maxRefusalHead bytes: the key and its workspace from both, though the
// shadow could decode or parse all of it). The bound is exact: a cap
// refusal of maxRefusalHead bytes is read, one a byte longer is not, and
// neither is a whole one followed by anything.
//
// The shadow's lookup is made to come before the decide path's eviction
// (orderedShadowCache), so it holds the key's workspace and evicts it when
// the answer says to; in production either may come first.
func TestACapRefusalEvictsTheKeyAlone(t *testing.T) {
	const limit = int64(10_000_000)
	capped := errorBody(http.StatusPaymentRequired, capRefusal, "API key spend limit exceeded")
	var zipped bytes.Buffer
	zw := gzip.NewWriter(&zipped)
	_, _ = zw.Write(capped)
	_ = zw.Close()
	atBound := capBodyOf(t, maxRefusalHead)
	bubble.Test(t, func(t *testing.T) {
		for _, v := range []struct {
			name     string
			body     []byte
			headers  []string
			budget   bool // the shadow's byte budget holds the request and not a byte of the answer
			keyAlone bool
		}{
			{"the key's cap", capped, nil, false, true},
			{"the key's cap, the shadow's copy over its budget", capped, nil, true, true},
			{"the key's cap at the bound", atBound, nil, false, true},
			{"the key's cap a byte past the bound", capBodyOf(t, maxRefusalHead+1), nil, false, false},
			{"the key's cap at the bound, then more", append(slices.Clone(atBound), 'x'), nil, false, false},
			{"the key's cap, identity", capped, []string{"Content-Encoding", "identity"}, false, false},
			{"the key's cap, gzip", zipped.Bytes(), []string{"Content-Encoding", "gzip"}, false, false},
			{"the workspace's credit", errorBody(http.StatusPaymentRequired, creditRefusal, "Insufficient credits"),
				nil, false, false},
		} {
			f := authorizeGoldens(t)
			c := authorizeCaseNamed(t, "answer:app_categories_empty")
			body := keyBodyWith(t, c, map[string]any{"limit_microdollars": limit})
			c.Key.KeyBody = &body
			h := newDecideEdgeWith(t, f, c, nil, &DecideShadowConfig{Decides: &fakeDecides{},
				Rows: &fakeRows{by: map[string]store.AuthorizationForCompare{}}, SampleEvery: 1, ReadsPerSecond: 1e9})
			allow, read := make(chan struct{}), make(chan struct{})
			close(allow)
			h.edge.full.cfg.Cache = &orderedShadowCache{KeyCache: h.cache, allow: allow, read: read}
			if v.budget {
				h.edge.full.budget = int64(len(c.body()))
			}
			mode := routingsnapshot.SoftCapsEnforce
			h.policy.FastpathPilotSoftCaps = &mode
			h.edge.decider.cfg.Caps = &fakeCaps{read: func(context.Context) ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, limit, limit)}, nil
			}}
			seasonCaps(h)
			answer := answerWith(http.StatusPaymentRequired, v.body, v.headers...)
			respond := func(w http.ResponseWriter) {
				<-read
				answer(w)
			}
			h.python.respond.Store(&respond)
			rec := h.send(t, c)
			encoding := ""
			if len(v.headers) == 2 {
				encoding = v.headers[1]
			}
			if rec.Code != http.StatusPaymentRequired || !bytes.Equal(rec.Body.Bytes(), v.body) ||
				rec.Header().Get("Content-Encoding") != encoding || h.edge.DecideCounts().Passed[keycap.PassNear] != 1 {
				t.Fatalf("%s: the enclave got %d %q %s, passed %v", v.name, rec.Code, rec.Header().Get("Content-Encoding"),
					rec.Body.Bytes(), h.edge.DecideCounts().Passed)
			}
			// The shadow evicts once Python's answer is compared, off the
			// request's goroutine.
			h.edge.WaitDecideShadow()
			if unread := h.edge.DecideShadowCounts().Classes[ClassWouldAdmit+".402.unread"]; v.budget != (unread == 1) {
				t.Errorf("%s: the shadow's copy over its budget %v, classes %v", v.name, v.budget,
					h.edge.DecideShadowCounts().Classes)
			}
			h.cache.mu.Lock()
			evicted, keys, workspaces := slices.Clone(h.cache.evicted), slices.Clone(h.cache.keys),
				slices.Clone(h.cache.workspaces)
			h.cache.mu.Unlock()
			lookup, ws := c.Facts.Key.LookupHash, c.Facts.Key.WorkspaceID
			if v.keyAlone && (!slices.Equal(keys, []string{lookup, lookup}) || len(evicted) != 0 || len(workspaces) != 0) {
				t.Errorf("%s: evicted alone %v, with the workspace %v, workspaces %v; want the key alone, twice", v.name,
					keys, evicted, workspaces)
			}
			if !v.keyAlone && (len(keys) != 0 || !slices.Equal(evicted, []string{lookup, lookup}) ||
				!slices.Equal(workspaces, []string{ws, ws})) {
				t.Errorf("%s: evicted alone %v, with the workspace %v, workspaces %v; want the key and its workspace, twice",
					v.name, keys, evicted, workspaces)
			}
			if r := h.cache.KeyCache.Lookup(lookup, c.at()); r.Key != gwstate.Cold {
				t.Errorf("%s: the key is still held after the eviction: %+v", v.name, r)
			}
		}
	})
}

// TestACappedStreamUnderTheCeilingIsCheckedOnItsEstimate (sections 4.1 and
// 4.7): a stream past its hold bound, decided under fastpath_stream_ceiling,
// leases its reservation with its estimate as its Ceiling, and Python holds
// the estimate on the key. Its cap check needs ten estimates of room, not ten
// reservations, and what its answer leaves in the key's pending sum is its
// estimate; the lease still asks for the reservation, as a stream, with the
// estimate as its Ceiling. A second request then needs ten estimates beside
// the first one's.
func TestACappedStreamUnderTheCeilingIsCheckedOnItsEstimate(t *testing.T) {
	const name = "answer:stream:ceiling:deepseek/deepseek-v4-flash:1000+131072"
	const limit = int64(1_000_000_000_000)
	f := authorizeGoldens(t)
	base := authorizeCaseNamed(t, name)
	body := keyBodyWith(t, base, map[string]any{"limit_microdollars": limit})
	base.Key.KeyBody = &body
	in, _ := caseInputs(t, f, withSoftCapsMode(base, routingsnapshot.SoftCapsEnforce))
	dec, ok := Decide(in).Admit()
	if !ok || dec.Cap == nil || !dec.Stream || dec.Reservation >= dec.Estimate || dec.Ceiling != dec.Estimate {
		t.Fatalf("the case must decide a capped stream whose reservation is below its estimate, its Ceiling: %+v", dec)
	}
	bubble.Test(t, func(t *testing.T) {
		edgeWithRoom := func(room int64) *decideEdge {
			h := newDecideEdge(t, f, base, nil)
			seasonCaps(h)
			mode := routingsnapshot.SoftCapsEnforce
			h.policy.FastpathPilotSoftCaps = &mode
			h.edge.decider.cfg.Caps = &fakeCaps{read: func(context.Context) ([]keycap.Row, error) {
				return []keycap.Row{capRow(0, limit, limit-room)}, nil
			}}
			return h
		}
		for _, v := range []struct {
			room int64
			pass string
		}{
			{10 * dec.Reservation, keycap.PassNear},
			{10*dec.Estimate - 1, keycap.PassNear},
			{10 * dec.Estimate, ""},
		} {
			h := edgeWithRoom(v.room)
			rec := h.send(t, base)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			pending, _ := pendingOf(h.edge.decider.capPending, base.Facts.Key.Hash)
			if v.pass != "" {
				if rec.Code != http.StatusTeapot || len(admits) != 0 || counts.Passed[v.pass] != 1 || pending != 0 {
					t.Errorf("room %d: %d, %d admits, passed %v, pending %d; want %q", v.room, rec.Code, len(admits),
						counts.Passed, pending, v.pass)
				}
				continue
			}
			if rec.Code != http.StatusOK || len(admits) != 1 {
				t.Fatalf("room %d: %d, %d admits, passed %v", v.room, rec.Code, len(admits), counts.Passed)
			}
			if a := admits[0]; a.Estimate != dec.Reservation || !a.Stream || a.Ceiling != dec.Estimate {
				t.Errorf("room %d: the lease asked for %d, stream %v, Ceiling %d; want the reservation %d, a stream, the "+
					"estimate %d", v.room, a.Estimate, a.Stream, a.Ceiling, dec.Reservation, dec.Estimate)
			}
			if pending != dec.Estimate {
				t.Errorf("room %d: the key's pending sum %d, want the estimate %d (the reservation is %d)", v.room, pending,
					dec.Estimate, dec.Reservation)
			}
		}
		// Room for eleven estimates less one microdollar: the first is answered,
		// and the second, needing ten estimates beside the first's, is busy. A
		// charge of the reservation would leave it room.
		h := edgeWithRoom(11*dec.Estimate - 1)
		h.edge.decider.cfg.Mint = Mint{}
		if rec := h.send(t, base); rec.Code != http.StatusOK {
			t.Fatalf("the first of two: %d, passed %v", rec.Code, h.edge.DecideCounts().Passed)
		}
		rec := h.send(t, base)
		admits, _, _ := h.admitter.seen()
		if rec.Code != http.StatusTeapot || len(admits) != 1 || h.edge.DecideCounts().Passed[keycap.PassBusy] != 1 {
			t.Errorf("the second of two: %d, %d admits, passed %v; want busy", rec.Code, len(admits),
				h.edge.DecideCounts().Passed)
		}
	})
}

// softCapsPolicyBody is the goldens' policy with the case's patch, its soft
// caps mode at mode ("" for the member absent, which is off), issued later
// seconds after the goldens' policy with its window moved along, in the
// publisher's canonical encoding.
func softCapsPolicyBody(t *testing.T, f authorizeFile, c authorizeCase, mode string, later int64) []byte {
	t.Helper()
	merged := map[string]json.RawMessage{}
	maps.Copy(merged, f.Policy)
	maps.Copy(merged, c.PolicyPatch)
	delete(merged, "fastpath_pilot_soft_caps")
	if mode != "" {
		merged["fastpath_pilot_soft_caps"] = json.RawMessage(strconv.Quote(mode))
	}
	for _, field := range []string{"issued_at", "refresh_at", "not_after"} {
		var at int64
		if err := json.Unmarshal(merged[field], &at); err != nil {
			t.Fatalf("the goldens' policy %s: %v", field, err)
		}
		merged[field] = json.RawMessage(strconv.FormatInt(at+later, 10))
	}
	body, err := json.Marshal(merged)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := routingsnapshot.ParseEdgePolicy(body); err != nil {
		t.Fatalf("not a policy the publisher writes: %v", err)
	}
	return body
}

// TestAPolicyFlipFromEnforceToOffStopsCappedAnswers (section 9, the way
// back): the soft caps mode reaches the decide path only in the signed edge
// policy the node polls. A capped key answered under a policy carrying
// enforce is passed as key.key_cap, its rows not read and the owner not
// asked, from the first request after the poll installs a newer policy
// without the member (off); a newer one carrying enforce again answers it.
func TestAPolicyFlipFromEnforceToOffStopsCappedAnswers(t *testing.T) {
	const limit = int64(10_000_000)
	bubble.Test(t, func(t *testing.T) {
		h, c, caps := softCapDecideEdge(t, map[string]any{"limit_microdollars": limit}, "",
			func(context.Context) ([]keycap.Row, error) { return []keycap.Row{capRow(0, limit, 0)}, nil })
		h.edge.decider.cfg.Mint = Mint{}
		f := authorizeGoldens(t)
		public, private, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			t.Fatal(err)
		}
		signer := &policyEdge{private: private, kid: "routing-snapshot-key-soft-caps-test"}
		keys, _, err := pinnedKeys("edge policy", []SnapshotKey{{Kid: signer.kid, PublicKey: public}}, "gcp/us-central1")
		if err != nil {
			t.Fatal(err)
		}
		h.edge.policy.keys = keys
		teapot := answerWith(http.StatusTeapot, []byte(`{"python":true}`))
		enforce := routingsnapshot.SoftCapsEnforce
		for i, step := range []struct {
			mode     string
			answered bool
		}{{enforce, true}, {"", false}, {enforce, true}} {
			body := softCapsPolicyBody(t, f, c, step.mode, int64(i+1))
			published := answerWith(http.StatusOK, policyPublication(signer.manifest(t, routingsnapshot.PolicyTyp, body), body),
				"Cache-Control", "no-store", "ETag", `"`+sha(body)+`"`)
			h.python.respond.Store(&published)
			installed := h.edge.PolicyCounts().Installed
			h.edge.policy.poll(context.Background())
			h.python.respond.Store(&teapot)
			want := step.mode
			if want == "" {
				want = routingsnapshot.SoftCapsOff
			}
			if p, digest := h.edge.Policy(); h.edge.PolicyCounts().Installed != installed+1 || p == nil ||
				digest != sha(body) || p.SoftCapsMode() != want {
				t.Fatalf("step %d: the poll did not install the policy carrying %q: %+v", i, want, h.edge.PolicyCounts())
			}
			before, _, _ := h.admitter.seen()
			reads, admitsBefore := len(caps.seen()), len(before)
			answered, passed := h.edge.DecideCounts().Answered, h.edge.DecideCounts().Passed[PassKeyCap]
			rec := h.send(t, c)
			admits, _, _ := h.admitter.seen()
			counts := h.edge.DecideCounts()
			if step.answered {
				if rec.Code != http.StatusOK || counts.Answered != answered+1 || len(caps.seen()) != reads+1 ||
					len(admits) != admitsBefore+1 {
					t.Errorf("step %d, %q: %d, %d reads, %d admits, passed %v; want answered", i, want, rec.Code,
						len(caps.seen())-reads, len(admits)-admitsBefore, counts.Passed)
				}
				continue
			}
			if rec.Code != http.StatusTeapot || counts.Answered != answered || counts.Passed[PassKeyCap] != passed+1 ||
				len(caps.seen()) != reads || len(admits) != admitsBefore {
				t.Errorf("step %d, %q: %d, %d reads, %d admits, passed %v; want key.key_cap", i, want, rec.Code,
					len(caps.seen())-reads, len(admits)-admitsBefore, counts.Passed)
			}
		}
	})
}
