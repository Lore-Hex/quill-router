package auditor

import (
	"bytes"
	"context"
	"runtime"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

func TestPackWorkCarriesOriginFromBothSources(t *testing.T) {
	began := time.Date(2026, 10, 8, 12, 0, 1, 125_000_000, time.UTC)
	acked := time.Date(2026, 10, 8, 12, 0, 1, 375_000_000, time.UTC)
	digest := bytes.Repeat([]byte{0xab}, record.DigestSize)
	const digestB64 = "q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s="

	// Owner's records: settle with and without origin/interval, refund, reap, release.
	lo := load(t, "open")
	h := hb(1, "a-reap", 1, 20)
	if out, err := lo.Apply(h, start); err != nil || out != Applied {
		t.Fatalf("hb: %v %v", out, err)
	}
	sWith := owner(2, record.Settle)
	sWith.Auth, sWith.Estimate, sWith.Charge, sWith.Digest = "a-settle", 100, 40, digest
	sWith.Origin, sWith.PublishBegan, sWith.PublishAcked = "async_v1", began, acked
	if out, err := lo.Apply(sWith, start); err != nil || out != Applied {
		t.Fatalf("settle with origin: %v %v", out, err)
	}
	sPlain := owner(3, record.Settle)
	sPlain.Auth, sPlain.Estimate, sPlain.Charge, sPlain.Digest = "a-plain", 100, 30, digest
	if out, err := lo.Apply(sPlain, start); err != nil || out != Applied {
		t.Fatalf("plain settle: %v %v", out, err)
	}
	if out, err := lo.Apply(refund(4, "a-refund"), start); err != nil || out != Applied {
		t.Fatalf("refund: %v %v", out, err)
	}
	rp := owner(5, record.Reap)
	rp.Auth, rp.Estimate, rp.Charge, rp.Digest, rp.SnapshotSeq = "a-reap", 100, 20, digest, 1
	if out, err := lo.Apply(rp, start); err != nil || out != Applied {
		t.Fatalf("reap: %v %v", out, err)
	}
	rel := owner(6, record.Release)
	rel.Auth, rel.Estimate, rel.Boot = "a-release", 100, boot
	if out, err := lo.Apply(rel, start); err != nil || out != Applied {
		t.Fatalf("release: %v %v", out, err)
	}

	gotOwner := map[string]string{}
	for _, w := range lo.Request().Winners {
		gotOwner[w.AuthorizationID] = string(w.Work)
	}
	wantOwner := map[string]string{
		"a-settle": `{"v":1,"est":100,"digest":"` + digestB64 + `",` +
			`"origin":"async_v1","began":"2026-10-08T12:00:01.125Z","acked":"2026-10-08T12:00:01.375Z"}`,
		"a-plain":   `{"v":1,"est":100,"digest":"` + digestB64 + `"}`,
		"a-refund":  `{"v":1,"est":100,"boot":"Ym9vdC0x"}`,
		"a-reap":    `{"v":1,"est":100,"digest":"` + digestB64 + `","snap":1}`,
		"a-release": `{"v":1,"est":100,"boot":"Ym9vdC0x"}`,
	}
	for auth, want := range wantOwner {
		if gotOwner[auth] != want {
			t.Errorf("owner winner %s:\ngot  %s\nwant %s", auth, gotOwner[auth], want)
		}
	}

	// Drain rows: settle with and without origin/interval, refund and reap (even if raw row carried them).
	ld := load(t, "draining")
	if out, err := ld.Apply(tick(1, fence.Add(2*time.Second)), fence.Add(2*time.Second)); err != nil || out != Applied {
		t.Fatalf("fence tick: %v %v", out, err)
	}
	if err := ld.Committed(store.CommitResult{NewVersion: 4, State: "draining"}); err != nil {
		t.Fatal(err)
	}
	plus2 := time.FixedZone("UTC+2", 2*3600)
	// Seed a hold for the drain reap row.
	ld.holds["d-reap"] = &hold{row: store.HoldRow{AuthorizationID: "d-reap", Estimate: 100, Listed: true}}
	for _, row := range []store.DrainRow{
		{
			AuthorizationID: "d-settle", RecordID: "r1", Kind: "settle", Charge: 50, Estimate: 100,
			Digest: digest, Money: []byte(`{"m":1}`), Cause: "unreachable",
			Origin:       spanner.NullString{StringVal: "drain", Valid: true},
			PublishBegan: spanner.NullTime{Time: began.In(plus2), Valid: true},
			PublishAcked: spanner.NullTime{Time: acked.In(plus2), Valid: true},
		},
		{
			AuthorizationID: "d-bad", RecordID: "r0", Kind: "settle", Charge: 20, Estimate: 100,
			Digest: digest, Money: []byte(`{"m":0}`), Cause: "unreachable",
			Origin:       spanner.NullString{StringVal: "drain", Valid: true},
			PublishBegan: spanner.NullTime{Time: began, Valid: true},
		},
		{
			AuthorizationID: "d-plain", RecordID: "r2", Kind: "settle", Charge: 10, Estimate: 100,
			Digest: digest, Money: []byte(`{"m":2}`), Cause: "unreachable",
		},
		{
			AuthorizationID: "d-refund", RecordID: "r3", Kind: "refund", Estimate: 100,
			Money: []byte(`{"m":3}`), Cause: "unreachable",
			Origin:       spanner.NullString{StringVal: "sync", Valid: true},
			PublishBegan: spanner.NullTime{Time: began, Valid: true},
			PublishAcked: spanner.NullTime{Time: acked, Valid: true},
		},
		{
			AuthorizationID: "d-reap", RecordID: "reap-d-reap", Kind: "reap", Estimate: 100,
			Digest: digest, Money: []byte(`{"charge":0,"est":100}`), Cause: "reap",
			SnapshotOwnerSeq: spanner.NullInt64{Int64: 0, Valid: true},
			Origin:           spanner.NullString{StringVal: "sync", Valid: true},
			PublishBegan:     spanner.NullTime{Time: began, Valid: true},
			PublishAcked:     spanner.NullTime{Time: acked, Valid: true},
		},
	} {
		if err := ld.ApplyRow(row); err != nil {
			t.Fatalf("ApplyRow %s: %v", row.AuthorizationID, err)
		}
	}
	gotDrain := map[string]string{}
	for _, w := range ld.Request().Winners {
		gotDrain[w.AuthorizationID] = string(w.Work)
	}
	wantDrain := map[string]string{
		"d-settle": `{"v":1,"est":100,"digest":"` + digestB64 + `","money":"eyJtIjoxfQ==","cause":"unreachable",` +
			`"origin":"drain","began":"2026-10-08T12:00:01.125Z","acked":"2026-10-08T12:00:01.375Z"}`,
		"d-bad":    `{"v":1,"est":100,"digest":"` + digestB64 + `","money":"eyJtIjowfQ==","cause":"unreachable"}`,
		"d-plain":  `{"v":1,"est":100,"digest":"` + digestB64 + `","money":"eyJtIjoyfQ==","cause":"unreachable"}`,
		"d-refund": `{"v":1,"est":100,"money":"eyJtIjozfQ==","cause":"unreachable"}`,
		"d-reap":   `{"v":1,"est":100,"digest":"` + digestB64 + `","money":"eyJjaGFyZ2UiOjAsImVzdCI6MTAwfQ==","cause":"reap"}`,
	}
	for auth, want := range wantDrain {
		if gotDrain[auth] != want {
			t.Errorf("drain winner %s:\ngot  %s\nwant %s", auth, gotDrain[auth], want)
		}
	}
}

type recordOriginStore struct {
	mu      sync.Mutex
	batches [][]store.StagedRecord
}

func (*recordOriginStore) FindLease(_ context.Context, leaseID string) (store.LeaseRef, error) {
	return store.LeaseRef{Workspace: "ws", LeaseID: leaseID}, nil
}

func (r *recordOriginStore) StageRecords(_ context.Context, rs []store.StagedRecord) ([]error, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.batches = append(r.batches, slices.Clone(rs))
	return make([]error, len(rs)), nil
}

func TestStagerDropsInvalidOriginAndStages(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		st := &recordOriginStore{}
		var alerts []string
		s, err := NewStager(st, func(auth, what string) { alerts = append(alerts, auth+"|"+what) })
		if err != nil {
			t.Fatal(err)
		}
		a, err := store.NewAuthorizationID(store.NewLeaseID())
		if err != nil {
			t.Fatal(err)
		}
		bad := &fakeStaged{auth: a, kind: settlelog.FullRecord, origin: "BAD-ORIGIN", data: []byte("body")}
		s.Handle(context.Background(), bad)
		if bad.acked != 1 || bad.nacked != 0 {
			t.Fatalf("bad origin: acked=%d nacked=%d", bad.acked, bad.nacked)
		}
		if len(alerts) != 1 || !strings.HasPrefix(alerts[0], a+"|") || !strings.Contains(alerts[0], "origin") {
			t.Fatalf("alerts = %q, want one origin alert for %s", alerts, a)
		}
		if len(st.batches) != 1 || len(st.batches[0]) != 1 || st.batches[0][0].Origin != "" {
			t.Fatalf("staged = %+v, want one record with empty Origin", st.batches)
		}

		// Valid origin is forwarded without alerting.
		good := &fakeStaged{auth: a, kind: settlelog.FullRecord, origin: "async_v1", data: []byte("body")}
		s.Handle(context.Background(), good)
		if len(alerts) != 1 || len(st.batches) != 2 || st.batches[1][0].Origin != "async_v1" {
			t.Fatalf("valid origin: alerts=%q batches=%+v", alerts, st.batches)
		}
	})
}

