package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

var (
	emulator *storetest.Emulator
	skipped  string
	shared   *spanner.Client
)

func TestMain(m *testing.M) {
	ctx := context.Background()
	var err error
	if emulator, skipped, err = storetest.Start(ctx); err != nil {
		fmt.Fprintln(os.Stderr, "fastpathctl tests:", err)
		os.Exit(1)
	}
	if emulator != nil {
		if shared, err = emulator.Database(ctx, "spike", nil); err != nil {
			fmt.Fprintln(os.Stderr, "fastpathctl tests:", err)
			_ = emulator.Close(ctx)
			os.Exit(1)
		}
	}
	code := m.Run()
	if emulator != nil {
		shared.Close()
		if err := emulator.Close(ctx); err != nil {
			fmt.Fprintln(os.Stderr, "fastpathctl tests: deleting the emulator's instance:", err)
			code = 1
		}
	}
	os.Exit(code)
}

// onShared is the command's store, on the test's database.
func onShared(t *testing.T) func(context.Context, string, store.Config) (*store.Store, func(), error) {
	t.Helper()
	if shared == nil {
		t.Skip(skipped)
	}
	return func(_ context.Context, _ string, cfg store.Config) (*store.Store, func(), error) {
		s, err := store.New(shared, cfg)
		return s, func() {}, err
	}
}

// TestTheCommandRefusesWhatItCannotDo: no database, no workspace, another
// command, each exit 2, and none reaches the store.
func TestTheCommandRefusesWhatItCannotDo(t *testing.T) {
	never := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Fatal("the store was opened")
		return nil, nil, nil
	}
	for _, args := range [][]string{{"status", "ws"}, {"-database", "d", "status"}, {"-database", "d", "drop", "ws"},
		{"-database", "d", "status", ""}, {"-database", "d"}, {"-database", "d", "disable-all", "ws"},
		{"-database", "d", "enable", "ws", "more"}, {"-database", "d", "node"}, {"-database", "d", "node", ""},
		{"-database", "d", "node", "a", "b"}, {"-database", "d", "closed"}, {"-database", "d", "closed", "a", "b"},
		{"-database", "d", "leave"}, {"-database", "d", "leave", "a", "b"}, {"-database", "d", "audit"},
		{"-database", "d", "audit", "a", "b"}, {"-database", "d", "decide"}, {"-database", "d", "decide", "on"},
		{"-database", "d", "decide", "maybe", "ws"}, {"-database", "d", "decide", "on", ""},
		{"-database", "d", "decide", "on", "ws", "more"}, {"-database", "d", "decide", "on", "ws", "-region", "r", "more"},
		{"-database", "d", "decide", "on", "ws", "-cloud", "GCP"}, {"-database", "d", "-region", "", "decide", "status", "ws"},
		{"-database", "d", "decide", "off", "ws", "-nope"}, {"-database", "d", "decide-off-all", "ws"},
		{"-database", "d", "decide", "delete"}, {"-database", "d", "decide", "delete", ""},
		{"-database", "d", "decide", "delete", "ws", "-cloud", "GCP"}, {"-database", "d", "decide", "delete", "ws", "more"},
		{"-database", "d", "ready"}, {"-database", "d", "ready", ""}, {"-database", "d", "ready", "ws", "more"},
		{"-database", "d", "ready", "ws", "-required-tier", "4"}, {"-database", "d", "ready", "ws", "-floor", "20"},
		{"-database", "d", "-required-tier", "-1", "ready", "ws"}, {"-database", "d", "ready", "ws", "-floor", "-1"},
		{"-database", "d", "ready", "ws", "-floor", "1125899906842625"}, {"-database", "d", "ready", "ws", "-nope"},
		{"-database", "d", "-floor", "20", "status", "ws"}, {"-database", "d", "ready", "ws", "-floor", "020000000"},
		{"-database", "d", "ready", "ws", "-required-tier", "0x3"},
		{"-database", "d", "ready", "ws", "-allowance-tier2", "1000"},
		{"-database", "d", "ready", "ws", "-allowance-tier1", "10000000"},
		{"-database", "d", "ready", "ws", "-allowance-tier2", "-1"}} {
		if code, err := run(context.Background(), args, &bytes.Buffer{}, never); code != 2 || err == nil {
			t.Errorf("%q: exit %d, %v", args, code, err)
		}
	}
	if _, err := run(context.Background(), []string{"-database", "d"}, &bytes.Buffer{}, never); err == nil ||
		!strings.HasPrefix(err.Error(), "usage:") {
		t.Errorf("no command: %v, want the usage", err)
	}
}

// TestAFlagAfterTheCommandIsNotAnID: Go's flags end at the command, so a
// flag after it, -h among them, would be taken for the workspace or the
// address; each such word, and each id not of a workspace's or an
// address's form, is refused with the usage, exit 2, and none reaches the
// store, so no row is written for it.
func TestAFlagAfterTheCommandIsNotAnID(t *testing.T) {
	never := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Fatal("the store was opened")
		return nil, nil, nil
	}
	for _, args := range [][]string{
		{"enable", "-h"}, {"disable", "-h"}, {"status", "--help"}, {"audit", "-funded"}, {"enable", "-database"},
		{"decide", "on", "-h"}, {"decide", "off", "-h"}, {"decide", "status", "-h"}, {"decide", "on", "-region"},
		{"decide", "off", "-h", "-cloud", "gcp"}, {"node", "-h"}, {"leave", "-h"}, {"closed", "--help"},
		{"enable", "a workspace"}, {"disable", "ws\n"}, {"status", "ws;"}, {"audit", strings.Repeat("w", 65)},
		{"decide", "on", "ws id"}, {"decide", "off", strings.Repeat("w", 65)}, {"enable", "_ws"},
		{"node", "10.0.0.7 :8080"}, {"leave", "node/a"}, {"closed", ":8080"}, {"node", strings.Repeat("n", 256)},
		{"ready", "-h"}, {"ready", "-required-tier"}, {"ready", "ws id"},
	} {
		code, err := run(context.Background(), append([]string{"-database", "d"}, args...), &bytes.Buffer{}, never)
		if code != 2 || err == nil || !strings.Contains(err.Error(), "usage:") {
			t.Errorf("%q: exit %d, %v; want 2 and the usage", args, code, err)
		}
	}
}

// TestStatusSaysWhenAWorkspaceIsDone: a workspace enabled is not done, exit
// 3, and once disabled, with nothing of the fast path left of it, it is,
// exit 0; enable and disable answer what they did.
func TestStatusSaysWhenAWorkspaceIsDone(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	do := func(command string) (int, map[string]any) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, []string{"-database", "d", command, ws}, &out, open)
		if err != nil {
			t.Fatalf("%s: %v", command, err)
		}
		var got map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatalf("%s wrote %q: %v", command, out.String(), err)
		}
		return code, got
	}
	if code, got := do("enable"); code != 0 || got["enabled"] != true {
		t.Fatalf("enable: exit %d, %v", code, got)
	}
	code, got := do("status")
	if why, _ := json.Marshal(got["why_not"]); code != 3 || got["done"] != false ||
		!strings.Contains(string(why), "enabled") {
		t.Fatalf("an enabled workspace's status: exit %d, %v", code, got)
	}
	if code, got := do("disable"); code != 0 || got["enabled"] != false || got["revoked_leases"] != float64(0) {
		t.Fatalf("disable: exit %d, %v", code, got)
	}
	if code, got := do("status"); code != 0 || got["done"] != true {
		t.Fatalf("a disabled workspace with nothing left: exit %d, %v", code, got)
	}
}

