package owner

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math"
	"math/rand/v2"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// releaseFixture is an owner with a store and the record topic, a grace of
// a minute and a first-heartbeat allowance of ten seconds.
func releaseFixture(t *testing.T) (*fixture, *fakeSpanner) {
	t.Helper()
	sp := newFakeSpanner()
	sp.expiry = start.Add(10 * time.Minute)
	f := newFixture(t, 1000, nil, func(c *Config) {
		c.Spanner, c.Node, c.RenewEvery, c.Window, c.KeyStatus = sp, "owner-1", time.Hour, 30*time.Second, 7
		c.Grace, c.Records, c.FirstHeartbeat = time.Minute, &fakeRecords{}, 10*time.Second
	})
	renew(t, f)
	return f, sp
}

func reapPass(t *testing.T, f *fixture) {
	t.Helper()
	if err := f.owner.Reap(context.Background()); err != nil {
		t.Fatal(err)
	}
}

// TestAStreamWithNoHeartbeatIsReleased: a stream's hold whose boot declares
// the heartbeat at stream open, and for which none was issued by its
// admission plus the allowance plus the grace, is released uncharged, its
// record naming its boot binding; not a microsecond sooner, and, before its
// end of life, no hold that heartbeated, does not stream, or whose boot
// declares nothing (§4.5, TerminalOrder's OwnerRelease).
func TestAStreamWithNoHeartbeatIsReleased(t *testing.T) {
	f, _ := releaseFixture(t)
	ctx := context.Background()
	admit := func(e int64, stream, open bool) string {
		t.Helper()
		a, err := f.lease.Admit(Admission{Estimate: e, Stream: stream, Boot: boot, OpenHeartbeat: open})
		if err != nil {
			t.Fatal(err)
		}
		return a.Auth
	}
	silent := admit(40, true, true)
	beat := admit(30, true, true)
	plain := admit(20, false, true)
	undeclared := admit(10, true, false)
	if _, err := f.lease.Heartbeat(ctx, beat, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1,
		Basis: []byte("terms")}); err != nil {
		t.Fatal(err)
	}
	f.clock.advance(70*time.Second - time.Microsecond)
	reapPass(t, f)
	if ts := terminals(t, f); len(ts) != 0 {
		t.Fatalf("a release before its allowance and grace passed: %+v", ts)
	}
	before := f.lease.Books()
	f.clock.advance(time.Microsecond)
	reapPass(t, f)
	ts := terminals(t, f)
	if len(ts) != 1 || ts[0].Kind != record.Release || ts[0].Auth != silent || ts[0].Charge != 0 ||
		!bytes.Equal(ts[0].Boot, boot) {
		t.Fatalf("the releases: %+v; of %s, and not %s, %s or %s", ts, silent, beat, plain, undeclared)
	}
	if b := f.lease.Books(); b.Held != before.Held-40 || b.Consumed != before.Consumed || b.Open != before.Open-1 {
		t.Fatalf("the books after the release: %+v, before %+v", b, before)
	}

	// A first heartbeat issued, its acknowledgement not come by the
	// allowance and the grace: the stream is not released.
	bubble.Test(t, func(t *testing.T) {
		h, _ := releaseFixture(t)
		issued := func() string {
			a, err := h.lease.Admit(Admission{Estimate: 40, Stream: true, Boot: boot, OpenHeartbeat: true})
			if err != nil {
				t.Fatal(err)
			}
			return a.Auth
		}()
		h.log.hold()
		answered := make(chan error, 1)
		go func() {
			_, err := h.lease.Heartbeat(ctx, issued, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1,
				Basis: []byte("terms")})
			answered <- err
		}()
		synctest.Wait()
		found := false
		for _, r := range h.log.records(t, "lease-1") {
			if r.Kind == record.Heartbeat && r.Auth == issued {
				found = true
				break
			}
		}
		if !found {
			t.Fatal("the heartbeat's record did not happen")
		}
		select {
		case err := <-answered:
			t.Fatalf("the heartbeat answered with its acknowledgement held: %v", err)
		default:
		}
		h.clock.advance(70 * time.Second)
		reapPass(t, h)
		if ts := terminals(t, h); len(ts) != 0 {
			t.Fatalf("a release of a stream whose heartbeat was issued: %+v", ts)
		}
		h.log.letGo()
		synctest.Wait()
		select {
		case <-answered:
		default:
			t.Fatal("the heartbeat did not return after acknowledgement")
		}
	})

	// An allowance whose sum with the grace is past the longest duration
	// releases nothing, rather than wrapping round to release at once.
	o, _ := releaseFixture(t)
	o.owner.cfg.FirstHeartbeat = math.MaxInt64 - time.Second
	if _, err := o.lease.Admit(Admission{Estimate: 40, Stream: true, Boot: boot, OpenHeartbeat: true}); err != nil {
		t.Fatal(err)
	}
	o.clock.advance(70 * time.Second)
	reapPass(t, o)
	if ts := terminals(t, o); len(ts) != 0 {
		t.Fatalf("a release with an allowance past the longest duration: %+v", ts)
	}

	g, _ := releaseFixture(t)
	g.owner.cfg.FirstHeartbeat = 0
	if _, err := g.lease.Admit(Admission{Estimate: 40, Stream: true, Boot: boot, OpenHeartbeat: true}); err != nil {
		t.Fatal(err)
	}
	g.clock.advance(70 * time.Second) // the grace and more, within the lease's cutoff
	reapPass(t, g)
	if ts := terminals(t, g); len(ts) != 0 {
		t.Fatalf("a release with no allowance: %+v", ts)
	}
}

// TestADecidedDeclaredStreamIsNotReleasedAtItsAllowance checks that a declared
// stream whose hold already has a terminal is not released once its
// first-heartbeat allowance and grace elapse.
func TestADecidedDeclaredStreamIsNotReleasedAtItsAllowance(t *testing.T) {
	f, _ := releaseFixture(t)
	ctx := context.Background()
	decided, err := f.lease.Admit(Admission{Estimate: 40, Stream: true, Boot: boot, OpenHeartbeat: true})
	if err != nil {
		t.Fatal(err)
	}
	// Keep a second hold open so held room stays non-negative if decide runs again.
	f.admit(t, 40, false)
	if _, err := f.lease.Refund(ctx, decided.Auth); err != nil {
		t.Fatal(err)
	}
	before := f.lease.Books()
	f.clock.advance(70 * time.Second)
	reapPass(t, f)
	if ts := terminals(t, f); len(ts) != 1 || ts[0].Kind != record.Refund || ts[0].Auth != decided.Auth {
		t.Fatalf("terminals after allowance passed for decided stream: %+v", ts)
	}
	if b := f.lease.Books(); b != before {
		t.Fatalf("books changed after allowance passed for decided stream: %+v, before %+v", b, before)
	}
}

// TestAHoldWithNoTerminalIsReleasedAtItsEndOfLife: a hold with no heartbeat
// record issued, of a request that does not stream or of a stream whose boot
// declares nothing, is released uncharged once its end of life plus the
// grace has passed, its record naming its boot binding, and its room
// returns to the lease; not a microsecond sooner; a hold that heartbeated is
// left to the reap at its snapshot, and one with a terminal is untouched;
// a settle arriving after the release is answered as the release, charging
// nothing, and a heartbeat as decided, with no second record; a hold whose
// settle awaits adoption from the drain log is adopted, not released; and
// the release needs no first-heartbeat allowance (§4.5).
func TestAHoldWithNoTerminalIsReleasedAtItsEndOfLife(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := releaseFixture(t)
		ctx := context.Background()
		plain := f.admit(t, 40, false)
		undeclared := f.admit(t, 30, true)
		settled := f.admit(t, 20, false)
		beat := f.admit(t, 10, true)
		if _, err := f.lease.Settle(ctx, settled, 5, sum("d")); err != nil {
			t.Fatal(err)
		}
		if _, err := f.lease.Heartbeat(ctx, beat, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1,
			Basis: []byte("terms")}); err != nil {
			t.Fatal(err)
		}
		// The record topic refuses the heartbeated hold's reap, so it stays
		// open, with its snapshot, through every pass.
		rec := f.owner.cfg.Records.(*fakeRecords)
		rec.mu.Lock()
		rec.failing = 1 << 20
		rec.mu.Unlock()
		// A hold's life is an hour; each renewal keeps the lease within its
		// cutoff as the clock moves.
		pass := func() {
			t.Helper()
			sp.mu.Lock()
			sp.expiry = f.clock.Now().Add(10 * time.Minute)
			sp.mu.Unlock()
			renewAndReap(t, f)
		}
		f.clock.advance(time.Hour + time.Minute - time.Microsecond)
		pass()
		if ts := terminals(t, f); len(ts) != 1 || ts[0].Kind != record.Settle {
			t.Fatalf("the terminals before the end of life and the grace passed: %+v", ts)
		}
		synctest.Wait()
		if f.lease.Books().Pending != 0 {
			t.Fatal("the settle's acknowledgement did not happen")
		}
		before := f.lease.Books()
		f.clock.advance(time.Microsecond)
		pass()
		ts := terminals(t, f)
		if len(ts) != 3 {
			t.Fatalf("the terminals once the end of life and the grace passed: %+v", ts)
		}
		for i, want := range []struct {
			auth     string
			estimate int64
		}{{plain, 40}, {undeclared, 30}} {
			if r := ts[i+1]; r.Kind != record.Release || r.Auth != want.auth || r.Estimate != want.estimate || r.Charge != 0 ||
				!bytes.Equal(r.Boot, boot) {
				t.Fatalf("release %d: %+v; of %s, and not %s or %s", i, r, want.auth, settled, beat)
			}
		}
		synctest.Wait()
		if f.lease.Books().Pending != 0 {
			t.Fatal("the releases' acknowledgements did not happen")
		}
		if b := f.lease.Books(); b.Held != before.Held-70 || b.Consumed != before.Consumed || b.Open != before.Open-2 ||
			b.Free() != before.Free()+70 {
			t.Fatalf("the books after the releases: %+v, before %+v", b, before)
		}
		if out, err := f.lease.Settle(ctx, plain, 25, sum("d")); err != nil || !reflect.DeepEqual(out, Outcome{Kind: record.Release}) {
			t.Fatalf("a settle after the release: %+v %v", out, err)
		}
		if _, err := f.lease.Heartbeat(ctx, undeclared, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1,
			Basis: []byte("terms")}); !errors.Is(err, ErrDecided) {
			t.Fatalf("a heartbeat after the release: %v", err)
		}
		if again := terminals(t, f); len(again) != len(ts) {
			t.Fatalf("records after the terminals that followed the releases: %+v", again)
		}

		// A hold whose terminal a front door appended to the drain log while the
		// owner was out of reach, and whose adoption the read of a renewal
		// within the cutoff failed, so the lease decides on, is not released at
		// its end of life: the release reads the hold's rows first, the backstop
		// before a reap, and adopts the settle instead.
		d, dsp := releaseFixture(t)
		drained := d.admit(t, 40, false)
		dsp.mu.Lock()
		dsp.expiry = start.Add(2 * time.Hour) // the lease outlives the hold's life
		dsp.mu.Unlock()
		renew(t, d)
		dsp.appendRow("lease-1", store.DrainRow{AuthorizationID: drained, RecordID: "d1", Kind: "settle", Charge: 30,
			Estimate: 40, Digest: sum("d1")}, start.Add(time.Second))
		d.clock.advance(time.Hour + time.Minute)
		dsp.mu.Lock()
		dsp.failReads = 1 // the renewal's adoption read, within the cutoff
		dsp.mu.Unlock()
		renewAndReap(t, d)
		if ts := terminals(t, d); len(ts) != 1 || ts[0].Kind != record.Settle || ts[0].Auth != drained || ts[0].Drain != "d1" ||
			ts[0].Charge != 30 {
			t.Fatalf("the terminals of a hold with a settle awaiting adoption: %+v", ts)
		}
		if b := d.lease.Books(); b.Consumed != 30 || b.Held != 0 || b.Open != 0 {
			t.Fatalf("the books after the adoption: %+v", b)
		}

		// With no first-heartbeat allowance, a declared stream's hold is still
		// released at its end of life.
		g, gsp := releaseFixture(t)
		g.owner.cfg.FirstHeartbeat = 0
		declared, err := g.lease.Admit(Admission{Estimate: 40, Stream: true, Boot: boot, OpenHeartbeat: true})
		if err != nil {
			t.Fatal(err)
		}
		g.clock.advance(time.Hour + time.Minute)
		gsp.mu.Lock()
		gsp.expiry = g.clock.Now().Add(10 * time.Minute)
		gsp.mu.Unlock()
		renewAndReap(t, g)
		if ts := terminals(t, g); len(ts) != 1 || ts[0].Kind != record.Release || ts[0].Auth != declared.Auth {
			t.Fatalf("the release with no allowance, at the end of life: %+v", ts)
		}
	})
}

