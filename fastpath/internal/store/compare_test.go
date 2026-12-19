package store

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func isolatedCompareStore(t *testing.T) (*Store, *spanner.Client) {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("cmp")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	s, err := New(db, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	return s, db
}

func encodeTestPack(t *testing.T, winners []Winner) []byte {
	t.Helper()
	b, err := json.Marshal(pack{Version: 1, Winners: winners})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func TestDonePacksWindowBoundsAndPaging(t *testing.T) {
	s, db := isolatedCompareStore(t)
	ctx := context.Background()
	start := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	end := time.Date(2026, 10, 14, 12, 10, 0, 0, time.UTC)
	expiry := start.Add(time.Hour)

	muts := []*spanner.Mutation{
		spanner.InsertMap("tr_lease", leaseRow("ws-a", "l-2", expiry)),
		spanner.InsertMap("tr_lease", leaseRow("ws-b", "l-1", expiry)),
		spanner.InsertMap("tr_lease", leaseRow("ws-b", "l-3", expiry)),
	}
	addPack := func(ws, lease string, ver int64, doneAt any, winners []Winner) {
		muts = append(muts, spanner.InsertMap("tr_lease_winners", map[string]any{
			"workspace_id":   ws,
			"lease_id":       lease,
			"commit_version": ver,
			"pack":           encodeTestPack(t, winners),
			"winner_count":   int64(len(winners)),
			"work_done_at":   doneAt,
		}))
	}
	w := func(auth, kind string, charge int64) Winner {
		return Winner{AuthorizationID: auth, Kind: kind, Charge: charge, RecordID: "o1", Work: json.RawMessage(`{"v":1}`)}
	}
	// Outside window or pending.
	addPack("ws-a", "l-2", 1, start.Add(-time.Microsecond), []Winner{w("a-before", "settle", 1)})
	addPack("ws-a", "l-2", 2, nil, []Winner{w("a-pending", "settle", 1)})
	addPack("ws-a", "l-2", 3, end, []Winner{w("a-at-end", "settle", 1)})
	addPack("ws-a", "l-2", 4, end.Add(time.Second), []Winner{w("a-after", "settle", 1)})
	// Inside the window: its exact start, its last microsecond, and four packs
	// of one work_done_at, so that a page ends inside the tie. The later
	// workspace has the smaller lease id, and one lease two versions.
	tie := start.Add(5 * time.Minute)
	addPack("ws-b", "l-3", 1, tie, []Winner{w("a-tie-4", "release", 0)})
	addPack("ws-a", "l-2", 5, start, []Winner{w("a-start", "settle", 10), w("a-start-r", "refund", 0)})
	addPack("ws-b", "l-1", 2, tie, []Winner{w("a-tie-3", "reap", 5)})
	addPack("ws-b", "l-1", 1, tie, []Winner{w("a-tie-2", "settle", 20)})
	addPack("ws-a", "l-2", 7, tie, []Winner{w("a-tie-1", "settle", 25)})
	addPack("ws-a", "l-2", 6, end.Add(-time.Microsecond), []Winner{w("a-last", "settle", 30)})

	if _, err := db.Apply(ctx, muts); err != nil {
		t.Fatal(err)
	}

	wantOrder := []string{
		"ws-a/l-2@5",
		"ws-a/l-2@7",
		"ws-b/l-1@1",
		"ws-b/l-1@2",
		"ws-b/l-3@1",
		"ws-a/l-2@6",
	}
	packBytes := maxDonePackBytes
	t.Cleanup(func() { maxDonePackBytes = packBytes })
	for _, tc := range []struct{ limit, bytes, pages int }{
		{1, packBytes, 7}, {2, packBytes, 4}, {3, packBytes, 3}, {5, packBytes, 2}, {10, packBytes, 1},
		// A page past the bytes ends after the pack that took it there, however
		// few it has, and says there can be more.
		{10, 1, 7},
		{10, len(encodeTestPack(t, []Winner{w("a-start", "settle", 10), w("a-start-r", "refund", 0)})) + 1, 4},
	} {
		limit := tc.limit
		maxDonePackBytes = tc.bytes
		var after *DonePackCursor
		var got []string
		var firstWinners []Winner
		pages := 0
		for {
			page, more, err := s.DonePacks(ctx, start, end, after, limit)
			if err != nil {
				t.Fatalf("limit=%d page=%d: %v", limit, pages, err)
			}
			pages++
			for _, p := range page {
				if p.WorkDoneAt.Location() != time.UTC {
					t.Fatalf("limit=%d: WorkDoneAt location = %v, want UTC", limit, p.WorkDoneAt.Location())
				}
				got = append(got, fmt.Sprintf("%s/%s@%d", p.Ref.Workspace, p.Ref.LeaseID, p.CommitVersion))
				if len(firstWinners) == 0 {
					firstWinners = p.Winners
				}
			}
			if !more {
				break
			}
			last := page[len(page)-1]
			after = &DonePackCursor{WorkDoneAt: last.WorkDoneAt, Ref: last.Ref, CommitVersion: last.CommitVersion}
		}
		if strings.Join(got, ",") != strings.Join(wantOrder, ",") {
			t.Fatalf("limit=%d: got %v, want %v", limit, got, wantOrder)
		}
		if pages != tc.pages {
			t.Fatalf("limit=%d bytes=%d: read %d pages, want %d", limit, tc.bytes, pages, tc.pages)
		}
		if len(firstWinners) != 2 || firstWinners[0].AuthorizationID != "a-start" || firstWinners[0].Charge != 10 ||
			firstWinners[1].AuthorizationID != "a-start-r" || firstWinners[1].Kind != "refund" {
			t.Fatalf("limit=%d: first pack winners = %+v", limit, firstWinners)
		}
	}

	// Argument validation.
	if _, _, err := s.DonePacks(ctx, start, end, nil, 0); err == nil {
		t.Error("expected error for limit 0")
	}
	if _, _, err := s.DonePacks(ctx, time.Time{}, end, nil, 10); err == nil {
		t.Error("expected error for zero start")
	}
	if _, _, err := s.DonePacks(ctx, end, end, nil, 10); err == nil {
		t.Error("expected error for empty window")
	}
	if _, _, err := s.DonePacks(ctx, start, end, &DonePackCursor{WorkDoneAt: start.Add(-time.Second)}, 10); err == nil {
		t.Error("expected error for cursor before start")
	}
	if _, _, err := s.DonePacks(ctx, start, end, &DonePackCursor{WorkDoneAt: end}, 10); err == nil {
		t.Error("expected error for cursor at end")
	}
}

func TestDonePacksRejectsCorruptAndDuplicatePacks(t *testing.T) {
	cases := []struct {
		name  string
		pack  []byte
		count int64
	}{
		{"bad json", []byte("{not-json"), 1},
		{"wrong count", encodeTestPack(t, []Winner{{AuthorizationID: "a1", Kind: "settle", Charge: 1, RecordID: "o1"}}), 2},
		{"duplicate auth", encodeTestPack(t, []Winner{
			{AuthorizationID: "a1", Kind: "settle", Charge: 1, RecordID: "o1"},
			{AuthorizationID: "a1", Kind: "refund", Charge: 0, RecordID: "o2"},
		}), 2},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s, db := isolatedCompareStore(t)
			ctx := context.Background()
			start := time.Date(2026, 10, 14, 13, 0, 0, 0, time.UTC)
			if _, err := db.Apply(ctx, []*spanner.Mutation{
				spanner.InsertMap("tr_lease", leaseRow("ws-1", "l-1", start.Add(time.Hour))),
				spanner.InsertMap("tr_lease_winners", map[string]any{
					"workspace_id": "ws-1", "lease_id": "l-1", "commit_version": int64(1),
					"pack":         encodeTestPack(t, []Winner{{AuthorizationID: "a0", Kind: "settle", Charge: 1, RecordID: "o0"}}),
					"winner_count": int64(1), "work_done_at": start,
				}),
				spanner.InsertMap("tr_lease_winners", map[string]any{
					"workspace_id": "ws-1", "lease_id": "l-1", "commit_version": int64(2),
					"pack": tc.pack, "winner_count": tc.count, "work_done_at": start,
				}),
			}); err != nil {
				t.Fatal(err)
			}
			packs, more, err := s.DonePacks(ctx, start, start.Add(time.Minute), nil, 10)
			if err == nil || more || len(packs) != 1 || packs[0].CommitVersion != 1 {
				t.Fatalf("%s: %+v, %t, %v, want the pack before it and an error", tc.name, packs, more, err)
			}
		})
	}
}