// onOwn is the command's store, on a database of the test's own, for a
// command that touches every workspace.
func onOwn(t *testing.T) func(context.Context, string, store.Config) (*store.Store, func(), error) {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	db, err := emulator.Database(context.Background(), storetest.UniqueID("own"), nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	return func(_ context.Context, _ string, cfg store.Config) (*store.Store, func(), error) {
		s, err := store.New(db, cfg)
		return s, func() {}, err
	}
}

// TestDisableAllTurnsEverythingOff: every workspace enabled is turned off,
// and the status of each then says so. It has its own database, so it turns
// off only its own workspaces.
func TestDisableAllTurnsEverythingOff(t *testing.T) {
	open := onOwn(t)
	ctx := context.Background()
	a, b := storetest.UniqueID("ws"), storetest.UniqueID("ws")
	for _, ws := range []string{a, b} {
		if code, err := run(ctx, []string{"-database", "d", "enable", ws}, &bytes.Buffer{}, open); code != 0 || err != nil {
			t.Fatalf("enable %s: %d %v", ws, code, err)
		}
	}
	var out bytes.Buffer
	if code, err := run(ctx, []string{"-database", "d", "disable-all"}, &out, open); code != 0 || err != nil {
		t.Fatalf("disable-all: %d %v", code, err)
	}
	var got map[string]any
	if err := json.Unmarshal(out.Bytes(), &got); err != nil || got["workspaces_turned_off"] != float64(2) ||
		got["revoked_leases"] != float64(0) {
		t.Fatalf("disable-all wrote %q: %v", out.String(), err)
	}
	for _, ws := range []string{a, b} {
		if code, err := run(ctx, []string{"-database", "d", "status", ws}, &bytes.Buffer{}, open); code != 0 || err != nil {
			t.Errorf("%s after disable-all: exit %d, %v", ws, code, err)
		}
	}
}

// TestDecideSetsWhoDecidesAtTheEdge: a workspace never set does not
// decide, exit 0; decide on sets its row for the cloud and region, gcp and
// us-central1 unless the flags, before the command or after the workspace,
// say otherwise; status then exits 3 for that row alone, listing every row
// of the workspace's, and 0 once it is off again; and decide leaves the
// switch as it was.
func TestDecideSetsWhoDecidesAtTheEdge(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	do := func(args ...string) (int, map[string]any) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, append([]string{"-database", "d"}, args...), &out, open)
		if err != nil {
			t.Fatalf("%q: %v", args, err)
		}
		var got map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatalf("%q wrote %q: %v", args, out.String(), err)
		}
		return code, got
	}
	if code, got := do("decide", "status", ws); code != 0 || got["decide"] != false || got["found"] != false ||
		len(got["rows"].([]any)) != 0 || got["cloud"] != "gcp" || got["region"] != "us-central1" {
		t.Fatalf("a workspace never set: exit %d, %v", code, got)
	}
	if code, got := do("decide", "on", ws); code != 0 || got["decide"] != true || got["cloud"] != "gcp" ||
		got["region"] != "us-central1" || got["at"] == nil {
		t.Fatalf("decide on: exit %d, %v", code, got)
	}
	if code, got := do("-region", "europe-west4", "decide", "off", ws); code != 0 || got["decide"] != false ||
		got["region"] != "europe-west4" {
		t.Fatalf("decide off in another region: exit %d, %v", code, got)
	}
	code, got := do("decide", "status", ws)
	if rows := got["rows"].([]any); code != 3 || got["decide"] != true || got["found"] != true || len(rows) != 2 ||
		got["changed_at"] == nil {
		t.Fatalf("a workspace that decides: exit %d, %v", code, got)
	}
	if code, got := do("decide", "status", ws, "-region", "europe-west4"); code != 0 || got["decide"] != false ||
		got["found"] != true {
		t.Fatalf("the region it does not decide in: exit %d, %v", code, got)
	}
	if code, got := do("decide", "status", ws, "-cloud", "aws"); code != 0 || got["decide"] != false || got["found"] != false {
		t.Fatalf("a cloud it has no row in: exit %d, %v", code, got)
	}
	if code, got := do("status", ws); got["status"].(map[string]any)["Enabled"] != false || code != 0 {
		t.Fatalf("the switch after decide on: exit %d, %v", code, got)
	}
	if code, got := do("decide", "off", ws, "-cloud", "gcp", "-region", "us-central1"); code != 0 || got["decide"] != false {
		t.Fatalf("decide off: exit %d, %v", code, got)
	}
	if code, got := do("decide", "status", ws); code != 0 || got["decide"] != false || got["found"] != true {
		t.Fatalf("a workspace turned off: exit %d, %v", code, got)
	}
}

// TestDecideDeleteRemovesARow: decide delete removes the workspace's row
// for the cloud and region alone, exit 0, so status no longer finds it
// while the other region's is kept; deleting it again finds none, exit 3;
// and a row written under a malformed workspace, as -h once was, can be
// removed though no other verb takes that workspace.
func TestDecideDeleteRemovesARow(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	do := func(args ...string) (int, map[string]any) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, append([]string{"-database", "d"}, args...), &out, open)
		if err != nil {
			t.Fatalf("%q: %v", args, err)
		}
		var got map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatalf("%q wrote %q: %v", args, out.String(), err)
		}
		return code, got
	}
	for _, args := range [][]string{{"decide", "on", ws}, {"decide", "on", ws, "-region", "europe-west4"}} {
		if code, _ := do(args...); code != 0 {
			t.Fatalf("%q: exit %d", args, code)
		}
	}
	if code, got := do("decide", "delete", ws); code != 0 || got["deleted"] != true || got["cloud"] != "gcp" ||
		got["region"] != "us-central1" || got["at"] == nil {
		t.Fatalf("decide delete: exit %d, %v", code, got)
	}
	if code, got := do("decide", "status", ws, "-region", "us-central1"); code != 0 || got["found"] != false ||
		len(got["rows"].([]any)) != 1 {
		t.Fatalf("the deleted row's status: exit %d, %v", code, got)
	}
	// Without -region, status reads every region: the other region's on row
	// still decides.
	if code, got := do("decide", "status", ws); code != 3 || got["region"] != "europe-west4" ||
		got["regions"].(map[string]any)["us-central1"] != false || got["regions"].(map[string]any)["europe-west4"] != true {
		t.Fatalf("the whole status after the delete: exit %d, %v", code, got)
	}
	if code, got := do("decide", "status", ws, "-region", "europe-west4"); code != 3 || got["found"] != true {
		t.Fatalf("the other region's row: exit %d, %v", code, got)
	}
	if code, got := do("decide", "delete", ws); code != 3 || got["deleted"] != false {
		t.Fatalf("deleting it again: exit %d, %v", code, got)
	}
	s, _, err := open(ctx, "d", service.Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	junk := "-" + storetest.UniqueID("h")
	if _, err := s.SetDecide(ctx, junk, "gcp", "us-central1", false); err != nil {
		t.Fatal(err)
	}
	if code, got := do("decide", "delete", junk, "-cloud", "gcp", "-region", "us-central1"); code != 0 ||
		got["deleted"] != true {
		t.Fatalf("deleting the malformed workspace's row: exit %d, %v", code, got)
	}
	rows, _, err := s.ReadDecide(ctx)
	if err != nil {
		t.Fatal(err)
	}
	for _, r := range rows {
		if r.Workspace == junk {
			t.Fatalf("the malformed workspace's row is still there: %+v", r)
		}
	}
}

// TestDecideOffAllTurnsEveryRowOff, on a database of its own, since it
// reaches every workspace: every row on is turned off and counted, and
// each workspace's status then says it does not decide; the switch is left
// on.
func TestDecideOffAllTurnsEveryRowOff(t *testing.T) {
	open := onOwn(t)
	ctx := context.Background()
	a, b := storetest.UniqueID("ws"), storetest.UniqueID("ws")
	for _, args := range [][]string{{"enable", a}, {"decide", "on", a}, {"decide", "on", a, "-region", "europe-west4"},
		{"decide", "on", b}, {"decide", "off", b, "-region", "us-east4"}} {
		if code, err := run(ctx, append([]string{"-database", "d"}, args...), &bytes.Buffer{}, open); code != 0 || err != nil {
			t.Fatalf("%q: %d %v", args, code, err)
		}
	}
	var out bytes.Buffer
	if code, err := run(ctx, []string{"-database", "d", "decide-off-all"}, &out, open); code != 0 || err != nil {
		t.Fatalf("decide-off-all: %d %v", code, err)
	}
	var got map[string]any
	if err := json.Unmarshal(out.Bytes(), &got); err != nil || got["rows_turned_off"] != float64(3) || got["at"] == nil {
		t.Fatalf("decide-off-all wrote %q: %v", out.String(), err)
	}
	for _, args := range [][]string{{"decide", "status", a}, {"decide", "status", a, "-region", "europe-west4"},
		{"decide", "status", b}} {
		if code, err := run(ctx, append([]string{"-database", "d"}, args...), &bytes.Buffer{}, open); code != 0 || err != nil {
			t.Errorf("%q after decide-off-all: exit %d, %v", args, code, err)
		}
	}
	// The switch is apart: a is still enabled, so its status is not done.
	if code, err := run(ctx, []string{"-database", "d", "status", a}, &bytes.Buffer{}, open); code != 3 || err != nil {
		t.Errorf("a's switch after decide-off-all: exit %d, %v", code, err)
	}
}