// handoffRecords are the lease's hand-off records and its manifest.
func handoffRecords(t *testing.T, f *fixture) (chunks []record.Record, manifest *record.Record) {
	t.Helper()
	for _, r := range f.log.records(t, "lease-1") {
		switch r.Kind {
		case record.Handoff:
			chunks = append(chunks, r)
		case record.Manifest:
			manifest = &r
		}
	}
	return chunks, manifest
}

// TestAForcedExitHandsOffItsOpenHolds: a forced exit stops admitting, lists
// its open holds in a hand-off, a heartbeated stream's with its last
// snapshot, the record that carried it and its basis, another's with its
// end of life, then the manifest naming the chunk and their holds' digest;
// then it marks the lease draining and lets it go (§4.2).
func TestAForcedExitHandsOffItsOpenHolds(t *testing.T) {
	f, sp := releaseFixture(t)
	ctx := context.Background()
	a := f.admit(t, 40, true)
	first, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 2, Running: 3,
		Basis: []byte("terms")})
	if err != nil {
		t.Fatal(err)
	}
	granted, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 5, Running: 7,
		Echoed: first})
	if err != nil {
		t.Fatal(err)
	}
	var hbSeq int64
	for _, r := range f.log.records(t, "lease-1") {
		if r.Kind == record.Heartbeat {
			hbSeq = r.Seq
		}
	}
	b := f.admit(t, 20, false)
	if err := f.owner.Handoff(ctx); err != nil {
		t.Fatal(err)
	}
	chunks, manifest := handoffRecords(t, f)
	if len(chunks) != 1 || manifest == nil {
		t.Fatalf("the hand-off: %d chunks, manifest %+v", len(chunks), manifest)
	}
	want := []record.HeldHold{
		{Auth: a, Estimate: 40, Deadline: granted.UTC(), Boot: boot,
			Snapshot: &record.Snapshot{GatewaySeq: 2, Hash: sum("h2"), Usage: []byte(`{"tokens":5}`), Running: 7,
				Deadline: granted.UTC()}, SnapshotSeq: hbSeq, Basis: []byte("terms")},
		{Auth: b, Estimate: 20, Deadline: start.Add(time.Hour), Boot: boot},
	}
	slices.SortFunc(want, func(x, y record.HeldHold) int { return strings.Compare(x.Auth, y.Auth) })
	got := chunks[0].Holds
	if len(got) != 2 {
		t.Fatalf("the chunk's holds: %+v", got)
	}
	for i := range want {
		g, w := got[i], want[i]
		if g.Auth != w.Auth || g.Estimate != w.Estimate || !g.Deadline.Equal(w.Deadline) || !bytes.Equal(g.Boot, w.Boot) ||
			g.SnapshotSeq != w.SnapshotSeq || !bytes.Equal(g.Basis, w.Basis) || (g.Snapshot == nil) != (w.Snapshot == nil) ||
			(g.Snapshot != nil && (g.Snapshot.GatewaySeq != w.Snapshot.GatewaySeq || !bytes.Equal(g.Snapshot.Hash, w.Snapshot.Hash) ||
				string(g.Snapshot.Usage) != string(w.Snapshot.Usage) || g.Snapshot.Running != w.Snapshot.Running ||
				!g.Snapshot.Deadline.Equal(w.Snapshot.Deadline))) {
			t.Fatalf("held hold %d: %+v (snapshot %+v), want %+v (snapshot %+v)", i, g, g.Snapshot, w, w.Snapshot)
		}
	}
	digest, err := record.HoldsDigest(got)
	if err != nil {
		t.Fatal(err)
	}
	if m := manifest.Manifest; m.Chunks != 1 || !slices.Equal(m.Seqs, []int64{chunks[0].Seq}) ||
		!bytes.Equal(m.HoldsDigest, digest) || manifest.Seq <= chunks[0].Seq {
		t.Fatalf("the manifest %+v at %d, the chunk at %d", m, manifest.Seq, chunks[0].Seq)
	}
	if _, _, _, drained := sp.state(); !slices.Equal(drained, []string{"lease-1"}) {
		t.Fatalf("the draining writes: %v", drained)
	}
	if _, ok := f.owner.Lease("lease-1"); ok {
		t.Fatal("the lease is held after its hand-off")
	}
}

// TestAHandOffDecidesNothingAfterItsManifest: once the manifest is handed
// over the lease issues no record, a decision, a heartbeat's or a
// checkpoint's, though its acknowledgement has not come;
// a hand-off whose manifest is not acknowledged by its deadline lets the
// lease go unmarked, and the auditor drains it once it expires.
func TestAHandOffDecidesNothingAfterItsManifest(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := releaseFixture(t)
		a := f.admit(t, 40, false)
		s := f.admit(t, 30, true)
		first, err := f.lease.Heartbeat(context.Background(), s, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1,
			Running: 1, Basis: []byte("terms")})
		if err != nil {
			t.Fatal(err)
		}
		f.log.hold()
		ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
		defer cancel()
		began := time.Now()
		done := make(chan error, 1)
		go func() { done <- f.owner.Handoff(ctx) }()
		synctest.Wait()
		if _, m := handoffRecords(t, f); m == nil {
			t.Fatal("the manifest was not handed over")
		}
		select {
		case err := <-done:
			t.Fatalf("a hand-off returned before its deadline: %v", err)
		default:
		}
		issued := len(f.log.records(t, "lease-1"))
		if _, err := f.lease.Refund(context.Background(), a); !errors.Is(err, ErrPastCutoff) {
			t.Fatalf("a refund after the manifest: %v", err)
		}
		if _, err := f.lease.Heartbeat(context.Background(), s, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 2,
			Running: 2, Echoed: first}); !errors.Is(err, ErrRetry) {
			t.Fatalf("a heartbeat after the manifest: %v", err)
		}
		if final := f.lease.checkpoint(); final != nil {
			t.Fatal("a final checkpoint after the manifest")
		}
		if n := len(f.log.records(t, "lease-1")); n != issued {
			t.Fatalf("%d records issued after the manifest", n-issued)
		}
		if _, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot}); err == nil {
			t.Fatal("an admission during a hand-off")
		}
		if err := <-done; !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("a hand-off past its deadline: %v", err)
		}
		if took := time.Since(began); took != 300*time.Millisecond {
			t.Fatalf("the hand-off ended after %v, want 300ms", took)
		}
		f.log.letGo()
		if _, _, _, drained := sp.state(); len(drained) != 0 {
			t.Fatalf("a draining write past the hand-off's deadline: %v", drained)
		}
		if _, ok := f.owner.Lease("lease-1"); ok {
			t.Fatal("the lease is held after its hand-off's deadline")
		}
	})
}

// TestAHandOffIsChunkedUnderTheRecordSize: holds too many for one record
// go in chunks each the settle log takes, and the manifest names them all.
func TestAHandOffIsChunkedUnderTheRecordSize(t *testing.T) {
	f, _ := releaseFixture(t)
	f.lease.mu.Lock()
	f.lease.allocation = 1 << 40
	f.lease.mu.Unlock()
	ctx := context.Background()
	var auths []string
	for i := range 12 {
		a := f.admit(t, 1, true)
		basis := bytes.Repeat([]byte{byte('a' + i)}, 200_000)
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum(a), Usage: 1, Running: 1,
			Basis: basis}); err != nil {
			t.Fatal(err)
		}
		auths = append(auths, a)
	}
	if err := f.owner.Handoff(ctx); err != nil {
		t.Fatal(err)
	}
	chunks, manifest := handoffRecords(t, f)
	var seqs []int64
	var listed []string
	for _, c := range chunks {
		data, err := record.Encode(c)
		if err != nil || len(data) > maxRecord {
			t.Fatalf("a chunk of %d bytes: %v", len(data), err)
		}
		seqs = append(seqs, c.Seq)
		for _, h := range c.Holds {
			listed = append(listed, h.Auth)
		}
	}
	slices.Sort(auths)
	if len(chunks) < 3 || manifest == nil || !slices.Equal(manifest.Manifest.Seqs, seqs) ||
		manifest.Manifest.Chunks != len(chunks) || !slices.Equal(listed, auths) {
		t.Fatalf("%d chunks listing %v, manifest %+v", len(chunks), listed, manifest)
	}
}

// TestAHandOffTakesNoNewLease: from a forced exit's start the owner takes
// no lease, so none admits during it or is held after.
func TestAHandOffTakesNoNewLease(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, _ := releaseFixture(t)
		f.admit(t, 40, false)
		f.log.hold()
		done := make(chan error, 1)
		go func() { done <- f.owner.Handoff(context.Background()) }()
		synctest.Wait()
		if _, m := handoffRecords(t, f); m == nil {
			t.Fatal("the manifest was not handed over")
		}
		if _, err := f.owner.Take("lease-2", "ws-1", 100, start.Add(10*time.Minute)); err == nil {
			t.Fatal("a lease taken during a hand-off")
		}
		f.log.letGo()
		synctest.Wait()
		select {
		case err := <-done:
			if err != nil {
				t.Fatal(err)
			}
		default:
			t.Fatal("the hand-off did not return after acknowledgement")
		}
		if _, ok := f.owner.Lease("lease-2"); ok {
			t.Fatal("a lease held after a hand-off")
		}
	})
}