func TestReadCompareBatches(t *testing.T) {
	s, db := isolatedCompareStore(t)
	ctx := context.Background()
	ts := time.Date(2026, 10, 14, 12, 0, 1, 500_000_000, time.UTC)
	term := time.Date(2026, 10, 14, 12, 0, 5, 0, time.UTC)
	digest := bytes.Repeat([]byte{7}, 32)

	if _, err := db.Apply(ctx, []*spanner.Mutation{
		spanner.InsertMap("tr_lease_record", map[string]any{
			"authorization_id": "la-1", "kind": "generation", "workspace_id": "ws-1",
			"lease_id": "l-1", "outcome": "settled", "cost": int64(42), "winner_digest": digest, "boot_binding": []byte("boot-1"),
			"body": []byte(`{"v":1}`),
		}),
		spanner.InsertMap("tr_lease_record", map[string]any{
			"authorization_id": "la-1", "kind": "activity", "workspace_id": "ws-1",
			"lease_id": "l-2", "outcome": "settled", "cost": int64(43), "body": []byte(`{"activity":true}`),
		}),
		spanner.InsertMap("tr_lease_record", map[string]any{
			"authorization_id": "la-2", "kind": "disposition", "workspace_id": "ws-1",
			"lease_id": "l-1", "outcome": "refunded", "body": []byte(`{"disp":true}`),
		}),
		spanner.InsertMap("tr_gateway_authorization", map[string]any{
			"authorization_id": "a-1", "workspace_id": "ws-1", "key_hash": "k-1",
			"model_id": "m", "provider": "p", "usage_type": "Credits", "lease_id": "l-1",
			"estimated_microdollars": int64(100), "settled": true, "created_at": ts,
			"idempotency_fingerprint": "print-1", "pricing_snapshot": `{"v":1}`,
			"terminal_at": term, "finalization_outcome": "settled",
			"finalized_cost_microdollars": int64(42), "gateway_request_id": "rlog_abc",
			"payload": `{"id":"a-1"}`, "reservation_id": "r-1",
			"stage_d_boot_kid": "boot-1", "invocation_nonce": "nonce-1", "finalized_generation_id": "gen-1", "zero_reap_at": term,
		}),
		spanner.InsertMap("tr_gateway_authorization", map[string]any{
			"authorization_id": "a-2", "workspace_id": "ws-1", "key_hash": "k-1",
			"model_id": "m2", "provider": "p2", "usage_type": "BYOK",
			"estimated_microdollars": int64(101), "settled": false, "created_at": ts,
		}),
		spanner.InsertMap("tr_reservation", map[string]any{
			"reservation_id": "r-1", "settled": true, "authorization_id": "a-1", "workspace_id": "ws-1", "key_hash": "k-1",
			"idempotency_scope": "ws-1#k-1#scope", "idempotency_fingerprint": "print-1", "credit_reserved_micro": int64(43),
			"key_reserved_micro": int64(44), "hold_usage_type": "BYOK", "actual_micro": int64(42), "settled_usage_type": "Credits",
		}),
		spanner.InsertMap("tr_reservation", map[string]any{
			"reservation_id": "r-2", "settled": false,
		}),
		spanner.InsertMap("tr_generation", map[string]any{
			"generation_id": "g-1", "workspace_id": "ws-1", "key_hash": "k-1",
			"created_at": ts, "terminal_at": term, "payload": `{"id":"g-1"}`,
		}),
	}); err != nil {
		t.Fatal(err)
	}

	recs, err := s.ReadLeaseRecords(ctx, []string{"la-1", "la-1", "la-2", "la-missing"})
	if err != nil {
		t.Fatal(err)
	}
	if want := (map[string]LeaseRecord{"la-1": {AuthorizationID: "la-1", Kind: "generation",
		Ref: LeaseRef{Workspace: "ws-1", LeaseID: "l-1"}, Outcome: "settled", Cost: spanner.NullInt64{Int64: 42, Valid: true},
		WinnerDigest: digest, BootBinding: []byte("boot-1"), Body: []byte(`{"v":1}`)}}); !reflect.DeepEqual(recs, want) {
		t.Fatalf("ReadLeaseRecords = %v, want %v", recs, want)
	}

	auths, err := s.ReadCompareAuthorizations(ctx, []string{"a-1", "a-2", "a-1", "a-missing"})
	if err != nil {
		t.Fatal(err)
	}
	if len(auths) != 2 {
		t.Fatalf("ReadCompareAuthorizations len = %d, want 2", len(auths))
	}
	wantA1 := CompareAuthRow{
		AuthorizationID:           "a-1",
		WorkspaceID:               "ws-1",
		KeyHash:                   "k-1",
		ReservationID:             spanner.NullString{StringVal: "r-1", Valid: true},
		LeaseID:                   spanner.NullString{StringVal: "l-1", Valid: true},
		ModelID:                   "m",
		Provider:                  "p",
		UsageType:                 "Credits",
		EstimatedMicrodollars:     100,
		CreatedAt:                 ts,
		Settled:                   true,
		IdempotencyFingerprint:    spanner.NullString{StringVal: "print-1", Valid: true},
		PricingSnapshot:           spanner.NullString{StringVal: `{"v":1}`, Valid: true},
		FinalizationOutcome:       spanner.NullString{StringVal: "settled", Valid: true},
		FinalizedCostMicrodollars: spanner.NullInt64{Int64: 42, Valid: true},
		GatewayRequestID:          spanner.NullString{StringVal: "rlog_abc", Valid: true},
		StageDBootKid:             spanner.NullString{StringVal: "boot-1", Valid: true},
		InvocationNonce:           spanner.NullString{StringVal: "nonce-1", Valid: true},
		FinalizedGenerationID:     spanner.NullString{StringVal: "gen-1", Valid: true},
		ZeroReapAt:                spanner.NullTime{Time: term, Valid: true},
		Payload:                   spanner.NullString{StringVal: `{"id":"a-1"}`, Valid: true},
	}
	if auths["a-1"] != wantA1 {
		t.Fatalf("auths[a-1] = %+v, want %+v", auths["a-1"], wantA1)
	}
	if want := (CompareAuthRow{AuthorizationID: "a-2", WorkspaceID: "ws-1", KeyHash: "k-1", ModelID: "m2",
		Provider: "p2", UsageType: "BYOK", EstimatedMicrodollars: 101, CreatedAt: ts}); auths["a-2"] != want {
		t.Fatalf("auths[a-2] = %+v, want unsettled with NULL optionals", auths["a-2"])
	}

	res, err := s.ReadCompareReservations(ctx, []string{"r-1", "r-2", "r-missing"})
	if err != nil {
		t.Fatal(err)
	}
	wantR1 := CompareReservationRow{
		ReservationID:          "r-1",
		AuthorizationID:        spanner.NullString{StringVal: "a-1", Valid: true},
		WorkspaceID:            spanner.NullString{StringVal: "ws-1", Valid: true},
		KeyHash:                spanner.NullString{StringVal: "k-1", Valid: true},
		IdempotencyScope:       spanner.NullString{StringVal: "ws-1#k-1#scope", Valid: true},
		IdempotencyFingerprint: spanner.NullString{StringVal: "print-1", Valid: true},
		CreditReservedMicro:    spanner.NullInt64{Int64: 43, Valid: true},
		KeyReservedMicro:       spanner.NullInt64{Int64: 44, Valid: true},
		HoldUsageType:          spanner.NullString{StringVal: "BYOK", Valid: true},
		Settled:                true,
		ActualMicro:            spanner.NullInt64{Int64: 42, Valid: true},
		SettledUsageType:       spanner.NullString{StringVal: "Credits", Valid: true},
	}
	if len(res) != 2 || res["r-1"] != wantR1 || res["r-2"] != (CompareReservationRow{ReservationID: "r-2"}) {
		t.Fatalf("ReadCompareReservations = %+v", res)
	}

	gens, err := s.ReadCompareGenerations(ctx, []string{"g-1", "g-missing"})
	if err != nil {
		t.Fatal(err)
	}
	wantG1 := CompareGenerationRow{
		GenerationID: "g-1",
		WorkspaceID:  "ws-1",
		KeyHash:      "k-1",
		CreatedAt:    ts,
		Payload:      `{"id":"g-1"}`,
	}
	if len(gens) != 1 || gens["g-1"] != wantG1 || gens["g-1"].CreatedAt.Location() != time.UTC {
		t.Fatalf("ReadCompareGenerations = %+v", gens)
	}

	// Empty inputs and batch limit enforcement.
	if m, err := s.ReadLeaseRecords(ctx, nil); err != nil || m != nil {
		t.Fatalf("empty ReadLeaseRecords: %v, %v", m, err)
	}
	if m, err := s.ReadCompareAuthorizations(ctx, nil); err != nil || m != nil {
		t.Fatalf("empty ReadCompareAuthorizations: %v, %v", m, err)
	}
	if m, err := s.ReadCompareReservations(ctx, nil); err != nil || m != nil {
		t.Fatalf("empty ReadCompareReservations: %v, %v", m, err)
	}
	if m, err := s.ReadCompareGenerations(ctx, nil); err != nil || m != nil {
		t.Fatalf("empty ReadCompareGenerations: %v, %v", m, err)
	}
	tooMany := make([]string, MaxCompareBatch+1)
	if _, err := s.ReadLeaseRecords(ctx, tooMany); err == nil {
		t.Error("ReadLeaseRecords accepted over MaxCompareBatch")
	}
	if _, err := s.ReadCompareAuthorizations(ctx, tooMany); err == nil {
		t.Error("ReadCompareAuthorizations accepted over MaxCompareBatch")
	}
	if _, err := s.ReadCompareReservations(ctx, tooMany); err == nil {
		t.Error("ReadCompareReservations accepted over MaxCompareBatch")
	}
	if _, err := s.ReadCompareGenerations(ctx, tooMany); err == nil {
		t.Error("ReadCompareGenerations accepted over MaxCompareBatch")
	}
}