// full is an output that takes nothing.
type full struct{}

func (full) Write([]byte) (int, error) { return 0, errors.New("the output is full") }

// TestAnAnswerNotWrittenIsAFailure: each command whose answer cannot be
// written exits 1, though what it did is done.
func TestAnAnswerNotWrittenIsAFailure(t *testing.T) {
	open := onOwn(t)
	ws := storetest.UniqueID("ws")
	for _, args := range [][]string{{"enable", ws}, {"status", ws}, {"disable", ws}, {"disable-all"}, {"decide", "on", ws},
		{"decide", "status", ws}, {"decide", "delete", ws}, {"decide-off-all"}} {
		code, err := run(context.Background(), append([]string{"-database", "d"}, args...), full{}, open)
		if code != 1 || err == nil {
			t.Errorf("%q with its answer not written: exit %d, %v", args, code, err)
		}
	}
}

// TestNodeSaysWhenANodeMayStop: a node with no row may not stop, exit 3;
// joined and marked leaving, owning no lease, it may, exit 0.
func TestNodeSaysWhenANodeMayStop(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	address := storetest.UniqueID("node")
	node := func() (int, map[string]any) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, []string{"-database", "d", "node", address}, &out, open)
		if err != nil {
			t.Fatal(err)
		}
		var got map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatalf("node wrote %q: %v", out.String(), err)
		}
		return code, got
	}
	if code, got := node(); code != 3 || got["done"] != false {
		t.Fatalf("a node with no row: exit %d, %v", code, got)
	}
	s, err := store.New(shared, service.Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	epoch, _, err := s.Join(ctx, address, []string{"owner"})
	if err != nil {
		t.Fatal(err)
	}
	if ok, _, err := s.Heartbeat(ctx, address, epoch, store.Leaving); err != nil || !ok {
		t.Fatalf("marking the node leaving: %v %v", ok, err)
	}
	if code, got := node(); code != 0 || got["done"] != true {
		t.Fatalf("a node leaving with no lease: exit %d, %v", code, got)
	}
}

// TestClosedSaysWhenNothingOfANodeIsLeft: closed exits 3 for a node with
// no row, and for one owning a lease, open or draining, which it lists,
// and 0 once every lease of the node's is closed, leaving or not.
func TestClosedSaysWhenNothingOfANodeIsLeft(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	address := storetest.UniqueID("node")
	closed := func() (int, map[string]any) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, []string{"-database", "d", "closed", address}, &out, open)
		if err != nil {
			t.Fatal(err)
		}
		var got map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatalf("closed wrote %q: %v", out.String(), err)
		}
		return code, got
	}
	if code, got := closed(); code != 3 || got["done"] != false {
		t.Fatalf("a node with no row: exit %d, %v", code, got)
	}
	s, err := store.New(shared, service.Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	epoch, _, err := s.Join(ctx, address, []string{"owner"})
	if err != nil {
		t.Fatal(err)
	}
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), spanner.InsertMap("tr_credit_balance",
		map[string]any{"workspace_id": ws, "shard": int64(0), "total_credits": int64(100), "trust_tier": int64(3)})}); err != nil {
		t.Fatal(err)
	}
	req := store.GrantRequest{Workspace: ws, LeaseID: store.NewLeaseID(), Region: "us-central1",
		Owner: store.Owner{Node: address, Epoch: epoch}, Amount: 10}
	if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
		t.Fatalf("the grant: %+v %v", got, err)
	}
	code, got := closed()
	why, _ := got["why_not"].([]any)
	if code != 3 || got["done"] != false || len(why) != 2 || !strings.Contains(fmt.Sprint(why[1]), req.LeaseID) {
		t.Fatalf("a node owning an open lease: exit %d, %v", code, got)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: req.LeaseID}
	if ok, _, err := s.OwnerMarkDraining(ctx, req.Owner, ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	if code, got := closed(); code != 3 || got["done"] != false {
		t.Fatalf("a node owning a draining lease: exit %d, %v", code, got)
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.UpdateMap("tr_lease", map[string]any{"workspace_id": ws,
		"lease_id": req.LeaseID, "state": "closed", "closed_at": time.Now(), "close_kind": "operator"})}); err != nil {
		t.Fatal(err)
	}
	if code, got := closed(); code != 3 || got["done"] != false {
		t.Fatalf("a node whose every lease is closed, its row still serving: exit %d, %v", code, got)
	}
	leave := func(addr string) (int, map[string]any) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, []string{"-database", "d", "leave", addr}, &out, open)
		if err != nil {
			t.Fatal(err)
		}
		var got map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatalf("leave wrote %q: %v", out.String(), err)
		}
		return code, got
	}
	if code, got := leave(storetest.UniqueID("nobody")); code != 3 || got["found"] != false {
		t.Fatalf("leaving a node with no row: exit %d, %v", code, got)
	}
	if code, got := leave(address); code != 0 || got["found"] != true {
		t.Fatalf("leaving the node: exit %d, %v", code, got)
	}
	if code, got := closed(); code != 0 || got["done"] != true {
		t.Fatalf("a node fenced, its every lease closed: exit %d, %v", code, got)
	}
}

