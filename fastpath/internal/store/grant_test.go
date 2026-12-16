package store

import (
	"bytes"
	"context"
	"maps"
	"math"
	"math/big"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func grantOf(ws string, amount int64) GrantRequest {
	return GrantRequest{Workspace: ws, LeaseID: storetest.UniqueID("l"), Region: "us-central1",
		Owner: Owner{Node: "node-a", Epoch: 1}, Amount: amount}
}

func reserved(rows []row) []int64 {
	out := make([]int64, len(rows))
	for i, r := range rows {
		out[i] = r.reserved
	}
	return out
}

// leaseCount is how many leases a workspace has, in any state.
func leaseCount(t *testing.T, ws string) int64 {
	t.Helper()
	var n int64
	err := shared.Single().Query(context.Background(), spanner.Statement{
		SQL: `SELECT COUNT(*) FROM tr_lease WHERE workspace_id = @w`, Params: map[string]any{"w": ws},
	}).Do(func(r *spanner.Row) error { return r.Column(0, &n) })
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func identityHolds(t *testing.T, s *Store, ws string) {
	t.Helper()
	problems, err := s.CheckIdentity(context.Background(), ws)
	if err != nil || len(problems) > 0 {
		t.Fatalf("the identity of %s: %v %v", ws, problems, err)
	}
}

func TestGrantReservesOnDonorsInShardOrder(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ws := seedWorkspace(t, 50, 30, 100)
	req := grantOf(ws, 70)
	got, err := s.Grant(ctx, req)
	if err != nil || got.Refused != "" {
		t.Fatalf("the grant: %+v %v", got, err)
	}
	if want := []Donor{{0, 50}, {1, 20}}; !slices.Equal(got.Donors, want) {
		t.Fatalf("donors %v, want %v", got.Donors, want)
	}
	if r := reserved(readRows(t, ws)); !slices.Equal(r, []int64{50, 20, 0}) {
		t.Fatalf("reserved %v", r)
	}
	// The expiry is Spanner's time plus the window, read in the grant.
	if got.Expiry.After(got.CommitTS.Add(testConfig().Window)) || got.Expiry.Before(got.CommitTS.Add(testConfig().Window-5*time.Second)) {
		t.Fatalf("expiry %v for a commit at %v", got.Expiry, got.CommitTS)
	}
	row, err := shared.Single().ReadRow(ctx, "tr_lease", spanner.Key{ws, req.LeaseID},
		[]string{"state", "granted", "allocation", "consumed", "owner_node", "owner_epoch", "expiry", "revoked"})
	if err != nil {
		t.Fatal(err)
	}
	var state, node string
	var granted, allocation, consumed, epoch int64
	var expiry time.Time
	var revoked bool
	if err := row.Columns(&state, &granted, &allocation, &consumed, &node, &epoch, &expiry, &revoked); err != nil {
		t.Fatal(err)
	}
	if state != "open" || granted != 70 || allocation != 70 || consumed != 0 || node != "node-a" || epoch != 1 ||
		!expiry.Equal(got.Expiry) || revoked {
		t.Fatalf("the lease row: %s %d %d %d %s %d %v %v", state, granted, allocation, consumed, node, epoch, expiry, revoked)
	}
	identityHolds(t, s, ws)
}

func TestGrantRefusesWhatTheDesignRefuses(t *testing.T) {
	ctx := context.Background()
	latched := time.Date(2026, 10, 1, 0, 0, 0, 0, time.UTC)
	cases := []struct {
		name    string
		credits []int64
		set     map[string]any
		change  func(*Config)
		amount  int64
		refused Refusal
	}{
		{"in debt", []int64{100}, map[string]any{"in_debt": true}, nil, 10, RefusedInDebt},
		{"paused", []int64{100}, map[string]any{"billing_pause_causes": []string{"dispute"}}, nil, 10, RefusedPaused},
		{"below the tier", []int64{100}, map[string]any{"trust_tier": int64(2)}, nil, 10, RefusedTier},
		{"latched", []int64{100}, map[string]any{"trust_latched_at": latched}, nil, 10, RefusedTier},
		{"past the allowance", []int64{1000}, nil, func(c *Config) { c.Allowance = 100 }, 101, RefusedAllowance},
		{"below the floor", []int64{100}, nil, func(c *Config) { c.Floor = 30 }, 80, RefusedFloor},
		{"more than the headroom", []int64{40, 10}, nil, nil, 60, RefusedFloor},
	}
	for _, c := range cases {
		var changes []func(*Config)
		if c.change != nil {
			changes = append(changes, c.change)
		}
		s := spikeStore(t, changes...)
		ws := seedWorkspace(t, c.credits...)
		if c.set != nil {
			setRows(t, ws, c.set)
		}
		before := readRows(t, ws)
		got, err := s.Grant(ctx, grantOf(ws, c.amount))
		if err != nil || got.Refused != c.refused {
			t.Errorf("%s: %+v %v, want refused %q", c.name, got, err, c.refused)
			continue
		}
		// The floor's and the allowance's refusals say the headroom they
		// read, which the owner weighs against the request (owner/starved.go).
		var headroom int64
		if c.refused == RefusedFloor || c.refused == RefusedAllowance {
			for _, credit := range c.credits {
				headroom += credit
			}
		}
		if got.Headroom != headroom {
			t.Errorf("%s: headroom %d, want %d", c.name, got.Headroom, headroom)
		}
		if after := readRows(t, ws); !slices.Equal(after, before) || leaseCount(t, ws) != 0 {
			t.Errorf("%s: the refused grant wrote rows %+v, leases %d", c.name, after, leaseCount(t, ws))
		}
	}
	// An empty list of pause causes is no pause, as production reads it.
	s := spikeStore(t)
	ws := seedWorkspace(t, 100)
	setRows(t, ws, map[string]any{"billing_pause_causes": []string{}})
	if got, err := s.Grant(ctx, grantOf(ws, 10)); err != nil || got.Refused != "" {
		t.Fatalf("an empty pause list: %+v %v", got, err)
	}
}

// TestTheRequiredTierIsTheNodes: a workspace at tier 2 is granted under
// RequiredTier 1 with a tier-2 allowance, refused for its allowance under
// RequiredTier 1 without one, and refused for the tier under 3 whatever its
// allowance (docs/design/fast-admission-widening.md, (b)); an operator's
// override to 3 with its identity met is
// granted, Python having written the effective tier on every shard beside
// the override's; an override whose effective tier stayed 1 is still
// refused, since the grant reads the effective tier, not the override's.
func TestTheRequiredTierIsTheNodes(t *testing.T) {
	ctx := context.Background()
	today := spikeStore(t, func(c *Config) { c.RequiredTier = 1 })
	lowered := spikeStore(t, func(c *Config) { c.RequiredTier, c.AllowanceTier2 = 1, c.Allowance })
	widened := spikeStore(t, func(c *Config) { c.AllowanceTier2 = c.Allowance })
	ws := seedWorkspace(t, 100, 100)
	setRows(t, ws, map[string]any{"trust_tier": int64(2)})
	if got, err := today.Grant(ctx, grantOf(ws, 10)); err != nil || got.Refused != RefusedTierAllowance {
		t.Fatalf("tier 2 under RequiredTier 1 with no tier-2 allowance: %+v %v", got, err)
	}
	if got, err := lowered.Grant(ctx, grantOf(ws, 10)); err != nil || got.Refused != "" {
		t.Fatalf("tier 2 under RequiredTier 1 with a tier-2 allowance: %+v %v", got, err)
	}
	before := readRows(t, ws)
	if got, err := widened.Grant(ctx, grantOf(ws, 10)); err != nil || got.Refused != RefusedTier {
		t.Fatalf("tier 2 under RequiredTier 3: %+v %v, want refused for the tier", got, err)
	}
	if why, err := widened.GrantReadiness(ctx, ws); err != nil || why != RefusedTier {
		t.Fatalf("readiness at tier 2 under RequiredTier 3: %q %v", why, err)
	}
	if after := readRows(t, ws); !slices.Equal(after, before) {
		t.Fatalf("the refused grant wrote rows %+v", after)
	}
	setRows(t, ws, map[string]any{"trust_tier": int64(3), "trust_override_tier": int64(3)})
	if why, err := widened.GrantReadiness(ctx, ws); err != nil || why != "" {
		t.Fatalf("readiness at tier 3 by the override: %q %v", why, err)
	}
	if got, err := widened.Grant(ctx, grantOf(ws, 10)); err != nil || got.Refused != "" {
		t.Fatalf("tier 3 by the override under RequiredTier 3: %+v %v", got, err)
	}
	capped := seedWorkspace(t, 100)
	setRows(t, capped, map[string]any{"trust_tier": int64(1), "trust_override_tier": int64(3)})
	if got, err := widened.Grant(ctx, grantOf(capped, 10)); err != nil || got.Refused != RefusedTier {
		t.Fatalf("an override capped at 1: %+v %v, want refused for the tier", got, err)
	}
	// One shard behind is the workspace behind: the least shard's tier.
	split := seedWorkspace(t, 100, 100)
	setRow(t, split, 1, map[string]any{"trust_tier": int64(2)})
	if got, err := widened.Grant(ctx, grantOf(split, 10)); err != nil || got.Refused != RefusedTier {
		t.Fatalf("one shard at tier 2: %+v %v, want refused for the tier", got, err)
	}
}

// TestExposureCountsWhatTheDesignCounts: an open or draining lease counts
// its remaining allocation; a draining lease whose open holds are listed
// counts their estimates; a closed lease counts nothing (§4.2).
func TestExposureCountsWhatTheDesignCounts(t *testing.T) {
	ctx := context.Background()
	s := spikeStore(t, func(c *Config) { c.Allowance = 100 })
	ws := seedWorkspace(t, 1000)
	first := grantOf(ws, 60)
	if got, err := s.Grant(ctx, first); err != nil || got.Refused != "" {
		t.Fatalf("the first grant: %+v %v", got, err)
	}
	exec := func(sql string) {
		t.Helper()
		_, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{SQL: sql, Params: map[string]any{"w": ws, "l": first.LeaseID}})
			return err
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	try := func(amount int64, want Refusal) {
		t.Helper()
		got, err := s.Grant(ctx, grantOf(ws, amount))
		if err != nil || got.Refused != want {
			t.Fatalf("a grant of %d: %+v %v, want refused %q", amount, got, err, want)
		}
		if want == "" {
			// Leave the exposure as it was for the next step.
			exec(`UPDATE tr_lease SET state = 'closed', fence_time = TIMESTAMP_ADD(expiry, INTERVAL 1 SECOND),
			       drained_by = 'owner', closed_at = CURRENT_TIMESTAMP(), close_kind = 'auditor'
			       WHERE workspace_id = @w AND lease_id != @l AND state = 'open'`)
		}
	}
	try(41, RefusedAllowance) // 60 + 41
	exec(`UPDATE tr_lease SET consumed = 20 WHERE workspace_id = @w AND lease_id = @l`)
	try(61, RefusedAllowance) // 40 + 61
	try(60, "")
	exec(`UPDATE tr_lease SET state = 'draining', fence_time = TIMESTAMP_ADD(expiry, INTERVAL 1 SECOND),
	       drained_by = 'owner' WHERE workspace_id = @w AND lease_id = @l`)
	try(61, RefusedAllowance) // a draining lease still counts its 40
	exec(`UPDATE tr_lease SET holds_listed_seq = 5 WHERE workspace_id = @w AND lease_id = @l`)
	_, err := shared.Apply(ctx, []*spanner.Mutation{
		spanner.InsertMap("tr_lease_hold", map[string]any{"workspace_id": ws, "lease_id": first.LeaseID,
			"authorization_id": "a1", "estimate": int64(10), "deadline": time.Now().Add(time.Hour)}),
		spanner.InsertMap("tr_lease_hold", map[string]any{"workspace_id": ws, "lease_id": first.LeaseID,
			"authorization_id": "a2", "estimate": int64(15), "deadline": time.Now().Add(time.Hour)}),
	})
	if err != nil {
		t.Fatal(err)
	}
	try(76, RefusedAllowance) // listed: 25, not 40
	try(75, "")
	exec(`UPDATE tr_lease SET state = 'closed', closed_at = CURRENT_TIMESTAMP(), close_kind = 'auditor'
	       WHERE workspace_id = @w AND lease_id = @l`)
	try(100, "") // a closed lease counts nothing
}

func TestGrantRetryFindsItsLease(t *testing.T) {
	ctx := context.Background()
	s := spikeStore(t)
	ws := seedWorkspace(t, 100)
	req := grantOf(ws, 30)
	first, err := s.Grant(ctx, req)
	if err != nil || first.Refused != "" {
		t.Fatalf("the grant: %+v %v", first, err)
	}
	again, err := s.Grant(ctx, req)
	if err != nil || again.Refused != "" || !again.Expiry.Equal(first.Expiry) || !slices.Equal(again.Donors, first.Donors) {
		t.Fatalf("the retry: %+v %v, first %+v", again, err, first)
	}
	if r := reserved(readRows(t, ws)); !slices.Equal(r, []int64{30}) || leaseCount(t, ws) != 1 {
		t.Fatalf("after the retry: reserved %v, leases %d", r, leaseCount(t, ws))
	}
	// A request with the ID that asks for any other lease is not the retry
	// (Codex, round 3 of S4b: another shard or region was answered as one).
	for name, change := range map[string]func(*GrantRequest){
		"another owner":              func(r *GrantRequest) { r.Owner = Owner{Node: "node-b", Epoch: 1} },
		"another epoch":              func(r *GrantRequest) { r.Owner.Epoch = 2 },
		"another amount":             func(r *GrantRequest) { r.Amount = 31 },
		"another region":             func(r *GrantRequest) { r.Region = "europe-west4" },
		"another workspace shard":    func(r *GrantRequest) { r.WorkspaceShard = 1 },
		"another key-status version": func(r *GrantRequest) { r.KeyStatusVersion = 7 },
	} {
		other := req
		change(&other)
		if got, err := s.Grant(ctx, other); err != nil || got.Refused != RefusedLeaseID {
			t.Errorf("%s with the ID: %+v %v", name, got, err)
		}
	}
	elsewhere := grantOf(seedWorkspace(t, 100), 30)
	elsewhere.LeaseID = req.LeaseID
	got, err := s.Grant(ctx, elsewhere)
	if err != nil || got.Refused != RefusedLeaseID {
		t.Fatalf("another workspace's grant with the ID: %+v %v", got, err)
	}
	if r := reserved(readRows(t, elsewhere.Workspace)); !slices.Equal(r, []int64{0}) {
		t.Fatalf("the refused grant in another workspace reserved %v", r)
	}
	identityHolds(t, s, ws)
	identityHolds(t, s, elsewhere.Workspace)
}

// TestGrantsRaceForOneWorkspace: grants that together ask for more than the
// headroom, all at once; whichever order Spanner serializes them in, the
// headroom grants two and refuses the rest, and nothing is reserved twice.
func TestGrantsRaceForOneWorkspace(t *testing.T) {
	ctx := context.Background()
	s := spikeStore(t)
	ws := seedWorkspace(t, 60, 40)
	var wg sync.WaitGroup
	results := make([]GrantResult, 6)
	errs := make([]error, 6)
	for i := range results {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			results[i], errs[i] = s.Grant(ctx, grantOf(ws, 40))
		}(i)
	}
	wg.Wait()
	granted := 0
	for i, r := range results {
		if errs[i] != nil {
			t.Fatalf("grant %d: %v", i, errs[i])
		}
		switch r.Refused {
		case "":
			granted++
		case RefusedFloor:
		default:
			t.Fatalf("grant %d refused: %s", i, r.Refused)
		}
	}
	if granted != 2 || leaseCount(t, ws) != 2 {
		t.Fatalf("%d grants of 40 from 100 succeeded, %d leases", granted, leaseCount(t, ws))
	}
	if r := reserved(readRows(t, ws)); r[0]+r[1] != 80 {
		t.Fatalf("reserved %v", r)
	}
	identityHolds(t, s, ws)
}

// TestTheWindowIsWholeMicroseconds: Spanner's intervals here are whole
// microseconds, so a window finer than that is refused rather than cut
// short, and one with a part of a millisecond in it is taken whole.
func TestTheWindowIsWholeMicroseconds(t *testing.T) {
	cfg := testConfig()
	cfg.Window = 30*time.Second + 500*time.Nanosecond
	if _, err := New(shared, cfg); err == nil {
		t.Fatal("a window finer than a microsecond is taken")
	}
	s := spikeStore(t, func(c *Config) { c.Window = 30*time.Second + 500*time.Microsecond })
	if got, err := s.Grant(context.Background(), grantOf(seedWorkspace(t, 100), 10)); err != nil || got.Refused != "" {
		t.Fatalf("a grant with a window of 30.0005 s: %+v %v", got, err)
	}
}

// TestGrantReadinessSaysWhyAGrantWouldBeRefused: read only, the refusal a
// grant would meet before its amount: not enabled, below the tier or
// latched, paused, in debt, or no headroom above the floor; "" once a grant
// could land, and the floor again once grants take the headroom.
func TestGrantReadinessSaysWhyAGrantWouldBeRefused(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ready := func(ws string, want Refusal, what string) {
		t.Helper()
		if why, err := s.GrantReadiness(ctx, ws); err != nil || why != want {
			t.Fatalf("%s: %q %v, want %q", what, why, err, want)
		}
	}
	ready(storetest.UniqueID("ws"), RefusedNotEnabled, "a workspace never enabled")
	tier := seedWorkspace(t, 50, 30)
	setRow(t, tier, 1, map[string]any{"trust_tier": int64(2)})
	ready(tier, RefusedTier, "a shard below the tier")
	latched := seedWorkspace(t, 50)
	setRows(t, latched, map[string]any{"trust_latched_at": time.Now()})
	ready(latched, RefusedTier, "a shard latched")
	paused := seedWorkspace(t, 50)
	setRows(t, paused, map[string]any{"billing_pause_causes": []string{"manual"}})
	ready(paused, RefusedPaused, "a shard paused")
	debt := seedWorkspace(t, 50)
	setRows(t, debt, map[string]any{"in_debt": true, "total_usage": int64(60)})
	ready(debt, RefusedInDebt, "a workspace in debt")
	ready(seedWorkspace(t, 0), RefusedFloor, "a workspace with no credit")
	spent := seedWorkspace(t, 50)
	setRows(t, spent, map[string]any{"total_usage": int64(50)})
	ready(spent, RefusedFloor, "a workspace whose credit is used")
	ws := seedWorkspace(t, 50, 30)
	ready(ws, "", "a funded workspace at the tier")
	if got, err := s.Grant(ctx, grantOf(ws, 70)); err != nil || got.Refused != "" {
		t.Fatalf("the grant: %+v %v", got, err)
	}
	ready(ws, "", "a workspace with headroom left beside its lease")
	if got, err := s.Grant(ctx, grantOf(ws, 10)); err != nil || got.Refused != "" {
		t.Fatalf("the second grant: %+v %v", got, err)
	}
	ready(ws, RefusedFloor, "a workspace whose leases hold all its headroom")
	if r := reserved(readRows(t, ws)); !slices.Equal(r, []int64{50, 30}) {
		t.Fatalf("reserved %v after the readiness checks", r)
	}
	// The floor is the store's: with one of 10, a workspace needs headroom
	// above it, across its shards, for a lease of anything.
	floored := spikeStore(t, func(c *Config) { c.Floor = 10 })
	readyAt := func(ws string, want Refusal, what string) {
		t.Helper()
		if why, err := floored.GrantReadiness(ctx, ws); err != nil || why != want {
			t.Fatalf("%s: %q %v, want %q", what, why, err, want)
		}
	}
	readyAt(seedWorkspace(t, 5), RefusedFloor, "headroom below the floor")
	readyAt(seedWorkspace(t, 4, 6), RefusedFloor, "headroom at the floor")
	above := seedWorkspace(t, 4, 7)
	readyAt(above, "", "headroom above the floor")
	if got, err := floored.Grant(ctx, grantOf(above, 1)); err != nil || got.Refused != "" {
		t.Fatalf("the grant above the floor: %+v %v", got, err)
	}
	readyAt(above, RefusedFloor, "headroom at the floor once a lease holds the rest")
}

// TestSaturatedKeepsWhatFitsAndClampsTheRest: a refusal's headroom is the
// signed sum as an int64 when it fits, else the nearest bound, so the
// owner never reads a huge headroom as small or a deep debt as large.
func TestSaturatedKeepsWhatFitsAndClampsTheRest(t *testing.T) {
	huge := new(big.Int).Lsh(big.NewInt(1), 70)
	for _, c := range []struct {
		v    *big.Int
		want int64
	}{
		{big.NewInt(0), 0}, {big.NewInt(-5), -5}, {big.NewInt(math.MaxInt64), math.MaxInt64},
		{big.NewInt(math.MinInt64), math.MinInt64}, {huge, math.MaxInt64}, {new(big.Int).Neg(huge), math.MinInt64},
	} {
		if got := saturated(c.v); got != c.want {
			t.Errorf("saturated(%v) = %d, want %d", c.v, got, c.want)
		}
	}
}

// TestCheckHolds: each bad hold is a good one with one thing about it changed.
func TestCheckHolds(t *testing.T) {
	ctx := context.Background()
	s := spikeStore(t)
	ws := seedWorkspace(t, 1000)
	usage, err := record.EncodeHoldUsage(&record.Snapshot{Usage: []byte(`{"tokens":10}`),
		Counts: &record.Counts{InputTokens: 4, OutputTokens: 6}, Endpoint: "<a&b>"})
	if err != nil {
		t.Fatal(err)
	}
	good := map[string]any{"snapshot_seq": int64(1), "running_charge": int64(10), "snapshot_owner_seq": int64(2),
		"snapshot_hash": bytes.Repeat([]byte{1}, 32), "snapshot_usage": usage, "reap_basis": []byte("basis")}
	with := func(column string, v any) map[string]any {
		row := maps.Clone(good)
		row[column] = v
		return row
	}
	const part, empty = "has part of a snapshot", "has empty snapshot bytes"
	fence := time.Now().Add(24 * time.Hour)
	draining := map[string]any{"state": "draining", "fence_time": fence, "drained_by": "owner"}
	listed := map[string]any{"state": "draining", "fence_time": fence, "drained_by": "owner", "holds_listed_seq": int64(1)}
	other := seedWorkspace(t, 1000)
	want := map[string]string{} // each bad hold's lease, and what is said of it
	for i, tc := range []struct {
		workspace   string
		lease, hold map[string]any
		told        string
	}{
		{ws, listed, good, ""},
		{ws, listed, map[string]any{"listed": true}, ""},
		{ws, listed, nil, "has no snapshot, and its lease's hand-off did not list it"},
		{ws, draining, nil, ""},
		{ws, map[string]any{"holds_listed_seq": int64(1)}, nil, ""},
		{ws, nil, with("snapshot_hash", []byte{}), empty},
		{ws, nil, with("snapshot_usage", []byte{}), empty},
		{ws, nil, with("reap_basis", []byte{}), empty},
		{ws, nil, with("snapshot_usage", []byte("u")), "has snapshot usage that does not decode: "},
		{ws, nil, with("snapshot_owner_seq", nil), part},
		{ws, nil, with("snapshot_owner_seq", int64(0)), part},
		{ws, nil, map[string]any{"listed": true, "reap_basis": []byte("basis")}, part},
		{other, nil, with("snapshot_owner_seq", nil), ""},
	} {
		req := grantOf(tc.workspace, 10)
		if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
			t.Fatalf("grant %d: %+v %v", i, got, err)
		}
		lease := map[string]any{"workspace_id": tc.workspace, "lease_id": req.LeaseID}
		hold := map[string]any{"workspace_id": tc.workspace, "lease_id": req.LeaseID, "authorization_id": "a1",
			"estimate": int64(40), "deadline": time.Now()}
		maps.Copy(lease, tc.lease)
		maps.Copy(hold, tc.hold)
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.UpdateMap("tr_lease", lease),
			spanner.InsertMap("tr_lease_hold", hold)}); err != nil {
			t.Fatalf("hold %d: %v", i, err)
		}
		if tc.told != "" {
			want["lease "+req.LeaseID+"'s hold a1 "] = tc.told
		}
	}
	got, err := s.CheckHolds(ctx, ws)
	if err != nil || len(got) != len(want) {
		t.Fatalf("%d holds told, want %d: %q %v", len(got), len(want), got, err)
	}
	for _, line := range got {
		at := strings.Index(line, "has ")
		if told := want[line[:at]]; told == "" || !strings.HasPrefix(line[at:], told) {
			t.Errorf("told %q, want %q", line, told)
		}
	}
}