// TestADrainWaitsForItsManifest: a lease is marked draining only once its
// manifest is acknowledged: not when it handed none over, past its cutoff,
// nor at a second hand-off's call, which waits for the first.
func TestADrainWaitsForItsManifest(t *testing.T) {
	f, sp := releaseFixture(t)
	f.admit(t, 40, false)
	f.clock.advance(time.Hour) // past the lease's cutoff
	if err := f.owner.Handoff(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, m := handoffRecords(t, f); m != nil {
		t.Fatalf("a manifest past the cutoff: %+v", m)
	}
	if _, _, _, drained := sp.state(); len(drained) != 0 {
		t.Fatalf("a draining write with no manifest: %v", drained)
	}
	if _, ok := f.owner.Lease("lease-1"); ok {
		t.Fatal("the lease held after its hand-off")
	}

	bubble.Test(t, func(t *testing.T) {
		g, gp := releaseFixture(t)
		g.admit(t, 40, false)
		g.log.hold()
		first, second := make(chan error, 1), make(chan error, 1)
		go func() { first <- g.owner.Handoff(context.Background()) }()
		synctest.Wait()
		if _, m := handoffRecords(t, g); m == nil {
			t.Fatal("the manifest was not handed over")
		}
		go func() { second <- g.owner.Handoff(context.Background()) }()
		time.Sleep(50 * time.Millisecond)
		synctest.Wait()
		if _, _, _, drained := gp.state(); len(drained) != 0 {
			t.Fatalf("a draining write before the manifest's acknowledgement: %v", drained)
		}
		select {
		case err := <-second:
			t.Fatalf("a second hand-off returned before the first: %v", err)
		default:
		}
		g.log.letGo()
		synctest.Wait()
		select {
		case err := <-first:
			if err != nil {
				t.Fatal(err)
			}
		default:
			t.Fatal("the first hand-off did not return after acknowledgement")
		}
		select {
		case err := <-second:
			if err != nil {
				t.Fatal(err)
			}
		default:
			t.Fatal("the second hand-off did not return after acknowledgement")
		}
		if _, _, _, drained := gp.state(); !slices.Equal(drained, []string{"lease-1"}) {
			t.Fatalf("the draining writes: %v", drained)
		}
	})
}

// TestStopEndsAHandOff: Stop ends a hand-off's draining write under way,
// and returns once it has.
func TestStopEndsAHandOff(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := releaseFixture(t)
		f.admit(t, 40, false)
		begun, hold := make(chan struct{}, 1), make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		defer openHold()
		sp.mu.Lock()
		sp.drainGate, sp.drainBegun, sp.drainHold, sp.drainReturned = make(chan struct{}), begun, hold, make(chan struct{})
		sp.drainCancelled = make(chan struct{})
		sp.mu.Unlock()
		done := make(chan error, 1)
		go func() { done <- f.owner.Handoff(context.Background()) }()
		synctest.Wait()
		select {
		case <-begun:
		default:
			t.Fatal("the draining write did not begin")
		}
		if _, m := handoffRecords(t, f); m == nil {
			t.Fatal("the manifest was not handed over")
		}
		stopped := make(chan struct{})
		go func() {
			f.owner.Stop()
			close(stopped)
		}()
		synctest.Wait()
		select {
		case <-sp.drainCancelled:
		default:
			t.Fatal("Stop did not end the draining write at once")
		}
		time.Sleep(time.Minute)
		synctest.Wait()
		select {
		case <-stopped:
			t.Fatal("Stop returned while a draining write ran")
		default:
		}
		began := time.Now()
		openHold()
		synctest.Wait()
		select {
		case <-stopped:
		default:
			t.Fatal("Stop did not return")
		}
		if took := time.Since(began); took != 0 {
			t.Fatalf("Stop waited %v after the draining write unwound", took)
		}
		select {
		case <-sp.drainReturned:
		default:
			t.Fatal("Stop returned while a draining write ran")
		}
		select {
		case err := <-done:
			if err == nil {
				t.Fatal("a hand-off Stop ended reported none")
			}
		default:
			t.Fatal("the hand-off did not end")
		}
	})
}

// TestAChunkIsSizedAtItsOwnSequence: each hand-off record is sized at the
// sequence number it takes: two holds that fit one record at the first
// chunk's number, but not at the next, go in two.
func TestAChunkIsSizedAtItsOwnSequence(t *testing.T) {
	f, _ := releaseFixture(t)
	f.lease.mu.Lock()
	f.lease.allocation = 1 << 40
	f.lease.mu.Unlock()
	auths := []string{f.admit(t, 1, false), f.admit(t, 1, false), f.admit(t, 1, false)}
	slices.Sort(auths)
	f.lease.mu.Lock()
	f.lease.nextSeq = 9 // the first chunk takes 9, the second 10
	held := func(a string, bootLen int, estimate int64) record.HeldHold {
		h := f.lease.holds[a]
		h.boot, h.estimate = bytes.Repeat([]byte{'b'}, bootLen), estimate
		return record.HeldHold{Auth: a, Estimate: estimate, Deadline: h.endOfLife.UTC(), Boot: h.boot}
	}
	size := func(seq int64, holds ...record.HeldHold) int {
		data, err := record.Encode(record.Record{Version: record.Version, Lease: f.lease.id, Epoch: f.lease.o.cfg.Epoch,
			Seq: seq, Kind: record.Handoff, Holds: holds})
		if err != nil {
			t.Fatal(err)
		}
		return len(data)
	}
	held(auths[0], 700_000, 1) // a chunk alone
	b1 := held(auths[1], 300_000, 1)
	// The second and third together are exactly a record's size at 9: the
	// boot moves it four bytes at a time, the estimate's digits one.
	n, e := 300_000, int64(1)
	for {
		d := maxRecord - size(9, b1, held(auths[2], n, e))
		if d == 0 {
			break
		}
		switch {
		case d < 0:
			n -= 3 * ((-d + 3) / 4)
		case d >= 4:
			n += 3 * (d / 4)
		default:
			e *= 10
		}
	}
	b2 := held(auths[2], n, e)
	f.lease.mu.Unlock()
	if size(10, b1, b2) <= maxRecord {
		t.Fatal("the second and third fit one record at 10")
	}
	if err := f.owner.Handoff(context.Background()); err != nil {
		t.Fatal(err)
	}
	chunks, manifest := handoffRecords(t, f)
	if manifest == nil || len(chunks) != 3 {
		t.Fatalf("%d chunks, manifest %+v", len(chunks), manifest)
	}
	for i, c := range chunks {
		data, err := record.Encode(c)
		if err != nil || len(data) > maxRecord || len(c.Holds) != 1 || c.Holds[0].Auth != auths[i] || c.Seq != int64(9+i) {
			t.Fatalf("chunk %d at %d: %d bytes, %d holds, %v", i, c.Seq, len(data), len(c.Holds), err)
		}
	}
}

// TestAnExitingOwnerAsksForNoLease: once a forced exit starts, a shard
// whose leases take no request asks Spanner for none.
func TestAnExitingOwnerAsksForNoLease(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := shardFixture(t)
		if _, err := f.owner.Admit(key, Admission{Estimate: 5, Boot: boot}); !errors.Is(err, ErrNoRoom) {
			t.Fatalf("the first request: %v", err)
		}
		ls := f.waitLeases(t, 1)
		f.log.hold()
		done := make(chan error, 1)
		go func() { done <- f.owner.Handoff(context.Background()) }()
		synctest.Wait()
		manifest := false
		for _, r := range f.log.records(t, ls[0].id) {
			if r.Kind == record.Manifest {
				manifest = true
				break
			}
		}
		if !manifest {
			t.Fatal("the manifest was not handed over")
		}
		for range 3 {
			f.clock.advance(time.Minute) // past the cooldown
			if _, err := f.owner.Admit(key, Admission{Estimate: 5, Boot: boot}); err == nil {
				t.Fatal("a request admitted during a hand-off")
			}
		}
		time.Sleep(50 * time.Millisecond)
		synctest.Wait()
		if grants := sp.granted(); len(grants) != 1 {
			t.Fatalf("%d grants asked for during a hand-off", len(grants)-1)
		}
		f.log.letGo()
		synctest.Wait()
		select {
		case err := <-done:
			if err != nil {
				t.Fatal(err)
			}
		default:
			t.Fatal("the hand-off did not return after acknowledgement")
		}
	})
}

// heavyFixture is a lease with n streams, each heartbeated once with a
// basis of size bytes.
func heavyFixture(t *testing.T, n, size int) *fixture {
	t.Helper()
	f, _ := releaseFixture(t)
	f.lease.mu.Lock()
	f.lease.allocation = 1 << 40
	f.lease.mu.Unlock()
	basis := bytes.Repeat([]byte{'b'}, size)
	for range n {
		a := f.admit(t, 1, true)
		if _, err := f.lease.Heartbeat(context.Background(), a, HeartbeatOf{GatewaySeq: 1, Hash: sum(a), Usage: 1,
			Running: 1, Basis: basis}); err != nil {
			t.Fatal(err)
		}
	}
	return f
}