// TestAuditHoldsTheRowsToTheIdentity: a workspace with no credit rows cannot
// be audited, exit 1; one whose rows keep the identity answers no problem,
// exit 0; and a reservation no lease holds is a problem named, exit 3, with
// the rows left as they were.
func TestAuditHoldsTheRowsToTheIdentity(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	audit := func(flags ...string) (int, map[string]any, error) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, append(append([]string{"-database", "d"}, flags...), "audit", ws), &out, open)
		var got map[string]any
		if out.Len() > 0 {
			if err := json.Unmarshal(out.Bytes(), &got); err != nil {
				t.Fatalf("audit wrote %q: %v", out.String(), err)
			}
		}
		return code, got, err
	}
	if code, _, err := audit(); code != 1 || !errors.Is(err, store.ErrCreditRowsIncomplete) {
		t.Fatalf("a workspace with no credit rows: exit %d, %v", code, err)
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), storetest.Member("node-a", 1),
		spanner.InsertMap("tr_credit_balance", map[string]any{"workspace_id": ws, "shard": int64(0),
			"total_credits": int64(100), "trust_tier": int64(3)})}); err != nil {
		t.Fatal(err)
	}
	code, got, err := audit("-funded", "100")
	if problems, _ := got["problems"].([]any); code != 0 || err != nil || len(problems) != 0 ||
		got["status"].(map[string]any)["Enabled"] != true || got["sums"].(map[string]any)["Credits"] != float64(100) {
		t.Fatalf("a workspace whose rows keep the identity: exit %d, %v %v", code, got, err)
	}
	// What no row says: the funding.
	if code, got, err := audit("-funded", "90"); code != 3 || err != nil ||
		!strings.Contains(fmt.Sprint(got["problems"]), "hold 100 credits, and the workspace was funded 90") {
		t.Fatalf("funded 90: exit %d, %v %v", code, got, err)
	}
	// A reservation held by no lease, written as the emulator takes a change
	// to one column (DML).
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: "UPDATE tr_credit_balance SET reserved = 5 WHERE workspace_id = @w", Params: map[string]any{"w": ws}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	code, got, err = audit()
	problems, _ := got["problems"].([]any)
	if code != 3 || err != nil || len(problems) != 1 || !strings.Contains(problems[0].(string), "shard 0 reserves 5") {
		t.Fatalf("a reservation no lease holds: exit %d, %v %v", code, got, err)
	}
	// A lease's booking with its winner, once: kept; the same winner stored
	// again by a later commit books it twice, which the audit names.
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: "UPDATE tr_credit_balance SET reserved = 0 WHERE workspace_id = @w", Params: map[string]any{"w": ws}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	s, _, err := open(ctx, "d", service.Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: storetest.UniqueID("l")}
	granted, err := s.Grant(ctx, store.GrantRequest{Workspace: ws, LeaseID: ref.LeaseID, Region: "us-central1",
		Owner: store.Owner{Node: "node-a", Epoch: 1}, Amount: 30})
	if err != nil || granted.Refused != "" {
		t.Fatalf("the grant: %+v %v", granted, err)
	}
	book := func(readVersion, seq int64) int64 {
		t.Helper()
		results, _, err := s.Commit(ctx, []store.CommitRequest{{Ref: ref, ReadVersion: readVersion, AppliedSeq: seq,
			Money:   []store.MoneyOp{store.Book(10, 0)},
			Winners: []store.Winner{{AuthorizationID: "auth-1", Kind: "settle", Charge: 10, RecordID: "rec-1"}}}})
		if err != nil || len(results) != 1 || results[0].Refused != "" {
			t.Fatalf("the commit at version %d: %+v %v", readVersion, results, err)
		}
		return results[0].NewVersion
	}
	version := book(0, 1)
	if code, got, err := audit("-funded", "100"); code != 0 || err != nil ||
		got["sums"].(map[string]any)["Consumed"] != float64(10) {
		t.Fatalf("one booking with its winner: exit %d, %v %v", code, got, err)
	}
	// Usage below what the retained leases booked.
	setUsage := func(usage int64) {
		t.Helper()
		if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{SQL: "UPDATE tr_credit_balance SET total_usage = @u WHERE workspace_id = @w",
				Params: map[string]any{"w": ws, "u": usage}})
			return err
		}); err != nil {
			t.Fatal(err)
		}
	}
	setUsage(0)
	if code, got, err := audit("-funded", "100"); code != 3 || err != nil ||
		!strings.Contains(fmt.Sprint(got["problems"]), "shard 0 books 0 of usage, below the 10 its retained leases booked on it") {
		t.Fatalf("usage below the leases' bookings: exit %d, %v %v", code, got, err)
	}
	setUsage(10)
	// The same winner stored again by a later commit.
	version = book(version, 2)
	code, got, err = audit("-funded", "100")
	problems, _ = got["problems"].([]any)
	if code != 3 || err != nil || len(problems) != 1 ||
		!strings.Contains(problems[0].(string), "decides authorization auth-1 twice: settle in pack 1 and settle in pack 2") {
		t.Fatalf("the winner stored twice: exit %d, %v %v", code, got, err)
	}
	// One authorization decided as a release and then, under another
	// record, as a settle; and one pack naming a winner twice, written as
	// no commit would (the request refuses it), straight to the table.
	commit := func(readVersion, seq int64, money []store.MoneyOp, winners ...store.Winner) int64 {
		t.Helper()
		results, _, err := s.Commit(ctx, []store.CommitRequest{{Ref: ref, ReadVersion: readVersion, AppliedSeq: seq,
			Money: money, Winners: winners}})
		if err != nil || len(results) != 1 || results[0].Refused != "" {
			t.Fatalf("the commit at version %d: %+v %v", readVersion, results, err)
		}
		return results[0].NewVersion
	}
	version = commit(version, 3, nil, store.Winner{AuthorizationID: "auth-2", Kind: "release", Charge: 0, RecordID: "rec-2"})
	commit(version, 4, []store.MoneyOp{store.Book(10, 0)},
		store.Winner{AuthorizationID: "auth-2", Kind: "settle", Charge: 10, RecordID: "rec-3"})
	twice := store.Winner{AuthorizationID: "auth-3", Kind: "release", Charge: 0, RecordID: "rec-5"}
	packBody, err := json.Marshal(map[string]any{"v": 1, "winners": []store.Winner{twice, twice}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_lease_winners", map[string]any{
		"workspace_id": ws, "lease_id": ref.LeaseID, "commit_version": int64(99), "pack": packBody, "winner_count": int64(2)})}); err != nil {
		t.Fatal(err)
	}
	code, got, err = audit("-funded", "100")
	problems, _ = got["problems"].([]any)
	if code != 3 || err != nil || len(problems) != 3 ||
		!strings.Contains(problems[0].(string), "auth-1 twice: settle in pack 1 and settle in pack 2") ||
		!strings.Contains(problems[1].(string), "auth-2 twice: release in pack 3 and settle in pack 4") ||
		!strings.Contains(problems[2].(string), "auth-3 twice: release in pack 99 and release in pack 99") {
		t.Fatalf("the winners stored twice: exit %d, %v %v", code, got, err)
	}
	// A booking apart from its winner's charge: the lease books 20 more,
	// past its donors' allocation, and its new winner charges 10, so the
	// retained packs charge 40 and the rows book 50.
	commit(version+1, 5, []store.MoneyOp{store.Book(20, 0)},
		store.Winner{AuthorizationID: "auth-4", Kind: "settle", Charge: 10, RecordID: "rec-6"})
	code, got, err = audit("-funded", "100")
	problems, _ = got["problems"].([]any)
	if code != 3 || err != nil || len(problems) != 4 ||
		!strings.Contains(problems[3].(string), "retained packs charge 40, and its rows book 50 (30 on the donors and 20 past them)") {
		t.Fatalf("a booking apart from its winner's charge: exit %d, %v %v", code, got, err)
	}
	// A hold whose snapshot does not decode is told beside them.
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_lease_hold", map[string]any{
		"workspace_id": ws, "lease_id": ref.LeaseID, "authorization_id": "a-hold", "estimate": int64(10),
		"deadline": time.Now(), "snapshot_seq": int64(1), "running_charge": int64(5), "snapshot_owner_seq": int64(1),
		"snapshot_usage": []byte("u")})}); err != nil {
		t.Fatal(err)
	}
	code, got, err = audit("-funded", "100")
	problems, _ = got["problems"].([]any)
	if code != 3 || err != nil || len(problems) != 5 || !strings.Contains(problems[4].(string), "a-hold") {
		t.Fatalf("a hold that does not decode: exit %d, %v %v", code, got, err)
	}
}

