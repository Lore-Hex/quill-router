package owner

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"reflect"
	"slices"
	"testing"
	"testing/synctest"
	"time"
	"unsafe"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

func TestTheOwnerKeepsTheWinnersDigest(t *testing.T) {
	ctx := context.Background()
	wantA := []byte{
		0xfb, 0xff, 0xfe, 0x00, 0x01, 0x02, 0x03, 0x04,
		0x05, 0x06, 0x07, 0x08, 0x09, 0x0a, 0x0b, 0x0c,
		0x0d, 0x0e, 0x0f, 0x10, 0x11, 0x12, 0x13, 0x14,
		0x15, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x1b, 0x1c,
	}
	wantB := []byte{
		0x20, 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27,
		0x28, 0x29, 0x2a, 0x2b, 0x2c, 0x2d, 0x2e, 0x2f,
		0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x37,
		0x38, 0x39, 0x3a, 0x3b, 0x3c, 0x3d, 0x3e, 0x3f,
	}
	wantZero := make([]byte, 32)

	f := newFixture(t, 1000, nil)
	settled := f.admit(t, 400, false)
	callerBuf := slices.Clone(wantA)
	out, err := f.lease.Settle(ctx, settled, 250, callerBuf)
	if err != nil || !reflect.DeepEqual(out, Outcome{Kind: record.Settle, Charge: 250, Digest: wantA}) {
		t.Fatalf("winning settle: %+v %v", out, err)
	}
	// Mutating the caller's slice and the returned Outcome must not change what is kept.
	callerBuf[0] ^= 0xff
	out.Digest[0] ^= 0xff

	again, err := f.lease.Settle(ctx, settled, 399, slices.Clone(wantB))
	if err != nil || !reflect.DeepEqual(again, Outcome{Kind: record.Settle, Charge: 250, Digest: wantA}) {
		t.Fatalf("second settle with another digest: %+v %v", again, err)
	}
	refundAfterSettle, err := f.lease.Refund(ctx, settled)
	if err != nil || !reflect.DeepEqual(refundAfterSettle, Outcome{Kind: record.Settle, Charge: 250, Digest: wantA}) {
		t.Fatalf("refund after settle: %+v %v", refundAfterSettle, err)
	}

	// All-zero digest is kept (not dropped as empty).
	zeroAuth := f.admit(t, 100, false)
	out, err = f.lease.Settle(ctx, zeroAuth, 10, slices.Clone(wantZero))
	if err != nil || !bytes.Equal(out.Digest, wantZero) || out.Digest == nil {
		t.Fatalf("zero digest settle: %+v %v", out, err)
	}

	// Refund and release have no digest.
	refunded := f.admit(t, 100, false)
	if out, err := f.lease.Refund(ctx, refunded); err != nil || !reflect.DeepEqual(out, Outcome{Kind: record.Refund}) {
		t.Fatalf("winning refund: %+v %v", out, err)
	}
	if out, err := f.lease.Settle(ctx, refunded, 50, slices.Clone(wantA)); err != nil || !reflect.DeepEqual(out, Outcome{Kind: record.Refund}) {
		t.Fatalf("settle after refund: %+v %v", out, err)
	}

	rf, _ := releaseFixture(t)
	rel, err := rf.lease.Admit(Admission{Estimate: 40, Stream: true, Boot: boot, OpenHeartbeat: true})
	if err != nil {
		t.Fatal(err)
	}
	rf.clock.advance(70 * time.Second)
	reapPass(t, rf)
	if out, err := rf.lease.Settle(ctx, rel.Auth, 20, slices.Clone(wantA)); err != nil || !reflect.DeepEqual(out, Outcome{Kind: record.Release}) {
		t.Fatalf("settle after release: %+v %v", out, err)
	}

	// Reap: both with and without full heartbeat recording, the owner built
	// the reap's full record and keeps its SHA-256 digest.
	for _, full := range []bool{false, true} {
		af, _, rec := adoptFixture(t, func(c *Config) { c.RecordFullHeartbeat = full })
		renew(t, af)
		ra := af.admit(t, 100, true)
		hb := HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 7, Running: 31, Basis: []byte("terms")}
		if full {
			c := record.Counts{InputTokens: 5, OutputTokens: 2}
			hb.Counts, hb.Endpoint = &c, "ep-1"
		}
		if _, err := af.lease.Heartbeat(ctx, ra, hb); err != nil {
			t.Fatalf("full=%t heartbeat: %v", full, err)
		}
		af.clock.advance(90 * time.Second)
		reapPass(t, af)
		keys, bodies := rec.published()
		var reapDigest []byte
		for i, k := range keys {
			if k == ra+"/"+settlelog.FullRecord {
				s := sha256.Sum256(bodies[i])
				reapDigest = s[:]
			}
		}
		if len(reapDigest) != 32 {
			t.Fatalf("full=%t: published record keys %v, missing reap full record", full, keys)
		}
		for _, call := range []string{"settle", "refund"} {
			var got Outcome
			if call == "settle" {
				got, err = af.lease.Settle(ctx, ra, 99, slices.Clone(wantB))
			} else {
				got, err = af.lease.Refund(ctx, ra)
			}
			if err != nil || got.Kind != record.Reap || got.Charge != 31 || !bytes.Equal(got.Digest, reapDigest) {
				t.Fatalf("full=%t %s after reap: got %+v %v, want digest %x", full, call, got, err, reapDigest)
			}
		}
	}

	// Adoption of a drain-log settle keeps the row's digest; a drain-log refund has none.
	bubble.Test(t, func(t *testing.T) {
		af, sp, _ := adoptFixture(t)
		renew(t, af)
		adSettle := af.admit(t, 40, false)
		adRefund := af.admit(t, 40, false)
		rowBuf := slices.Clone(wantA)
		sp.appendRow("lease-1", store.DrainRow{
			AuthorizationID: adSettle, RecordID: "d-settle", Kind: "settle",
			Charge: 30, Estimate: 40, Digest: rowBuf,
		}, start.Add(time.Second))
		sp.appendRow("lease-1", store.DrainRow{
			AuthorizationID: adRefund, RecordID: "d-refund", Kind: "refund",
			Charge: 0, Estimate: 40, Digest: slices.Clone(wantB),
		}, start.Add(2*time.Second))
		af.clock.advance(5 * time.Second)
		renew(t, af)
		synctest.Wait()
		rowBuf[0] ^= 0xff

		if got, err := af.lease.Settle(ctx, adSettle, 40, slices.Clone(wantB)); err != nil ||
			!reflect.DeepEqual(got, Outcome{Kind: record.Settle, Charge: 30, Digest: wantA}) {
			t.Fatalf("settle after adopting drain settle: %+v %v", got, err)
		}
		if got, err := af.lease.Refund(ctx, adSettle); err != nil ||
			!reflect.DeepEqual(got, Outcome{Kind: record.Settle, Charge: 30, Digest: wantA}) {
			t.Fatalf("refund after adopting drain settle: %+v %v", got, err)
		}
		if got, err := af.lease.Settle(ctx, adRefund, 10, slices.Clone(wantA)); err != nil ||
			!reflect.DeepEqual(got, Outcome{Kind: record.Refund}) {
			t.Fatalf("settle after adopting drain refund: %+v %v", got, err)
		}
	})

	// Hand-off and restart: while handedOff is set before release, Lease still
	// answers the settled auth with its digest and rejects open holds. Once
	// Handoff finishes, Lease returns false, a kept handle still answers the
	// settled auth with its digest, and a restarted owner holds no leases.
	hf, hsp := releaseFixture(t)
	hSettled := hf.admit(t, 40, false)
	hOpen := hf.admit(t, 40, false)
	if _, err := hf.lease.Settle(ctx, hSettled, 25, slices.Clone(wantA)); err != nil {
		t.Fatal(err)
	}
	hf.lease.mu.Lock()
	hf.lease.handedOff = true
	hf.lease.mu.Unlock()
	if l, ok := hf.owner.Lease("lease-1"); !ok {
		t.Fatal("lease missing while handedOff before release")
	} else if got, err := l.Settle(ctx, hSettled, 99, slices.Clone(wantB)); err != nil ||
		!reflect.DeepEqual(got, Outcome{Kind: record.Settle, Charge: 25, Digest: wantA}) {
		t.Fatalf("settled auth while handedOff: %+v %v", got, err)
	}
	if _, err := hf.lease.Refund(ctx, hOpen); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("open hold while handedOff: %v, want ErrPastCutoff", err)
	}
	hf.lease.mu.Lock()
	hf.lease.handedOff = false
	hf.lease.mu.Unlock()

	if err := hf.owner.Handoff(ctx); err != nil {
		t.Fatal(err)
	}
	if _, ok := hf.owner.Lease("lease-1"); ok {
		t.Fatal("owner still lists lease after Handoff")
	}
	if got, err := hf.lease.Settle(ctx, hSettled, 99, slices.Clone(wantB)); err != nil ||
		!reflect.DeepEqual(got, Outcome{Kind: record.Settle, Charge: 25, Digest: wantA}) {
		t.Fatalf("kept handle after Handoff: %+v %v", got, err)
	}
	if _, err := hf.lease.Refund(ctx, hOpen); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("open hold on kept handle after Handoff: %v, want ErrPastCutoff", err)
	}
	restarted, err := New(Config{
		Epoch: 4, Skew: 2 * time.Second, AnswerWait: time.Minute, HoldLife: time.Hour,
		HeartbeatEvery: 30 * time.Second, Clock: hf.clock.Now, Enabled: everyWorkspace,
		Spanner: hsp, Node: "owner-1", RenewEvery: time.Hour, Window: 30 * time.Second,
		NewAuthorization: func(string) (string, error) { return "gwa-new", nil },
	}, hf.log)
	if err != nil {
		t.Fatal(err)
	}
	defer restarted.Stop()
	if _, ok := restarted.Lease("lease-1"); ok {
		t.Fatal("restarted owner holds previous lease")
	}
}

func TestADecisionGrowsByNoMoreThanTheDigest(t *testing.T) {
	type before struct {
		kind    record.Kind
		charge  int64
		sent    *sent
		snapSeq int64
		snap    *record.ReapSnapshot
	}
	beforeSize := unsafe.Sizeof(before{})
	afterSize := unsafe.Sizeof(decision{})
	if afterSize < beforeSize || afterSize-beforeSize > record.DigestSize {
		t.Fatalf("decision size grew from %d to %d bytes (delta %d, want <= %d)",
			beforeSize, afterSize, afterSize-beforeSize, record.DigestSize)
	}
	dt := reflect.TypeOf(decision{})
	if dt.NumField() != 6 {
		t.Fatalf("decision has %d fields, want 6", dt.NumField())
	}
	f, ok := dt.FieldByName("digest")
	if !ok || f.Type != reflect.TypeOf([32]byte{}) {
		t.Fatalf("decision.digest field = %+v, want [32]byte", f)
	}
}