// TestAHandOffKeepsToItsDeadline: one whose time is up hands nothing over,
// no manifest even with no holds, and lets its leases go at once, however
// much its holds would take to encode; one whose time runs out as it hands
// its chunks over hands no more over; and many holds are sized in time in
// step with them.
func TestAHandOffKeepsToItsDeadline(t *testing.T) {
	seedHolds := func(n, basisSize int) (*fixture, *fakeSpanner) {
		f, sp := releaseFixture(t)
		f.lease.mu.Lock()
		f.lease.allocation = 1 << 40
		f.lease.mu.Unlock()
		basis := bytes.Repeat([]byte{'b'}, basisSize)
		for range n {
			auth := f.admit(t, 1, basisSize > 0)
			if basisSize == 0 {
				continue
			}
			if _, err := f.lease.Heartbeat(context.Background(), auth, HeartbeatOf{GatewaySeq: 1, Hash: sum(auth),
				Usage: 1, Running: 1, Basis: basis}); err != nil {
				t.Fatal(err)
			}
		}
		return f, sp
	}
	type seeded struct {
		f  *fixture
		sp *fakeSpanner
	}
	makeSeeded := func(n, basisSize int) seeded {
		f, sp := seedHolds(n, basisSize)
		return seeded{f, sp}
	}
	ended, cancel := context.WithCancel(context.Background())
	cancel()
	for name, c := range map[string]seeded{
		"8,000 holds":                       makeSeeded(8000, 0),
		"256 holds of a 128 KiB basis each": makeSeeded(256, 128<<10),
		"no hold":                           makeSeeded(0, 0),
	} {
		before := len(c.f.log.attemptsFrom(time.Time{}))
		var err error
		took := allocated(func() { err = c.f.owner.Handoff(ended) })
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("%s: a hand-off whose time was up: %v", name, err)
		}
		// Encoding the holds, to hash or to size them, would take more.
		if took > 1<<20 {
			t.Fatalf("%s: a hand-off whose time was up allocated %d bytes", name, took)
		}
		if chunks, m := handoffRecords(t, c.f); len(chunks) != 0 || m != nil {
			t.Fatalf("%s: %d chunks, manifest %v", name, len(chunks), m != nil)
		}
		if attempts := len(c.f.log.attemptsFrom(time.Time{})) - before; attempts != 0 {
			t.Fatalf("%s: %d publish attempts on a canceled hand-off", name, attempts)
		}
		if _, _, _, drained := c.sp.state(); len(drained) != 0 {
			t.Fatalf("%s: draining writes on a canceled hand-off: %v", name, drained)
		}
		if _, ok := c.f.owner.Lease("lease-1"); ok {
			t.Fatalf("%s: the lease held after its hand-off", name)
		}
	}

	// Time that runs out as the first chunk is handed over hands no more
	// over.
	f, sp := seedHolds(12, 200_000)
	before := len(f.log.attemptsFrom(time.Time{}))
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	f.log.mu.Lock()
	f.log.onPublish = func(data []byte) {
		if bytes.Contains(data, []byte(`"kind":"handoff"`)) {
			cancel()
		}
	}
	f.log.mu.Unlock()
	if err := f.owner.Handoff(ctx); !errors.Is(err, context.Canceled) {
		t.Fatalf("a hand-off whose time ran out: %v", err)
	}
	if chunks, m := handoffRecords(t, f); len(chunks) != 1 || m != nil {
		t.Fatalf("%d chunks, manifest %v", len(chunks), m != nil)
	}
	if attempts := len(f.log.attemptsFrom(time.Time{})) - before; attempts != 1 {
		t.Fatalf("%d publish attempts, want 1", attempts)
	}
	if _, _, _, drained := sp.state(); len(drained) != 0 {
		t.Fatalf("draining writes after a stopped hand-off: %v", drained)
	}

	g, gp := releaseFixture(t)
	g.lease.mu.Lock()
	g.lease.allocation = 1 << 40
	g.lease.mu.Unlock()
	for range 8000 {
		g.admit(t, 1, false)
	}
	before = len(g.log.attemptsFrom(time.Time{}))
	var err error
	per := allocated(func() { err = g.owner.Handoff(context.Background()) }) / 8000
	if err != nil {
		t.Fatal(err)
	}
	// A chunk encoded again for each hold it takes would come to much more.
	if per > 64<<10 {
		t.Fatalf("8,000 holds handed off with %d bytes allocated for each", per)
	}
	chunks, m := handoffRecords(t, g)
	if len(chunks) == 0 || m == nil || m.Manifest.Chunks != len(chunks) || len(m.Manifest.Seqs) != len(chunks) {
		t.Fatalf("8,000 holds handed off in %d chunks, manifest %+v", len(chunks), m)
	}
	if len(chunks) > 4 {
		t.Fatalf("8,000 holds split across %d chunks, want at most 4", len(chunks))
	}
	if attempts := len(g.log.attemptsFrom(time.Time{})) - before; attempts != len(chunks)+1 {
		t.Fatalf("8,000 holds made %d publish attempts, want %d", attempts, len(chunks)+1)
	}
	var seen int
	var prev string
	for _, c := range chunks {
		for _, h := range c.Holds {
			if seen > 0 && h.Auth <= prev {
				t.Fatalf("8,000 holds out of order at %d: %q after %q", seen, h.Auth, prev)
			}
			prev = h.Auth
			seen++
		}
	}
	if seen != 8000 {
		t.Fatalf("8,000 holds handed off %d holds", seen)
	}
	if _, _, _, drained := gp.state(); !slices.Equal(drained, []string{"lease-1"}) {
		t.Fatalf("the draining writes: %v", drained)
	}
}

// TestEveryHeartbeatedHoldCanBeHandedOff: the owner takes no heartbeat
// whose hold, its boot binding at its longest and its later snapshots'
// numbers at theirs, would not fit a hand-off record alone; so a forced
// exit hands every hold over, each in a chunk the log takes (§4.2). A hold
// the log could not take all the same is reported, not passed over.
func TestEveryHeartbeatedHoldCanBeHandedOff(t *testing.T) {
	f, _ := releaseFixture(t)
	f.lease.mu.Lock()
	f.lease.allocation = 1 << 62
	f.lease.mu.Unlock()
	ctx := context.Background()
	longBoot := bytes.Repeat([]byte{0xff}, maxBoot)
	admit := func() string {
		t.Helper()
		a, err := f.lease.Admit(Admission{Estimate: 1 << 55, Stream: true, Boot: longBoot})
		if err != nil {
			t.Fatal(err)
		}
		return a.Auth
	}
	// The largest basis a first heartbeat may carry, found by halving: a
	// heartbeat refused changes nothing, and one taken leaves its hold for
	// the hand-off, so the next try takes a new hold.
	auth := admit()
	var taken []string
	lo, hi := 1, maxRecord
	for hi-lo > 1 {
		mid := (lo + hi) / 2
		_, err := f.lease.Heartbeat(ctx, auth, HeartbeatOf{GatewaySeq: 1, Hash: sum(auth), Usage: 1, Running: 1,
			Basis: bytes.Repeat([]byte{'b'}, mid)})
		switch {
		case err == nil:
			lo = mid
			taken = append(taken, auth)
			auth = admit()
		case errors.Is(err, ErrRejected):
			hi = mid
		default:
			t.Fatal(err)
		}
	}
	largest := 0
	for _, r := range f.log.records(t, "lease-1") {
		if r.Kind == record.Heartbeat {
			data, err := record.Encode(r)
			if err != nil {
				t.Fatal(err)
			}
			largest = max(largest, len(data))
		}
	}
	if largest > maxHeartbeat || largest < maxHeartbeat-8 {
		t.Fatalf("the largest heartbeat record taken is %d bytes, and the bound %d", largest, maxHeartbeat)
	}
	// Each hold's later snapshot carries every number at its longest.
	for _, a := range taken {
		h := f.lease.holds[a]
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: math.MaxInt64, Hash: sum(a + "!"),
			Usage: math.MaxInt64, Running: 1 << 55, Echoed: h.deadline}); err != nil {
			t.Fatal(err)
		}
	}
	if err := f.owner.Handoff(ctx); err != nil {
		t.Fatal(err)
	}
	chunks, manifest := handoffRecords(t, f)
	var listed []string
	for _, c := range chunks {
		data, err := record.Encode(c)
		if err != nil || len(data) > maxRecord {
			t.Fatalf("a chunk of %d bytes: %v", len(data), err)
		}
		for _, h := range c.Holds {
			listed = append(listed, h.Auth)
		}
	}
	if manifest == nil || len(listed) != len(taken)+1 {
		t.Fatalf("%d holds handed over in %d chunks, manifest %v; %d heartbeated", len(listed), len(chunks),
			manifest != nil, len(taken))
	}

	// A hold the log could not take all the same is reported, and the
	// hand-off hands nothing over.
	g, _ := releaseFixture(t)
	a := g.admit(t, 40, true)
	if _, err := g.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum(a), Usage: 1, Running: 1,
		Basis: []byte("terms")}); err != nil {
		t.Fatal(err)
	}
	g.lease.mu.Lock()
	g.lease.holds[a].basis = bytes.Repeat([]byte{'b'}, maxRecord)
	g.lease.mu.Unlock()
	if err := g.owner.Handoff(ctx); !errors.Is(err, ErrTooLarge) || !strings.Contains(err.Error(), "lease-1") {
		t.Fatalf("a hold past the record size: %v", err)
	}
	if chunks, m := handoffRecords(t, g); len(chunks) != 0 || m != nil {
		t.Fatalf("%d chunks, manifest %v", len(chunks), m != nil)
	}
	if _, ok := g.owner.Lease("lease-1"); ok {
		t.Fatal("the lease held after its hand-off")
	}

	t.Run("full_heartbeat_with_floor_and_ceiling", func(t *testing.T) {
		newMaxFixture := func(t *testing.T) *fixture {
			t.Helper()
			sp := newFakeSpanner()
			sp.expiry = start.Add(10 * time.Minute)
			ff := newFixture(t, 1<<62, nil, func(c *Config) {
				c.Spanner, c.Node, c.RenewEvery, c.Window, c.KeyStatus = sp, "owner-1", time.Hour, 30*time.Second, 7
				c.Grace, c.Records, c.FirstHeartbeat = time.Minute, &fakeRecords{}, 10*time.Second
				c.RecordFullHeartbeat = true
				c.RecordReapFloor = true
				c.RecordCeiling = true
				c.StreamReap = StreamReap{AfterAdmission: 2 * time.Hour, AfterHeartbeat: 5 * time.Minute}
			})
			renew(t, ff)
			return ff
		}
		// Find the largest HB1 basis accepted without Counts/Endpoint alongside
		// ReapDeadline and Ceiling.
		probe := newMaxFixture(t)
		probeAdmit := func() string {
			t.Helper()
			a, err := probe.lease.Admit(Admission{Estimate: 1 << 55, Ceiling: math.MaxInt64, Stream: true, Boot: longBoot})
			if err != nil {
				t.Fatal(err)
			}
			return a.Auth
		}
		pAuth := probeAdmit()
		pLo, pHi := 1, maxRecord
		for pHi-pLo > 1 {
			mid := (pLo + pHi) / 2
			_, err := probe.lease.Heartbeat(ctx, pAuth, HeartbeatOf{
				GatewaySeq: 1, Hash: sum(pAuth), Usage: 1, Running: 1, Basis: bytes.Repeat([]byte{'b'}, mid),
			})
			switch {
			case err == nil:
				pLo = mid
				pAuth = probeAdmit()
			case errors.Is(err, ErrRejected):
				pHi = mid
			default:
				t.Fatal(err)
			}
		}
		maxCounts := record.Counts{
			CacheCreationInputTokens: math.MaxInt64,
			CacheReadInputTokens:     math.MaxInt64,
			InputTokens:              math.MaxInt64,
			OutputTokens:             math.MaxInt64,
			PriceTierInputTokens:     math.MaxInt64,
			ReasoningTokens:          math.MaxInt64,
		}
		endpoints := []struct {
			name string
			ep   string
		}{
			{"ascii_128", strings.Repeat("a", record.MaxEndpoint)},
			{"utf8_4b_128", strings.Repeat("\U0001F600", record.MaxEndpoint)},
			{"lt_128", strings.Repeat("<", record.MaxEndpoint)},
			{"ctrl_128", strings.Repeat("\x1c", record.MaxEndpoint)},
		}
		for _, tc := range endpoints {
			t.Run(tc.name, func(t *testing.T) {
				ff := newMaxFixture(t)
				adm, err := ff.lease.Admit(Admission{Estimate: 1 << 55, Ceiling: math.MaxInt64, Stream: true, Boot: longBoot})
				if err != nil {
					t.Fatal(err)
				}
				d1, err := ff.lease.Heartbeat(ctx, adm.Auth, HeartbeatOf{
					GatewaySeq: 1, Hash: sum("max1"), Usage: 1, Running: 1, Basis: bytes.Repeat([]byte{'b'}, pLo),
				})
				if err != nil {
					t.Fatalf("HB1 with basis %d: %v", pLo, err)
				}
				recs := ff.log.records(t, "lease-1")
				var hb1Bytes []byte
				for _, r := range recs {
					if r.Kind == record.Heartbeat {
						if r.Snapshot.ReapDeadline.IsZero() || r.Ceiling != math.MaxInt64 {
							t.Fatalf("HB1 missing floor/ceiling: %+v", r)
						}
						hb1Bytes, err = record.Encode(r)
						if err != nil {
							t.Fatal(err)
						}
					}
				}
				if len(hb1Bytes) > maxHeartbeat || len(hb1Bytes) < maxHeartbeat-8 {
					t.Fatalf("HB1 record size %d, want in [%d, %d]", len(hb1Bytes), maxHeartbeat-8, maxHeartbeat)
				}
				if _, err := ff.lease.Heartbeat(ctx, adm.Auth, HeartbeatOf{
					GatewaySeq: math.MaxInt64, Hash: sum("max2"), Usage: math.MaxInt64, Running: math.MaxInt64,
					Echoed: d1, Counts: maxCounts.Clone(), Endpoint: tc.ep,
				}); err != nil {
					t.Fatalf("HB2: %v", err)
				}
				if err := ff.owner.Handoff(ctx); err != nil {
					t.Fatalf("Handoff: %v", err)
				}
				cs, man := handoffRecords(t, ff)
				if len(cs) != 1 || man == nil || len(cs[0].Holds) != 1 {
					t.Fatalf("got %d chunks, manifest=%v", len(cs), man != nil)
				}
				data, err := record.Encode(cs[0])
				if err != nil || len(data) > maxRecord {
					t.Fatalf("chunk size %d (max %d), err=%v", len(data), maxRecord, err)
				}
				held := cs[0].Holds[0]
				if held.Ceiling != math.MaxInt64 || held.Snapshot == nil || held.Snapshot.ReapDeadline.IsZero() {
					t.Fatalf("held missing ceiling/reap_deadline: %+v", held)
				}
				checkPair(t, "held max", held.Snapshot.Counts, held.Snapshot.Endpoint, &maxCounts, tc.ep)
				dig, err := record.HoldsDigest(cs[0].Holds)
				if err != nil || !bytes.Equal(dig, man.Manifest.HoldsDigest) {
					t.Fatalf("HoldsDigest mismatch: err=%v", err)
				}
			})
		}
	})
}

