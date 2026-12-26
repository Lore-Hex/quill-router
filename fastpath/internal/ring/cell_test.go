package ring

import (
	"context"
	"errors"
	"net/netip"
	"reflect"
	"slices"
	"testing"
)

// TestACellSeesItsOwnMembersAlone: the others are in the table, and are no
// owner, no auditor and no rank to it.
func TestACellSeesItsOwnMembersAlone(t *testing.T) {
	f := newFake()
	ctx := context.Background()
	for _, address := range []string{"10.128.0.2:8080", "10.128.15.255:8080", "10.128.16.0:8080", "10.142.0.2:8080",
		"[::ffff:10.128.0.7]:8080", "[::ffff:10.142.0.7]:8080", "auditor-1", "10.128.0.9", "10.128.0.9:", "10.128.0.9:http",
		"10.128.0.9:65536", "10.128.0.9:+80", "[10.128.0.9]:8080", "::ffff:10.128.0.9:8080", "[fd00::9]:8080"} {
		if _, _, err := f.Join(ctx, address, []string{OwnerRole, AuditorRole}); err != nil {
			t.Fatal(err)
		}
	}
	all, at, err := f.Members(ctx)
	if err != nil {
		t.Fatal(err)
	}
	cell := Cell{Membership: f, Range: netip.MustParsePrefix("10.128.0.0/20")}
	own, ownAt, err := cell.Members(ctx)
	if err != nil || !ownAt.Equal(at) {
		t.Fatalf("read at %v, want %v: %v", ownAt, at, err)
	}
	var addresses []string
	for _, m := range own {
		addresses = append(addresses, m.Address)
	}
	if want := []string{"10.128.0.2:8080", "10.128.15.255:8080", "[::ffff:10.128.0.7]:8080"}; !reflect.DeepEqual(addresses, want) {
		t.Fatalf("the cell's members: %v, want %v", addresses, want)
	}
	if again, _, err := f.Members(ctx); err != nil || !reflect.DeepEqual(again, all) {
		t.Fatalf("the table's members after the cell's read: %+v, want %+v: %v", again, all, err)
	}
	// Each shard's owner is one of the cell's, whatever the others score, and
	// each key's auditors are the cell's in some order.
	view := View{Members: own, ReadAt: at}
	for shard := range int64(64) {
		if m, ok := view.Owner(ShardKey("w", shard)); !ok || !Within(cell.Range, m.Address) {
			t.Fatalf("shard %d's owner: %+v, %v", shard, m, ok)
		}
		var ranks []int
		for _, address := range addresses {
			ranks = append(ranks, view.Rank(AuditorRole, address, ShardKey("w", shard)))
		}
		slices.Sort(ranks)
		outside := view.Rank(AuditorRole, "10.142.0.2:8080", ShardKey("w", shard))
		if !slices.Equal(ranks, []int{0, 1, 2}) || outside != 3 {
			t.Fatalf("shard %d's auditors have the ranks %v among %v, and one outside %d", shard, ranks, addresses, outside)
		}
	}
	// Its writes are the table's, and a read that fails is said to have.
	if ok, _, err := cell.Heartbeat(ctx, "10.128.0.2:8080", 1, "serving"); err != nil || !ok || f.beatCount("10.128.0.2:8080") != 1 {
		t.Fatalf("a heartbeat through the cell: %v %v, %d at the table", ok, err, f.beatCount("10.128.0.2:8080"))
	}
	failed := errors.New("unavailable")
	f.setFail(failed)
	if got, _, err := cell.Members(ctx); !errors.Is(err, failed) || got != nil {
		t.Fatalf("a read that failed: %v %v", got, err)
	}
}