// TestAuditHoldsEachShardAndSumsExactly: usage booked to the wrong shard
// is below the bound on the shard it left, though the workspace's total is
// right; and winner charges whose exact sum is past int64 do not wrap to
// the lease's bookings.
func TestAuditHoldsEachShardAndSumsExactly(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	audit := func(flags ...string) (int, []any, error) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, append(append([]string{"-database", "d"}, flags...), "audit", ws), &out, open)
		var got map[string]any
		if out.Len() > 0 {
			if err := json.Unmarshal(out.Bytes(), &got); err != nil {
				t.Fatalf("audit wrote %q: %v", out.String(), err)
			}
		}
		problems, _ := got["problems"].([]any)
		return code, problems, err
	}
	rows := []*spanner.Mutation{storetest.Enabled(ws), storetest.Member("node-a", 1)}
	for shard := range int64(2) {
		rows = append(rows, spanner.InsertMap("tr_credit_balance", map[string]any{"workspace_id": ws, "shard": shard,
			"total_credits": int64(100), "trust_tier": int64(3)}))
	}
	if _, err := shared.Apply(ctx, rows); err != nil {
		t.Fatal(err)
	}
	s, _, err := open(ctx, "d", service.Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: storetest.UniqueID("l")}
	if got, err := s.Grant(ctx, store.GrantRequest{Workspace: ws, LeaseID: ref.LeaseID, Region: "us-central1",
		Owner: store.Owner{Node: "node-a", Epoch: 1}, Amount: 30}); err != nil || got.Refused != "" {
		t.Fatalf("the grant: %+v %v", got, err)
	}
	commit := func(readVersion, seq int64, money []store.MoneyOp, winners ...store.Winner) int64 {
		t.Helper()
		results, _, err := s.Commit(ctx, []store.CommitRequest{{Ref: ref, ReadVersion: readVersion, AppliedSeq: seq,
			Money: money, Winners: winners}})
		if err != nil || len(results) != 1 || results[0].Refused != "" {
			t.Fatalf("the commit at version %d: %+v %v", readVersion, results, err)
		}
		return results[0].NewVersion
	}
	version := commit(0, 1, []store.MoneyOp{store.Book(10, 0)},
		store.Winner{AuthorizationID: "auth-1", Kind: "settle", Charge: 10, RecordID: "rec-1"})
	if code, problems, err := audit("-funded", "200"); code != 0 || err != nil || len(problems) != 0 {
		t.Fatalf("a booking on its donor's shard: exit %d, %v %v", code, problems, err)
	}
	// The same total usage, on the other shard.
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    "UPDATE tr_credit_balance SET total_usage = CASE shard WHEN 0 THEN 0 ELSE 10 END WHERE workspace_id = @w",
			Params: map[string]any{"w": ws}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	code, problems, err := audit("-funded", "200")
	if code != 3 || err != nil || len(problems) != 1 ||
		!strings.Contains(problems[0].(string), "shard 0 books 0 of usage, below the 10 its retained leases booked on it") {
		t.Fatalf("usage on the wrong shard: exit %d, %v %v", code, problems, err)
	}
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    "UPDATE tr_credit_balance SET total_usage = CASE shard WHEN 0 THEN 10 ELSE 0 END WHERE workspace_id = @w",
			Params: map[string]any{"w": ws}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	// Winners whose charges, with the first's 10, sum to 2^64 + 10, which
	// wraps in int64 to exactly the lease's bookings: not taken as equal.
	huge := int64(math.MaxInt64)
	version = commit(version, 2, nil,
		store.Winner{AuthorizationID: "auth-2", Kind: "settle", Charge: huge, RecordID: "rec-2"},
		store.Winner{AuthorizationID: "auth-3", Kind: "settle", Charge: huge, RecordID: "rec-3"},
		store.Winner{AuthorizationID: "auth-4", Kind: "settle", Charge: 2, RecordID: "rec-4"})
	code, problems, err = audit("-funded", "200")
	if code != 3 || err != nil || len(problems) != 1 ||
		!strings.Contains(problems[0].(string), "retained packs charge 18446744073709551626, and its rows book 10") {
		t.Fatalf("charges past int64: exit %d, %v %v", code, problems, err)
	}
	// A closed lease still there whose donor's consumption is gone, with
	// the usage it booked: the shard's bound no longer holds it, so the
	// lease's row does.
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		for _, sql := range []string{
			"UPDATE tr_lease SET state = 'closed', closed_at = CURRENT_TIMESTAMP(), close_kind = 'auditor', " +
				"fence_time = expiry, drained_by = 'auditor', returned = 20, allocation = 10 " +
				"WHERE workspace_id = @w AND lease_id = @l",
			"UPDATE tr_lease_donor SET allocation = 10, consumed = 0 WHERE workspace_id = @w AND lease_id = @l",
			"UPDATE tr_credit_balance SET reserved = 0, total_usage = 0 WHERE workspace_id = @w",
		} {
			if _, err := txn.Update(ctx, spanner.Statement{SQL: sql, Params: map[string]any{"w": ws, "l": ref.LeaseID}}); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	// The winners' charges still differ from the bookings; the donor's
	// loss is the problem named first.
	code, problems, err = audit("-funded", "200")
	if code != 3 || err != nil || len(problems) < 1 ||
		!strings.Contains(fmt.Sprint(problems), "'s donors consumed 0, and its row books 10 on them") {
		t.Fatalf("a closed lease's donor consumption lost: exit %d, %v %v", code, problems, err)
	}
	// Sums over the leases' states that do not fit int64 are no answer:
	// a second lease, draining, with fault usage past what the first's
	// leaves room for.
	second := store.LeaseRef{Workspace: ws, LeaseID: storetest.UniqueID("l")}
	if got, err := s.Grant(ctx, store.GrantRequest{Workspace: ws, LeaseID: second.LeaseID, Region: "us-central1",
		Owner: store.Owner{Node: "node-a", Epoch: 1}, Amount: 5}); err != nil || got.Refused != "" {
		t.Fatalf("the second grant: %+v %v", got, err)
	}
	if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		for _, stmt := range []spanner.Statement{
			{SQL: "UPDATE tr_lease SET fault_usage = @f WHERE workspace_id = @w AND lease_id = @l",
				Params: map[string]any{"w": ws, "l": ref.LeaseID, "f": huge}},
			{SQL: "UPDATE tr_lease SET state = 'draining', fence_time = expiry, drained_by = 'auditor', " +
				"fault_usage = 1 WHERE workspace_id = @w AND lease_id = @l", Params: map[string]any{"w": ws, "l": second.LeaseID}},
		} {
			if _, err := txn.Update(ctx, stmt); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if code, _, err := audit("-funded", "200"); code != 1 || !errors.Is(err, store.ErrSumsPastInt64) {
		t.Fatalf("sums past int64: exit %d, %v", code, err)
	}
	_ = version
}

// TestReadySaysWhetherAGrantCouldReachTheWorkspace: ready asks the grant's
// own check with the money settings given, read only, and exits 0 when a
// grant could reach the workspace and 3 with the refusal when one would be
// refused: not enabled; a shard at tier 2 under today's tier 1 with no
// tier-2 allowance, and ready once -allowance-tier2 gives it one, but not
// under -required-tier 3 whatever its allowance; the override's tier 3 (the effective tier Python
// writes on every shard) passing; headroom at the floor refused and above it
// passing. The settings go before the command or after the workspace.
func TestReadySaysWhetherAGrantCouldReachTheWorkspace(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	ready := func(args ...string) (int, map[string]any) {
		t.Helper()
		var out bytes.Buffer
		code, err := run(ctx, append([]string{"-database", "d"}, args...), &out, open)
		if err != nil {
			t.Fatalf("%q: %v", args, err)
		}
		var got map[string]any
		if err := json.Unmarshal(out.Bytes(), &got); err != nil {
			t.Fatalf("%q wrote %q: %v", args, out.String(), err)
		}
		return code, got
	}
	seed := func(credits, tier int64) string {
		t.Helper()
		ws := storetest.UniqueID("ws")
		if _, err := shared.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), spanner.InsertMap("tr_credit_balance",
			map[string]any{"workspace_id": ws, "shard": int64(0), "total_credits": credits, "trust_tier": tier})}); err != nil {
			t.Fatal(err)
		}
		return ws
	}
	// The tiers are set by a statement, as Python's override writes them,
	// leaving the credit as it was.
	setTier := func(ws string, tier, override int64) {
		t.Helper()
		if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    "UPDATE tr_credit_balance SET trust_tier = @t, trust_override_tier = @o WHERE workspace_id = @w",
				Params: map[string]any{"w": ws, "t": tier, "o": override}})
			return err
		}); err != nil {
			t.Fatal(err)
		}
	}
	never := storetest.UniqueID("ws")
	if code, got := ready("ready", never); code != notDone || got["ready"] != false ||
		got["refused"] != string(store.RefusedNotEnabled) {
		t.Fatalf("a workspace never enabled: exit %d, %v", code, got)
	}
	ws := seed(100_000_000, 2)
	if code, got := ready("ready", ws); code != notDone || got["ready"] != false ||
		got["refused"] != string(store.RefusedTierAllowance) || got["required_tier"] != float64(1) ||
		got["floor"] != float64(0) || got["allowance_tier2"] != float64(0) || got["allowance_tier1"] != float64(0) {
		t.Fatalf("tier 2 at today's settings, no tier-2 allowance: exit %d, %v", code, got)
	}
	for _, args := range [][]string{
		{"ready", ws, "-allowance-tier2", "100000000"},
		{"-allowance-tier2", "100000000", "ready", ws},
		{"ready", ws, "-allowance-tier2", "100000000", "-allowance-tier1", "25000000"},
	} {
		if code, got := ready(args...); code != 0 || got["ready"] != true || got["refused"] != "" ||
			got["allowance_tier2"] != float64(100_000_000) {
			t.Fatalf("%q, tier 2 with an allowance: exit %d, %v", args, code, got)
		}
	}
	for _, args := range [][]string{
		{"ready", ws, "-required-tier", "3", "-floor", "20000000"},
		{"-required-tier", "3", "-floor", "20000000", "ready", ws},
		{"-floor", "20000000", "ready", ws, "-required-tier", "3"},
		{"ready", ws, "-required-tier", "3", "-floor", "20000000", "-allowance-tier2", "100000000"},
	} {
		if code, got := ready(args...); code != notDone || got["ready"] != false ||
			got["refused"] != string(store.RefusedTier) || got["required_tier"] != float64(3) ||
			got["floor"] != float64(20_000_000) {
			t.Fatalf("%q, tier 2: exit %d, %v", args, code, got)
		}
	}
	// The override to tier 3: Python writes the effective tier on every
	// shard with the override's, and the grant reads the effective one.
	setTier(ws, 3, 3)
	if code, got := ready("ready", ws, "-required-tier", "3", "-floor", "20000000"); code != 0 || got["ready"] != true {
		t.Fatalf("tier 3 by the override: exit %d, %v", code, got)
	}
	// An override whose effective tier stayed 1 (no approved owner and no
	// bypass) is still refused: the override's column is not the tier.
	capped := seed(100_000_000, 1)
	setTier(capped, 1, 3)
	if code, got := ready("ready", capped, "-required-tier", "3"); code != notDone ||
		got["refused"] != string(store.RefusedTier) {
		t.Fatalf("an override capped at 1: exit %d, %v", code, got)
	}
	at := seed(20_000_000, 3)
	if code, got := ready("ready", at, "-required-tier", "3", "-floor", "20000000"); code != notDone ||
		got["refused"] != string(store.RefusedFloor) {
		t.Fatalf("headroom at the floor: exit %d, %v", code, got)
	}
	if code, got := ready("ready", at, "-required-tier", "3", "-floor", "19000000"); code != 0 || got["ready"] != true {
		t.Fatalf("headroom above the floor: exit %d, %v", code, got)
	}
	// A store that cannot be opened is exit 1.
	broken := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		return nil, nil, errors.New("no store")
	}
	if code, err := run(ctx, []string{"-database", "d", "ready", ws}, &bytes.Buffer{}, broken); code != 1 || err == nil {
		t.Fatalf("no store: exit %d, %v", code, err)
	}
}