// TestAHandOffLetsGoAtItsDeadline: a hand-off whose time is up lets its
// lease go at once, though the draining write it began is still unwinding
// its cancelled call; Stop waits for that write.
func TestAHandOffLetsGoAtItsDeadline(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := releaseFixture(t)
		f.admit(t, 40, false)
		begun, hold := make(chan struct{}, 1), make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		defer openHold()
		sp.mu.Lock()
		sp.drainGate, sp.drainBegun, sp.drainHold, sp.drainReturned = make(chan struct{}), begun, hold, make(chan struct{})
		sp.drainCancelled = make(chan struct{})
		sp.mu.Unlock()
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		done := make(chan error, 1)
		go func() { done <- f.owner.Handoff(ctx) }()
		synctest.Wait()
		select {
		case <-begun:
		default:
			t.Fatal("the draining write did not begin")
		}
		if _, m := handoffRecords(t, f); m == nil {
			t.Fatal("the manifest was not handed over")
		}
		cancel()
		synctest.Wait()
		select {
		case err := <-done:
			if !errors.Is(err, context.Canceled) {
				t.Fatalf("a hand-off whose time was up: %v", err)
			}
		default:
			t.Fatal("the hand-off waited for its cancelled draining write")
		}
		if _, ok := f.owner.Lease("lease-1"); ok {
			t.Fatal("the lease held past the hand-off's deadline")
		}
		select {
		case <-sp.drainCancelled:
		default:
			t.Fatal("the hand-off left the draining write running")
		}
		select {
		case <-sp.drainReturned:
			t.Fatal("the draining write unwound before the hand-off ended")
		default:
		}
		stopped := make(chan struct{})
		go func() {
			f.owner.Stop()
			close(stopped)
		}()
		time.Sleep(time.Minute)
		synctest.Wait()
		select {
		case <-stopped:
			t.Fatal("Stop returned while a draining write ran")
		default:
		}
		openHold()
		synctest.Wait()
		select {
		case <-stopped:
		default:
			t.Fatal("Stop did not return")
		}
		select {
		case <-sp.drainReturned:
		default:
			t.Fatal("Stop returned while a draining write ran")
		}
	})
}

// TestASortStopsWhenAsked: the hand-off's gathering of its holds'
// authorizations asks whether to stop before every sortRun of them, and its
// sort before each run it sorts and before every sortRun strings a merge
// writes, the last merge, of all of them, too; each stops at once when told,
// and told nothing, it sorts.
func TestASortStopsWhenAsked(t *testing.T) {
	rng := rand.New(rand.NewPCG(1, 2))
	for _, n := range []int{0, 1, 2, sortRun, sortRun + 1, 10*sortRun + 7} {
		l := &Lease{holds: map[string]*hold{}}
		for len(l.holds) < n {
			auth := fmt.Sprintf("auth-%08x", rng.Uint32())
			l.holds[auth] = &hold{auth: auth}
		}
		want := slices.Sorted(maps.Keys(l.holds))
		gathering := (n + sortRun - 1) / sortRun
		checks := gathering + (n+sortRun-1)/sortRun
		for width := sortRun; width < n; width *= 2 {
			for lo := 0; lo < n; lo += 2 * width {
				checks += (min(lo+2*width, n) - lo + sortRun - 1) / sortRun
			}
		}
		calls := 0
		got, ok := l.sortedAuths(func() bool { calls++; return false })
		if !ok || !slices.Equal(got, want) || calls != checks {
			t.Fatalf("%d holds: sorted %v, %d checks, want %d", n, ok && slices.Equal(got, want), calls, checks)
		}
		for k := 1; k <= checks; k++ {
			calls := 0
			if _, ok := l.sortedAuths(func() bool { calls++; return calls == k }); ok || calls != k {
				t.Fatalf("%d holds told to stop at check %d of %d (%d gathering): done %v after %d checks", n, k,
					checks, gathering, ok, calls)
			}
		}
	}
}

// TestAHandOffInterruptsTheReleasePass: a reaper's pass releasing many holds
// does so a batch at a time, so a hand-off whose time is up takes the
// lease's lock between batches and lets the lease go at once; the pass then
// releases no more.
func TestAHandOffInterruptsTheReleasePass(t *testing.T) {
	endsWithinAMinute(t)
	f, _ := releaseFixture(t)
	f.lease.mu.Lock()
	f.lease.allocation = 1 << 40
	f.lease.mu.Unlock()
	const holds = 2560
	if releaseBatch > holds/10 {
		t.Fatalf("a hand-off waits for %d holds at a time to be released", releaseBatch)
	}
	for range holds {
		if _, err := f.lease.Admit(Admission{Estimate: 1, Stream: true, Boot: boot, OpenHeartbeat: true}); err != nil {
			t.Fatal(err)
		}
	}
	refunded := f.admit(t, 1, false)
	f.clock.advance(70 * time.Second)
	ended, cancel := context.WithDeadline(context.Background(), time.Time{}) // its time is up already
	defer cancel()
	// The lease's flusher and shortfall writer take its lock too. While one
	// ahead of the hand-off is woken and does not run, the pass can take the
	// lock again and again (giveWay). So both are at rest before the pass: the
	// flusher waits for the refund's acknowledgement, which does not come, and
	// the writer for a shortfall.
	f.log.hold()
	_, _ = f.lease.Refund(ended, refunded)
	waitFor(t, "the rest of the flusher and the shortfall writer", func() bool {
		return blockedCount("waiter.Wait", "select") > 0 && blockedCount("(*Lease).writeShortfalls", "select") > 0
	})
	releasing := make(chan struct{})
	var releases atomic.Int64
	var over atomic.Bool
	f.log.mu.Lock()
	f.log.onPublish = func(data []byte) { // Runs under the lease's lock.
		if !bytes.Contains(data, []byte(`"kind":"release"`)) {
			return
		}
		n := releases.Add(1)
		if n == 1 {
			close(releasing)
		}
		if n%releaseBatch == 1 {
			// A hand-off blocked in Handoff itself waits for the pass to end:
			// the pass goes on, releases every hold, and the test fails.
			giveWay(over.Load, "(*Lease).handoff", "(*Owner).release", "(*Owner).Handoff")
		}
	}
	f.log.mu.Unlock()
	passed := make(chan error, 1)
	go func() { passed <- f.owner.Reap(context.Background()) }()
	<-releasing
	err := f.owner.Handoff(ended)
	before := int(releases.Load()) // a batch begun after the lease was let go holds on until over
	over.Store(true)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("a hand-off whose time ran out: %v", err)
	}
	if _, ok := f.owner.Lease("lease-1"); ok {
		t.Fatal("the hand-off kept the lease")
	}
	if err := <-passed; err != nil {
		t.Fatal(err)
	}
	released := 0
	for _, r := range f.log.records(t, "lease-1") {
		if r.Kind == record.Release {
			released++
		}
	}
	if released == 0 || released >= holds || released%releaseBatch != 0 {
		t.Fatalf("%d of %d holds released, in batches of %d", released, holds, releaseBatch)
	}
	if released != before {
		t.Fatalf("%d holds released, %d of them before the hand-off returned", released, before)
	}
}

// TestAHandOffInterruptsAScan: the reaper's scans of a lease's holds, for
// those due to be reaped and those due to be released, let the lease's lock
// go between batches, so a hand-off whose time is up takes it and lets the
// lease go at once, though 100,000 holds are due to be reaped, or 600,000
// released; and the scan then stops. The reap scan shows it by stopping
// before it visits every hold. The release scan cannot, since its first
// pass only gathers, so it is timed, against work on the same holds under
// the same load rather than a fixed time a busy runner can pass: waiting
// out a pass that kept the lock, or ordering the holds past the deadline,
// each costs about one ordering of them; a hand-off that takes the lock
// between batches costs about its deadline and a batch, well under a
// third of an ordering.
func TestAHandOffInterruptsAScan(t *testing.T) {
	for _, c := range []struct {
		name  string
		holds int
		make  func(holds int) *fixture
		scan  func(f *fixture) (left int)
	}{
		{"the reap scan", 100_000, func(holds int) *fixture {
			f := heavyFixture(t, holds, 16)
			f.clock.advance(5 * time.Minute) // past each heartbeat's deadline and the grace
			return f
		}, func(f *fixture) int { return len(f.lease.due(f.clock.Now(), time.Minute)) }},
		{"the release scan", 600_000, func(holds int) *fixture {
			f, _ := releaseFixture(t)
			f.lease.mu.Lock()
			f.lease.allocation = 1 << 40
			f.lease.mu.Unlock()
			for range holds {
				if _, err := f.lease.Admit(Admission{Estimate: 1, Stream: true, Boot: boot, OpenHeartbeat: true}); err != nil {
					t.Fatal(err)
				}
			}
			f.clock.advance(70 * time.Second) // past the allowance and the grace
			return f
		}, func(f *fixture) int {
			f.lease.releaseDue(f.clock.Now(), 10*time.Second, time.Minute)
			f.lease.mu.Lock()
			defer f.lease.mu.Unlock()
			return len(f.lease.holds)
		}},
	} {
		f := c.make(c.holds)
		scanned := make(chan int, 1)
		go func() { scanned <- c.scan(f) }()
		// The hand-off begins once the scan holds the lease's lock.
		for f.lease.mu.TryLock() {
			f.lease.mu.Unlock()
			runtime.Gosched()
		}
		ctx, cancel := context.WithTimeout(context.Background(), time.Millisecond)
		began := time.Now()
		err := f.owner.Handoff(ctx)
		took := time.Since(began)
		cancel()
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("%s: the hand-off returned %v, not its deadline", c.name, err)
		}
		switch left := <-scanned; {
		case c.name == "the reap scan" && left >= c.holds:
			t.Fatalf("%s: the scan found all %d due once the lease was let go", c.name, left)
		case c.name == "the release scan" && left != c.holds:
			t.Fatalf("%s: %d of %d holds left once the lease was let go", c.name, left, c.holds)
		case c.name == "the release scan":
			if order := orderingTime(f); took >= order/3 {
				t.Fatalf("%s: the hand-off let its lease go %v after it began, not within a third of ordering its %d holds (%v)",
					c.name, took, c.holds, order)
			}
		}
	}
}