func TestStagerOriginsOnEmulator(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var mu sync.Mutex
	var alerts []string
	stager, err := NewStager(f.store, func(auth, what string) {
		mu.Lock()
		defer mu.Unlock()
		alerts = append(alerts, auth+"|"+what)
	})
	if err != nil {
		t.Fatal(err)
	}
	stager.store = f.store // without StoreDeadline: the emulator's time is real
	readOrigins := func(auth string, body []byte) []string {
		t.Helper()
		row, err := shared.Single().ReadRow(ctx, "tr_lease_staged",
			spanner.Key{auth, sum(string(body))}, []string{"origins"})
		if err != nil {
			t.Fatalf("read origins: %v", err)
		}
		var vals []spanner.NullString
		if err := row.Column(0, &vals); err != nil {
			t.Fatal(err)
		}
		if vals == nil {
			return nil
		}
		out := make([]string, len(vals))
		for i, v := range vals {
			out[i] = v.StringVal
		}
		return out
	}
	mint := func() string {
		a, err := store.NewAuthorizationID(f.ref.LeaseID)
		if err != nil {
			t.Fatal(err)
		}
		return a
	}

	// Sequential: first message, second with another origin, same twice, none after one, invalid after two.
	a1 := mint()
	body1 := []byte("full-1")
	for _, step := range []struct {
		id, origin string
		want       []string
	}{
		{"m1", "async_v1", []string{"async_v1"}},
		{"m2", "sync", []string{"async_v1", "sync"}},
		{"m3", "async_v1", []string{"async_v1", "sync"}},
		{"m4", "", []string{"async_v1", "sync"}},
		{"m5", "NOT_VALID", []string{"async_v1", "sync"}},
	} {
		m := &fakeStaged{auth: a1, kind: settlelog.FullRecord, origin: step.origin, id: step.id, data: body1}
		stager.Handle(ctx, m)
		if m.acked != 1 {
			t.Fatalf("%s: acked=%d", step.id, m.acked)
		}
		if got := readOrigins(a1, body1); !slices.Equal(got, step.want) {
			t.Fatalf("%s: got %v, want %v", step.id, got, step.want)
		}
	}
	mu.Lock()
	if len(alerts) != 1 || !strings.HasPrefix(alerts[0], a1+"|") {
		t.Fatalf("alerts = %q, want 1 alert for %s", alerts, a1)
	}
	mu.Unlock()

	// One with origin after one with none.
	a2 := mint()
	body2 := []byte("full-2")
	stager.Handle(ctx, &fakeStaged{auth: a2, kind: settlelog.FullRecord, origin: "", id: "m1", data: body2})
	if got := readOrigins(a2, body2); got != nil {
		t.Fatalf("before origin: %v, want nil", got)
	}
	stager.Handle(ctx, &fakeStaged{auth: a2, kind: settlelog.FullRecord, origin: "edge", id: "m2", data: body2})
	if got := readOrigins(a2, body2); !slices.Equal(got, []string{"edge"}) {
		t.Fatalf("after origin: %v, want [edge]", got)
	}

	// Two in one batch via the stager's drain queue: hold a blocker in StageRecords
	// until both messages wait in stager.waiting, then release.
	aBlock, aBatch := mint(), mint()
	f.store.staging = make(chan struct{}, 4)
	f.store.staged = make(chan struct{})
	var wg sync.WaitGroup
	release := sync.OnceFunc(func() { close(f.store.staged) })
	defer release()
	wg.Go(func() {
		stager.Handle(ctx, &fakeStaged{auth: aBlock, kind: settlelog.FullRecord, id: "mb", data: []byte("block")})
	})
	within(t, "the first stage", func() { <-f.store.staging })
	bodyB := []byte("full-batch")
	mFirst := &fakeStaged{auth: aBatch, kind: settlelog.FullRecord, origin: "older", id: "mb1", data: bodyB}
	mSecond := &fakeStaged{auth: aBatch, kind: settlelog.FullRecord, origin: "drain", id: "mb2", data: bodyB}
	// Enqueue mFirst until it is waiting before starting mSecond so arrival order is deterministic.
	waitQueued := func(want int) {
		t.Helper()
		within(t, "a message that waits for the stage under way", func() {
			for queued := 0; queued < want; runtime.Gosched() {
				select {
				case <-f.store.staged: // the test is over
					return
				default:
				}
				stager.mu.Lock()
				queued = len(stager.waiting)
				stager.mu.Unlock()
			}
		})
	}
	wg.Go(func() { stager.Handle(ctx, mFirst) })
	waitQueued(1)
	wg.Go(func() { stager.Handle(ctx, mSecond) })
	waitQueued(2)
	release()
	within(t, "the two messages", wg.Wait)
	if mFirst.acked != 1 || mSecond.acked != 1 {
		t.Fatalf("batch acks: %d %d", mFirst.acked, mSecond.acked)
	}
	if got := readOrigins(aBatch, bodyB); !slices.Equal(got, []string{"older", "drain"}) {
		t.Fatalf("batch origins = %v, want [older drain]", got)
	}
}