// doOn runs the command on the store open gives, and decodes its answer.
func doOn(t *testing.T, open func(context.Context, string, store.Config) (*store.Store, func(), error),
	args ...string) (int, map[string]any, error) {
	t.Helper()
	var out bytes.Buffer
	code, err := run(context.Background(), append([]string{"-database", "d"}, args...), &out, open)
	var got map[string]any
	if out.Len() > 0 {
		if jerr := json.Unmarshal(out.Bytes(), &got); jerr != nil {
			t.Fatalf("%q wrote %q: %v", args, out.String(), jerr)
		}
	}
	return code, got, err
}

// TestTheWildcardCommandsRefuseWhatTheyCannotDo: decide wildcard takes on,
// off or status alone; '*' is no workspace for any other decide verb;
// -follow-wildcard is decide delete's and -at decide-restore's, which needs
// a timestamp; each exit 2, and none reaches the store.
func TestTheWildcardCommandsRefuseWhatTheyCannotDo(t *testing.T) {
	never := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Fatal("the store was opened")
		return nil, nil, nil
	}
	for _, args := range [][]string{
		{"decide", "wildcard"}, {"decide", "wildcard", "maybe"}, {"decide", "wildcard", "delete"},
		{"decide", "wildcard", "on", "more"}, {"decide", "wildcard", "on", "-cloud", "GCP"},
		{"decide", "wildcard", "on", "-follow-wildcard"}, {"decide", "on", "*"}, {"decide", "off", "*"},
		{"decide", "status", "*"}, {"enable", "*"}, {"decide", "on", "ws", "-follow-wildcard"},
		{"-follow-wildcard", "status", "ws"}, {"-follow-wildcard", "decide-off-all"}, {"decide-restore"},
		{"decide-restore", "-at", ""}, {"decide-restore", "-at", "yesterday"}, {"decide-restore", "-at", "1792368000"},
		{"decide-restore", "-at", "2026-11-06T00:00:00Z", "more"}, {"-at", "2026-11-06T00:00:00Z", "decide-off-all"},
		{"decide", "delete", "ws", "-at", "2026-11-06T00:00:00Z"}, {"decide-restore", "-at", "0001-01-01T00:00:00Z"},
		// The wildcard row names only gcp in us-central1, us-east4,
		// europe-west4 and us-west1 (widening section 4(c)).
		{"decide", "wildcard", "on", "-region", "us-east1"}, {"decide", "wildcard", "off", "-region", "southamerica-east1"},
		{"decide", "wildcard", "on", "-region", "US-EAST4"}, {"decide", "wildcard", "on", "-region", ""},
		{"-cloud", "aws", "decide", "wildcard", "on"}, {"decide", "wildcard", "on", "-cloud", "azure"},
	} {
		if code, err := run(context.Background(), append([]string{"-database", "d"}, args...), &bytes.Buffer{},
			never); code != 2 || err == nil {
			t.Errorf("%q: exit %d, %v", args, code, err)
		}
	}
}

// TestTheWildcardDecidesInEachWidenedRegion: decide wildcard on writes the
// wildcard row of us-east4, europe-west4 and us-west1 as of us-central1
// (approved 2026-11-15), each its own row: a rowless workspace decides under the
// region whose wildcard is on, not in another, and wildcard off in one
// region leaves the other on.
func TestTheWildcardDecidesInEachWidenedRegion(t *testing.T) {
	open := onOwn(t)
	rowless := storetest.UniqueID("ws")
	for _, region := range []string{"us-east4", "europe-west4", "us-west1"} {
		if code, got, err := doOn(t, open, "decide", "wildcard", "on", "-region", region); code != 0 || err != nil ||
			got["wildcard"] != true || got["decide"] != true || got["cloud"] != "gcp" || got["region"] != region {
			t.Fatalf("decide wildcard on -region %s: exit %d, %v, %v", region, code, err, got)
		}
		if code, got, err := doOn(t, open, "decide", "status", rowless, "-region", region); code != 3 || err != nil ||
			got["via"] != "wildcard" || got["decide"] != true {
			t.Fatalf("a rowless workspace in %s: exit %d, %v, %v", region, code, err, got)
		}
	}
	if code, got, err := doOn(t, open, "decide", "status", rowless, "-region", "southamerica-east1"); code != 0 ||
		err != nil || got["via"] != "none" {
		t.Fatalf("southamerica-east1, no wildcard there: exit %d, %v, %v", code, err, got)
	}
	if code, _, err := doOn(t, open, "decide", "wildcard", "off", "-region", "us-east4"); code != 0 || err != nil {
		t.Fatalf("decide wildcard off -region us-east4: exit %d, %v", code, err)
	}
	if code, got, err := doOn(t, open, "decide", "status", rowless, "-region", "us-east4"); code != 0 || err != nil ||
		got["via"] != "wildcard" || got["decide"] != false {
		t.Fatalf("us-east4 after its wildcard off: exit %d, %v, %v", code, err, got)
	}
	if code, got, err := doOn(t, open, "decide", "wildcard", "status", "-region", "europe-west4"); code != 3 ||
		err != nil || got["decide"] != true {
		t.Fatalf("europe-west4 after us-east4's off: exit %d, %v, %v", code, err, got)
	}
}