// allocated is how many bytes the process allocates as f runs, which tells
// f's work on a slow machine as on a fast one. The limits on it leave room for
// whatever else runs.
func allocated(f func()) uint64 {
	var was, is runtime.MemStats
	runtime.ReadMemStats(&was)
	f()
	runtime.ReadMemStats(&is)
	return is.TotalAlloc - was.TotalAlloc
}

// orderingTime is the least of three times the lease's holds take to order
// as a hand-off orders them, with no deadline to stop it.
func orderingTime(f *fixture) time.Duration {
	f.lease.mu.Lock()
	defer f.lease.mu.Unlock()
	least := time.Duration(math.MaxInt64)
	for range 3 {
		began := time.Now()
		f.lease.sortedAuths(func() bool { return false })
		least = min(least, time.Since(began))
	}
	return least
}

// TestAHandOffLeavesNoLeaseDeciding: a lease being let go while a decision
// under it is under way stays among the owner's leases until it is let go,
// so a hand-off begun meanwhile returns only once no lease of the owner's
// decides, and no record follows its return.
func TestAHandOffLeavesNoLeaseDeciding(t *testing.T) {
	endsWithinAMinute(t)
	f, _ := releaseFixture(t)
	f.owner.cfg.AnswerWait = time.Minute
	a := f.admit(t, 10, false)
	// The flusher reads the clock at each acknowledgement, the last of them
	// the hold's checkpoint's: it must not be the one the gate stops.
	for over := time.Now().Add(time.Minute); ; runtime.Gosched() {
		f.lease.mu.Lock()
		inflight := len(f.lease.inflight)
		f.lease.mu.Unlock()
		if inflight == 0 {
			break
		}
		if time.Now().After(over) {
			t.Fatalf("%d records were not acknowledged", inflight)
		}
	}
	gate, waiting := make(chan struct{}), make(chan struct{})
	open := sync.OnceFunc(func() { close(gate) })
	t.Cleanup(open)
	f.clock.mu.Lock()
	f.clock.gate, f.clock.waiting = gate, waiting
	f.clock.mu.Unlock()
	rctx, rcancel := context.WithTimeout(context.Background(), time.Minute)
	defer rcancel()
	refunded := make(chan struct{})
	go func() {
		defer close(refunded)
		_, _ = f.lease.Refund(rctx, a)
	}()
	<-waiting // the refund decides under the lease's lock, at its cutoff's reading
	let := make(chan struct{})
	go func() {
		defer close(let)
		f.owner.Let("lease-1")
	}()
	// Wait until Let is blocked on the lease's lock.
	waitBlocked(t, "(*Owner).release", 1, func() {
		select {
		case <-let:
			t.Fatal("Let returned while a decision held the lease's lock")
		default:
		}
	})
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	handedOff := make(chan error, 1)
	go func() { handedOff <- f.owner.Handoff(ctx) }()
	waitBlocked(t, "(*Lease).handoff", 1, func() {
		select {
		case err := <-handedOff:
			t.Fatalf("the hand-off returned, %v, while a decision under a lease being let go was under way", err)
		default:
		}
	})
	open()
	if err := <-handedOff; err != nil {
		t.Fatal(err)
	}
	issued := len(f.log.records(t, "lease-1"))
	for _, done := range []chan struct{}{refunded, let} {
		select {
		case <-done:
		case <-time.After(time.Minute):
			t.Fatal("the refund or the Let did not return")
		}
	}
	if n := len(f.log.records(t, "lease-1")); n != issued {
		t.Fatalf("%d records after the hand-off returned, %d before", n, issued)
	}
}

// TestACheckpointsLatestEndIsItsOpenHoldsLatest: a checkpoint's latest end
// of life is the latest of the holds open at it, as holds are admitted and
// decided, the latest first too, and as the owner's clock steps back.
func TestACheckpointsLatestEndIsItsOpenHoldsLatest(t *testing.T) {
	f, _ := releaseFixture(t)
	ctx := context.Background()
	life := time.Hour // releaseFixture's HoldLife
	latest := func(want time.Time) {
		t.Helper()
		f.lease.checkpoint()
		r := f.lastRecord(t)
		if r.Kind != record.Checkpoint || !r.Checkpoint.LatestEnd.Equal(want) {
			t.Fatalf("the checkpoint's latest end %v, want %v (%+v)", r.Checkpoint.LatestEnd, want, r)
		}
	}
	at := f.clock.Now()
	first := f.admit(t, 10, false)
	f.clock.advance(time.Second)
	second := f.admit(t, 10, false)
	f.clock.advance(time.Second)
	third := f.admit(t, 10, false)
	latest(at.Add(2*time.Second + life))
	if _, err := f.lease.Settle(ctx, third, 5, sum("third")); err != nil {
		t.Fatal(err)
	}
	latest(at.Add(time.Second + life))
	// The clock steps back ten seconds: the next hold ends earliest.
	f.clock.advance(-10 * time.Second)
	fourth := f.admit(t, 10, false)
	latest(at.Add(time.Second + life))
	for _, auth := range []string{second, first} {
		if _, err := f.lease.Settle(ctx, auth, 5, sum(auth)); err != nil {
			t.Fatal(err)
		}
	}
	latest(at.Add(-8*time.Second + life))
	if _, err := f.lease.Settle(ctx, fourth, 5, sum("fourth")); err != nil {
		t.Fatal(err)
	}
	latest(time.Time{})
}

// TestALetAfterTheLeaseLeftWaitsForItToStop: a Let that comes once another
// has taken the lease out of the owner's leases still returns only once
// the lease's workers have, a final checkpoint's draining write here.
func TestALetAfterTheLeaseLeftWaitsForItToStop(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := releaseFixture(t)
		begun, hold := make(chan struct{}, 1), make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		defer openHold()
		sp.mu.Lock()
		sp.drainGate, sp.drainBegun, sp.drainHold, sp.drainReturned = make(chan struct{}), begun, hold, make(chan struct{})
		sp.drainCancelled = make(chan struct{})
		sp.mu.Unlock()
		f.lease.Close()
		renew(t, f)
		synctest.Wait()
		select {
		case <-begun: // the final checkpoint's draining write, a worker of the lease, is held
		default:
			t.Fatal("the draining write did not begin")
		}
		first, second := make(chan struct{}), make(chan struct{})
		go func() {
			f.owner.Let("lease-1")
			close(first)
		}()
		synctest.Wait()
		if _, held := f.owner.Lease("lease-1"); held {
			t.Fatal("the lease did not leave the owner's leases")
		}
		go func() {
			f.owner.Let("lease-1")
			close(second)
		}()
		synctest.Wait()
		select {
		case <-sp.drainCancelled:
		default:
			t.Fatal("the lease's draining write was left running")
		}
		time.Sleep(time.Minute)
		synctest.Wait()
		select {
		case <-first:
			t.Fatal("the first Let returned while the lease's draining write ran")
		case <-second:
			t.Fatal("a Let that came after the lease left returned while its draining write ran")
		default:
		}
		began := time.Now()
		openHold()
		synctest.Wait()
		for _, done := range []chan struct{}{first, second} {
			select {
			case <-done:
			default:
				t.Fatal("a Let did not return")
			}
		}
		if took := time.Since(began); took != 0 {
			t.Fatalf("a Let waited %v after the draining write unwound", took)
		}
		select {
		case <-sp.drainReturned:
		default:
			t.Fatal("a Let returned before the draining write did")
		}
	})
}

// TestAnOversizedBasisIsRefusedBeforeTheLock: a first heartbeat whose
// basis no heartbeat record can carry is refused without the lease's lock,
// so encoding it never keeps a hand-off waiting; one whose basis fits is
// still taken.
func TestAnOversizedBasisIsRefusedBeforeTheLock(t *testing.T) {
	f, _ := releaseFixture(t)
	a := f.admit(t, 10, true)
	f.lease.mu.Lock()
	unlock := sync.OnceFunc(f.lease.mu.Unlock)
	defer unlock()
	refused := make(chan error, 1)
	go func() {
		_, err := f.lease.Heartbeat(context.Background(), a, HeartbeatOf{GatewaySeq: 1, Hash: sum(a), Usage: 1,
			Running: 1, Basis: make([]byte, 32<<20)})
		refused <- err
	}()
	select {
	case err := <-refused:
		if !errors.Is(err, ErrRejected) {
			t.Fatalf("an oversized basis: %v", err)
		}
	case <-time.After(time.Minute): // only if it waits for the lock held here
		t.Fatal("a heartbeat with an oversized basis waited for the lease's lock")
	}
	unlock()
	if _, err := f.lease.Heartbeat(context.Background(), a, HeartbeatOf{GatewaySeq: 1, Hash: sum(a), Usage: 1,
		Running: 1, Basis: make([]byte, 1<<10)}); err != nil {
		t.Fatalf("a basis that fits: %v", err)
	}
}

// TestAScanLetsTheLockGoBetweenBatches: a scan visits each hold with the
// lease's lock held, at most scanBatch of them between flushes, and flushes
// with the lock let go, between batches and once at the end; gather's result
// is every hold its visit takes, which it joins in those flushes.
func TestAScanLetsTheLockGoBetweenBatches(t *testing.T) {
	l := &Lease{holds: map[string]*hold{}}
	const holds = 3*scanBatch + 5
	for i := range holds {
		auth := fmt.Sprintf("auth-%05d", i)
		l.holds[auth] = &hold{auth: auth, estimate: int64(i % 2)}
	}
	visited, since, flushes := 0, 0, 0
	l.scan(func(h *hold) {
		if l.mu.TryLock() {
			l.mu.Unlock()
			t.Fatal("a hold visited without the lease's lock")
		}
		visited++
		if since++; since > scanBatch {
			t.Fatalf("%d holds visited between flushes", since)
		}
	}, func() {
		if !l.mu.TryLock() {
			t.Fatal("a flush with the lease's lock held")
		}
		l.mu.Unlock()
		flushes, since = flushes+1, 0
	})
	if visited != holds || flushes != holds/scanBatch+1 {
		t.Fatalf("%d of %d holds visited, %d flushes", visited, holds, flushes)
	}
	odd := gather(l, func(h *hold) (string, bool) { return h.auth, h.estimate == 1 })
	var want []string
	for i := 1; i < holds; i += 2 {
		want = append(want, fmt.Sprintf("auth-%05d", i))
	}
	if slices.Sort(odd); !slices.Equal(odd, want) {
		t.Fatalf("gathered %d holds, %d of them the visit's, each once", len(odd), len(want))
	}
}

