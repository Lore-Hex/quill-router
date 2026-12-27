package ring

import (
	"context"
	"encoding/json"
	"errors"
	"net/netip"
	"os"
	"reflect"
	"slices"
	"testing"
)

// TestACellSeesItsOwnMembersAlone: the others are in the table, and are no
// owner, no auditor and no rank to it. Which are its own is of the cases that
// Python's tests read too (tests/test_fastpath_frontdoor.py).
func TestACellSeesItsOwnMembersAlone(t *testing.T) {
	f := newFake()
	ctx := context.Background()
	raw, err := os.ReadFile("../../testdata/cell_members_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases struct {
		Range   netip.Prefix
		Members []struct {
			Address string
			Within  bool
		}
	}
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	var want []string
	var outsider string
	for _, m := range cases.Members {
		if _, _, err := f.Join(ctx, m.Address, []string{OwnerRole, AuditorRole}); err != nil {
			t.Fatal(err)
		}
		if m.Within {
			want = append(want, m.Address)
		} else {
			outsider = m.Address
		}
	}
	if len(want) == 0 || len(want) == len(cases.Members) {
		t.Fatalf("%d of the %d cases are within", len(want), len(cases.Members))
	}
	slices.Sort(want)
	all, at, err := f.Members(ctx)
	if err != nil {
		t.Fatal(err)
	}
	cell := Cell{Membership: f, Range: cases.Range}
	own, ownAt, err := cell.Members(ctx)
	if err != nil || !ownAt.Equal(at) {
		t.Fatalf("read at %v, want %v: %v", ownAt, at, err)
	}
	var addresses []string
	for _, m := range own {
		addresses = append(addresses, m.Address)
	}
	if !reflect.DeepEqual(addresses, want) {
		t.Fatalf("the cell's members: %v, want %v", addresses, want)
	}
	if again, _, err := f.Members(ctx); err != nil || !reflect.DeepEqual(again, all) {
		t.Fatalf("the table's members after the cell's read: %+v, want %+v: %v", again, all, err)
	}
	// Each shard's owner is one of the cell's, whatever the others score, and
	// each key's auditors are the cell's in some order.
	view := View{Members: own, ReadAt: at}
	var places []int
	for i := range want {
		places = append(places, i)
	}
	for shard := range int64(64) {
		if m, ok := view.Owner(ShardKey("w", shard)); !ok || !Within(cell.Range, m.Address) {
			t.Fatalf("shard %d's owner: %+v, %v", shard, m, ok)
		}
		var ranks []int
		for _, address := range addresses {
			ranks = append(ranks, view.Rank(AuditorRole, address, ShardKey("w", shard)))
		}
		slices.Sort(ranks)
		outside := view.Rank(AuditorRole, outsider, ShardKey("w", shard))
		if !slices.Equal(ranks, places) || outside != len(want) {
			t.Fatalf("shard %d's auditors have the ranks %v among %v, and one outside %d", shard, ranks, addresses, outside)
		}
	}
	// Its writes are the table's, and a read that fails is said to have.
	if ok, _, err := cell.Heartbeat(ctx, want[0], 1, "serving"); err != nil || !ok || f.beatCount(want[0]) != 1 {
		t.Fatalf("a heartbeat through the cell: %v %v, %d at the table", ok, err, f.beatCount(want[0]))
	}
	failed := errors.New("unavailable")
	f.setFail(failed)
	if got, _, err := cell.Members(ctx); !errors.Is(err, failed) || got != nil {
		t.Fatalf("a read that failed: %v %v", got, err)
	}
}