// TestTheStopCoversEveryRegion (review of the widening to us-east4,
// europe-west4 and us-west1): without -region, decide off and decide wildcard off write
// every region the wildcard may name, and status reads the worst case, so
// the runbooks' first stop, decide off WORKSPACE, is whole; an explicit
// -region names that region alone.
func TestTheStopCoversEveryRegion(t *testing.T) {
	open := onOwn(t)
	ws := storetest.UniqueID("ws")
	if code, _, err := doOn(t, open, "decide", "wildcard", "on", "-region", "us-east4"); code != 0 || err != nil {
		t.Fatalf("decide wildcard on -region us-east4: exit %d, %v", code, err)
	}
	// An override of us-central1 alone leaves the workspace deciding in
	// us-east4, and status without -region says so.
	if code, _, err := doOn(t, open, "decide", "off", ws, "-region", "us-central1"); code != 0 || err != nil {
		t.Fatalf("decide off -region us-central1: exit %d, %v", code, err)
	}
	code, got, err := doOn(t, open, "decide", "status", ws)
	if code != 3 || err != nil || got["region"] != "us-east4" || got["via"] != "wildcard" ||
		got["regions"].(map[string]any)["us-central1"] != false || got["regions"].(map[string]any)["us-east4"] != true {
		t.Fatalf("status after a us-central1 override: exit %d, %v, %v", code, err, got)
	}
	if code, got, err := doOn(t, open, "decide", "status", ws, "-region", "us-central1"); code != 0 || err != nil ||
		got["region"] != "us-central1" {
		t.Fatalf("status -region us-central1: exit %d, %v, %v", code, err, got)
	}
	// decide off without -region writes every region's override.
	code, got, err = doOn(t, open, "decide", "off", ws)
	if code != 0 || err != nil || !slices.Equal(got["regions"].([]any),
		[]any{"us-central1", "us-east4", "europe-west4", "us-west1"}) {
		t.Fatalf("decide off: exit %d, %v, %v", code, err, got)
	}
	if code, got, err := doOn(t, open, "decide", "status", ws); code != 0 || err != nil || got["via"] != "own" {
		t.Fatalf("status after decide off: exit %d, %v, %v", code, err, got)
	}
	// decide wildcard off without -region turns every region's wildcard off.
	for _, region := range []string{"europe-west4", "us-west1"} {
		if code, _, err := doOn(t, open, "decide", "wildcard", "on", "-region", region); code != 0 || err != nil {
			t.Fatalf("decide wildcard on -region %s: exit %d, %v", region, code, err)
		}
	}
	if code, _, err := doOn(t, open, "decide", "wildcard", "off"); code != 0 || err != nil {
		t.Fatalf("decide wildcard off: exit %d, %v", code, err)
	}
	if code, got, err := doOn(t, open, "decide", "wildcard", "status"); code != 0 || err != nil {
		t.Fatalf("the wildcards after decide wildcard off: exit %d, %v, %v", code, err, got)
	}
	// on without -region still names us-central1 alone.
	code, got, err = doOn(t, open, "decide", "on", ws)
	if code != 0 || err != nil || got["region"] != "us-central1" || len(got["regions"].([]any)) != 1 {
		t.Fatalf("decide on: exit %d, %v, %v", code, err, got)
	}
}

// TestDecideStatusIsTheEffectiveAnswer (docs/design/fast-admission-widening.md
// section 6.2): a workspace with no row of its own decides under an on
// wildcard, exit 3 and via wildcard; its off override holds under it, exit 0
// and via own; with the wildcard off, a rowless workspace does not decide,
// via wildcard; in another region, with no wildcard there, via none. decide
// wildcard status reads the wildcard row itself, exit 3 while it is on.
func TestDecideStatusIsTheEffectiveAnswer(t *testing.T) {
	open := onOwn(t)
	rowless, override := storetest.UniqueID("ws"), storetest.UniqueID("ws")
	if code, got, err := doOn(t, open, "decide", "status", rowless); code != 0 || err != nil || got["via"] != "none" ||
		got["decide"] != false || got["wildcard"] != nil {
		t.Fatalf("before the wildcard: exit %d, %v, %v", code, err, got)
	}
	if code, got, err := doOn(t, open, "decide", "wildcard", "status"); code != 0 || err != nil || got["found"] != false {
		t.Fatalf("the wildcard before it is set: exit %d, %v, %v", code, err, got)
	}
	// status reads any cloud and region, though on and off write only gcp's
	// four.
	if code, got, err := doOn(t, open, "decide", "wildcard", "status", "-region", "europe-west4"); code != 0 ||
		err != nil || got["region"] != "europe-west4" || got["found"] != false {
		t.Fatalf("the wildcard of another region: exit %d, %v, %v", code, err, got)
	}
	if code, got, err := doOn(t, open, "decide", "wildcard", "on"); code != 0 || err != nil || got["wildcard"] != true ||
		got["workspace"] != "*" || got["decide"] != true || got["cloud"] != "gcp" || got["region"] != "us-central1" {
		t.Fatalf("decide wildcard on: exit %d, %v, %v", code, err, got)
	}
	if code, _, err := doOn(t, open, "decide", "off", override); code != 0 || err != nil {
		t.Fatalf("decide off: exit %d, %v", code, err)
	}
	code, got, err := doOn(t, open, "decide", "status", rowless)
	if code != 3 || err != nil || got["decide"] != true || got["via"] != "wildcard" || got["found"] != false ||
		got["wildcard"].(map[string]any)["decide"] != true {
		t.Fatalf("a rowless workspace under the wildcard: exit %d, %v, %v", code, err, got)
	}
	code, got, err = doOn(t, open, "decide", "status", override)
	if code != 0 || err != nil || got["decide"] != false || got["via"] != "own" || got["found"] != true {
		t.Fatalf("an off override under the wildcard: exit %d, %v, %v", code, err, got)
	}
	if code, got, err := doOn(t, open, "decide", "status", rowless, "-region", "europe-west4"); code != 0 || err != nil ||
		got["via"] != "none" {
		t.Fatalf("another region, no wildcard there: exit %d, %v, %v", code, err, got)
	}
	if code, got, err := doOn(t, open, "decide", "wildcard", "status"); code != 3 || err != nil || got["decide"] != true {
		t.Fatalf("decide wildcard status, on: exit %d, %v, %v", code, err, got)
	}
	if code, _, err := doOn(t, open, "decide", "wildcard", "off"); code != 0 || err != nil {
		t.Fatalf("decide wildcard off: exit %d, %v", code, err)
	}
	if code, got, err := doOn(t, open, "decide", "status", rowless); code != 0 || err != nil || got["decide"] != false ||
		got["via"] != "wildcard" {
		t.Fatalf("a rowless workspace under the wildcard off: exit %d, %v, %v", code, err, got)
	}
	if code, got, err := doOn(t, open, "decide", "wildcard", "status"); code != 0 || err != nil || got["found"] != true ||
		got["decide"] != false {
		t.Fatalf("decide wildcard status, off: exit %d, %v, %v", code, err, got)
	}
}

// TestDecideDeleteRefusesToStartOneDeciding (section 6.2): under an on
// wildcard, decide delete of a workspace's off row is refused, exit 2 and
// the row kept, since the workspace would start deciding; -follow-wildcard
// removes it and says so, and the workspace then decides under the
// wildcard. decide delete '*' removes the wildcard row itself, with no
// flag, and every rowless workspace then does not decide.
func TestDecideDeleteRefusesToStartOneDeciding(t *testing.T) {
	open := onOwn(t)
	override, rowless := storetest.UniqueID("ws"), storetest.UniqueID("ws")
	for _, args := range [][]string{{"decide", "wildcard", "on"}, {"decide", "off", override}} {
		if code, _, err := doOn(t, open, args...); code != 0 || err != nil {
			t.Fatalf("%q: exit %d, %v", args, code, err)
		}
	}
	code, got, err := doOn(t, open, "decide", "delete", override)
	if code != 2 || err == nil || !strings.Contains(err.Error(), "-follow-wildcard") || got["refused"] != true ||
		got["deleted"] != false {
		t.Fatalf("an off row under the wildcard: exit %d, %v, %v", code, err, got)
	}
	if code, got, _ := doOn(t, open, "decide", "status", override); code != 0 || got["found"] != true || got["via"] != "own" {
		t.Fatalf("the refused row: exit %d, %v", code, got)
	}
	code, got, err = doOn(t, open, "decide", "delete", override, "-follow-wildcard")
	if code != 0 || err != nil || got["deleted"] != true || got["follows_wildcard"] != true || got["refused"] != false {
		t.Fatalf("followed: exit %d, %v, %v", code, err, got)
	}
	if code, got, _ := doOn(t, open, "decide", "status", override); code != 3 || got["via"] != "wildcard" {
		t.Fatalf("the workspace after it followed: exit %d, %v", code, got)
	}
	// An own on row is removed always; the workspace keeps deciding through
	// the wildcard, which the answer says.
	if code, _, err := doOn(t, open, "decide", "on", rowless); code != 0 || err != nil {
		t.Fatalf("decide on: exit %d, %v", code, err)
	}
	code, got, err = doOn(t, open, "decide", "delete", rowless)
	if code != 0 || err != nil || got["deleted"] != true || got["follows_wildcard"] != true || got["refused"] != false {
		t.Fatalf("an on row under the wildcard: exit %d, %v, %v", code, err, got)
	}
	if code, got, _ := doOn(t, open, "decide", "status", rowless); code != 3 || got["via"] != "wildcard" {
		t.Fatalf("the workspace after its on row went: exit %d, %v", code, got)
	}
	code, got, err = doOn(t, open, "decide", "delete", "*")
	if code != 0 || err != nil || got["deleted"] != true || got["wildcard"] != true || got["follows_wildcard"] != false {
		t.Fatalf("decide delete '*': exit %d, %v, %v", code, err, got)
	}
	for _, ws := range []string{override, rowless} {
		if code, got, _ := doOn(t, open, "decide", "status", ws); code != 0 || got["decide"] != false || got["via"] != "none" {
			t.Errorf("%s after the wildcard's delete: exit %d, %v", ws, code, got)
		}
	}
	if code, got, _ := doOn(t, open, "decide", "delete", "*"); code != 3 || got["deleted"] != false {
		t.Fatalf("deleting the wildcard again: exit %d, %v", code, got)
	}
}