func TestCompareStoreIsReadOnlyStrongAndLowPriority(t *testing.T) {
	b, err := os.ReadFile("compare.go")
	if err != nil {
		t.Fatal(err)
	}
	src := string(b)
	for _, forbidden := range []string{"ReadWriteTransaction", ".Apply(", "BufferWrite", "BatchUpdate",
		"spanner.Insert", "spanner.Update", "spanner.Delete", "TimestampBound", "Staleness",
		"INSERT ", "UPDATE ", "DELETE "} {
		if strings.Contains(src, forbidden) {
			t.Errorf("compare.go contains forbidden token %q", forbidden)
		}
	}
	if got := strings.Count(src, "s.client.Single()"); got != 5 {
		t.Errorf("compare.go calls s.client.Single() %d times, want 5", got)
	}
	if got := strings.Count(src, "lowPriority"); got != 5 {
		t.Errorf("compare.go sets lowPriority %d times, want 5", got)
	}
}

func TestSettleWork(t *testing.T) {
	digest := bytes.Repeat([]byte{7}, record.DigestSize)
	stated := base64.StdEncoding.EncodeToString(digest)
	origin := record.SettleOrigin{Origin: "sync", PublishBegan: time.Date(2026, 10, 14, 12, 0, 1, 2, time.UTC),
		PublishAcked: time.Date(2026, 10, 14, 12, 0, 2, 0, time.UTC)}
	whole := `{"v":1,"est":100,"digest":"` + stated + `","origin":"sync","began":"2026-10-14T12:00:01.000000002Z",` +
		`"acked":"2026-10-14T12:00:02Z"}`
	for work, want := range map[string]record.SettleOrigin{
		whole: origin,
		`{"v":1,"est":100,"digest":"` + stated + `"}`: {},
	} {
		got, held, from, err := SettleWork([]byte(work))
		if err != nil || !bytes.Equal(got, digest) || held != 100 || from != want {
			t.Errorf("SettleWork(%s) = %x, %d, %+v, %v", work, got, held, from, err)
		}
	}
	// Whatever is wrong is an error. The digest is known all the same, if it is
	// the only one of work of version 1.
	for known, changes := range map[bool][][2]string{
		false: {
			{`"v":1`, `"v":2`}, {`"v":1,`, ``}, {`"v":1`, `"v":1,"v":1`}, {`"v":1`, `"V":1,"v":1`}, {`"v":1`, `"v":null`}, {`"v":1`, `"v":"1"`},
			{stated, "AAAA"}, {`"` + stated + `"`, "7"}, {`"` + stated + `"`, "null"}, {`"digest":`, `"digests":`},
			{`"digest":`, `"digest":"AAAA","digest":`}, {`"digest":`, `"digest":null,"digest":`}, {`"digest":`, `"DIGEST":"AAAA","digest":`},
			{`"digest":`, `"dige\u017ft":"AAAA","digest":`}, {`}`, `}{}`}, {`}`, ``}, {`{`, `[`},
		},
		true: {
			{`"est":100,`, ``}, {`"est":100`, `"est":"100"`}, {`"est":100`, `"est":-1`}, {`"est":100`, `"est":1.5`}, {`"est":100`, `"est":null`},
			{`"est":100`, `"est":100,"est":100`}, {`"digest":`, `"Digest":`}, {`"v":1`, `"V":1`},
			{`"began":"2026-10-14T12:00:01.000000002Z"`, `"began":"noon"`},
			{`"began":"2026-10-14T12:00:01.000000002Z"`, `"began":"0001-01-01T00:00:00Z"`},
			{`"began":`, `"Began":`}, {`"began":`, `"began":"2026-10-14T12:00:00Z","began":`},
			{`,"acked":"2026-10-14T12:00:02Z"`, ``}, {`"began":"2026-10-14T12:00:01.000000002Z",`, ``},
			{`"acked":"2026-10-14T12:00:02Z"`, `"acked":"2026-10-14T12:00:01.000000001Z"`},
			{`"acked":"2026-10-14T12:00:02Z"`, `"acked":null`}, {`"origin":"sync"`, `"origin":"Sync"`},
			{`"origin":"sync"`, `"origin":""`}, {`"origin":"sync"`, `"origin":null`}, {`"acked":`, `"ACKED":`}, {`"origin":`, `"Origin":`},
			{`"began":"2026-10-14T12:00:01.000000002Z","acked":`, `"Began":"2026-10-14T12:00:01.000000002Z","Acked":`},
		},
	} {
		for _, change := range changes {
			if strings.Count(whole, change[0]) != 1 {
				t.Fatalf("%s is not once in %s", change[0], whole)
			}
			work := strings.Replace(whole, change[0], change[1], 1)
			got, held, from, err := SettleWork([]byte(work))
			if err == nil || held != 0 || !from.Zero() || bytes.Equal(got, digest) != known || got != nil != known {
				t.Errorf("SettleWork(%s) = %x, %d, %+v, %v, want an error and the digest: %t", work, got, held, from, err, known)
			}
		}
	}
}