// TestAHandOffLetsGoDuringAFinalDrain: a lease whose final checkpoint's
// draining write is under way is let go at the hand-off's deadline, not once
// that write has unwound; Stop waits for it.
func TestAHandOffLetsGoDuringAFinalDrain(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := releaseFixture(t)
		begun, hold := make(chan struct{}, 1), make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		defer openHold()
		sp.mu.Lock()
		sp.drainGate, sp.drainBegun, sp.drainHold, sp.drainReturned = make(chan struct{}), begun, hold, make(chan struct{})
		sp.drainCancelled = make(chan struct{})
		sp.mu.Unlock()
		f.lease.Close()
		renew(t, f)
		synctest.Wait()
		select {
		case <-begun: // the final checkpoint acknowledged, its draining write held
		default:
			t.Fatal("the draining write did not begin")
		}
		// The hand-off's manifest is never acknowledged, so its own draining
		// write never begins: the one under way is the final checkpoint's.
		f.log.hold()
		ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
		defer cancel()
		began := time.Now()
		done := make(chan error, 1)
		go func() { done <- f.owner.Handoff(ctx) }()
		time.Sleep(99 * time.Millisecond)
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("the hand-off returned before its deadline: %v", err)
		case <-sp.drainCancelled:
			t.Fatal("the draining write was cancelled before the hand-off's deadline")
		default:
		}
		if _, ok := f.owner.Lease("lease-1"); !ok {
			t.Fatal("the lease was let go before the hand-off's deadline")
		}
		time.Sleep(time.Millisecond)
		synctest.Wait()
		select {
		case err := <-done:
			if !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("the hand-off returned %v, want deadline exceeded", err)
			}
		default:
			t.Fatal("the hand-off waited for a draining write")
		}
		if took := time.Since(began); took != 100*time.Millisecond {
			t.Fatalf("the hand-off waited %v, want 100ms", took)
		}
		if _, ok := f.owner.Lease("lease-1"); ok {
			t.Fatal("the lease held past the hand-off's deadline")
		}
		select {
		case <-sp.drainCancelled:
		default:
			t.Fatal("the hand-off left the draining write running")
		}
		stopped := make(chan struct{})
		go func() {
			f.owner.Stop()
			close(stopped)
		}()
		time.Sleep(time.Minute)
		synctest.Wait()
		select {
		case <-stopped:
			t.Fatal("Stop returned while a draining write ran")
		default:
		}
		openHold()
		synctest.Wait()
		select {
		case <-stopped:
		default:
			t.Fatal("Stop did not return")
		}
		select {
		case <-sp.drainReturned:
		default:
			t.Fatal("Stop returned while a draining write ran")
		}
	})
}

// TestAReleaseSkipsAHoldThatHeartbeated: the release pass rechecks each hold
// as its batch comes, so a hold whose first heartbeat was issued between the
// pass's scan and its batch is not released.
func TestAReleaseSkipsAHoldThatHeartbeated(t *testing.T) {
	endsWithinAMinute(t)
	f, _ := releaseFixture(t)
	f.owner.cfg.AnswerWait = time.Minute
	f.lease.mu.Lock()
	f.lease.allocation = 1 << 40
	f.lease.mu.Unlock()
	var last string
	for range 20 * releaseBatch {
		a, err := f.lease.Admit(Admission{Estimate: 1, Stream: true, Boot: boot, OpenHeartbeat: true})
		if err != nil {
			t.Fatal(err)
		}
		last = max(last, a.Auth)
	}
	f.clock.advance(70 * time.Second)
	// The lease's flusher and shortfall writer take its lock too. While one is
	// woken ahead of the heartbeat and does not run, the pass can take the lock
	// again and again (giveWay), and release the last hold. So both are at rest
	// until the heartbeat is in: the flusher waits for the checkpoint's
	// acknowledgement, which comes then, and the writer for a shortfall.
	f.log.hold()
	f.lease.checkpoint()
	waitFor(t, "the rest of the flusher and the shortfall writer", func() bool {
		return blockedCount("waiter.Wait", "select") > 0 && blockedCount("(*Lease).writeShortfalls", "select") > 0
	})
	beat := make(chan error, 1)
	n, beaten := 0, false // The hook's, which runs under the lease's lock.
	var answered atomic.Bool
	f.log.mu.Lock()
	f.log.onPublish = func(data []byte) {
		if !bytes.Contains(data, []byte(`"kind":"release"`)) {
			hb := bytes.Contains(data, []byte(`"kind":"hb"`))
			if hb && f.log.holding {
				// The flusher goes on beside the pass, as far as this
				// heartbeat: that is acknowledged once the pass is over.
				close(f.log.release)
				f.log.release = make(chan struct{})
			}
			beaten = beaten || hb
			return
		}
		if n++; n == 1 {
			// The first batch is being decided: the last hold, in the last
			// batch, heartbeats as soon as the lease's lock is free.
			go func() {
				_, err := f.lease.Heartbeat(context.Background(), last, HeartbeatOf{GatewaySeq: 1, Hash: sum(last),
					Usage: 1, Running: 1, Basis: []byte("terms")})
				answered.Store(true)
				beat <- err
			}()
		}
		if n%releaseBatch == 1 {
			giveWay(func() bool { return beaten || answered.Load() }, "(*Lease).Heartbeat")
		}
	}
	f.log.mu.Unlock()
	if err := f.owner.Reap(context.Background()); err != nil {
		t.Fatal(err)
	}
	f.log.letGo()
	if err := <-beat; err != nil {
		t.Fatalf("the heartbeat: %v", err)
	}
	if !beaten {
		t.Fatal("no heartbeat was published")
	}
	released := 0
	for _, r := range f.log.records(t, "lease-1") {
		if r.Kind == record.Release {
			released++
			if r.Auth == last {
				t.Fatal("a hold whose heartbeat was issued was released")
			}
		}
	}
	if released != 20*releaseBatch-1 {
		t.Fatalf("%d holds released", released)
	}
}

// TestAHandOffInterruptsARepublish: after a failed publish the flusher
// hands the lease's backlog to its key again a batch at a time, so a
// hand-off whose time is up takes the lease's lock between batches and lets
// the lease go before the rest of the backlog is republished.
func TestAHandOffInterruptsARepublish(t *testing.T) {
	endsWithinAMinute(t)
	f, _ := releaseFixture(t)
	f.lease.mu.Lock()
	f.lease.allocation = 1 << 40
	f.lease.mu.Unlock()
	const holds = 2560
	if republishBatch > holds/10 {
		t.Fatalf("a hand-off waits for %d records at a time to be republished", republishBatch)
	}
	for range holds {
		if _, err := f.lease.Admit(Admission{Estimate: 1, Stream: true, Boot: boot, OpenHeartbeat: true}); err != nil {
			t.Fatal(err)
		}
	}
	f.clock.advance(70 * time.Second)
	f.log.hold()
	reapPass(t, f)
	// The lease's shortfall writer takes its lock too. While it is woken ahead
	// of the hand-off and does not run, the flusher can take the lock again and
	// again (giveWay), and republish the whole backlog. So the writer is at rest
	// before the republish: it waits for a shortfall.
	waitFor(t, "the rest of the shortfall writer", func() bool {
		return blockedCount("(*Lease).writeShortfalls", "select") > 0
	})
	ended, cancel := context.WithCancel(context.Background())
	cancel()
	handedOff := make(chan error, 1)
	var republished atomic.Int64
	var over atomic.Bool
	f.log.mu.Lock()
	f.log.onRepublish = func() { // Runs under the lease's lock.
		n := republished.Add(1)
		if n == 1 {
			go func() { handedOff <- f.owner.Handoff(ended) }()
		}
		if n%republishBatch == 1 {
			giveWay(over.Load, "(*Lease).handoff", "(*Owner).release")
		}
	}
	f.log.mu.Unlock()
	f.log.letGoFailing(errors.New("the publish failed"))
	err := <-handedOff
	afterHandoff := int(republished.Load()) // a batch begun after the lease was let go holds on until over
	over.Store(true)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("a hand-off whose time ran out: %v", err)
	}
	if _, ok := f.owner.Lease("lease-1"); ok {
		t.Fatal("the hand-off kept the lease")
	}
	f.owner.Stop()
	if afterHandoff == 0 || afterHandoff >= holds || afterHandoff%republishBatch != 0 {
		t.Fatalf("republished %d records before the hand-off returned, want whole batches of %d, fewer than %d",
			afterHandoff, republishBatch, holds)
	}
	if n := int(republished.Load()) - afterHandoff; n != 0 {
		t.Fatalf("%d records republished after the lease was let go", n)
	}
}