// TestDecideRestoreUndoesExactlyTheKill (section 6.2): decide-off-all turns
// the wildcard off with every row and prints the commit timestamp they keep;
// decide-restore -at it turns back on exactly those rows, so an off
// override from before the kill stays off, and each workspace decides as it
// did; restoring again, or at another instant, turns on nothing, exit 3.
func TestDecideRestoreUndoesExactlyTheKill(t *testing.T) {
	open := onOwn(t)
	own, rowless, override := storetest.UniqueID("ws"), storetest.UniqueID("ws"), storetest.UniqueID("ws")
	for _, args := range [][]string{{"decide", "wildcard", "on"}, {"decide", "on", own}, {"decide", "off", override}} {
		if code, _, err := doOn(t, open, args...); code != 0 || err != nil {
			t.Fatalf("%q: exit %d, %v", args, code, err)
		}
	}
	code, kill, err := doOn(t, open, "decide-off-all")
	if code != 0 || err != nil || kill["rows_turned_off"] != float64(2) {
		t.Fatalf("decide-off-all: exit %d, %v, %v", code, err, kill)
	}
	for _, args := range [][]string{{"decide", "status", own}, {"decide", "status", rowless}, {"decide", "wildcard", "status"}} {
		if code, got, _ := doOn(t, open, args...); code != 0 || got["decide"] != false {
			t.Errorf("%q after the kill: exit %d, %v", args, code, got)
		}
	}
	at := kill["at"].(string)
	code, got, err := doOn(t, open, "decide-restore", "-at", at)
	if code != 0 || err != nil || got["rows_turned_on"] != float64(2) || got["restored"] != at || got["at"] == nil {
		t.Fatalf("decide-restore: exit %d, %v, %v", code, err, got)
	}
	for _, v := range []struct {
		ws   string
		code int
		via  string
	}{{own, 3, "own"}, {rowless, 3, "wildcard"}, {override, 0, "own"}} {
		if code, got, _ := doOn(t, open, "decide", "status", v.ws); code != v.code || got["via"] != v.via {
			t.Errorf("%s after the restore: exit %d, %v; want %d via %s", v.ws, code, got, v.code, v.via)
		}
	}
	if code, got, err := doOn(t, open, "decide-restore", "-at", at); code != 3 || err != nil || got["rows_turned_on"] != float64(0) {
		t.Fatalf("restoring again: exit %d, %v, %v", code, err, got)
	}
	if code, got, _ := doOn(t, open, "-at", "2026-11-06T00:00:00Z", "decide-restore"); code != 3 ||
		got["rows_turned_on"] != float64(0) {
		t.Fatalf("another instant: exit %d, %v", code, got)
	}
}

// TestStatusShowsKeptLeaseAndOpenRow: a disabled workspace whose closed lease
// is kept from retiring by an open authorization row is not done (exit 3),
// with status naming the kept lease and the open row's authorization id; once
// the row settles and the lease retires, status exits 0.
func TestStatusShowsKeptLeaseAndOpenRow(t *testing.T) {
	open := onShared(t)
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member("node-a", 1),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(100), "trust_tier": int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}
	s, _, err := open(ctx, "d", service.Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: store.NewLeaseID()}
	req := store.GrantRequest{Workspace: ws, LeaseID: ref.LeaseID, Region: "us-central1",
		Owner: store.Owner{Node: "node-a", Epoch: 1}, Amount: 10}
	if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
		t.Fatalf("grant: %+v %v", got, err)
	}
	if _, _, err := s.SetWorkspace(ctx, ws, false, store.Reason{Kind: store.HoldOperator}); err != nil {
		t.Fatal(err)
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, req.Owner, ref); err != nil || !ok {
		t.Fatalf("mark draining: %v %v", ok, err)
	}
	zero := int64(0)
	packAuth, err := store.NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	committed, _, err := s.Commit(ctx, []store.CommitRequest{{Ref: ref, Boundary: &store.Boundary{S: 0, T: time.Now()},
		HoldsListedSeq: &zero, Winners: []store.Winner{{AuthorizationID: packAuth, Kind: "refund", RecordID: "o1"}}}})
	if err != nil || len(committed) != 1 || committed[0].Refused != "" {
		t.Fatalf("commit: %+v %v", committed, err)
	}
	authID, err := store.NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", map[string]any{
		"authorization_id": authID, "workspace_id": ws, "key_hash": "kh", "model_id": "m", "provider": "p",
		"usage_type": "Credits", "estimated_microdollars": int64(1), "created_at": time.Now().UTC(),
		"lease_id": ref.LeaseID,
	})}); err != nil {
		t.Fatal(err)
	}
	_, read, err := s.ReadDrainSince(ctx, ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	lease, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	if c, err := s.CloseLease(ctx, ref, committed[0].NewVersion, read, lease.Expiry); err != nil || c.Refused != "" {
		t.Fatalf("close: %+v %v", c, err)
	}
	if ok, err := s.MarkPackDone(ctx, ref, committed[0].NewVersion); err != nil || !ok {
		t.Fatalf("mark pack done: %v %v", ok, err)
	}
	code, got, err := doOn(t, open, "status", ws)
	if err != nil {
		t.Fatalf("status while kept: %v", err)
	}
	statusMap := got["status"].(map[string]any)
	whyJSON, _ := json.Marshal(got["why_not"])
	kept, _ := got["kept_leases"].([]any)
	if code != notDone || got["done"] != false || statusMap["Closed"] != float64(1) ||
		statusMap["ClosedUnretired"] != float64(1) ||
		!strings.Contains(string(whyJSON), "1 closed leases are not retired") ||
		!strings.Contains(string(whyJSON), ref.LeaseID) ||
		!strings.Contains(string(whyJSON), authID) ||
		len(kept) != 1 {
		t.Fatalf("status while kept: exit %d, %v", code, got)
	}
	firstKept := kept[0].(map[string]any)
	if firstKept["lease_id"] != ref.LeaseID || firstKept["open_authorization_id"] != authID {
		t.Fatalf("kept_leases[0] = %v, want lease %s and open row %s", firstKept, ref.LeaseID, authID)
	}

	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
		[]string{"authorization_id", "settled"}, []any{authID, true})}); err != nil {
		t.Fatal(err)
	}
	if res, err := s.RetireLease(ctx, ref); err != nil || res.Outcome != store.RetireRetired {
		t.Fatalf("retire lease: %+v %v", res, err)
	}
	code, got, err = doOn(t, open, "status", ws)
	if err != nil {
		t.Fatalf("status after sweep: %v", err)
	}
	statusMap = got["status"].(map[string]any)
	if code != 0 || got["done"] != true || statusMap["Closed"] != float64(1) ||
		statusMap["ClosedUnretired"] != float64(0) || got["kept_leases"] != nil {
		t.Fatalf("status after sweep: exit %d, %v", code, got)
	}
}