// TestHandoffFullHeartbeatRoundTripMergeAndOldReader checks the owner's
// hand-off records through record.Decode, record.HoldsDigest, and auditor
// manifest merge (both adding a pair on R1->R2 and clearing a pair on R2->R1),
// including reloading persisted chunk JSON, and confirms that an old reader
// dropping counts/endpoint computes a different HoldsDigest and discards the
// hand-off (while matching a dark-mode hand-off).
func TestHandoffFullHeartbeatRoundTripMergeAndOldReader(t *testing.T) {
	ctx := context.Background()
	c1 := record.Counts{InputTokens: 1, OutputTokens: 2}
	c2 := record.Counts{InputTokens: 3, OutputTokens: 4, ReasoningTokens: 5}

	type legacySnapshot struct {
		GatewaySeq   int64     `json:"gseq"`
		Hash         []byte    `json:"hash"`
		Usage        []byte    `json:"usage"`
		Running      int64     `json:"run"`
		Deadline     time.Time `json:"deadline"`
		ReapDeadline time.Time `json:"reap_deadline,omitzero"`
	}
	type legacyHeldHold struct {
		Auth        string          `json:"a"`
		Estimate    int64           `json:"est"`
		Ceiling     int64           `json:"ceil,omitempty"`
		Deadline    time.Time       `json:"deadline"`
		Boot        []byte          `json:"boot"`
		Snapshot    *legacySnapshot `json:"hb,omitempty"`
		SnapshotSeq int64           `json:"snap,omitempty"`
		Basis       []byte          `json:"basis,omitempty"`
	}
	stripAsOldReader := func(t *testing.T, holdsJSON []byte) ([]record.HeldHold, []byte) {
		t.Helper()
		var old []legacyHeldHold
		if err := json.Unmarshal(holdsJSON, &old); err != nil {
			t.Fatal(err)
		}
		out := make([]record.HeldHold, len(old))
		for i, h := range old {
			hh := record.HeldHold{
				Auth: h.Auth, Estimate: h.Estimate, Ceiling: h.Ceiling,
				Deadline: h.Deadline, Boot: h.Boot, SnapshotSeq: h.SnapshotSeq, Basis: h.Basis,
			}
			if h.Snapshot != nil {
				hh.Snapshot = &record.Snapshot{
					GatewaySeq: h.Snapshot.GatewaySeq, Hash: h.Snapshot.Hash, Usage: h.Snapshot.Usage,
					Running: h.Snapshot.Running, Deadline: h.Snapshot.Deadline, ReapDeadline: h.Snapshot.ReapDeadline,
				}
			}
			out[i] = hh
		}
		stripped, err := json.Marshal(out)
		if err != nil {
			t.Fatal(err)
		}
		return out, stripped
	}

	buildOwner := func(recordFull bool) (*fixture, string, string, string, string, string) {
		sp := newFakeSpanner()
		sp.expiry = start.Add(10 * time.Minute)
		f := newFixture(t, 10000, nil, func(c *Config) {
			c.Spanner, c.Node, c.RenewEvery, c.Window, c.KeyStatus = sp, "owner-1", time.Hour, 30*time.Second, 7
			c.Grace, c.Records = time.Minute, &fakeRecords{}
			c.RecordFullHeartbeat = recordFull
		})
		renew(t, f)
		aKeep := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, aKeep, HeartbeatOf{
			GatewaySeq: 1, Hash: sum("ak1"), Usage: 10, Running: 10, Basis: []byte("t"),
			Counts: c1.Clone(), Endpoint: "ep-1",
		}); err != nil {
			t.Fatal(err)
		}
		bAdd := f.admit(t, 100, true)
		bd1, err := f.lease.Heartbeat(ctx, bAdd, HeartbeatOf{
			GatewaySeq: 1, Hash: sum("ba1"), Usage: 10, Running: 10, Basis: []byte("t"),
		})
		if err != nil {
			t.Fatal(err)
		}
		cClear := f.admit(t, 100, true)
		cd1, err := f.lease.Heartbeat(ctx, cClear, HeartbeatOf{
			GatewaySeq: 1, Hash: sum("cc1"), Usage: 10, Running: 10, Basis: []byte("t"),
			Counts: c1.Clone(), Endpoint: "ep-1",
		})
		if err != nil {
			t.Fatal(err)
		}
		dLegacy := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, dLegacy, HeartbeatOf{
			GatewaySeq: 1, Hash: sum("dl1"), Usage: 5, Running: 5, Basis: []byte("t"),
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := f.lease.Heartbeat(ctx, bAdd, HeartbeatOf{
			GatewaySeq: 2, Hash: sum("ba2"), Usage: 20, Running: 20, Echoed: bd1,
			Counts: c2.Clone(), Endpoint: "ep-2",
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := f.lease.Heartbeat(ctx, cClear, HeartbeatOf{
			GatewaySeq: 2, Hash: sum("cc2"), Usage: 20, Running: 20, Echoed: cd1,
		}); err != nil {
			t.Fatal(err)
		}
		eNone := f.admit(t, 100, true)
		if err := f.owner.Handoff(ctx); err != nil {
			t.Fatal(err)
		}
		return f, aKeep, bAdd, cClear, dLegacy, eNone
	}

	f, aKeep, bAdd, cClear, dLegacy, eNone := buildOwner(true)
	recs := f.log.records(t, "lease-1")
	chunks, manifest := handoffRecords(t, f)
	if len(chunks) != 1 || manifest == nil {
		t.Fatalf("got %d chunks, manifest=%v", len(chunks), manifest != nil)
	}
	dig, err := record.HoldsDigest(chunks[0].Holds)
	if err != nil || !bytes.Equal(dig, manifest.Manifest.HoldsDigest) {
		t.Fatalf("HoldsDigest mismatch: err=%v", err)
	}
	byAuth := map[string]record.HeldHold{}
	for _, h := range chunks[0].Holds {
		byAuth[h.Auth] = h
	}
	checkPair(t, "chunk aKeep", byAuth[aKeep].Snapshot.Counts, byAuth[aKeep].Snapshot.Endpoint, &c1, "ep-1")
	checkPair(t, "chunk bAdd", byAuth[bAdd].Snapshot.Counts, byAuth[bAdd].Snapshot.Endpoint, &c2, "ep-2")
	checkPair(t, "chunk cClear", byAuth[cClear].Snapshot.Counts, byAuth[cClear].Snapshot.Endpoint, nil, "")
	checkPair(t, "chunk dLegacy", byAuth[dLegacy].Snapshot.Counts, byAuth[dLegacy].Snapshot.Endpoint, nil, "")
	if byAuth[eNone].Snapshot != nil {
		t.Fatalf("chunk eNone unexpectedly has snapshot: %+v", byAuth[eNone].Snapshot)
	}

	// Build prior HB1 rows to verify auditor manifest merge (adding and clearing).
	hb1Seq := map[string]int64{}
	for _, r := range recs {
		if r.Kind == record.Heartbeat && r.Snapshot.GatewaySeq == 1 {
			hb1Seq[r.Auth] = r.Seq
		}
	}
	wrappedC1, err := record.EncodeHoldUsage(&record.Snapshot{
		GatewaySeq: 1, Hash: sum("cc1"), Usage: []byte(`{"tokens":10}`), Running: 10,
		Deadline: start.Add(30 * time.Second), Counts: c1.Clone(), Endpoint: "ep-1",
	})
	if err != nil {
		t.Fatal(err)
	}
	priorHolds := []store.HoldRow{
		{
			AuthorizationID: bAdd, Estimate: 100, Deadline: start.Add(30 * time.Second), Boot: boot,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("ba1"),
			SnapshotUsage: []byte(`{"tokens":10}`), RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: hb1Seq[bAdd], Valid: true}, ReapBasis: []byte("t"),
		},
		{
			AuthorizationID: cClear, Estimate: 100, Deadline: start.Add(30 * time.Second), Boot: boot,
			SnapshotSeq: spanner.NullInt64{Int64: 1, Valid: true}, SnapshotHash: sum("cc1"),
			SnapshotUsage: wrappedC1, RunningCharge: spanner.NullInt64{Int64: 10, Valid: true},
			SnapshotOwnerSeq: spanner.NullInt64{Int64: hb1Seq[cClear], Valid: true}, ReapBasis: []byte("t"),
		},
	}
	ref := store.LeaseRef{Workspace: "ws-1", LeaseID: "lease-1"}
	checkMerged := func(t *testing.T, preloadedChunk []byte) {
		t.Helper()
		appliedSeq := chunks[0].Seq - 1
		var storedChunks []store.Chunk
		if preloadedChunk != nil {
			appliedSeq = manifest.Seq - 1
			storedChunks = []store.Chunk{{Seq: chunks[0].Seq, Holds: preloadedChunk}}
		}
		ld := store.Loaded{
			Lease: store.Lease{
				Ref: ref, State: "open", Granted: 10000, Allocation: 10000,
				CommitVersion: 1, AppliedSeq: appliedSeq, Expiry: start.Add(10 * time.Minute),
			},
			Holds:  priorHolds,
			Chunks: storedChunks,
		}
		al, err := auditor.Load(ref, ld, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if err := al.LoadWinners(ld.Lease, nil); err != nil {
			t.Fatal(err)
		}
		if preloadedChunk == nil {
			if out, err := al.Apply(chunks[0], start); err != nil || out != auditor.Applied {
				t.Fatalf("apply chunk: %v %v", out, err)
			}
		}
		if out, err := al.Apply(*manifest, start); err != nil || out != auditor.Applied {
			t.Fatalf("apply manifest: %v %v", out, err)
		}
		req := al.Request()
		if req.HoldsListedSeq == nil || *req.HoldsListedSeq != manifest.Seq {
			t.Fatalf("auditor HoldsListedSeq=%v, want %d after valid manifest", req.HoldsListedSeq, manifest.Seq)
		}
		puts := map[string]store.HoldRow{}
		for _, p := range req.PutHolds {
			puts[p.AuthorizationID] = p
		}
		assertUsage := func(auth, wantUsage string, wantC *record.Counts, wantE string) {
			t.Helper()
			row, ok := puts[auth]
			if !ok {
				t.Fatalf("missing PutHold for %s", auth)
			}
			u, c, ep, err := record.DecodeHoldUsage(row.SnapshotUsage)
			if err != nil {
				t.Fatalf("DecodeHoldUsage(%s): %v", auth, err)
			}
			if string(u) != wantUsage {
				t.Fatalf("%s usage=%q, want %q", auth, u, wantUsage)
			}
			checkPair(t, "merged "+auth, c, ep, wantC, wantE)
		}
		assertUsage(aKeep, `{"tokens":10}`, &c1, "ep-1")
		assertUsage(bAdd, `{"tokens":20}`, &c2, "ep-2")
		assertUsage(cClear, `{"tokens":20}`, nil, "")
		assertUsage(dLegacy, `{"tokens":5}`, nil, "")
		assertUsage(eNone, "", nil, "")
	}
	checkMerged(t, nil)
	holdsJSON, err := json.Marshal(chunks[0].Holds)
	if err != nil {
		t.Fatal(err)
	}
	checkMerged(t, holdsJSON)

	// Old reader drops counts/endpoint -> HoldsDigest fails and manifest is discarded.
	oldHolds, strippedJSON := stripAsOldReader(t, holdsJSON)
	oldDig, err := record.HoldsDigest(oldHolds)
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Equal(oldDig, manifest.Manifest.HoldsDigest) {
		t.Fatal("old reader stripped counts/endpoint yet matched HoldsDigest")
	}
	ldOld := store.Loaded{
		Lease: store.Lease{
			Ref: ref, State: "open", Granted: 10000, Allocation: 10000,
			CommitVersion: 1, AppliedSeq: manifest.Seq - 1, Expiry: start.Add(10 * time.Minute),
		},
		Chunks: []store.Chunk{{Seq: chunks[0].Seq, Holds: strippedJSON}},
	}
	alOld, err := auditor.Load(ref, ldOld, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := alOld.LoadWinners(ldOld.Lease, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := alOld.Apply(*manifest, start); err != nil {
		t.Fatal(err)
	}
	if got := alOld.Request().HoldsListedSeq; got != nil {
		t.Fatalf("auditor listed holds (%d) despite old-reader HoldsDigest mismatch", *got)
	}

	// Control: dark-mode hand-off (with pairs supplied) still matches an old reader.
	fDark, _, _, _, _, _ := buildOwner(false)
	dChunks, dManifest := handoffRecords(t, fDark)
	dJSON, err := json.Marshal(dChunks[0].Holds)
	if err != nil {
		t.Fatal(err)
	}
	dOld, _ := stripAsOldReader(t, dJSON)
	dOldDig, err := record.HoldsDigest(dOld)
	if err != nil || !bytes.Equal(dOldDig, dManifest.Manifest.HoldsDigest) {
		t.Fatalf("dark-mode hand-off failed old-reader HoldsDigest: err=%v", err)
	}
}

// TestAReleasePastTheCutoffDecidesNothing checks that releaseDue issues no
// release record once the lease passes its cutoff.
func TestAReleasePastTheCutoffDecidesNothing(t *testing.T) {
	f, _ := releaseFixture(t)
	if _, err := f.lease.Admit(Admission{Estimate: 40, Stream: true, Boot: boot, OpenHeartbeat: true}); err != nil {
		t.Fatal(err)
	}
	f.clock.advance(10 * time.Minute)
	f.lease.releaseDue(f.clock.Now(), f.owner.cfg.FirstHeartbeat, f.owner.cfg.Grace)
	if ts := terminals(t, f); len(ts) != 0 || f.lease.Books().Open != 1 {
		t.Fatalf("releaseDue past the cutoff decided: terminals=%+v open=%d", ts, f.lease.Books().Open)
	}
}
