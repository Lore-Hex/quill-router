package store

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func insertBackfillPair(t *testing.T, db *spanner.Client, resID, authID, ws string, resSettled, authSettled bool,
	expiresAt, resCreatedAt *time.Time, authCreatedAt time.Time, leaseID, payload *string) {
	t.Helper()
	res := map[string]any{
		"reservation_id":   resID,
		"workspace_id":     ws,
		"key_hash":         "kh",
		"credit_shard":     int64(0),
		"authorization_id": authID,
		"settled":          resSettled,
	}
	if expiresAt != nil {
		res["expires_at"] = *expiresAt
	}
	if resCreatedAt != nil {
		res["created_at"] = *resCreatedAt
	}
	auth := map[string]any{
		"authorization_id":       authID,
		"workspace_id":           ws,
		"key_hash":               "kh",
		"reservation_id":         resID,
		"model_id":               "m",
		"provider":               "p",
		"usage_type":             "Credits",
		"estimated_microdollars": int64(1),
		"settled":                authSettled,
		"created_at":             authCreatedAt,
	}
	if leaseID != nil {
		auth["lease_id"] = *leaseID
	}
	if payload != nil {
		auth["payload"] = *payload
	}
	if _, err := db.Apply(context.Background(), []*spanner.Mutation{
		spanner.InsertMap("tr_reservation", res),
		spanner.InsertMap("tr_gateway_authorization", auth),
	}); err != nil {
		t.Fatal(err)
	}
}

func authLeaseIDOn(t *testing.T, db *spanner.Client, authID string) spanner.NullString {
	t.Helper()
	row, err := db.Single().ReadRow(context.Background(), "tr_gateway_authorization", spanner.Key{authID}, []string{"lease_id"})
	if err != nil {
		t.Fatal(err)
	}
	var lid spanner.NullString
	if err := row.Column(0, &lid); err != nil {
		t.Fatal(err)
	}
	return lid
}

func envelopePayloadWithKey(authID, resID, ws, keyHash, env string) *string {
	b, err := json.Marshal(map[string]any{
		"id":                    authID,
		"workspace_id":          ws,
		"key_hash":              keyHash,
		"credit_reservation_id": resID,
		"fastpath_envelope":     env,
	})
	if err != nil {
		panic(err)
	}
	s := string(b)
	return &s
}

func envelopePayload(authID, resID, ws, env string) *string {
	return envelopePayloadWithKey(authID, resID, ws, "kh", env)
}

func envelopePayloadWithEOL(authID, resID, ws, env, eol string) *string {
	b, err := json.Marshal(map[string]any{
		"id":                    authID,
		"workspace_id":          ws,
		"key_hash":              "kh",
		"credit_reservation_id": resID,
		"fastpath_envelope":     env,
		"fastpath_end_of_life":  eol,
	})
	if err != nil {
		panic(err)
	}
	s := string(b)
	return &s
}

func strPtr(s string) *string { return &s }

func mustHoldAuthID(t *testing.T, leaseID string) string {
	t.Helper()
	id, err := NewAuthorizationID(leaseID)
	if err != nil {
		t.Fatal(err)
	}
	return id
}

func testHoldAuthFor(leaseID, seed string) string {
	sum := sha256.Sum256([]byte(leaseID + "\x00" + seed))
	return authorizationPrefix + leaseID + base64.RawURLEncoding.EncodeToString(sum[:16])
}

var testDefaultEndOfLife = time.Date(2026, 12, 15, 14, 0, 0, 0, time.UTC)

func testEnv(tag, ws, leaseID, seed string) string {
	return tag + "|" + ws + "|" + leaseID + "|" + testHoldAuthFor(leaseID, seed)
}

func testEnvWithEOL(tag, ws, leaseID, seed string, eol time.Time) string {
	return testEnv(tag, ws, leaseID, seed) + "|" + eol.UTC().Format(time.RFC3339Nano)
}

// testOpener accepts synthetic sealed strings "<tag>|<ws>|<lease>" (deriving a
// matching owner hold authorization id and testDefaultEndOfLife),
// "<tag>|<ws>|<lease>|<holdAuth>" (returning holdAuth verbatim so tests can
// inject an inconsistent envelope), or "<tag>|<ws>|<lease>|<holdAuth>|<eol>"
// (RFC 3339 nano timestamp), standing in for frontdoor.OpenWith without
// importing frontdoor.
func testOpener(accepted ...string) OpenEnvelopeFunc {
	return func(sealed string) (string, string, string, time.Time, bool) {
		parts := strings.Split(sealed, "|")
		if len(parts) < 3 || len(parts) > 5 || !slices.Contains(accepted, parts[0]) || parts[1] == "" || parts[2] == "" {
			return "", "", "", time.Time{}, false
		}
		holdAuth := authorizationPrefix + parts[2] + strings.Repeat("A", leaseIDLength)
		if len(parts) >= 4 {
			holdAuth = parts[3]
		}
		eol := testDefaultEndOfLife
		if len(parts) == 5 {
			var err error
			eol, err = time.Parse(time.RFC3339Nano, parts[4])
			if err != nil {
				return "", "", "", time.Time{}, false
			}
		}
		return parts[1], parts[2], holdAuth, eol, true
	}
}

func interceptedStore(t *testing.T, prefix string,
	onUnary func(ctx context.Context, method string, req any, invoke func() error) error,
	onSend func(ctx context.Context, method string, msg any) error) (*Store, *spanner.Client, *spanner.Client) {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	dbName := storetest.UniqueID(prefix)[:20]
	rawDB, err := emulator.Database(ctx, dbName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(rawDB.Close)
	client, err := emulator.Client(ctx, dbName,
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(func(ictx context.Context, method string, req, reply any,
			cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
			invoke := func() error { return invoker(ictx, method, req, reply, cc, opts...) }
			if onUnary != nil {
				return onUnary(ictx, method, req, invoke)
			}
			return invoke()
		})),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(storetest.FaultStreamInterceptor(onSend))))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	return s, rawDB, client
}

func TestScanOpenReservationUnreadableCreatedAt(t *testing.T) {
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	exp := checkedAt.Add(time.Hour)
	badRow, err := spanner.NewRow(
		[]string{"reservation_id", "expires_at", "authorization_id", "created_at", "workspace_id", "key_hash"},
		[]any{"r-1", exp, "a-1", "not-a-timestamp", "ws-1", "kh"},
	)
	if err != nil {
		t.Fatal(err)
	}
	r, err := scanOpenReservation(badRow)
	if err != nil {
		t.Fatalf("scanOpenReservation returned error instead of flagging createdAtBad: %v", err)
	}
	if !r.createdAtBad || r.createdAt.Valid || !reservationLate(r, checkedAt) ||
		!r.workspaceID.Valid || r.workspaceID.StringVal != "ws-1" ||
		!r.keyHash.Valid || r.keyHash.StringVal != "kh" {
		t.Fatalf("unreadable created_at did not count as late: %+v", r)
	}
}

func TestBackfillLeaseIDsValidation(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	if _, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{OpenEnvelope: testOpener("cur")}); err == nil {
		t.Fatal("zero checked-at was accepted")
	}
	if _, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{CheckedAt: checkedAt}); err == nil {
		t.Fatal("nil envelope opener was accepted")
	}
	if _, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{CheckedAt: checkedAt, OpenEnvelope: testOpener("cur"), PageSize: -1}); err == nil {
		t.Fatal("negative page size was accepted")
	}
	if _, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{CheckedAt: checkedAt, OpenEnvelope: testOpener("cur"), TxnTimeout: -time.Second}); err == nil {
		t.Fatal("negative txn timeout was accepted")
	}
}

func TestBackfillLeaseIDsBehaviorAndDryRun(t *testing.T) {
	s, db := ownStore(t, "bfbehav")
	ctx := context.Background()
	ws := "ws-bf"
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	retiredAt := checkedAt.Add(-2 * time.Hour)

	openLease := NewLeaseID()
	acceptedLease := NewLeaseID()
	existingLease := NewLeaseID()
	retiredLease := NewLeaseID()
	lateRetiredLease := NewLeaseID()
	goneLease := NewLeaseID()
	otherHoldAuth := mustHoldAuthID(t, acceptedLease)

	seedLeaseOn(t, db, ws, openLease, nil, nil)
	seedLeaseOn(t, db, ws, acceptedLease, nil, nil)
	seedLeaseOn(t, db, ws, existingLease, nil, nil)
	seedLeaseOn(t, db, ws, retiredLease, &retiredAt, nil)
	seedLeaseOn(t, db, ws, lateRetiredLease, &retiredAt, nil)

	// Leased row missing lease_id (current key, reservation committed before checkedAt).
	insertBackfillPair(t, db, "r-01", "a-open", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-open", "r-01", ws, testEnv("cur", ws, openLease, "a-open")))
	// Leased row opened by accepted (previous) key.
	insertBackfillPair(t, db, "r-02", "a-prev", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-prev", "r-02", ws, "prev|"+ws+"|"+acceptedLease))
	// Row already carrying lease_id matching its envelope: untouched, even after checkedAt.
	insertBackfillPair(t, db, "r-03", "a-already", ws, false, false, &exp, &after, after, &existingLease,
		envelopePayload("a-already", "r-03", ws, "cur|"+ws+"|"+existingLease))
	// Unleased rows: absent field, explicit null, and NULL payload.
	insertBackfillPair(t, db, "r-04", "a-unleased-1", ws, false, false, &exp, &before, before, nil, strPtr(`{"id":"a-unleased-1"}`))
	insertBackfillPair(t, db, "r-05", "a-unleased-2", ws, false, false, &exp, &before, before, nil, strPtr(`{"fastpath_envelope":null}`))
	insertBackfillPair(t, db, "r-06", "a-unleased-3", ws, false, false, &exp, &before, before, nil, nil)
	// Settled rows: reservation settled, and orphaned open reservation with settled auth.
	insertBackfillPair(t, db, "r-07", "a-settled-both", ws, true, true, &exp, &before, before, nil,
		envelopePayload("a-settled-both", "r-07", ws, "cur|"+ws+"|"+openLease))
	insertBackfillPair(t, db, "r-08", "a-settled-auth", ws, false, true, &exp, &before, before, nil,
		envelopePayload("a-settled-auth", "r-08", ws, "cur|"+ws+"|"+openLease))
	// Two rows under the same retired-not-deleted lease (distinct owner holds).
	insertBackfillPair(t, db, "r-09", "a-ret-1", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-ret-1", "r-09", ws, testEnv("cur", ws, retiredLease, "a-ret-1")))
	insertBackfillPair(t, db, "r-10", "a-ret-2", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-ret-2", "r-10", ws, testEnv("cur", ws, retiredLease, "a-ret-2")))
	// Lease already gone.
	insertBackfillPair(t, db, "r-11", "a-gone", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-gone", "r-11", ws, "cur|"+ws+"|"+goneLease))
	// Envelope no key opens, wrong workspace, malformed payload, non-string envelope, inconsistent hold auth.
	insertBackfillPair(t, db, "r-12", "a-bad-key", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-bad-key", "r-12", ws, "unknown|"+ws+"|"+openLease))
	insertBackfillPair(t, db, "r-13", "a-bad-ws", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-bad-ws", "r-13", ws, "cur|other-ws|"+openLease))
	insertBackfillPair(t, db, "r-14", "a-bad-json", ws, false, false, &exp, &before, before, nil, strPtr(`{not-json`))
	insertBackfillPair(t, db, "r-15", "a-bad-type", ws, false, false, &exp, &before, before, nil,
		strPtr(`{"id":"a-bad-type","workspace_id":"ws-bf","key_hash":"kh","credit_reservation_id":"r-15","fastpath_envelope":123}`))
	insertBackfillPair(t, db, "r-20", "a-bad-hold-auth", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-bad-hold-auth", "r-20", ws, "cur|"+ws+"|"+openLease+"|"+otherHoldAuth))
	insertBackfillPair(t, db, "r-21", "a-syn-hold-auth", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-syn-hold-auth", "r-21", ws, "cur|"+ws+"|"+openLease+"|hold-"+openLease))
	// Late rows (at checkedAt, after checkedAt, NULL reservation created_at, and late under a retired lease):
	// listed and left untouched in dry run and apply alike.
	insertBackfillPair(t, db, "r-16", "a-at-check", ws, false, false, &exp, &checkedAt, before, nil,
		envelopePayload("a-at-check", "r-16", ws, testEnv("cur", ws, openLease, "a-at-check")))
	insertBackfillPair(t, db, "r-17", "a-after-check", ws, false, false, &exp, &after, before, nil,
		envelopePayload("a-after-check", "r-17", ws, testEnv("cur", ws, openLease, "a-after-check")))
	insertBackfillPair(t, db, "r-18", "a-null-res-ts", ws, false, false, &exp, nil, before, nil,
		envelopePayload("a-null-res-ts", "r-18", ws, testEnv("cur", ws, openLease, "a-null-res-ts")))
	insertBackfillPair(t, db, "r-19", "a-late-retired", ws, false, false, &exp, &after, before, nil,
		envelopePayload("a-late-retired", "r-19", ws, "cur|"+ws+"|"+lateRetiredLease))

	wantUnopenable := []string{"a-bad-hold-auth", "a-bad-json", "a-bad-key", "a-bad-type", "a-bad-ws", "a-syn-hold-auth"}
	wantAfter := []string{"a-after-check", "a-at-check", "a-late-retired", "a-null-res-ts"}

	opts := LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        false,
		PageSize:     3,
		OpenEnvelope: testOpener("cur", "prev"),
	}
	dry, err := s.BackfillLeaseIDs(ctx, opts)
	if err != nil {
		t.Fatal(err)
	}
	if dry.Applied || dry.Refused || dry.ReadAt.IsZero() || dry.Written != 0 || dry.RetirementsCleared != 0 {
		t.Fatalf("dry run reported writes or refusal: %+v", dry)
	}
	if dry.WouldWrite != 4 || dry.WouldClearRetirements != 1 {
		t.Fatalf("dry run counts: %+v, want would_write=4 would_clear=1", dry)
	}
	if dry.AlreadySet != 1 || dry.Unleased != 3 || dry.SettledOrMissing != 1 || dry.ReservationsScanned != 20 {
		t.Fatalf("dry run scan counts: %+v", dry)
	}
	if !slices.Equal(dry.MissingLeaseIDs, []string{"a-gone"}) {
		t.Fatalf("dry missing lease ids: %v", dry.MissingLeaseIDs)
	}
	if !slices.Equal(dry.UnopenableIDs, wantUnopenable) {
		t.Fatalf("dry unopenable ids: %v, want %v", dry.UnopenableIDs, wantUnopenable)
	}
	if !slices.Equal(dry.AfterCheckedAtIDs, wantAfter) || len(dry.LinkageMismatchIDs) != 0 {
		t.Fatalf("dry after_checked_at=%v linkage_mismatch=%v, want %v []", dry.AfterCheckedAtIDs, dry.LinkageMismatchIDs, wantAfter)
	}
	for _, id := range []string{"a-open", "a-prev", "a-ret-1", "a-ret-2", "a-at-check", "a-after-check", "a-null-res-ts", "a-late-retired"} {
		if got := authLeaseIDOn(t, db, id); got.Valid {
			t.Fatalf("dry run wrote lease_id on %s: %v", id, got)
		}
	}
	if got := leaseRetireAt(t, db, LeaseRef{Workspace: ws, LeaseID: retiredLease}); !got.Valid {
		t.Fatal("dry run cleared retire_at")
	}
	if got := leaseRetireAt(t, db, LeaseRef{Workspace: ws, LeaseID: lateRetiredLease}); !got.Valid {
		t.Fatal("dry run cleared late lease retire_at")
	}

	// Apply writes only the 4 pre-check rows and clears only retiredLease.
	opts.Apply = true
	res, err := s.BackfillLeaseIDs(ctx, opts)
	if err != nil {
		t.Fatal(err)
	}
	if !res.Applied || res.Refused || res.ReadAt.IsZero() || res.Written != 4 || res.WouldWrite != 0 ||
		res.RetirementsCleared != 1 || res.WouldClearRetirements != 0 {
		t.Fatalf("apply counts: %+v", res)
	}
	if !slices.Equal(res.MissingLeaseIDs, []string{"a-gone"}) ||
		!slices.Equal(res.UnopenableIDs, wantUnopenable) ||
		!slices.Equal(res.AfterCheckedAtIDs, wantAfter) ||
		len(res.LinkageMismatchIDs) != 0 {
		t.Fatalf("apply lists: %+v", res)
	}

	wantSet := map[string]string{
		"a-open":    openLease,
		"a-prev":    acceptedLease,
		"a-already": existingLease,
		"a-ret-1":   retiredLease,
		"a-ret-2":   retiredLease,
	}
	for id, want := range wantSet {
		got := authLeaseIDOn(t, db, id)
		if !got.Valid || got.StringVal != want {
			t.Fatalf("%s lease_id = %v, want %q", id, got, want)
		}
	}
	for _, id := range []string{"a-unleased-1", "a-unleased-2", "a-unleased-3", "a-settled-both", "a-settled-auth",
		"a-gone", "a-bad-key", "a-bad-ws", "a-bad-json", "a-bad-type", "a-bad-hold-auth", "a-syn-hold-auth",
		"a-at-check", "a-after-check", "a-null-res-ts", "a-late-retired"} {
		if got := authLeaseIDOn(t, db, id); got.Valid {
			t.Fatalf("%s should remain untouched, got lease_id=%q", id, got.StringVal)
		}
	}
	if got := leaseRetireAt(t, db, LeaseRef{Workspace: ws, LeaseID: retiredLease}); got.Valid {
		t.Fatalf("retired lease still has retire_at: %v", got)
	}
	if got := leaseRetireAt(t, db, LeaseRef{Workspace: ws, LeaseID: lateRetiredLease}); !got.Valid {
		t.Fatal("late row's retired lease had retire_at cleared")
	}
	// The cleared closed lease is now back in ScanUnretired and kept by its open rows.
	unret, err := s.ScanUnretired(ctx, LeaseRef{}, 10)
	if err != nil || !slices.Equal(unret, []LeaseRef{{Workspace: ws, LeaseID: retiredLease}}) {
		t.Fatalf("ScanUnretired after backfill: %+v %v", unret, err)
	}
	if rr, err := s.RetireLease(ctx, LeaseRef{Workspace: ws, LeaseID: retiredLease}); err != nil || rr.Outcome != RetireOpenRow {
		t.Fatalf("RetireLease after backfill: %+v %v", rr, err)
	}

	// Second run writes nothing and still reports all 4 late rows (never turned into AlreadySet).
	again, err := s.BackfillLeaseIDs(ctx, opts)
	if err != nil {
		t.Fatal(err)
	}
	if again.Written != 0 || again.RetirementsCleared != 0 || again.AlreadySet != 5 || !slices.Equal(again.AfterCheckedAtIDs, wantAfter) {
		t.Fatalf("second run: %+v", again)
	}
	if !slices.Equal(again.MissingLeaseIDs, []string{"a-gone"}) || !slices.Equal(again.UnopenableIDs, wantUnopenable) || len(again.LinkageMismatchIDs) != 0 {
		t.Fatalf("second run unresolved lists: %+v", again)
	}
}

func TestBackfillLeaseIDsUsesReservationCommitTimeNotAuthTime(t *testing.T) {
	s, db := ownStore(t, "bftime")
	ctx := context.Background()
	ws := "ws-time"
	lease := NewLeaseID()
	seedLeaseOn(t, db, ws, lease, nil, nil)
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Second)
	after := checkedAt.Add(time.Second)
	exp := checkedAt.Add(time.Hour)

	// Auth sampled early, reservation committed late -> late, untouched.
	insertBackfillPair(t, db, "r-skew-late", "a-skew-late", ws, false, false, &exp, &after, before, nil,
		envelopePayload("a-skew-late", "r-skew-late", ws, testEnv("cur", ws, lease, "a-skew-late")))
	// Auth sampled early, reservation committed exactly at checkedAt -> late, untouched.
	insertBackfillPair(t, db, "r-skew-at", "a-skew-at", ws, false, false, &exp, &checkedAt, before, nil,
		envelopePayload("a-skew-at", "r-skew-at", ws, testEnv("cur", ws, lease, "a-skew-at")))
	// Auth sampled with skewed future clock, reservation committed before checkedAt -> written.
	insertBackfillPair(t, db, "r-skew-early", "a-skew-early", ws, false, false, &exp, &before, checkedAt.Add(5*time.Minute), nil,
		envelopePayload("a-skew-early", "r-skew-early", ws, testEnv("cur", ws, lease, "a-skew-early")))
	// Reservation created_at is NULL -> late, untouched.
	insertBackfillPair(t, db, "r-null-res", "a-null-res", ws, false, false, &exp, nil, before, nil,
		envelopePayload("a-null-res", "r-null-res", ws, testEnv("cur", ws, lease, "a-null-res")))

	wantLate := []string{"a-null-res", "a-skew-at", "a-skew-late"}
	dry, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        false,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if dry.WouldWrite != 1 || !slices.Equal(dry.AfterCheckedAtIDs, wantLate) || len(dry.LinkageMismatchIDs) != 0 {
		t.Fatalf("dry run: %+v", dry)
	}

	res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        true,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.Written != 1 || !slices.Equal(res.AfterCheckedAtIDs, wantLate) || len(res.LinkageMismatchIDs) != 0 {
		t.Fatalf("apply: %+v", res)
	}
	if got := authLeaseIDOn(t, db, "a-skew-early"); !got.Valid || got.StringVal != lease {
		t.Fatalf("a-skew-early lease_id = %v, want %q", got, lease)
	}
	for _, id := range wantLate {
		if got := authLeaseIDOn(t, db, id); got.Valid {
			t.Fatalf("%s should remain untouched, got %v", id, got)
		}
	}
}

func TestBackfillLeaseIDsRefusesFutureCheckedAt(t *testing.T) {
	s, db := ownStore(t, "bffut")
	ctx := context.Background()
	ws := "ws-fut"
	lease := NewLeaseID()
	seedLeaseOn(t, db, ws, lease, nil, nil)
	past := time.Date(2026, 10, 19, 11, 0, 0, 0, time.UTC)
	exp := past.Add(time.Hour)
	future := time.Now().UTC().Add(time.Hour)

	// Phase 1 empty, Phase 2 has a row: refused before processing Phase 2.
	insertBackfillPair(t, db, "r-t1", "a-t1", ws, false, false, &exp, &past, past, nil,
		envelopePayload("a-t1", "r-t1", ws, testEnv("cur", ws, lease, "a-t1")))
	res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    future,
		Apply:        true,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if !res.Refused || res.RefusedReason == "" || res.ReadAt.IsZero() || !res.CheckedAt.After(res.ReadAt) ||
		res.Written != 0 || res.ReservationsScanned != 0 {
		t.Fatalf("expected refusal on future checked-at (empty phase 1): %+v", res)
	}
	if got := authLeaseIDOn(t, db, "a-t1"); got.Valid {
		t.Fatalf("refused pass wrote a-t1: %v", got)
	}

	// Phase 1 non-empty: refused before reading/writing page 1's rows.
	insertBackfillPair(t, db, "r-n1", "a-n1", ws, false, false, nil, &past, past, nil,
		envelopePayload("a-n1", "r-n1", ws, testEnv("cur", ws, lease, "a-n1")))
	res2, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    future,
		Apply:        true,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if !res2.Refused || res2.Written != 0 || res2.ReservationsScanned != 0 {
		t.Fatalf("expected refusal on future checked-at (non-empty phase 1): %+v", res2)
	}
	if got := authLeaseIDOn(t, db, "a-n1"); got.Valid {
		t.Fatalf("refused pass wrote a-n1: %v", got)
	}
}

func TestBackfillLeaseIDsPaginationAndNullExpiry(t *testing.T) {
	s, db := ownStore(t, "bfpage")
	ctx := context.Background()
	ws := "ws-page"
	lease := NewLeaseID()
	seedLeaseOn(t, db, ws, lease, nil, nil)
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	created := checkedAt.Add(-time.Hour)
	exp1 := checkedAt.Add(10 * time.Minute)
	exp2 := checkedAt.Add(20 * time.Minute)

	// Three rows with NULL expires_at (more than one page of size 2).
	for _, id := range []string{"n1", "n2", "n3"} {
		insertBackfillPair(t, db, "r-"+id, "a-"+id, ws, false, false, nil, &created, created, nil,
			envelopePayload("a-"+id, "r-"+id, ws, testEnv("cur", ws, lease, "a-"+id)))
	}
	// Four rows with non-NULL expires_at including ties on exp1 (split across page boundary).
	for i, exp := range []*time.Time{&exp1, &exp1, &exp1, &exp2} {
		id := string(rune('a' + i))
		insertBackfillPair(t, db, "r-t"+id, "a-t"+id, ws, false, false, exp, &created, created, nil,
			envelopePayload("a-t"+id, "r-t"+id, ws, testEnv("cur", ws, lease, "a-t"+id)))
	}
	// One reservation with NULL authorization_id fails closed into LinkageMismatchIDs
	// by reservation id (no production writer inserts a reservation without an authorization).
	if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_reservation", map[string]any{
		"reservation_id": "r-noauth", "workspace_id": ws, "credit_shard": int64(0),
		"settled": false, "expires_at": exp2, "created_at": created,
	})}); err != nil {
		t.Fatal(err)
	}

	res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        true,
		PageSize:     2,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.ReservationsScanned != 8 || res.Written != 7 || res.SettledOrMissing != 0 || res.Pages != 5 ||
		!slices.Equal(res.LinkageMismatchIDs, []string{"r-noauth"}) {
		t.Fatalf("paginated result: %+v", res)
	}
	for _, id := range []string{"a-n1", "a-n2", "a-n3", "a-ta", "a-tb", "a-tc", "a-td"} {
		if got := authLeaseIDOn(t, db, id); !got.Valid || got.StringVal != lease {
			t.Fatalf("%s lease_id = %v, want %q", id, got, lease)
		}
	}
}

func TestBackfillLeaseIDsFixedSnapshotAcrossPages(t *testing.T) {
	s, db := ownStore(t, "bfsnap")
	ctx := context.Background()
	ws := "ws-snap"
	lease := NewLeaseID()
	seedLeaseOn(t, db, ws, lease, nil, nil)
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	created := checkedAt.Add(-time.Hour)
	exp0 := checkedAt.Add(5 * time.Minute)
	exp1 := checkedAt.Add(10 * time.Minute)
	exp2 := checkedAt.Add(20 * time.Minute)
	exp3 := checkedAt.Add(30 * time.Minute)
	exp4 := checkedAt.Add(40 * time.Minute)

	for _, id := range []string{"n1", "n2", "n3"} {
		insertBackfillPair(t, db, "r-"+id, "a-"+id, ws, false, false, nil, &created, created, nil,
			envelopePayload("a-"+id, "r-"+id, ws, testEnv("cur", ws, lease, "a-"+id)))
	}
	for _, item := range []struct {
		id  string
		exp time.Time
	}{{"ta", exp1}, {"tb", exp1}, {"tc", exp1}, {"td", exp2}} {
		e := item.exp
		insertBackfillPair(t, db, "r-"+item.id, "a-"+item.id, ws, false, false, &e, &created, created, nil,
			envelopePayload("a-"+item.id, "r-"+item.id, ws, testEnv("cur", ws, lease, "a-"+item.id)))
	}

	updateExpiry := func(resID string, exp time.Time) {
		t.Helper()
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_reservation SET expires_at = @e WHERE reservation_id = @r`,
				Params: map[string]any{"r": resID, "e": exp},
			})
			return err
		}); err != nil {
			t.Errorf("update expiry %s: %v", resID, err)
		}
	}

	mutated1, mutated3 := false, false
	s.backfillAfterPage = func(page int) {
		switch page {
		case 1:
			// Move already-read NULL-expiry row into Phase 2, and insert behind and ahead of the cursor.
			mutated1 = true
			updateExpiry("r-n1", exp3)
			insertBackfillPair(t, db, "r-n0", "a-n0", ws, false, false, nil, &created, created, nil,
				envelopePayload("a-n0", "r-n0", ws, testEnv("cur", ws, lease, "a-n0")))
			insertBackfillPair(t, db, "r-n9", "a-n9", ws, false, false, nil, &created, created, nil,
				envelopePayload("a-n9", "r-n9", ws, testEnv("cur", ws, lease, "a-n9")))
		case 3:
			// Heartbeat already-read and unread timed rows forward, and insert behind and ahead of the cursor.
			mutated3 = true
			updateExpiry("r-ta", exp3)
			updateExpiry("r-td", exp4)
			insertBackfillPair(t, db, "r-t0", "a-t0", ws, false, false, &exp0, &created, created, nil,
				envelopePayload("a-t0", "r-t0", ws, testEnv("cur", ws, lease, "a-t0")))
			insertBackfillPair(t, db, "r-tz", "a-tz", ws, false, false, &exp4, &created, created, nil,
				envelopePayload("a-tz", "r-tz", ws, testEnv("cur", ws, lease, "a-tz")))
		}
	}
	t.Cleanup(func() { s.backfillAfterPage = nil })

	res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        true,
		PageSize:     2,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if !mutated1 || !mutated3 {
		t.Fatalf("expected mutations after pages 1 and 3, got %v %v (res=%+v)", mutated1, mutated3, res)
	}
	if res.ReservationsScanned != 7 || res.Written != 7 || res.Pages != 4 {
		t.Fatalf("fixed snapshot walk mismatch: %+v", res)
	}
	for _, id := range []string{"a-n1", "a-n2", "a-n3", "a-ta", "a-tb", "a-tc", "a-td"} {
		if got := authLeaseIDOn(t, db, id); !got.Valid || got.StringVal != lease {
			t.Fatalf("%s lease_id = %v, want %q", id, got, lease)
		}
	}
	for _, id := range []string{"a-n0", "a-n9", "a-t0", "a-tz"} {
		if got := authLeaseIDOn(t, db, id); got.Valid {
			t.Fatalf("post-snapshot row %s should not be visited in pinned walk, got %v", id, got)
		}
	}
}

func TestBackfillLeaseIDsSkipsRowSettledOrSetBetweenWalkAndWrite(t *testing.T) {
	s, db := ownStore(t, "bfrace")
	ctx := context.Background()
	ws := "ws-race"
	lease := NewLeaseID()
	seedLeaseOn(t, db, ws, lease, nil, nil)
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)

	insertBackfillPair(t, db, "r-settle", "a-settle", ws, false, false, &exp, &after, after, nil,
		envelopePayload("a-settle", "r-settle", ws, testEnv("cur", ws, lease, "a-settle")))
	insertBackfillPair(t, db, "r-filled", "a-filled", ws, false, false, &exp, &after, after, nil,
		envelopePayload("a-filled", "r-filled", ws, testEnv("cur", ws, lease, "a-filled")))
	insertBackfillPair(t, db, "r-early-settle", "a-early-settle", ws, false, false, &exp, &before, before, nil,
		envelopePayload("a-early-settle", "r-early-settle", ws, testEnv("cur", ws, lease, "a-early-settle")))

	// Run the competing mutation directly inside the hook between the snapshot
	// read and the fresh re-read/write transaction so any regression fails fast.
	mutated := 0
	s.backfillBeforeWrite = func(authID string) {
		mutated++
		mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		var err error
		if authID == "a-filled" {
			_, err = db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				_, err := txn.Update(ctx, spanner.Statement{
					SQL:    `UPDATE tr_gateway_authorization SET lease_id = @l WHERE authorization_id = @a`,
					Params: map[string]any{"a": authID, "l": lease},
				})
				return err
			})
		} else {
			_, err = db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				_, err := txn.Update(ctx, spanner.Statement{
					SQL:    `UPDATE tr_gateway_authorization SET settled = TRUE WHERE authorization_id = @a`,
					Params: map[string]any{"a": authID},
				})
				return err
			})
		}
		if err != nil {
			t.Errorf("concurrent update of %s: %v", authID, err)
		}
	}
	t.Cleanup(func() { s.backfillBeforeWrite = nil })

	res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        true,
		PageSize:     10,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if mutated != 3 {
		t.Fatalf("expected 3 competing updates, got %d", mutated)
	}
	if res.Written != 0 || res.ChangedBeforeWrite != 3 || len(res.LinkageMismatchIDs) != 0 ||
		!slices.Equal(res.AfterCheckedAtIDs, []string{"a-filled", "a-settle"}) {
		t.Fatalf("after concurrent settle/fill: %+v", res)
	}
	for _, id := range []string{"a-settle", "a-early-settle"} {
		if got := authLeaseIDOn(t, db, id); got.Valid {
			t.Fatalf("settled row %s was written: %v", id, got)
		}
	}
	if got := authLeaseIDOn(t, db, "a-filled"); !got.Valid || got.StringVal != lease {
		t.Fatalf("concurrently filled row changed: %v, want %q", got, lease)
	}
}

func TestBackfillLeaseIDsReportsLateRowDeletedBetweenWalkAndCheck(t *testing.T) {
	s, db := ownStore(t, "bflatedel")
	ctx := context.Background()
	ws := "ws-latedel"
	lease := NewLeaseID()
	seedLeaseOn(t, db, ws, lease, nil, nil)
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	insertBackfillPair(t, db, "r-gone-auth", "a-gone-auth", ws, false, false, &exp, &after, after, nil,
		envelopePayload("a-gone-auth", "r-gone-auth", ws, testEnv("cur", ws, lease, "a-gone-auth")))
	insertBackfillPair(t, db, "r-null-settle", "a-null-settle", ws, false, false, &exp, nil, checkedAt.Add(-time.Minute), nil,
		envelopePayload("a-null-settle", "r-null-settle", ws, testEnv("cur", ws, lease, "a-null-settle")))

	mutated := 0
	s.backfillBeforeWrite = func(authID string) {
		mutated++
		mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		_, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			if authID == "a-gone-auth" {
				_, err := txn.Update(ctx, spanner.Statement{
					SQL:    `DELETE FROM tr_gateway_authorization WHERE authorization_id = @a`,
					Params: map[string]any{"a": authID},
				})
				return err
			}
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_gateway_authorization SET settled = TRUE WHERE authorization_id = @a`,
				Params: map[string]any{"a": authID},
			})
			return err
		})
		if err != nil {
			t.Errorf("concurrent change of %s: %v", authID, err)
		}
	}
	t.Cleanup(func() { s.backfillBeforeWrite = nil })

	res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        true,
		PageSize:     10,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if mutated != 2 || res.Written != 0 || res.ChangedBeforeWrite != 1 ||
		!slices.Equal(res.AfterCheckedAtIDs, []string{"a-gone-auth", "a-null-settle"}) ||
		!slices.Equal(res.LinkageMismatchIDs, []string{"r-gone-auth"}) {
		t.Fatalf("mutated=%d res=%+v", mutated, res)
	}
}

func TestBackfillLeaseIDsLostCommitReply(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp1 := checkedAt.Add(time.Hour)
	exp2 := checkedAt.Add(2 * time.Hour)
	retiredAt := checkedAt.Add(-2 * time.Hour)

	t.Run("late rows are never committed so lost reply and rerun preserve them", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		var commits atomic.Int32
		s, rawDB, _ := interceptedStore(t, "bflost1", func(_ context.Context, method string, _ any, invoke func() error) error {
			if method == commitMethod && commits.Add(1) == 1 {
				if err := invoke(); err != nil {
					return err
				}
				return status.Error(codes.Aborted, "lost commit reply")
			}
			return invoke()
		}, nil)
		ws := "ws-lost1"
		openLease, retiredLease := NewLeaseID(), NewLeaseID()
		seedLeaseOn(t, rawDB, ws, openLease, nil, nil)
		seedLeaseOn(t, rawDB, ws, retiredLease, &retiredAt, nil)
		insertBackfillPair(t, rawDB, "r-1", "a-late-1", ws, false, false, &exp1, &after, before, nil,
			envelopePayload("a-late-1", "r-1", ws, "cur|"+ws+"|"+openLease))
		insertBackfillPair(t, rawDB, "r-2", "a-late-2", ws, false, false, &exp2, &checkedAt, before, nil,
			envelopePayload("a-late-2", "r-2", ws, "cur|"+ws+"|"+retiredLease))

		opts := LeaseIDBackfillOptions{CheckedAt: checkedAt, Apply: true, OpenEnvelope: testOpener("cur")}
		res, err := s.BackfillLeaseIDs(ctx, opts)
		if err != nil {
			t.Fatal(err)
		}
		if commits.Load() != 0 || res.Written != 0 || res.RetirementsCleared != 0 ||
			!slices.Equal(res.AfterCheckedAtIDs, []string{"a-late-1", "a-late-2"}) {
			t.Fatalf("run 1: commits=%d res=%+v", commits.Load(), res)
		}
		again, err := s.BackfillLeaseIDs(ctx, opts)
		if err != nil {
			t.Fatal(err)
		}
		if commits.Load() != 0 || again.Written != 0 || !slices.Equal(again.AfterCheckedAtIDs, []string{"a-late-1", "a-late-2"}) {
			t.Fatalf("run 2: commits=%d res=%+v", commits.Load(), again)
		}
		for _, id := range []string{"a-late-1", "a-late-2"} {
			if got := authLeaseIDOn(t, rawDB, id); got.Valid {
				t.Fatalf("late row %s was written: %v", id, got)
			}
		}
		if got := leaseRetireAt(t, rawDB, LeaseRef{Workspace: ws, LeaseID: retiredLease}); !got.Valid {
			t.Fatal("late row's retired lease had retire_at cleared")
		}
	})

	t.Run("early row lost commit reply as Aborted retries callback after write", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		var commits atomic.Int32
		var firstCommitErr atomic.Pointer[error]
		s, rawDB, _ := interceptedStore(t, "bflost2", func(_ context.Context, method string, _ any, invoke func() error) error {
			if method == commitMethod && commits.Add(1) == 1 {
				err := invoke()
				firstCommitErr.Store(&err)
				if err != nil {
					return err
				}
				return status.Error(codes.Aborted, "lost commit reply")
			}
			return invoke()
		}, nil)
		ws := "ws-lost2"
		retiredLease := NewLeaseID()
		seedLeaseOn(t, rawDB, ws, retiredLease, &retiredAt, nil)
		insertBackfillPair(t, rawDB, "r-1", "a-early", ws, false, false, &exp1, &before, before, nil,
			envelopePayload("a-early", "r-1", ws, "cur|"+ws+"|"+retiredLease))

		var attempts atomic.Int32
		s.backfillAttempt = func(string) error {
			attempts.Add(1)
			return nil
		}
		res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{CheckedAt: checkedAt, Apply: true, OpenEnvelope: testOpener("cur")})
		if err != nil {
			t.Fatal(err)
		}
		if ep := firstCommitErr.Load(); ep == nil || *ep != nil {
			t.Fatalf("first commit did not succeed before lost reply: %v", ep)
		}
		if attempts.Load() != 2 || res.ChangedBeforeWrite != 1 || res.Written != 0 || res.RetirementsCleared != 0 {
			t.Fatalf("attempts=%d commits=%d res=%+v", attempts.Load(), commits.Load(), res)
		}
		if got := authLeaseIDOn(t, rawDB, "a-early"); !got.Valid || got.StringVal != retiredLease {
			t.Fatalf("a-early lease_id = %v, want %q", got, retiredLease)
		}
		if got := leaseRetireAt(t, rawDB, LeaseRef{Workspace: ws, LeaseID: retiredLease}); got.Valid {
			t.Fatalf("retired lease still has retire_at: %v", got)
		}
	})

	t.Run("early row lost commit reply fails run then rerun still reports late row", func(t *testing.T) {
		ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		var failFirst atomic.Bool
		failFirst.Store(true)
		var firstCommitErr atomic.Pointer[error]
		s, rawDB, _ := interceptedStore(t, "bflost3", func(_ context.Context, method string, _ any, invoke func() error) error {
			if method == commitMethod && failFirst.Swap(false) {
				err := invoke()
				firstCommitErr.Store(&err)
				if err != nil {
					return err
				}
				return status.Error(codes.Internal, "lost commit reply")
			}
			return invoke()
		}, nil)
		ws := "ws-lost3"
		lease := NewLeaseID()
		seedLeaseOn(t, rawDB, ws, lease, nil, nil)
		insertBackfillPair(t, rawDB, "r-early", "a-early", ws, false, false, &exp1, &before, before, nil,
			envelopePayload("a-early", "r-early", ws, testEnv("cur", ws, lease, "a-early")))
		insertBackfillPair(t, rawDB, "r-late", "a-late", ws, false, false, &exp2, &after, before, nil,
			envelopePayload("a-late", "r-late", ws, testEnv("cur", ws, lease, "a-late")))

		opts := LeaseIDBackfillOptions{CheckedAt: checkedAt, Apply: true, OpenEnvelope: testOpener("cur")}
		if _, err := s.BackfillLeaseIDs(ctx, opts); err == nil || spanner.ErrCode(err) != codes.Internal {
			t.Fatalf("run 1: got err=%v, want Internal", err)
		}
		if ep := firstCommitErr.Load(); ep == nil || *ep != nil {
			t.Fatalf("first commit did not succeed before lost reply: %v", ep)
		}
		if got := authLeaseIDOn(t, rawDB, "a-early"); !got.Valid || got.StringVal != lease {
			t.Fatalf("a-early was not committed on run 1: %v", got)
		}
		if got := authLeaseIDOn(t, rawDB, "a-late"); got.Valid {
			t.Fatalf("a-late was written on run 1: %v", got)
		}

		res, err := s.BackfillLeaseIDs(ctx, opts)
		if err != nil {
			t.Fatal(err)
		}
		if res.AlreadySet != 1 || res.Written != 0 || !slices.Equal(res.AfterCheckedAtIDs, []string{"a-late"}) {
			t.Fatalf("rerun: %+v", res)
		}
		if got := authLeaseIDOn(t, rawDB, "a-late"); got.Valid {
			t.Fatalf("a-late was written on rerun: %v", got)
		}
	})
}

func TestBackfillLeaseIDsSameTransactionForRetiredLeaseAndIndexUsed(t *testing.T) {
	type sqlEvent struct {
		sql      string
		authArg  string
		tag      string
		priority spannerpb.RequestOptions_Priority
		txn      *spannerpb.TransactionSelector
		hasDL    bool
		dl       time.Time
		at       time.Time
	}
	type readEvent struct {
		table    string
		tag      string
		priority spannerpb.RequestOptions_Priority
		hasDL    bool
		dl       time.Time
		at       time.Time
	}
	type commitEvent struct {
		txnTag   string
		priority spannerpb.RequestOptions_Priority
		hasDL    bool
		dl       time.Time
		at       time.Time
	}
	var mu sync.Mutex
	var sqlEvs []sqlEvent
	var readEvs []readEvent
	var commitEvs []commitEvent
	var roBegins []*spannerpb.TransactionOptions_ReadOnly
	note := func(ictx context.Context, m any) {
		dl, hasDL := ictx.Deadline()
		now := time.Now()
		mu.Lock()
		defer mu.Unlock()
		switch r := m.(type) {
		case *spannerpb.BeginTransactionRequest:
			if ro := r.GetOptions().GetReadOnly(); ro != nil {
				roBegins = append(roBegins, proto.Clone(ro).(*spannerpb.TransactionOptions_ReadOnly))
			}
		case *spannerpb.CommitRequest:
			commitEvs = append(commitEvs, commitEvent{
				txnTag:   r.GetRequestOptions().GetTransactionTag(),
				priority: r.GetRequestOptions().GetPriority(),
				hasDL:    hasDL,
				dl:       dl,
				at:       now,
			})
		case *spannerpb.ReadRequest:
			readEvs = append(readEvs, readEvent{
				table:    r.GetTable(),
				tag:      r.GetRequestOptions().GetRequestTag(),
				priority: r.GetRequestOptions().GetPriority(),
				hasDL:    hasDL,
				dl:       dl,
				at:       now,
			})
		case *spannerpb.ExecuteSqlRequest:
			if ro := r.GetTransaction().GetBegin().GetReadOnly(); ro != nil {
				roBegins = append(roBegins, proto.Clone(ro).(*spannerpb.TransactionOptions_ReadOnly))
			}
			sqlEvs = append(sqlEvs, sqlEvent{
				sql:      strings.Join(strings.Fields(r.GetSql()), " "),
				authArg:  r.GetParams().GetFields()["a"].GetStringValue(),
				tag:      r.GetRequestOptions().GetRequestTag(),
				priority: r.GetRequestOptions().GetPriority(),
				txn:      proto.Clone(r.GetTransaction()).(*spannerpb.TransactionSelector),
				hasDL:    hasDL,
				dl:       dl,
				at:       now,
			})
		}
	}

	s, rawDB, _ := interceptedStore(t, "bftrace",
		func(ictx context.Context, _ string, req any, invoke func() error) error {
			note(ictx, req)
			return invoke()
		},
		func(ictx context.Context, _ string, msg any) error {
			note(ictx, msg)
			return nil
		})

	ws := "ws-trace"
	openLease, retiredLease := NewLeaseID(), NewLeaseID()
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	retiredAt := checkedAt.Add(-time.Hour)
	exp1 := checkedAt.Add(time.Hour)
	exp2 := checkedAt.Add(2 * time.Hour)
	seedLeaseOn(t, rawDB, ws, openLease, nil, nil)
	seedLeaseOn(t, rawDB, ws, retiredLease, &retiredAt, nil)
	// 3 NULL-expiry rows and 3 timed rows with PageSize 2 exercise all 4 page variants.
	for _, id := range []string{"n1", "n2", "n3"} {
		insertBackfillPair(t, rawDB, "r-"+id, "a-"+id, ws, false, false, nil, &before, before, nil,
			envelopePayload("a-"+id, "r-"+id, ws, testEnv("cur", ws, openLease, "a-"+id)))
	}
	insertBackfillPair(t, rawDB, "r-t1", "a-t1", ws, false, false, &exp1, &before, before, nil,
		envelopePayload("a-t1", "r-t1", ws, testEnv("cur", ws, retiredLease, "a-t1")))
	insertBackfillPair(t, rawDB, "r-t2", "a-t2", ws, false, false, &exp2, &before, before, nil,
		envelopePayload("a-t2", "r-t2", ws, testEnv("cur", ws, openLease, "a-t2")))
	insertBackfillPair(t, rawDB, "r-t3", "a-t3", ws, false, false, &exp2, &before, before, nil,
		envelopePayload("a-t3", "r-t3", ws, testEnv("cur", ws, openLease, "a-t3")))

	// Inject one Aborted retry on a-t1 to confirm attempt state resets cleanly.
	var attempts atomic.Int32
	s.backfillAttempt = func(id string) error {
		if id == "a-t1" && attempts.Add(1) == 1 {
			return status.Error(codes.Aborted, "simulated abort")
		}
		return nil
	}
	t.Cleanup(func() { s.backfillAttempt = nil })

	mu.Lock()
	sqlEvs, readEvs, commitEvs, roBegins = nil, nil, nil, nil
	mu.Unlock()

	parentCtx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	parentDL, _ := parentCtx.Deadline()

	res, err := s.BackfillLeaseIDs(parentCtx, LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        true,
		PageSize:     2,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.Written != 6 || res.RetirementsCleared != 1 || attempts.Load() != 2 || res.ReadAt.IsZero() {
		t.Fatalf("result=%+v attempts=%d", res, attempts.Load())
	}

	checkDL := func(label string, hasDL bool, dl, at time.Time) {
		t.Helper()
		if !hasDL || !dl.Before(parentDL.Add(-5*time.Minute)) || dl.Sub(at) > DefaultTxnTimeout+time.Second {
			t.Fatalf("%s deadline not bounded by DefaultTxnTimeout inside parent: hasDL=%v rem=%v", label, hasDL, dl.Sub(at))
		}
	}

	mu.Lock()
	defer mu.Unlock()
	variants := map[string]int{}
	var authTxnID, leaseTxnID []byte
	for _, e := range sqlEvs {
		if e.tag != tag(backfillOp) {
			t.Fatalf("SQL missing backfill tag: %+v", e)
		}
		if e.priority != spannerpb.RequestOptions_PRIORITY_LOW {
			t.Fatalf("SQL missing PRIORITY_LOW: %+v", e)
		}
		checkDL("sql "+e.sql, e.hasDL, e.dl, e.at)
		if strings.Contains(e.sql, "FROM tr_reservation") {
			if !strings.Contains(e.sql, "FORCE_INDEX=tr_reservation_by_expiry") || !strings.Contains(e.sql, "LIMIT @limit") {
				t.Fatalf("reservation page query missing index hint or limit: %+v", e)
			}
			switch {
			case strings.Contains(e.sql, "expires_at IS NULL") && !strings.Contains(e.sql, "reservation_id > @r"):
				variants["null-first"]++
			case strings.Contains(e.sql, "expires_at IS NULL") && strings.Contains(e.sql, "reservation_id > @r"):
				variants["null-after"]++
			case strings.Contains(e.sql, "expires_at IS NOT NULL") && !strings.Contains(e.sql, "expires_at > @e"):
				variants["timed-first"]++
			case strings.Contains(e.sql, "expires_at IS NOT NULL") && strings.Contains(e.sql, "expires_at > @e"):
				variants["timed-after"]++
			default:
				t.Fatalf("unexpected reservation query: %+v", e)
			}
		}
		if strings.Contains(e.sql, "UPDATE tr_gateway_authorization SET lease_id") && e.authArg == "a-t1" {
			authTxnID = e.txn.GetId()
		}
		if strings.Contains(e.sql, "UPDATE tr_lease SET retire_at = NULL") {
			leaseTxnID = e.txn.GetId()
		}
	}
	for _, want := range []string{"null-first", "null-after", "timed-first", "timed-after"} {
		if variants[want] != 1 {
			t.Fatalf("page variant %q count = %d, want 1 (all=%v)", want, variants[want], variants)
		}
	}
	if len(authTxnID) == 0 || len(leaseTxnID) == 0 || !bytes.Equal(authTxnID, leaseTxnID) {
		t.Fatalf("auth update txn %x != lease clear txn %x", authTxnID, leaseTxnID)
	}
	if len(readEvs) == 0 {
		t.Fatal("expected Read RPCs")
	}
	for _, e := range readEvs {
		if e.tag != tag(backfillOp) || e.priority != spannerpb.RequestOptions_PRIORITY_LOW {
			t.Fatalf("Read missing backfill tag or PRIORITY_LOW: %+v", e)
		}
		checkDL("read "+e.table, e.hasDL, e.dl, e.at)
	}
	taggedCommits := 0
	for _, e := range commitEvs {
		if e.txnTag != tag(backfillOp) {
			continue
		}
		taggedCommits++
		if e.priority != spannerpb.RequestOptions_PRIORITY_LOW {
			t.Fatalf("Commit missing PRIORITY_LOW: %+v", e)
		}
		checkDL("commit", e.hasDL, e.dl, e.at)
	}
	if taggedCommits < 6 {
		t.Fatalf("expected at least 6 tagged Commit RPCs, got %d", taggedCommits)
	}
	if len(roBegins) != 4 {
		t.Fatalf("expected 4 read-only page begins, got %d", len(roBegins))
	}
	if !roBegins[0].GetStrong() {
		t.Fatalf("first page begin was not strong: %+v", roBegins[0])
	}
	for i := 1; i < len(roBegins); i++ {
		ts := roBegins[i].GetReadTimestamp()
		if ts == nil || !ts.AsTime().Equal(res.ReadAt) {
			t.Fatalf("page %d read timestamp = %v, want %v", i+1, ts, res.ReadAt)
		}
	}
}

func TestBackfillLeaseIDsNotFoundPropagatesAndErrorsSanitized(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)
	ws := "ws-secret-bf-999"
	keyMarker := "secret-key-bytes-marker"
	lease := NewLeaseID()

	assertCleanErr := func(t *testing.T, err error, wantCode codes.Code, wantSubstr string) {
		t.Helper()
		if err == nil {
			t.Fatalf("expected %v error, got nil", wantCode)
		}
		if errors.Is(err, spanner.ErrRowNotFound) {
			t.Fatalf("generic error matched spanner.ErrRowNotFound: %v", err)
		}
		if got := spanner.ErrCode(err); got != wantCode {
			t.Fatalf("ErrCode = %v, want %v (err=%v)", got, wantCode, err)
		}
		msg := err.Error()
		for _, forbidden := range []string{ws, keyMarker, "[" + ws} {
			if strings.Contains(msg, forbidden) {
				t.Fatalf("error leaked %q: %s", forbidden, msg)
			}
		}
		if wantSubstr != "" && !strings.Contains(msg, wantSubstr) {
			t.Fatalf("error %q missing %q", msg, wantSubstr)
		}
		if !strings.Contains(msg, wantCode.String()) {
			t.Fatalf("error %q missing code %q", msg, wantCode.String())
		}
	}

	for _, apply := range []bool{false, true} {
		name := "dry_notfound_lease"
		if apply {
			name = "apply_notfound_lease"
		}
		t.Run(name, func(t *testing.T) {
			sctx, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			s, rawDB, _ := interceptedStore(t, "bfnf", nil, func(_ context.Context, _ string, msg any) error {
				if r, ok := msg.(*spannerpb.ReadRequest); ok && r.GetTable() == "tr_lease" {
					return status.Errorf(codes.NotFound, "database not found for [%s, %s] key=%s", ws, lease, keyMarker)
				}
				return nil
			})
			seedLeaseOn(t, rawDB, ws, lease, nil, nil)
			insertBackfillPair(t, rawDB, "r-1", "a-1", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-1", "r-1", ws, "cur|"+ws+"|"+lease))
			_, err := s.BackfillLeaseIDs(sctx, LeaseIDBackfillOptions{CheckedAt: checkedAt, Apply: apply, OpenEnvelope: testOpener("cur")})
			assertCleanErr(t, err, codes.NotFound, "a-1")
		})
	}

	t.Run("notfound_auth_recheck_propagates", func(t *testing.T) {
		sctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		var authReads atomic.Int32
		s, rawDB, _ := interceptedStore(t, "bfnfa", nil, func(_ context.Context, _ string, msg any) error {
			if r, ok := msg.(*spannerpb.ReadRequest); ok && r.GetTable() == "tr_gateway_authorization" {
				if authReads.Add(1) == 2 {
					return status.Errorf(codes.NotFound, "table not found for [%s, a-1] key=%s", ws, keyMarker)
				}
			}
			return nil
		})
		seedLeaseOn(t, rawDB, ws, lease, nil, nil)
		insertBackfillPair(t, rawDB, "r-1", "a-1", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-1", "r-1", ws, "cur|"+ws+"|"+lease))
		_, err := s.BackfillLeaseIDs(sctx, LeaseIDBackfillOptions{CheckedAt: checkedAt, Apply: true, OpenEnvelope: testOpener("cur")})
		assertCleanErr(t, err, codes.NotFound, "a-1")
	})

	t.Run("walk_error_sanitized", func(t *testing.T) {
		sctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		s, _, _ := interceptedStore(t, "bfwalkerr", nil, func(_ context.Context, _ string, msg any) error {
			if r, ok := msg.(*spannerpb.ExecuteSqlRequest); ok && strings.Contains(r.GetSql(), "tr_reservation") {
				return status.Errorf(codes.PermissionDenied, "denied on [%s] key=%s", ws, keyMarker)
			}
			return nil
		})
		_, err := s.BackfillLeaseIDs(sctx, LeaseIDBackfillOptions{CheckedAt: checkedAt, Apply: false, OpenEnvelope: testOpener("cur")})
		assertCleanErr(t, err, codes.PermissionDenied, "")
	})

	t.Run("per_row_txn_timeout_enforced", func(t *testing.T) {
		s, rawDB, _ := interceptedStore(t, "bftmo", nil, func(ictx context.Context, _ string, msg any) error {
			if r, ok := msg.(*spannerpb.ReadRequest); ok && r.GetTable() == "tr_lease" {
				<-ictx.Done()
				return status.FromContextError(ictx.Err()).Err()
			}
			return nil
		})
		seedLeaseOn(t, rawDB, ws, lease, nil, nil)
		insertBackfillPair(t, rawDB, "r-1", "a-1", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-1", "r-1", ws, "cur|"+ws+"|"+lease))
		parentCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		began := time.Now()
		_, err := s.BackfillLeaseIDs(parentCtx, LeaseIDBackfillOptions{
			CheckedAt: checkedAt,
			Apply:     true,
			// The page read before the stuck row is bounded by this too, so it
			// leaves room for a slow emulator.
			TxnTimeout:   2 * time.Second,
			OpenEnvelope: testOpener("cur"),
		})
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("expected DeadlineExceeded, got %v", err)
		}
		if took := time.Since(began); took > 15*time.Second {
			t.Fatalf("per-row timeout took too long: %v", took)
		}
		assertCleanErr(t, err, codes.DeadlineExceeded, "a-1")
	})

	t.Run("later_page_failed_precondition_keeps_earlier_commit", func(t *testing.T) {
		sctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		var resPages atomic.Int32
		var sawReadTS atomic.Bool
		s, rawDB, _ := interceptedStore(t, "bfret",
			func(_ context.Context, _ string, req any, invoke func() error) error {
				if r, ok := req.(*spannerpb.BeginTransactionRequest); ok && r.GetOptions().GetReadOnly().GetReadTimestamp() != nil {
					sawReadTS.Store(true)
				}
				return invoke()
			},
			func(_ context.Context, _ string, msg any) error {
				if r, ok := msg.(*spannerpb.ExecuteSqlRequest); ok && strings.Contains(r.GetSql(), "FROM tr_reservation") {
					if r.GetTransaction().GetBegin().GetReadOnly().GetReadTimestamp() != nil {
						sawReadTS.Store(true)
					}
					if resPages.Add(1) == 2 {
						return status.Errorf(codes.FailedPrecondition, "Cannot read at specified timestamp for [%s] key=%s", ws, keyMarker)
					}
				}
				return nil
			})
		seedLeaseOn(t, rawDB, ws, lease, nil, nil)
		insertBackfillPair(t, rawDB, "r-n1", "a-n1", ws, false, false, nil, &before, before, nil,
			envelopePayload("a-n1", "r-n1", ws, testEnv("cur", ws, lease, "a-n1")))
		insertBackfillPair(t, rawDB, "r-n2", "a-n2", ws, false, false, nil, &before, before, nil,
			envelopePayload("a-n2", "r-n2", ws, testEnv("cur", ws, lease, "a-n2")))

		_, err := s.BackfillLeaseIDs(sctx, LeaseIDBackfillOptions{
			CheckedAt:    checkedAt,
			Apply:        true,
			PageSize:     1,
			OpenEnvelope: testOpener("cur"),
		})
		assertCleanErr(t, err, codes.FailedPrecondition, "")
		if !sawReadTS.Load() {
			t.Fatal("expected later page read to pin a ReadTimestamp")
		}
		if got := authLeaseIDOn(t, rawDB, "a-n1"); !got.Valid || got.StringVal != lease {
			t.Fatalf("earlier page repair did not stay committed: a-n1=%v want %q", got, lease)
		}
		if got := authLeaseIDOn(t, rawDB, "a-n2"); got.Valid {
			t.Fatalf("later page row was unexpectedly written: a-n2=%v", got)
		}
	})
}

func TestBackfillLeaseIDsRacesRetirementAndDeletion(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)

	setupClosedUnretired := func(t *testing.T, s *Store, db *spanner.Client, ws string) LeaseRef {
		t.Helper()
		ref := grantOn(t, s, db, ws)
		v, read := drainAndCommitOn(t, s, ref)
		tmp := storetest.UniqueID("gwa")
		insertAuthRowOn(t, db, tmp, ws, &ref.LeaseID, false)
		if c, err := s.CloseLease(ctx, ref, v, read, time.Now()); err != nil || c.Refused != "" {
			t.Fatalf("close: %+v %v", c, err)
		}
		if ok, err := s.MarkPackDone(ctx, ref, v); err != nil || !ok {
			t.Fatalf("mark pack: %v %v", ok, err)
		}
		settleAuthRowOn(t, db, tmp)
		return ref
	}

	t.Run("backfill before real RetireLease blocks retirement", func(t *testing.T) {
		s, db := ownStore(t, "bfrret1")
		ws := "ws-rret1"
		ref := setupClosedUnretired(t, s, db, ws)
		insertBackfillPair(t, db, "r-bf", "a-bf", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-bf", "r-bf", ws, "cur|"+ws+"|"+ref.LeaseID))

		bfDone := make(chan struct{})
		var bfRes LeaseIDBackfillResult
		var bfErr error
		var retRes RetireResult
		var retErr error
		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			bfRes, bfErr = s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt: checkedAt, Apply: true, OpenEnvelope: testOpener("cur"),
			})
			close(bfDone)
		}()
		go func() {
			defer wg.Done()
			<-bfDone
			retRes, retErr = s.RetireLease(ctx, ref)
		}()
		wg.Wait()
		if bfErr != nil || bfRes.Written != 1 || bfRes.RetirementsCleared != 0 {
			t.Fatalf("backfill: %+v %v", bfRes, bfErr)
		}
		if retErr != nil || retRes.Outcome != RetireOpenRow || retRes.OpenAuthorizationID != "a-bf" {
			t.Fatalf("retire after backfill: %+v %v", retRes, retErr)
		}
		if got := leaseRetireAt(t, db, ref); got.Valid {
			t.Fatalf("lease was retired despite backfilled open row: %v", got)
		}
	})

	t.Run("real RetireLease between walk and write is cleared atomically", func(t *testing.T) {
		s, db := ownStore(t, "bfrret2")
		ws := "ws-rret2"
		ref := setupClosedUnretired(t, s, db, ws)
		insertBackfillPair(t, db, "r-bf", "a-bf", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-bf", "r-bf", ws, "cur|"+ws+"|"+ref.LeaseID))

		hookRan := false
		s.backfillBeforeWrite = func(string) {
			hookRan = true
			rctx, cancel := context.WithTimeout(ctx, 10*time.Second)
			defer cancel()
			rr, err := s.RetireLease(rctx, ref)
			if err != nil {
				t.Errorf("concurrent RetireLease: %v", err)
			} else if rr.Outcome != RetireRetired {
				t.Errorf("expected RetireRetired, got %+v", rr)
			}
		}
		t.Cleanup(func() { s.backfillBeforeWrite = nil })

		res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
			CheckedAt: checkedAt, Apply: true, OpenEnvelope: testOpener("cur"),
		})
		if err != nil {
			t.Fatal(err)
		}
		if !hookRan {
			t.Fatal("backfillBeforeWrite hook did not run")
		}
		if res.Written != 1 || res.RetirementsCleared != 1 {
			t.Fatalf("backfill after concurrent retire: %+v", res)
		}
		if got := authLeaseIDOn(t, db, "a-bf"); !got.Valid || got.StringVal != ref.LeaseID {
			t.Fatalf("a-bf lease_id = %v, want %q", got, ref.LeaseID)
		}
		if got := leaseRetireAt(t, db, ref); got.Valid {
			t.Fatalf("retire_at was not cleared: %v", got)
		}
		if rr, err := s.RetireLease(ctx, ref); err != nil || rr.Outcome != RetireOpenRow {
			t.Fatalf("RetireLease after clear: %+v %v", rr, err)
		}
	})

	t.Run("real lease deletion between walk and write lists missing lease", func(t *testing.T) {
		s, db := ownStore(t, "bfrdel")
		ws := "ws-rdel"
		lease := NewLeaseID()
		seedLeaseOn(t, db, ws, lease, nil, nil)
		insertBackfillPair(t, db, "r-bf", "a-bf", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-bf", "r-bf", ws, "cur|"+ws+"|"+lease))

		hookRan := false
		s.backfillBeforeWrite = func(string) {
			hookRan = true
			dctx, cancel := context.WithTimeout(ctx, 10*time.Second)
			defer cancel()
			_, err := db.ReadWriteTransaction(dctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				_, err := txn.Update(ctx, spanner.Statement{
					SQL:    `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`,
					Params: map[string]any{"w": ws, "l": lease},
				})
				return err
			})
			if err != nil {
				t.Errorf("concurrent lease delete: %v", err)
			}
		}
		t.Cleanup(func() { s.backfillBeforeWrite = nil })

		res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
			CheckedAt: checkedAt, Apply: true, OpenEnvelope: testOpener("cur"),
		})
		if err != nil {
			t.Fatal(err)
		}
		if !hookRan {
			t.Fatal("backfillBeforeWrite hook did not run")
		}
		if res.Written != 0 || !slices.Equal(res.MissingLeaseIDs, []string{"a-bf"}) {
			t.Fatalf("backfill after concurrent delete: %+v", res)
		}
		if got := authLeaseIDOn(t, db, "a-bf"); got.Valid {
			t.Fatalf("a-bf was written after lease deletion: %v", got)
		}
	})
}

func TestBackfillWalkStateLinkageAndLateBeforeOpen(t *testing.T) {
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	ws := "ws-unit"
	lease := NewLeaseID()
	otherLease := NewLeaseID()
	badHoldAuth := mustHoldAuthID(t, otherLease)

	ns := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	nt := func(v time.Time) spanner.NullTime { return spanner.NullTime{Time: v, Valid: true} }
	envOf := func(authID, resID, s string) spanner.NullString { return ns(*envelopePayload(authID, resID, ws, s)) }
	validEnv := "cur|" + ws + "|" + lease
	envFor := func(seed string) string { return testEnv("cur", ws, lease, seed) }

	st := newBackfillState(checkedAt, true, testOpener("cur"))
	var handled []string
	record := func(auth walkedAuth, res openReservation, env verifiedEnvelope, late bool) error {
		handled = append(handled, auth.authorizationID+":"+res.reservationID+":"+env.lease)
		return nil
	}

	// Phase 1: NULL expires_at. Includes r-first (early unrelated) for a-cross
	// whose own reservation is r-late in phase 2, and r-rev-own (early own) for
	// a-rev which also has r-rev-extra in phase 2.
	phase1Res := []openReservation{
		{reservationID: "r-first", authorizationID: ns("a-cross"), createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh")},
		{reservationID: "r-rev-own", authorizationID: ns("a-rev"), createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh")},
		{reservationID: "r-ok", authorizationID: ns("a-ok"), createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh")},
	}
	phase1Auth := map[string]walkedAuth{
		"a-cross": {authorizationID: "a-cross", workspaceID: ws, keyHash: "kh", reservationID: ns("r-late"), payload: envOf("a-cross", "r-late", envFor("a-cross"))},
		"a-rev":   {authorizationID: "a-rev", workspaceID: ws, keyHash: "kh", reservationID: ns("r-rev-own"), payload: envOf("a-rev", "r-rev-own", envFor("a-rev"))},
		"a-ok":    {authorizationID: "a-ok", workspaceID: ws, keyHash: "kh", reservationID: ns("r-ok"), payload: envOf("a-ok", "r-ok", envFor("a-ok"))},
	}
	phase1Links := map[string]authReservationLink{
		"a-cross": {count: 2, single: "r-first"},
		"a-rev":   {count: 2, single: "r-rev-own"},
		"a-ok":    {count: 1, single: "r-ok"},
	}
	if err := st.processPage(phase1Res, phase1Auth, phase1Links, nil, record); err != nil {
		t.Fatal(err)
	}

	// Phase 2: non-NULL expires_at.
	phase2Res := []openReservation{
		{reservationID: "r-late", expiresAt: nt(exp), authorizationID: ns("a-cross"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-rev-extra", expiresAt: nt(exp), authorizationID: ns("a-rev"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-null-auth", expiresAt: nt(exp), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-empty-auth", expiresAt: nt(exp), authorizationID: ns(""), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-absent-auth", expiresAt: nt(exp), authorizationID: ns("a-absent"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-settled-foreign", expiresAt: nt(exp), authorizationID: ns("a-settled-foreign"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-settled-ok", expiresAt: nt(exp), authorizationID: ns("a-settled-ok"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-null-fk", expiresAt: nt(exp), authorizationID: ns("a-null-fk"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-empty-fk", expiresAt: nt(exp), authorizationID: ns("a-empty-fk"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-wrong-fk", expiresAt: nt(exp), authorizationID: ns("a-wrong-fk"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-set-dup", expiresAt: nt(exp), authorizationID: ns("a-set-dup"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-ws-mismatch-early", expiresAt: nt(exp), authorizationID: ns("a-ws-mismatch-early"), createdAt: nt(before), workspaceID: ns("other-ws")},
		{reservationID: "r-ws-mismatch-late", expiresAt: nt(exp), authorizationID: ns("a-ws-mismatch-late"), createdAt: nt(after), workspaceID: ns("other-ws")},
		{reservationID: "r-ws-null", expiresAt: nt(exp), authorizationID: ns("a-ws-null"), createdAt: nt(before)},
		{reservationID: "r-po-early", expiresAt: nt(exp), authorizationID: ns("a-po-early"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-po-late", expiresAt: nt(exp), authorizationID: ns("a-po-late"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-pres-miss", expiresAt: nt(exp), authorizationID: ns("a-pres-miss"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-pres-null", expiresAt: nt(exp), authorizationID: ns("a-pres-null"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-pres-int", expiresAt: nt(exp), authorizationID: ns("a-pres-int"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-pid-wrong", expiresAt: nt(exp), authorizationID: ns("a-pid-wrong"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-pid-miss", expiresAt: nt(exp), authorizationID: ns("a-pid-miss"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-pid-null", expiresAt: nt(exp), authorizationID: ns("a-pid-null"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-pid-int", expiresAt: nt(exp), authorizationID: ns("a-pid-int"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-p-dupkey", expiresAt: nt(exp), authorizationID: ns("a-p-dupkey"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-p-case", expiresAt: nt(exp), authorizationID: ns("a-p-case"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-p-set", expiresAt: nt(exp), authorizationID: ns("a-p-set"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-p-type-noids", expiresAt: nt(exp), authorizationID: ns("a-p-type-noids"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-prev-late", expiresAt: nt(exp), authorizationID: ns("a-prev-late"), createdAt: nt(checkedAt), workspaceID: ns(ws)},
		{reservationID: "r-prev-early", expiresAt: nt(exp), authorizationID: ns("a-prev-early"), createdAt: nt(before), workspaceID: ns(ws)},
		{reservationID: "r-ws-late", expiresAt: nt(exp), authorizationID: ns("a-ws-late"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-hold-late", expiresAt: nt(exp), authorizationID: ns("a-hold-late"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-type-late", expiresAt: nt(exp), authorizationID: ns("a-type-late"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-empty-env-late", expiresAt: nt(exp), authorizationID: ns("a-empty-env-late"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-json-late", expiresAt: nt(exp), authorizationID: ns("a-json-late"), createdAt: nt(after), workspaceID: ns(ws)},
		{reservationID: "r-unleased-late", expiresAt: nt(exp), authorizationID: ns("a-unleased-late"), createdAt: nt(after), workspaceID: ns(ws)},
	}
	for i := range phase2Res {
		phase2Res[i].keyHash = ns("kh")
	}
	phase2Auth := map[string]walkedAuth{
		"a-cross":             phase1Auth["a-cross"],
		"a-rev":               phase1Auth["a-rev"],
		"a-settled-foreign":   {authorizationID: "a-settled-foreign", workspaceID: ws, reservationID: ns("r-other"), settled: true, payload: envOf("a-settled-foreign", "r-other", validEnv)},
		"a-settled-ok":        {authorizationID: "a-settled-ok", workspaceID: ws, reservationID: ns("r-settled-ok"), settled: true, payload: envOf("a-settled-ok", "r-settled-ok", validEnv)},
		"a-null-fk":           {authorizationID: "a-null-fk", workspaceID: ws, payload: envOf("a-null-fk", "r-null-fk", validEnv)},
		"a-empty-fk":          {authorizationID: "a-empty-fk", workspaceID: ws, reservationID: ns(""), payload: envOf("a-empty-fk", "r-empty-fk", validEnv)},
		"a-wrong-fk":          {authorizationID: "a-wrong-fk", workspaceID: ws, reservationID: ns("r-other"), payload: envOf("a-wrong-fk", "r-other", validEnv)},
		"a-set-dup":           {authorizationID: "a-set-dup", workspaceID: ws, reservationID: ns("r-set-dup"), leaseID: ns(lease), payload: envOf("a-set-dup", "r-set-dup", validEnv)},
		"a-ws-mismatch-early": {authorizationID: "a-ws-mismatch-early", workspaceID: ws, reservationID: ns("r-ws-mismatch-early"), payload: envOf("a-ws-mismatch-early", "r-ws-mismatch-early", validEnv)},
		"a-ws-mismatch-late":  {authorizationID: "a-ws-mismatch-late", workspaceID: ws, reservationID: ns("r-ws-mismatch-late"), payload: envOf("a-ws-mismatch-late", "r-ws-mismatch-late", validEnv)},
		"a-ws-null":           {authorizationID: "a-ws-null", workspaceID: ws, reservationID: ns("r-ws-null"), payload: envOf("a-ws-null", "r-ws-null", validEnv)},
		"a-po-early":          {authorizationID: "a-po-early", workspaceID: ws, reservationID: ns("r-po-early"), payload: envOf("a-po-early", "r-other", validEnv)},
		"a-po-late":           {authorizationID: "a-po-late", workspaceID: ws, reservationID: ns("r-po-late"), payload: envOf("a-po-late", "r-other", validEnv)},
		"a-pres-miss":         {authorizationID: "a-pres-miss", workspaceID: ws, reservationID: ns("r-pres-miss"), payload: ns(`{"id":"a-pres-miss","workspace_id":"ws-unit","key_hash":"kh","fastpath_envelope":"` + validEnv + `"}`)},
		"a-pres-null":         {authorizationID: "a-pres-null", workspaceID: ws, reservationID: ns("r-pres-null"), payload: ns(`{"id":"a-pres-null","workspace_id":"ws-unit","key_hash":"kh","credit_reservation_id":null,"fastpath_envelope":"` + validEnv + `"}`)},
		"a-pres-int":          {authorizationID: "a-pres-int", workspaceID: ws, reservationID: ns("r-pres-int"), payload: ns(`{"id":"a-pres-int","workspace_id":"ws-unit","key_hash":"kh","credit_reservation_id":42,"fastpath_envelope":"` + validEnv + `"}`)},
		"a-pid-wrong":         {authorizationID: "a-pid-wrong", workspaceID: ws, reservationID: ns("r-pid-wrong"), payload: envOf("a-other", "r-pid-wrong", validEnv)},
		"a-pid-miss":          {authorizationID: "a-pid-miss", workspaceID: ws, reservationID: ns("r-pid-miss"), payload: ns(`{"workspace_id":"ws-unit","key_hash":"kh","credit_reservation_id":"r-pid-miss","fastpath_envelope":"` + validEnv + `"}`)},
		"a-pid-null":          {authorizationID: "a-pid-null", workspaceID: ws, reservationID: ns("r-pid-null"), payload: ns(`{"id":null,"workspace_id":"ws-unit","key_hash":"kh","credit_reservation_id":"r-pid-null","fastpath_envelope":"` + validEnv + `"}`)},
		"a-pid-int":           {authorizationID: "a-pid-int", workspaceID: ws, reservationID: ns("r-pid-int"), payload: ns(`{"id":7,"workspace_id":"ws-unit","key_hash":"kh","credit_reservation_id":"r-pid-int","fastpath_envelope":"` + validEnv + `"}`)},
		"a-p-dupkey":          {authorizationID: "a-p-dupkey", workspaceID: ws, reservationID: ns("r-p-dupkey"), payload: ns(`{"id":"a-p-dupkey","workspace_id":"ws-unit","key_hash":"kh","credit_reservation_id":"r-p-dupkey","credit_reservation_id":"r-other","fastpath_envelope":"` + validEnv + `"}`)},
		"a-p-case":            {authorizationID: "a-p-case", workspaceID: ws, reservationID: ns("r-p-case"), payload: ns(`{"ID":"a-p-case","workspace_id":"ws-unit","key_hash":"kh","Credit_Reservation_Id":"r-p-case","fastpath_envelope":"` + validEnv + `"}`)},
		"a-p-set":             {authorizationID: "a-p-set", workspaceID: ws, reservationID: ns("r-p-set"), leaseID: ns(lease), payload: envOf("a-p-set", "r-other", validEnv)},
		"a-p-type-noids":      {authorizationID: "a-p-type-noids", workspaceID: ws, reservationID: ns("r-p-type-noids"), payload: ns(`{"fastpath_envelope":123}`)},
		"a-prev-late":         {authorizationID: "a-prev-late", workspaceID: ws, reservationID: ns("r-prev-late"), payload: envOf("a-prev-late", "r-prev-late", "prev|"+ws+"|"+lease)},
		"a-prev-early":        {authorizationID: "a-prev-early", workspaceID: ws, reservationID: ns("r-prev-early"), payload: envOf("a-prev-early", "r-prev-early", "prev|"+ws+"|"+lease)},
		"a-ws-late":           {authorizationID: "a-ws-late", workspaceID: ws, reservationID: ns("r-ws-late"), payload: envOf("a-ws-late", "r-ws-late", testEnv("cur", "other-ws", lease, "a-ws-late"))},
		"a-hold-late":         {authorizationID: "a-hold-late", workspaceID: ws, reservationID: ns("r-hold-late"), payload: envOf("a-hold-late", "r-hold-late", "cur|"+ws+"|"+lease+"|"+badHoldAuth)},
		"a-type-late":         {authorizationID: "a-type-late", workspaceID: ws, reservationID: ns("r-type-late"), payload: ns(`{"id":"a-type-late","workspace_id":"ws-unit","key_hash":"kh","credit_reservation_id":"r-type-late","fastpath_envelope":123}`)},
		"a-empty-env-late":    {authorizationID: "a-empty-env-late", workspaceID: ws, reservationID: ns("r-empty-env-late"), payload: ns(`{"id":"a-empty-env-late","workspace_id":"ws-unit","key_hash":"kh","credit_reservation_id":"r-empty-env-late","fastpath_envelope":""}`)},
		"a-json-late":         {authorizationID: "a-json-late", workspaceID: ws, reservationID: ns("r-json-late"), payload: ns(`{not-json`)},
		"a-unleased-late":     {authorizationID: "a-unleased-late", workspaceID: ws, reservationID: ns("r-unleased-late"), payload: ns(`{"fastpath_envelope":null}`)},
	}
	for k, a := range phase2Auth {
		a.keyHash = "kh"
		phase2Auth[k] = a
	}
	phase2Links := map[string]authReservationLink{
		"a-cross": {count: 2, single: "r-first"},
		"a-rev":   {count: 2, single: "r-rev-own"},
	}
	for _, rr := range phase2Res {
		if !rr.authorizationID.Valid || rr.authorizationID.StringVal == "" {
			continue
		}
		aid := rr.authorizationID.StringVal
		if _, exists := phase2Links[aid]; exists {
			continue
		}
		if aid == "a-set-dup" {
			phase2Links[aid] = authReservationLink{count: 2, single: rr.reservationID}
			continue
		}
		phase2Links[aid] = authReservationLink{count: 1, single: rr.reservationID}
	}
	if err := st.processPage(phase2Res, phase2Auth, phase2Links, nil, record); err != nil {
		t.Fatal(err)
	}
	got := st.finish()
	if !slices.Equal(handled, []string{"a-ok:r-ok:" + lease}) {
		t.Fatalf("handled candidates = %v, want only a-ok", handled)
	}
	wantMismatch := []string{
		"a-cross", "a-empty-fk", "a-null-fk", "a-p-case", "a-p-dupkey", "a-p-set", "a-p-type-noids",
		"a-pid-int", "a-pid-miss", "a-pid-null", "a-pid-wrong",
		"a-po-early", "a-po-late",
		"a-pres-int", "a-pres-miss", "a-pres-null",
		"a-rev", "a-set-dup", "a-settled-foreign", "a-wrong-fk",
		"a-ws-mismatch-early", "a-ws-mismatch-late", "a-ws-null",
		"r-absent-auth", "r-empty-auth", "r-null-auth",
	}
	wantLate := []string{
		"a-cross", "a-empty-env-late", "a-hold-late", "a-p-type-noids", "a-po-late",
		"a-prev-late", "a-type-late", "a-ws-late", "a-ws-mismatch-late",
	}
	wantUnopenable := []string{"a-empty-env-late", "a-hold-late", "a-json-late", "a-prev-early", "a-prev-late", "a-type-late", "a-ws-late"}
	if !slices.Equal(got.LinkageMismatchIDs, wantMismatch) {
		t.Fatalf("LinkageMismatchIDs = %v, want %v", got.LinkageMismatchIDs, wantMismatch)
	}
	if !slices.Equal(got.AfterCheckedAtIDs, wantLate) {
		t.Fatalf("AfterCheckedAtIDs = %v, want %v", got.AfterCheckedAtIDs, wantLate)
	}
	if !slices.Equal(got.UnopenableIDs, wantUnopenable) {
		t.Fatalf("UnopenableIDs = %v, want %v", got.UnopenableIDs, wantUnopenable)
	}
	if got.OpenAuthorizations != 31 || got.ReservationsScanned != 38 || got.Unleased != 1 || got.AlreadySet != 0 || got.SettledOrMissing != 1 {
		t.Fatalf("counts: %+v", got)
	}
}

func TestBackfillWalkStatePayloadWorkspaceAndExistingLease(t *testing.T) {
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	ws := "ws-unit"
	lease := NewLeaseID()
	otherLease := NewLeaseID()
	badHoldAuth := mustHoldAuthID(t, otherLease)
	validEnv := "cur|" + ws + "|" + lease

	ns := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	nt := func(v time.Time) spanner.NullTime { return spanner.NullTime{Time: v, Valid: true} }

	validPP := parsePayload(ns(*envelopePayload("a-1", "r-1", ws, validEnv)))
	if !payloadBindingMatches(validPP, "a-1", ws, ws, "kh", "kh", "r-1", "r-1") {
		t.Fatalf("valid payload rejected: %+v", validPP)
	}
	for name, ok := range map[string]bool{
		"typed vs res ws":       payloadBindingMatches(validPP, "a-1", ws, "ws-other", "kh", "kh", "r-1", "r-1"),
		"payload vs ws":         payloadBindingMatches(validPP, "a-1", "ws-other", "ws-other", "kh", "kh", "r-1", "r-1"),
		"empty typed ws":        payloadBindingMatches(parsePayload(ns(*envelopePayload("a-1", "r-1", "", validEnv))), "a-1", "", "", "kh", "kh", "r-1", "r-1"),
		"typed vs res key_hash": payloadBindingMatches(validPP, "a-1", ws, ws, "kh", "K2", "r-1", "r-1"),
		"payload vs key_hash":   payloadBindingMatches(validPP, "a-1", ws, ws, "K2", "K2", "r-1", "r-1"),
		"empty typed key_hash":  payloadBindingMatches(parsePayload(ns(*envelopePayloadWithKey("a-1", "r-1", ws, "", validEnv))), "a-1", ws, ws, "", "", "r-1", "r-1"),
	} {
		if ok {
			t.Fatalf("payloadBindingMatches accepted %s", name)
		}
	}

	type rowSpec struct {
		suffix    string
		createdAt time.Time
		leaseID   spanner.NullString
		payload   spanner.NullString
	}
	specs := []rowSpec{
		{"pws-wrong", before, spanner.NullString{}, ns(*envelopePayload("a-pws-wrong", "r-pws-wrong", "ws-other", validEnv))},
		{"pws-wrong-late", after, spanner.NullString{}, ns(*envelopePayload("a-pws-wrong-late", "r-pws-wrong-late", "ws-other", validEnv))},
		{"pws-miss", before, spanner.NullString{}, ns(`{"id":"a-pws-miss","key_hash":"kh","credit_reservation_id":"r-pws-miss","fastpath_envelope":"` + validEnv + `"}`)},
		{"pws-null", before, spanner.NullString{}, ns(`{"id":"a-pws-null","workspace_id":null,"key_hash":"kh","credit_reservation_id":"r-pws-null","fastpath_envelope":"` + validEnv + `"}`)},
		{"pws-int", before, spanner.NullString{}, ns(`{"id":"a-pws-int","workspace_id":9,"key_hash":"kh","credit_reservation_id":"r-pws-int","fastpath_envelope":"` + validEnv + `"}`)},
		{"pws-empty", before, spanner.NullString{}, ns(`{"id":"a-pws-empty","workspace_id":"","key_hash":"kh","credit_reservation_id":"r-pws-empty","fastpath_envelope":"` + validEnv + `"}`)},
		{"pws-dupkey", before, spanner.NullString{}, ns(`{"id":"a-pws-dupkey","workspace_id":"` + ws + `","workspace_id":"ws-other","key_hash":"kh","credit_reservation_id":"r-pws-dupkey","fastpath_envelope":"` + validEnv + `"}`)},
		{"pws-case", before, spanner.NullString{}, ns(`{"id":"a-pws-case","Workspace_Id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-pws-case","fastpath_envelope":"` + validEnv + `"}`)},
		{"pws-set", before, ns(lease), ns(*envelopePayload("a-pws-set", "r-pws-set", "ws-other", validEnv))},
		{"set-ok", before, ns(lease), ns(*envelopePayload("a-set-ok", "r-set-ok", ws, testEnv("cur", ws, lease, "a-set-ok")))},
		{"set-ok-late", after, ns(lease), ns(*envelopePayload("a-set-ok-late", "r-set-ok-late", ws, testEnv("cur", ws, lease, "a-set-ok-late")))},
		{"set-wrong", before, ns(otherLease), ns(*envelopePayload("a-set-wrong", "r-set-wrong", ws, testEnv("cur", ws, lease, "a-set-wrong")))},
		{"set-wrong-late", after, ns(otherLease), ns(*envelopePayload("a-set-wrong-late", "r-set-wrong-late", ws, testEnv("cur", ws, lease, "a-set-wrong-late")))},
		{"set-unopen-key", before, ns(lease), ns(*envelopePayload("a-set-unopen-key", "r-set-unopen-key", ws, "prev|"+ws+"|"+lease))},
		{"set-unopen-key-late", after, ns(lease), ns(*envelopePayload("a-set-unopen-key-late", "r-set-unopen-key-late", ws, "prev|"+ws+"|"+lease))},
		{"set-unopen-ws", before, ns(lease), ns(*envelopePayload("a-set-unopen-ws", "r-set-unopen-ws", ws, testEnv("cur", "ws-other", lease, "a-set-unopen-ws")))},
		{"set-unopen-hold", before, ns(lease), ns(*envelopePayload("a-set-unopen-hold", "r-set-unopen-hold", ws, "cur|"+ws+"|"+lease+"|"+badHoldAuth))},
		{"set-bad-json", before, ns(lease), ns(`{not-json`)},
		{"set-bad-envtype", before, ns(lease), ns(`{"id":"a-set-bad-envtype","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-set-bad-envtype","fastpath_envelope":123}`)},
		{"set-bad-env-noids", before, ns(lease), ns(`{"fastpath_envelope":123}`)},
		{"set-unleased-null", before, ns(lease), spanner.NullString{}},
		{"set-unleased-json", before, ns(lease), ns(`{"fastpath_envelope":null}`)},
		{"ok", before, spanner.NullString{}, ns(*envelopePayload("a-ok", "r-ok", ws, testEnv("cur", ws, lease, "a-ok")))},
	}

	resRows := make([]openReservation, 0, len(specs))
	auths := make(map[string]walkedAuth, len(specs))
	links := make(map[string]authReservationLink, len(specs))
	for _, sp := range specs {
		rid := "r-" + sp.suffix
		aid := "a-" + sp.suffix
		resRows = append(resRows, openReservation{
			reservationID:   rid,
			expiresAt:       nt(exp),
			authorizationID: ns(aid),
			createdAt:       nt(sp.createdAt),
			workspaceID:     ns(ws),
			keyHash:         ns("kh"),
		})
		auths[aid] = walkedAuth{
			authorizationID: aid,
			workspaceID:     ws,
			keyHash:         "kh",
			reservationID:   ns(rid),
			leaseID:         sp.leaseID,
			payload:         sp.payload,
		}
		links[aid] = authReservationLink{count: 1, single: rid}
	}

	st := newBackfillState(checkedAt, true, testOpener("cur"))
	leaseRetired := map[LeaseRef]bool{{Workspace: ws, LeaseID: lease}: false}
	var handled []string
	if err := st.processPage(resRows, auths, links, leaseRetired, func(auth walkedAuth, res openReservation, env verifiedEnvelope, _ bool) error {
		handled = append(handled, auth.authorizationID+":"+res.reservationID+":"+env.lease)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	got := st.finish()

	wantMismatch := []string{
		"a-pws-case", "a-pws-dupkey", "a-pws-empty", "a-pws-int", "a-pws-miss", "a-pws-null",
		"a-pws-set", "a-pws-wrong", "a-pws-wrong-late",
		"a-set-bad-env-noids", "a-set-unleased-json", "a-set-unleased-null",
		"a-set-wrong", "a-set-wrong-late",
	}
	wantUnopenable := []string{
		"a-set-bad-envtype", "a-set-bad-json", "a-set-unopen-hold",
		"a-set-unopen-key", "a-set-unopen-key-late", "a-set-unopen-ws",
	}
	wantLate := []string{"a-pws-wrong-late"}
	if !slices.Equal(handled, []string{"a-ok:r-ok:" + lease}) {
		t.Fatalf("handled = %v, want only a-ok", handled)
	}
	if !slices.Equal(got.LinkageMismatchIDs, wantMismatch) {
		t.Fatalf("LinkageMismatchIDs = %v, want %v", got.LinkageMismatchIDs, wantMismatch)
	}
	if !slices.Equal(got.UnopenableIDs, wantUnopenable) {
		t.Fatalf("UnopenableIDs = %v, want %v", got.UnopenableIDs, wantUnopenable)
	}
	if !slices.Equal(got.AfterCheckedAtIDs, wantLate) {
		t.Fatalf("AfterCheckedAtIDs = %v, want %v", got.AfterCheckedAtIDs, wantLate)
	}
	if got.AlreadySet != 2 || got.Unleased != 0 || got.OpenAuthorizations != len(specs) {
		t.Fatalf("counts: %+v", got)
	}
}

func TestBackfillWalkStateLiveLeaseAndKeyIdentity(t *testing.T) {
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	ws := "ws-unit-r6"
	liveLease := NewLeaseID()
	retiredLease := NewLeaseID()
	missingLease := NewLeaseID()
	liveEnv := "cur|" + ws + "|" + liveLease

	ns := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	nt := func(v time.Time) spanner.NullTime { return spanner.NullTime{Time: v, Valid: true} }

	type rowSpec struct {
		suffix    string
		createdAt time.Time
		resKH     spanner.NullString
		authKH    string
		settled   bool
		leaseID   spanner.NullString
		payload   spanner.NullString
	}
	specs := []rowSpec{
		{"set-live", before, ns("K1"), "K1", false, ns(liveLease), ns(*envelopePayloadWithKey("a-set-live", "r-set-live", ws, "K1", testEnv("cur", ws, liveLease, "a-set-live")))},
		{"set-ret-1", before, ns("K1"), "K1", false, ns(retiredLease), ns(*envelopePayloadWithKey("a-set-ret-1", "r-set-ret-1", ws, "K1", testEnv("cur", ws, retiredLease, "a-set-ret-1")))},
		{"set-ret-2", after, ns("K1"), "K1", false, ns(retiredLease), ns(*envelopePayloadWithKey("a-set-ret-2", "r-set-ret-2", ws, "K1", testEnv("cur", ws, retiredLease, "a-set-ret-2")))},
		{"set-miss-1", before, ns("K1"), "K1", false, ns(missingLease), ns(*envelopePayloadWithKey("a-set-miss-1", "r-set-miss-1", ws, "K1", testEnv("cur", ws, missingLease, "a-set-miss-1")))},
		{"set-miss-2", after, ns("K1"), "K1", false, ns(missingLease), ns(*envelopePayloadWithKey("a-set-miss-2", "r-set-miss-2", ws, "K1", testEnv("cur", ws, missingLease, "a-set-miss-2")))},
		{"pkh-k2", before, ns("K1"), "K1", false, spanner.NullString{}, ns(*envelopePayloadWithKey("a-pkh-k2", "r-pkh-k2", ws, "K2", liveEnv))},
		{"pkh-k2-late", after, ns("K1"), "K1", false, spanner.NullString{}, ns(*envelopePayloadWithKey("a-pkh-k2-late", "r-pkh-k2-late", ws, "K2", liveEnv))},
		{"pkh-miss", before, ns("K1"), "K1", false, spanner.NullString{}, ns(`{"id":"a-pkh-miss","workspace_id":"` + ws + `","credit_reservation_id":"r-pkh-miss","fastpath_envelope":"` + liveEnv + `"}`)},
		{"pkh-null", before, ns("K1"), "K1", false, spanner.NullString{}, ns(`{"id":"a-pkh-null","workspace_id":"` + ws + `","key_hash":null,"credit_reservation_id":"r-pkh-null","fastpath_envelope":"` + liveEnv + `"}`)},
		{"pkh-int", before, ns("K1"), "K1", false, spanner.NullString{}, ns(`{"id":"a-pkh-int","workspace_id":"` + ws + `","key_hash":7,"credit_reservation_id":"r-pkh-int","fastpath_envelope":"` + liveEnv + `"}`)},
		{"pkh-empty", before, ns("K1"), "K1", false, spanner.NullString{}, ns(`{"id":"a-pkh-empty","workspace_id":"` + ws + `","key_hash":"","credit_reservation_id":"r-pkh-empty","fastpath_envelope":"` + liveEnv + `"}`)},
		{"pkh-dupkey", before, ns("K1"), "K1", false, spanner.NullString{}, ns(`{"id":"a-pkh-dupkey","workspace_id":"` + ws + `","key_hash":"K1","key_hash":"K2","credit_reservation_id":"r-pkh-dupkey","fastpath_envelope":"` + liveEnv + `"}`)},
		{"pkh-case", before, ns("K1"), "K1", false, spanner.NullString{}, ns(`{"id":"a-pkh-case","workspace_id":"` + ws + `","Key_Hash":"K1","credit_reservation_id":"r-pkh-case","fastpath_envelope":"` + liveEnv + `"}`)},
		{"pkh-set", before, ns("K1"), "K1", false, ns(liveLease), ns(*envelopePayloadWithKey("a-pkh-set", "r-pkh-set", ws, "K2", liveEnv))},
		{"rkh-wrong", before, ns("K2"), "K1", false, spanner.NullString{}, ns(*envelopePayloadWithKey("a-rkh-wrong", "r-rkh-wrong", ws, "K1", liveEnv))},
		{"rkh-null", before, spanner.NullString{}, "K1", false, spanner.NullString{}, ns(*envelopePayloadWithKey("a-rkh-null", "r-rkh-null", ws, "K1", liveEnv))},
		{"rkh-empty", before, ns(""), "K1", false, spanner.NullString{}, ns(*envelopePayloadWithKey("a-rkh-empty", "r-rkh-empty", ws, "K1", liveEnv))},
		{"akh-empty", before, ns(""), "", false, spanner.NullString{}, ns(*envelopePayloadWithKey("a-akh-empty", "r-akh-empty", ws, "", liveEnv))},
		{"settled-kh", before, ns("K2"), "K1", true, spanner.NullString{}, ns(*envelopePayloadWithKey("a-settled-kh", "r-settled-kh", ws, "K1", liveEnv))},
		{"ok", before, ns("K1"), "K1", false, spanner.NullString{}, ns(*envelopePayloadWithKey("a-ok", "r-ok", ws, "K1", testEnv("cur", ws, liveLease, "a-ok")))},
	}

	resRows := make([]openReservation, 0, len(specs))
	auths := make(map[string]walkedAuth, len(specs))
	links := make(map[string]authReservationLink, len(specs))
	for _, sp := range specs {
		rid := "r-" + sp.suffix
		aid := "a-" + sp.suffix
		resRows = append(resRows, openReservation{
			reservationID:   rid,
			expiresAt:       nt(exp),
			authorizationID: ns(aid),
			createdAt:       nt(sp.createdAt),
			workspaceID:     ns(ws),
			keyHash:         sp.resKH,
		})
		auths[aid] = walkedAuth{
			authorizationID: aid,
			workspaceID:     ws,
			keyHash:         sp.authKH,
			reservationID:   ns(rid),
			settled:         sp.settled,
			leaseID:         sp.leaseID,
			payload:         sp.payload,
		}
		links[aid] = authReservationLink{count: 1, single: rid}
	}

	leaseRetired := map[LeaseRef]bool{
		{Workspace: ws, LeaseID: liveLease}:    false,
		{Workspace: ws, LeaseID: retiredLease}: true,
	}
	st := newBackfillState(checkedAt, true, testOpener("cur"))
	var handled []string
	if err := st.processPage(resRows, auths, links, leaseRetired, func(auth walkedAuth, res openReservation, env verifiedEnvelope, _ bool) error {
		handled = append(handled, auth.authorizationID+":"+res.reservationID+":"+env.lease)
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	got := st.finish()
	wantMismatch := []string{
		"a-akh-empty", "a-pkh-case", "a-pkh-dupkey", "a-pkh-empty", "a-pkh-int", "a-pkh-k2",
		"a-pkh-k2-late", "a-pkh-miss", "a-pkh-null", "a-pkh-set", "a-rkh-empty", "a-rkh-null",
		"a-rkh-wrong", "a-settled-kh",
	}
	if !slices.Equal(handled, []string{"a-ok:r-ok:" + liveLease}) {
		t.Fatalf("handled = %v, want only a-ok", handled)
	}
	if got.AlreadySet != 1 || got.SettledOrMissing != 0 || got.Unleased != 0 ||
		!slices.Equal(got.RetiredLeaseIDs, []string{"a-set-ret-1", "a-set-ret-2"}) ||
		!slices.Equal(got.MissingLeaseIDs, []string{"a-set-miss-1", "a-set-miss-2"}) ||
		!slices.Equal(got.LinkageMismatchIDs, wantMismatch) ||
		!slices.Equal(got.AfterCheckedAtIDs, []string{"a-pkh-k2-late"}) ||
		len(got.UnopenableIDs) != 0 {
		t.Fatalf("got = %+v", got)
	}
}

func TestFreshReservationMatches(t *testing.T) {
	ns := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	ts := time.Date(2026, 12, 15, 11, 59, 0, 0, time.UTC)
	tsOtherLoc := ts.In(time.FixedZone("UTC+2", 2*3600))
	tsLater := ts.Add(2 * time.Minute)
	nt := func(v time.Time) spanner.NullTime { return spanner.NullTime{Time: v, Valid: true} }

	walked := walkedAuth{authorizationID: "a-1", workspaceID: "ws-1", keyHash: "K1", reservationID: ns("r-1")}
	walkedRes := openReservation{reservationID: "r-1", authorizationID: ns("a-1"), workspaceID: ns("ws-1"), keyHash: ns("K1"), createdAt: nt(ts)}

	cases := []struct {
		name          string
		walkedRes     openReservation
		freshWS       string
		freshKH       string
		freshSettled  bool
		rSettled      bool
		rCreatedAt    spanner.NullTime
		rCreatedAtBad bool
		rWS           spanner.NullString
		rKH           spanner.NullString
		rAuthID       spanner.NullString
		want          bool
	}{
		{"identical", walkedRes, "ws-1", "K1", false, false, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-1"), true},
		{"same instant different location", walkedRes, "ws-1", "K1", false, false, nt(tsOtherLoc), false, ns("ws-1"), ns("K1"), ns("a-1"), true},
		{"both created_at null", openReservation{reservationID: "r-1", authorizationID: ns("a-1"), workspaceID: ns("ws-1"), keyHash: ns("K1")}, "ws-1", "K1", false, false, spanner.NullTime{}, false, ns("ws-1"), ns("K1"), ns("a-1"), true},
		{"normal concurrent settle of both rows", walkedRes, "ws-1", "K1", true, true, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-1"), true},
		{"only auth settled", walkedRes, "ws-1", "K1", true, false, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-1"), true},
		{"only reservation settled", walkedRes, "ws-1", "K1", false, true, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-1"), false},
		{"created_at changed", walkedRes, "ws-1", "K1", false, false, nt(tsLater), false, ns("ws-1"), ns("K1"), ns("a-1"), false},
		{"created_at became null", walkedRes, "ws-1", "K1", false, false, spanner.NullTime{}, false, ns("ws-1"), ns("K1"), ns("a-1"), false},
		{"created_at became non-null", openReservation{reservationID: "r-1", authorizationID: ns("a-1"), workspaceID: ns("ws-1"), keyHash: ns("K1")}, "ws-1", "K1", false, false, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-1"), false},
		{"fresh created_at unreadable", walkedRes, "ws-1", "K1", false, false, spanner.NullTime{}, true, ns("ws-1"), ns("K1"), ns("a-1"), false},
		{"snapshot created_at unreadable", openReservation{reservationID: "r-1", authorizationID: ns("a-1"), workspaceID: ns("ws-1"), keyHash: ns("K1"), createdAtBad: true}, "ws-1", "K1", false, false, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-1"), false},
		{"reservation workspace changed", walkedRes, "ws-1", "K1", false, false, nt(ts), false, ns("ws-2"), ns("K1"), ns("a-1"), false},
		{"reservation workspace null", walkedRes, "ws-1", "K1", false, false, nt(ts), false, spanner.NullString{}, ns("K1"), ns("a-1"), false},
		{"auth workspace changed", walkedRes, "ws-2", "K1", false, false, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-1"), false},
		{"both workspaces changed", walkedRes, "ws-2", "K1", false, false, nt(ts), false, ns("ws-2"), ns("K1"), ns("a-1"), false},
		{"reservation key_hash changed", walkedRes, "ws-1", "K1", false, false, nt(ts), false, ns("ws-1"), ns("K2"), ns("a-1"), false},
		{"reservation key_hash null", walkedRes, "ws-1", "K1", false, false, nt(ts), false, ns("ws-1"), spanner.NullString{}, ns("a-1"), false},
		{"auth key_hash changed", walkedRes, "ws-1", "K2", false, false, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-1"), false},
		{"both key_hashes changed", walkedRes, "ws-1", "K2", false, false, nt(ts), false, ns("ws-1"), ns("K2"), ns("a-1"), false},
		{"empty auth key_hash", walkedRes, "ws-1", "", false, false, nt(ts), false, ns("ws-1"), ns(""), ns("a-1"), false},
		{"authorization_id changed", walkedRes, "ws-1", "K1", false, false, nt(ts), false, ns("ws-1"), ns("K1"), ns("a-2"), false},
		{"authorization_id null", walkedRes, "ws-1", "K1", false, false, nt(ts), false, ns("ws-1"), ns("K1"), spanner.NullString{}, false},
	}
	for _, tc := range cases {
		res := freshReservation{
			settled:      tc.rSettled,
			createdAt:    tc.rCreatedAt,
			createdAtBad: tc.rCreatedAtBad,
			workspaceID:  tc.rWS,
			keyHash:      tc.rKH,
			authID:       tc.rAuthID,
		}
		if got := freshReservationMatches(walked, tc.walkedRes, tc.freshWS, tc.freshKH, tc.freshSettled, res); got != tc.want {
			t.Errorf("%s: got %v, want %v", tc.name, got, tc.want)
		}
	}
}

func TestBackfillLeaseIDsReservationLinkageAndCrossPhase(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	retiredAt := checkedAt.Add(-2 * time.Hour)

	insertRes := func(t *testing.T, db *spanner.Client, resID, authID, ws string, settled bool, expiresAt, createdAt *time.Time) {
		t.Helper()
		row := map[string]any{
			"reservation_id":   resID,
			"workspace_id":     ws,
			"key_hash":         "kh",
			"credit_shard":     int64(0),
			"authorization_id": authID,
			"settled":          settled,
		}
		if expiresAt != nil {
			row["expires_at"] = *expiresAt
		}
		if createdAt != nil {
			row["created_at"] = *createdAt
		}
		if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_reservation", row)}); err != nil {
			t.Fatal(err)
		}
	}
	insertAuth := func(t *testing.T, db *spanner.Client, authID, ws string, resID *string, createdAt time.Time, payload *string) {
		t.Helper()
		row := map[string]any{
			"authorization_id":       authID,
			"workspace_id":           ws,
			"key_hash":               "kh",
			"model_id":               "m",
			"provider":               "p",
			"usage_type":             "Credits",
			"estimated_microdollars": int64(1),
			"settled":                false,
			"created_at":             createdAt,
		}
		if resID != nil {
			row["reservation_id"] = *resID
		}
		if payload != nil {
			row["payload"] = *payload
		}
		if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", row)}); err != nil {
			t.Fatal(err)
		}
	}

	t.Run("cross-phase unrelated earlier reservation cannot conceal late real reservation", func(t *testing.T) {
		s, db := ownStore(t, "bflink")
		ws := "ws-link"
		okLease := NewLeaseID()
		crossLease := NewLeaseID()
		seedLeaseOn(t, db, ws, okLease, nil, nil)
		seedLeaseOn(t, db, ws, crossLease, &retiredAt, nil)

		// Reviewer's reproduction: r-first (NULL expiry, 11:59) met in phase 1,
		// r-late (13:00 expiry, 12:01) met in phase 2, a-cross names r-late.
		insertRes(t, db, "r-first", "a-cross", ws, false, nil, &before)
		insertRes(t, db, "r-late", "a-cross", ws, false, &exp, &after)
		insertAuth(t, db, "a-cross", ws, strPtr("r-late"), before, envelopePayload("a-cross", "r-late", ws, testEnv("cur", ws, crossLease, "a-cross")))

		// Reverse order: own reservation r-rev-own is early in phase 1, extra
		// reservation r-rev-extra is late in phase 2. Must not be written on
		// phase 1 and must not be marked late using the unrelated reservation.
		insertRes(t, db, "r-rev-own", "a-rev", ws, false, nil, &before)
		insertRes(t, db, "r-rev-extra", "a-rev", ws, false, &exp, &after)
		insertAuth(t, db, "a-rev", ws, strPtr("r-rev-own"), before, envelopePayload("a-rev", "r-rev-own", ws, "cur|"+ws+"|"+okLease))

		// Extra settled reservation pointing at the same authorization.
		insertRes(t, db, "r-set-extra", "a-settled-dup", ws, true, &exp, &before)
		insertRes(t, db, "r-set-own", "a-settled-dup", ws, false, nil, &before)
		insertAuth(t, db, "a-settled-dup", ws, strPtr("r-set-own"), before, envelopePayload("a-settled-dup", "r-set-own", ws, "cur|"+ws+"|"+okLease))

		// Missing and disagreeing reservation_id on the authorization.
		insertRes(t, db, "r-null-fk", "a-null-fk", ws, false, &exp, &before)
		insertAuth(t, db, "a-null-fk", ws, nil, before, envelopePayload("a-null-fk", "r-null-fk", ws, "cur|"+ws+"|"+okLease))
		insertRes(t, db, "r-wrong-fk", "a-wrong-fk", ws, false, &exp, &before)
		insertAuth(t, db, "a-wrong-fk", ws, strPtr("r-nonexistent"), before, envelopePayload("a-wrong-fk", "r-nonexistent", ws, "cur|"+ws+"|"+okLease))

		// Open reservations with NULL authorization_id or absent authorization
		// fail closed by reservation id.
		if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_reservation", map[string]any{
			"reservation_id": "r-null-auth", "workspace_id": ws, "key_hash": "kh", "credit_shard": int64(0),
			"settled": false, "expires_at": exp, "created_at": before,
		})}); err != nil {
			t.Fatal(err)
		}
		insertRes(t, db, "r-absent-auth", "a-absent", ws, false, &exp, &before)

		// Reservation workspace_id disagrees with authorization workspace_id.
		insertRes(t, db, "r-ws-mismatch", "a-ws-mismatch", "ws-other", false, &exp, &before)
		insertAuth(t, db, "a-ws-mismatch", ws, strPtr("r-ws-mismatch"), before, envelopePayload("a-ws-mismatch", "r-ws-mismatch", ws, "cur|"+ws+"|"+okLease))

		// Reviewer's payload_only cases (early and late), wrong payload id, and missing credit_reservation_id.
		insertBackfillPair(t, db, "r-po-early", "a-po-early", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-po-early", "r-other", ws, "cur|"+ws+"|"+okLease))
		insertBackfillPair(t, db, "r-po-late", "a-po-late", ws, false, false, &exp, &after, before, nil,
			envelopePayload("a-po-late", "r-other", ws, "cur|"+ws+"|"+okLease))
		insertBackfillPair(t, db, "r-bad-pid", "a-bad-pid", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-other", "r-bad-pid", ws, "cur|"+ws+"|"+okLease))
		insertBackfillPair(t, db, "r-miss-pres", "a-miss-pres", ws, false, false, &exp, &before, before, nil,
			strPtr(`{"id":"a-miss-pres","workspace_id":"ws-link","key_hash":"kh","fastpath_envelope":"cur|`+ws+`|`+okLease+`"}`))

		// Control: properly paired early row is written (distinct owner hold from mismatched rows above).
		insertBackfillPair(t, db, "r-ok", "a-ok", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-ok", "r-ok", ws, testEnv("cur", ws, okLease, "a-ok")))

		wantMismatch := []string{
			"a-bad-pid", "a-cross", "a-miss-pres", "a-null-fk", "a-po-early", "a-po-late",
			"a-rev", "a-settled-dup", "a-wrong-fk", "a-ws-mismatch", "r-absent-auth", "r-null-auth",
		}
		wantAfter := []string{"a-cross", "a-po-late"}

		for _, apply := range []bool{false, true} {
			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				PageSize:     1,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatalf("apply=%v: %v", apply, err)
			}
			wantWritten, wantWould := 0, 1
			if apply {
				wantWritten, wantWould = 1, 0
			}
			if res.Written != wantWritten || res.WouldWrite != wantWould ||
				res.ReservationsScanned != 15 || res.OpenAuthorizations != 11 ||
				res.RetirementsCleared != 0 || res.WouldClearRetirements != 0 {
				t.Fatalf("apply=%v counts: %+v", apply, res)
			}
			if !slices.Equal(res.LinkageMismatchIDs, wantMismatch) || !slices.Equal(res.AfterCheckedAtIDs, wantAfter) {
				t.Fatalf("apply=%v lists: mismatch=%v after=%v", apply, res.LinkageMismatchIDs, res.AfterCheckedAtIDs)
			}
		}
		if got := authLeaseIDOn(t, db, "a-ok"); !got.Valid || got.StringVal != okLease {
			t.Fatalf("a-ok lease_id = %v, want %q", got, okLease)
		}
		for _, id := range wantMismatch {
			if !strings.HasPrefix(id, "a-") {
				continue
			}
			if got := authLeaseIDOn(t, db, id); got.Valid {
				t.Fatalf("mismatched row %s was written: %v", id, got)
			}
		}
		if got := leaseRetireAt(t, db, LeaseRef{Workspace: ws, LeaseID: crossLease}); !got.Valid {
			t.Fatal("mismatched row's retired lease had retire_at cleared")
		}
	})

	t.Run("linkage changed between snapshot and write is rejected without writing", func(t *testing.T) {
		s, db := ownStore(t, "bflinkr")
		ws := "ws-linkr"
		lease := NewLeaseID()
		otherLease := NewLeaseID()
		seedLeaseOn(t, db, ws, lease, nil, nil)
		seedLeaseOn(t, db, ws, otherLease, nil, nil)
		for _, pair := range [][2]string{
			{"r-relink", "a-relink"},
			{"r-dup", "a-dup"},
			{"r-res-settled", "a-res-settled"},
			{"r-both-settled", "a-both-settled"},
			{"r-res-created-early", "a-res-created-early"},
			{"r-res-ws", "a-res-ws"},
			{"r-res-auth", "a-res-auth"},
			{"r-lease-and-relink", "a-lease-and-relink"},
			{"r-payload-only-race", "a-payload-only-race"},
			{"r-payload-id-race", "a-payload-id-race"},
			{"r-res-deleted", "a-res-deleted"},
		} {
			insertBackfillPair(t, db, pair[0], pair[1], ws, false, false, &exp, &before, before, nil,
				envelopePayload(pair[1], pair[0], ws, testEnv("cur", ws, lease, pair[1])))
		}
		insertBackfillPair(t, db, "r-res-created-late", "a-res-created-late", ws, false, false, &exp, &after, before, nil,
			envelopePayload("a-res-created-late", "r-res-created-late", ws, testEnv("cur", ws, lease, "a-res-created-late")))

		execSQL := func(label, sql string, params map[string]any) {
			if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				_, err := txn.Update(ctx, spanner.Statement{SQL: sql, Params: params})
				return err
			}); err != nil {
				t.Errorf("%s: %v", label, err)
			}
		}

		s.backfillBeforeWrite = func(authID string) {
			switch authID {
			case "a-relink":
				execSQL(authID, `UPDATE tr_gateway_authorization SET reservation_id = 'r-other' WHERE authorization_id = @a`, map[string]any{"a": authID})
			case "a-dup":
				insertRes(t, db, "r-dup-second", authID, ws, false, &exp, &after)
			case "a-res-settled":
				execSQL(authID, `UPDATE tr_reservation SET settled = TRUE WHERE reservation_id = 'r-res-settled'`, nil)
			case "a-both-settled":
				if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					if _, err := txn.Update(ctx, spanner.Statement{SQL: `UPDATE tr_reservation SET settled = TRUE WHERE reservation_id = 'r-both-settled'`}); err != nil {
						return err
					}
					_, err := txn.Update(ctx, spanner.Statement{SQL: `UPDATE tr_gateway_authorization SET settled = TRUE WHERE authorization_id = 'a-both-settled'`})
					return err
				}); err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			case "a-res-created-early":
				execSQL(authID, `UPDATE tr_reservation SET created_at = @c WHERE reservation_id = 'r-res-created-early'`, map[string]any{"c": after})
			case "a-res-created-late":
				execSQL(authID, `UPDATE tr_reservation SET created_at = @c WHERE reservation_id = 'r-res-created-late'`, map[string]any{"c": before})
			case "a-res-ws":
				execSQL(authID, `UPDATE tr_reservation SET workspace_id = 'ws-other' WHERE reservation_id = 'r-res-ws'`, nil)
			case "a-res-auth":
				execSQL(authID, `UPDATE tr_reservation SET authorization_id = 'a-other' WHERE reservation_id = 'r-res-auth'`, nil)
			case "a-lease-and-relink":
				execSQL(authID, `UPDATE tr_gateway_authorization SET lease_id = @l, reservation_id = 'r-other' WHERE authorization_id = @a`,
					map[string]any{"a": authID, "l": otherLease})
			case "a-payload-only-race":
				execSQL(authID, `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
					map[string]any{"a": authID, "p": *envelopePayload(authID, "r-other", ws, "cur|"+ws+"|"+lease)})
			case "a-payload-id-race":
				execSQL(authID, `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
					map[string]any{"a": authID, "p": *envelopePayload("a-other", "r-payload-id-race", ws, "cur|"+ws+"|"+lease)})
			case "a-res-deleted":
				execSQL(authID, `DELETE FROM tr_reservation WHERE reservation_id = 'r-res-deleted'`, nil)
			}
		}
		t.Cleanup(func() { s.backfillBeforeWrite = nil })

		res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
			CheckedAt:    checkedAt,
			Apply:        true,
			OpenEnvelope: testOpener("cur"),
		})
		if err != nil {
			t.Fatal(err)
		}
		wantMismatch := []string{
			"a-dup", "a-lease-and-relink", "a-payload-id-race", "a-payload-only-race", "a-relink",
			"a-res-auth", "a-res-created-early", "a-res-created-late", "a-res-deleted", "a-res-settled", "a-res-ws",
		}
		if res.Written != 0 || res.ChangedBeforeWrite != 1 ||
			!slices.Equal(res.LinkageMismatchIDs, wantMismatch) ||
			!slices.Equal(res.AfterCheckedAtIDs, []string{"a-res-created-late"}) {
			t.Fatalf("race result: %+v", res)
		}
		for _, id := range wantMismatch {
			got := authLeaseIDOn(t, db, id)
			if id == "a-lease-and-relink" {
				if !got.Valid || got.StringVal != otherLease {
					t.Fatalf("a-lease-and-relink lease_id = %v, want %q", got, otherLease)
				}
				continue
			}
			if got.Valid {
				t.Fatalf("raced row %s was written: %v", id, got)
			}
		}
	})

	t.Run("payload workspace and already-set lease_id in snapshot and candidate txn", func(t *testing.T) {
		s, db := ownStore(t, "bfpwsl")
		ws := "ws-pwsl"
		lease := NewLeaseID()
		otherLease := NewLeaseID()
		seedLeaseOn(t, db, ws, lease, nil, nil)
		seedLeaseOn(t, db, ws, otherLease, nil, nil)
		validEnv := "cur|" + ws + "|" + lease

		// Snapshot cases.
		insertBackfillPair(t, db, "r-wrong-pws", "a-wrong-pws", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-wrong-pws", "r-wrong-pws", "ws-other", validEnv))
		insertBackfillPair(t, db, "r-miss-pws", "a-miss-pws", ws, false, false, &exp, &before, before, nil,
			strPtr(`{"id":"a-miss-pws","key_hash":"kh","credit_reservation_id":"r-miss-pws","fastpath_envelope":"`+validEnv+`"}`))
		insertBackfillPair(t, db, "r-wrong-lease", "a-wrong-lease", ws, false, false, &exp, &before, before, &otherLease,
			envelopePayload("a-wrong-lease", "r-wrong-lease", ws, testEnv("cur", ws, lease, "a-wrong-lease")))
		insertBackfillPair(t, db, "r-unopen-set", "a-unopen-set", ws, false, false, &exp, &before, before, &lease,
			envelopePayload("a-unopen-set", "r-unopen-set", ws, "prev|"+ws+"|"+lease))
		insertBackfillPair(t, db, "r-unleased-set", "a-unleased-set", ws, false, false, &exp, &before, before, &lease, nil)
		insertBackfillPair(t, db, "r-ok-set", "a-ok-set", ws, false, false, &exp, &before, before, &lease,
			envelopePayload("a-ok-set", "r-ok-set", ws, testEnv("cur", ws, lease, "a-ok-set")))

		// Candidate-transaction race cases plus control.
		for _, pair := range [][2]string{
			{"r-fresh-pws", "a-fresh-pws"},
			{"r-fresh-pws-miss", "a-fresh-pws-miss"},
			{"r-fresh-wrong-lease", "a-fresh-wrong-lease"},
			{"r-fresh-unopen-lease", "a-fresh-unopen-lease"},
			{"r-fresh-unleased-lease", "a-fresh-unleased-lease"},
			{"r-fresh-ok-lease", "a-fresh-ok-lease"},
			{"r-ok", "a-ok"},
		} {
			insertBackfillPair(t, db, pair[0], pair[1], ws, false, false, &exp, &before, before, nil,
				envelopePayload(pair[1], pair[0], ws, testEnv("cur", ws, lease, pair[1])))
		}

		execSQL := func(label, sql string, params map[string]any) {
			mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
			defer cancel()
			if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				_, err := txn.Update(ctx, spanner.Statement{SQL: sql, Params: params})
				return err
			}); err != nil {
				t.Errorf("%s: %v", label, err)
			}
		}

		s.backfillBeforeWrite = func(authID string) {
			switch authID {
			case "a-fresh-pws":
				execSQL(authID, `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
					map[string]any{"a": authID, "p": *envelopePayload(authID, "r-fresh-pws", "ws-other", validEnv)})
			case "a-fresh-pws-miss":
				execSQL(authID, `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
					map[string]any{"a": authID, "p": `{"id":"a-fresh-pws-miss","key_hash":"kh","credit_reservation_id":"r-fresh-pws-miss","fastpath_envelope":"` + validEnv + `"}`})
			case "a-fresh-wrong-lease":
				execSQL(authID, `UPDATE tr_gateway_authorization SET lease_id = @l WHERE authorization_id = @a`,
					map[string]any{"a": authID, "l": otherLease})
			case "a-fresh-unopen-lease":
				execSQL(authID, `UPDATE tr_gateway_authorization SET lease_id = @l, payload = @p WHERE authorization_id = @a`,
					map[string]any{"a": authID, "l": lease, "p": *envelopePayload(authID, "r-fresh-unopen-lease", ws, "prev|"+ws+"|"+lease)})
			case "a-fresh-unleased-lease":
				execSQL(authID, `UPDATE tr_gateway_authorization SET lease_id = @l, payload = NULL WHERE authorization_id = @a`,
					map[string]any{"a": authID, "l": lease})
			case "a-fresh-ok-lease":
				execSQL(authID, `UPDATE tr_gateway_authorization SET lease_id = @l WHERE authorization_id = @a`,
					map[string]any{"a": authID, "l": lease})
			}
		}
		t.Cleanup(func() { s.backfillBeforeWrite = nil })

		res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
			CheckedAt:    checkedAt,
			Apply:        true,
			OpenEnvelope: testOpener("cur"),
		})
		if err != nil {
			t.Fatal(err)
		}
		wantMismatch := []string{
			"a-fresh-pws", "a-fresh-pws-miss", "a-fresh-unleased-lease", "a-fresh-wrong-lease",
			"a-miss-pws", "a-unleased-set", "a-wrong-lease", "a-wrong-pws",
		}
		wantUnopenable := []string{"a-fresh-unopen-lease", "a-unopen-set"}
		if res.ReservationsScanned != 13 || res.OpenAuthorizations != 13 ||
			res.AlreadySet != 1 || res.ChangedBeforeWrite != 1 || res.Written != 1 || res.Unleased != 0 ||
			len(res.AfterCheckedAtIDs) != 0 || len(res.MissingLeaseIDs) != 0 || len(res.RetiredLeaseIDs) != 0 ||
			!slices.Equal(res.LinkageMismatchIDs, wantMismatch) ||
			!slices.Equal(res.UnopenableIDs, wantUnopenable) {
			t.Fatalf("result: %+v", res)
		}
		for _, id := range []string{"a-wrong-pws", "a-miss-pws", "a-fresh-pws", "a-fresh-pws-miss"} {
			if got := authLeaseIDOn(t, db, id); got.Valid {
				t.Fatalf("%s was written: %v", id, got)
			}
		}
		for _, id := range []string{"a-wrong-lease", "a-fresh-wrong-lease"} {
			if got := authLeaseIDOn(t, db, id); !got.Valid || got.StringVal != otherLease {
				t.Fatalf("%s lease_id = %v, want %q", id, got, otherLease)
			}
		}
		for _, id := range []string{"a-ok-set", "a-unopen-set", "a-unleased-set", "a-fresh-unopen-lease", "a-fresh-unleased-lease", "a-fresh-ok-lease", "a-ok"} {
			if got := authLeaseIDOn(t, db, id); !got.Valid || got.StringVal != lease {
				t.Fatalf("%s lease_id = %v, want %q", id, got, lease)
			}
		}
	})
}

func TestBackfillLeaseIDsLateEvidenceBeforeEnvelopeOpen(t *testing.T) {
	s, db := ownStore(t, "bflateu")
	ctx := context.Background()
	ws := "ws-lateu"
	lease := NewLeaseID()
	seedLeaseOn(t, db, ws, lease, nil, nil)
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)

	insertBackfillPair(t, db, "r-prev-at", "a-prev-at", ws, false, false, &exp, &checkedAt, before, nil,
		envelopePayload("a-prev-at", "r-prev-at", ws, "prev|"+ws+"|"+lease))
	insertBackfillPair(t, db, "r-ws-after", "a-ws-after", ws, false, false, &exp, &after, before, nil,
		envelopePayload("a-ws-after", "r-ws-after", ws, "cur|other-ws|"+lease))
	insertBackfillPair(t, db, "r-type-nullts", "a-type-nullts", ws, false, false, &exp, nil, before, nil,
		strPtr(`{"id":"a-type-nullts","workspace_id":"ws-lateu","key_hash":"kh","credit_reservation_id":"r-type-nullts","fastpath_envelope":123}`))
	insertBackfillPair(t, db, "r-json-after", "a-json-after", ws, false, false, &exp, &after, before, nil,
		strPtr(`{not-json`))
	insertBackfillPair(t, db, "r-unleased-after", "a-unleased-after", ws, false, false, &exp, &after, before, nil,
		strPtr(`{"fastpath_envelope":null}`))

	res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        true,
		OpenEnvelope: testOpener("cur"),
	})
	if err != nil {
		t.Fatal(err)
	}
	wantAfter := []string{"a-prev-at", "a-type-nullts", "a-ws-after"}
	wantUnopenable := []string{"a-json-after", "a-prev-at", "a-type-nullts", "a-ws-after"}
	if res.Written != 0 || res.Unleased != 1 ||
		!slices.Equal(res.AfterCheckedAtIDs, wantAfter) ||
		!slices.Equal(res.UnopenableIDs, wantUnopenable) {
		t.Fatalf("result: %+v", res)
	}
}

func TestBackfillLeaseIDsAlreadySetAndConcurrentFillRequireLiveLease(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)
	retiredAt := checkedAt.Add(-2 * time.Hour)
	censusNow := checkedAt.Add(2 * time.Hour)

	for _, tc := range []struct {
		name    string
		retired bool
	}{
		{"retired_lease", true},
		{"missing_lease", false},
	} {
		t.Run("isolated a-ok-set with "+tc.name, func(t *testing.T) {
			s, db := ownStore(t, "bfsetlive")
			ws := "ws-setlive"
			lease := NewLeaseID()
			if tc.retired {
				seedLeaseOn(t, db, ws, lease, &retiredAt, nil)
			}
			insertBackfillPair(t, db, "r-ok-set", "a-ok-set", ws, false, false, &exp, &before, before, &lease,
				envelopePayload("a-ok-set", "r-ok-set", ws, "cur|"+ws+"|"+lease))

			for _, apply := range []bool{false, true} {
				res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
					CheckedAt:    checkedAt,
					Apply:        apply,
					OpenEnvelope: testOpener("cur"),
				})
				if err != nil {
					t.Fatalf("apply=%v: %v", apply, err)
				}
				var wantMissing, wantRetired []string
				if tc.retired {
					wantRetired = []string{"a-ok-set"}
				} else {
					wantMissing = []string{"a-ok-set"}
				}
				if res.AlreadySet != 0 || res.Written != 0 || res.WouldWrite != 0 ||
					res.RetirementsCleared != 0 || res.WouldClearRetirements != 0 ||
					!slices.Equal(res.MissingLeaseIDs, wantMissing) ||
					!slices.Equal(res.RetiredLeaseIDs, wantRetired) ||
					len(res.LinkageMismatchIDs) != 0 || len(res.UnopenableIDs) != 0 {
					t.Fatalf("apply=%v: %+v", apply, res)
				}
				if tc.retired {
					if got := leaseRetireAt(t, db, LeaseRef{Workspace: ws, LeaseID: lease}); !got.Valid {
						t.Fatalf("apply=%v: retire_at was cleared for already-set row", apply)
					}
				}
			}
			// Census lists only unretired leases, so it does not see this row.
			cen, err := s.LeaseCensus(ctx, LeaseCensusOptions{T: checkedAt, Now: censusNow, Apply: false})
			if err != nil || cen.LeasesListed != 0 || len(cen.FoundLeaseIDs) != 0 {
				t.Fatalf("census: %+v %v", cen, err)
			}
		})
	}

	t.Run("snapshot deduplicates tr_lease reads per distinct lease and skips mismatched lease_id", func(t *testing.T) {
		var mu sync.Mutex
		leaseReads := map[LeaseRef]int{}
		s, rawDB, _ := interceptedStore(t, "bfleasededup", nil, func(_ context.Context, _ string, msg any) error {
			r, ok := msg.(*spannerpb.ReadRequest)
			if !ok || r.GetTable() != "tr_lease" {
				return nil
			}
			mu.Lock()
			defer mu.Unlock()
			for _, k := range r.GetKeySet().GetKeys() {
				vals := k.GetValues()
				if len(vals) == 2 {
					leaseReads[LeaseRef{Workspace: vals[0].GetStringValue(), LeaseID: vals[1].GetStringValue()}]++
				}
			}
			return nil
		})
		ws := "ws-dedup"
		liveLease := NewLeaseID()
		retiredLease := NewLeaseID()
		wrongLease := NewLeaseID()
		seedLeaseOn(t, rawDB, ws, liveLease, nil, nil)
		seedLeaseOn(t, rawDB, ws, retiredLease, &retiredAt, nil)
		seedLeaseOn(t, rawDB, ws, wrongLease, nil, nil)
		for _, id := range []string{"1", "2"} {
			insertBackfillPair(t, rawDB, "r-live-"+id, "a-live-"+id, ws, false, false, &exp, &before, before, &liveLease,
				envelopePayload("a-live-"+id, "r-live-"+id, ws, testEnv("cur", ws, liveLease, "a-live-"+id)))
			insertBackfillPair(t, rawDB, "r-ret-"+id, "a-ret-"+id, ws, false, false, &exp, &before, before, &retiredLease,
				envelopePayload("a-ret-"+id, "r-ret-"+id, ws, testEnv("cur", ws, retiredLease, "a-ret-"+id)))
		}
		insertBackfillPair(t, rawDB, "r-wrong", "a-wrong", ws, false, false, &exp, &before, before, &wrongLease,
			envelopePayload("a-wrong", "r-wrong", ws, testEnv("cur", ws, liveLease, "a-wrong")))

		res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
			CheckedAt:    checkedAt,
			Apply:        true,
			PageSize:     20,
			OpenEnvelope: testOpener("cur"),
		})
		if err != nil {
			t.Fatal(err)
		}
		if res.AlreadySet != 2 ||
			!slices.Equal(res.RetiredLeaseIDs, []string{"a-ret-1", "a-ret-2"}) ||
			!slices.Equal(res.LinkageMismatchIDs, []string{"a-wrong"}) {
			t.Fatalf("result: %+v", res)
		}
		mu.Lock()
		defer mu.Unlock()
		if leaseReads[LeaseRef{Workspace: ws, LeaseID: liveLease}] != 1 ||
			leaseReads[LeaseRef{Workspace: ws, LeaseID: retiredLease}] != 1 ||
			leaseReads[LeaseRef{Workspace: ws, LeaseID: wrongLease}] != 0 {
			t.Fatalf("tr_lease reads = %+v", leaseReads)
		}
	})

	for _, apply := range []bool{false, true} {
		name := "dry"
		if apply {
			name = "apply"
		}
		t.Run("concurrent matching fill requires live lease ("+name+")", func(t *testing.T) {
			s, db := ownStore(t, "bffilllive")
			ws := "ws-filllive"
			liveLease := NewLeaseID()
			retiredLease := NewLeaseID()
			missingLease := NewLeaseID()
			seedLeaseOn(t, db, ws, liveLease, nil, nil)
			seedLeaseOn(t, db, ws, retiredLease, &retiredAt, nil)
			seedLeaseOn(t, db, ws, missingLease, nil, nil)

			insertBackfillPair(t, db, "r-fill-live", "a-fill-live", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-fill-live", "r-fill-live", ws, "cur|"+ws+"|"+liveLease))
			insertBackfillPair(t, db, "r-fill-ret", "a-fill-ret", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-fill-ret", "r-fill-ret", ws, "cur|"+ws+"|"+retiredLease))
			insertBackfillPair(t, db, "r-fill-miss", "a-fill-miss", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-fill-miss", "r-fill-miss", ws, "cur|"+ws+"|"+missingLease))

			s.backfillBeforeWrite = func(authID string) {
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				_, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					var target string
					switch authID {
					case "a-fill-live":
						target = liveLease
					case "a-fill-ret":
						target = retiredLease
					case "a-fill-miss":
						target = missingLease
						if _, err := txn.Update(ctx, spanner.Statement{
							SQL:    `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`,
							Params: map[string]any{"w": ws, "l": missingLease},
						}); err != nil {
							return err
						}
					default:
						return nil
					}
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET lease_id = @l WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID, "l": target},
					})
					return err
				})
				if err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			if res.ChangedBeforeWrite != 1 || res.AlreadySet != 0 || res.Written != 0 || res.WouldWrite != 0 ||
				res.RetirementsCleared != 0 || res.WouldClearRetirements != 0 ||
				!slices.Equal(res.RetiredLeaseIDs, []string{"a-fill-ret"}) ||
				!slices.Equal(res.MissingLeaseIDs, []string{"a-fill-miss"}) ||
				len(res.LinkageMismatchIDs) != 0 || len(res.UnopenableIDs) != 0 {
				t.Fatalf("result: %+v", res)
			}
			if got := leaseRetireAt(t, db, LeaseRef{Workspace: ws, LeaseID: retiredLease}); !got.Valid {
				t.Fatal("retired lease retire_at was cleared on concurrent matching fill")
			}
		})
	}
}

func TestBackfillLeaseIDsCandidateKeepsEnvelopeIdentity(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)

	for _, apply := range []bool{false, true} {
		mode := "dry"
		if apply {
			mode = "apply"
		}
		t.Run("isolated payload NULL leaves lease_id NULL and blocks clean ("+mode+")", func(t *testing.T) {
			s, db := ownStore(t, "bfnullp")
			ws := "ws-nullp"
			lease := NewLeaseID()
			seedLeaseOn(t, db, ws, lease, nil, nil)
			insertBackfillPair(t, db, "r-null-p", "a-null-p", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-null-p", "r-null-p", ws, "cur|"+ws+"|"+lease))

			s.backfillBeforeWrite = func(authID string) {
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET payload = NULL WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID},
					})
					return err
				}); err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			if res.Unleased != 0 || res.ChangedBeforeWrite != 0 || res.Written != 0 || res.WouldWrite != 0 ||
				!slices.Equal(res.LinkageMismatchIDs, []string{"a-null-p"}) {
				t.Fatalf("result: %+v", res)
			}
			if got := authLeaseIDOn(t, db, "a-null-p"); got.Valid {
				t.Fatalf("a-null-p was written: %v", got)
			}
		})

		t.Run("envelope replaced with other lease or hold auth or null envelope vs settle ("+mode+")", func(t *testing.T) {
			s, db := ownStore(t, "bfenvid")
			ws := "ws-envid"
			lease := NewLeaseID()
			otherLease := NewLeaseID()
			seedLeaseOn(t, db, ws, lease, nil, nil)
			seedLeaseOn(t, db, ws, otherLease, nil, nil)
			altHoldAuth := mustHoldAuthID(t, lease)
			for altHoldAuth == testHoldAuthFor(lease, "a-alt-hold") {
				altHoldAuth = mustHoldAuthID(t, lease)
			}
			otherEnv := "cur|" + ws + "|" + otherLease
			altHoldEnv := "cur|" + ws + "|" + lease + "|" + altHoldAuth

			for _, pair := range [][2]string{
				{"r-other-env", "a-other-env"},
				{"r-other-both", "a-other-both"},
				{"r-alt-hold", "a-alt-hold"},
				{"r-null-env", "a-null-env"},
				{"r-settled", "a-settled"},
			} {
				insertBackfillPair(t, db, pair[0], pair[1], ws, false, false, &exp, &before, before, nil,
					envelopePayload(pair[1], pair[0], ws, testEnv("cur", ws, lease, pair[1])))
			}

			s.backfillBeforeWrite = func(authID string) {
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				_, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					switch authID {
					case "a-other-env":
						_, err := txn.Update(ctx, spanner.Statement{
							SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
							Params: map[string]any{"a": authID, "p": *envelopePayload(authID, "r-other-env", ws, otherEnv)},
						})
						return err
					case "a-other-both":
						_, err := txn.Update(ctx, spanner.Statement{
							SQL:    `UPDATE tr_gateway_authorization SET lease_id = @l, payload = @p WHERE authorization_id = @a`,
							Params: map[string]any{"a": authID, "l": otherLease, "p": *envelopePayload(authID, "r-other-both", ws, otherEnv)},
						})
						return err
					case "a-alt-hold":
						_, err := txn.Update(ctx, spanner.Statement{
							SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
							Params: map[string]any{"a": authID, "p": *envelopePayload(authID, "r-alt-hold", ws, altHoldEnv)},
						})
						return err
					case "a-null-env":
						_, err := txn.Update(ctx, spanner.Statement{
							SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
							Params: map[string]any{"a": authID, "p": `{"id":"a-null-env","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-null-env","fastpath_envelope":null}`},
						})
						return err
					case "a-settled":
						if _, err := txn.Update(ctx, spanner.Statement{
							SQL: `UPDATE tr_reservation SET settled = TRUE WHERE reservation_id = 'r-settled'`,
						}); err != nil {
							return err
						}
						_, err := txn.Update(ctx, spanner.Statement{
							SQL: `UPDATE tr_gateway_authorization SET settled = TRUE WHERE authorization_id = 'a-settled'`,
						})
						return err
					}
					return nil
				})
				if err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			wantMismatch := []string{"a-alt-hold", "a-null-env", "a-other-both", "a-other-env"}
			if res.Unleased != 0 || res.ChangedBeforeWrite != 1 || res.Written != 0 || res.WouldWrite != 0 ||
				!slices.Equal(res.LinkageMismatchIDs, wantMismatch) {
				t.Fatalf("result: %+v", res)
			}
			for _, id := range []string{"a-alt-hold", "a-null-env", "a-other-env", "a-settled"} {
				if got := authLeaseIDOn(t, db, id); got.Valid {
					t.Fatalf("%s was written: %v", id, got)
				}
			}
			if got := authLeaseIDOn(t, db, "a-other-both"); !got.Valid || got.StringVal != otherLease {
				t.Fatalf("a-other-both lease_id = %v, want %q", got, otherLease)
			}
		})
	}
}

func TestBackfillLeaseIDsDeletedAuthWithOpenReservation(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)

	for _, apply := range []bool{false, true} {
		mode := "dry"
		if apply {
			mode = "apply"
		}
		t.Run("isolated early deleted auth with open reservation blocks clean on first pass ("+mode+")", func(t *testing.T) {
			s, db := ownStore(t, "bfdelearly")
			ws := "ws-delearly"
			lease := NewLeaseID()
			seedLeaseOn(t, db, ws, lease, nil, nil)
			insertBackfillPair(t, db, "r-gone-auth", "a-gone-auth", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-gone-auth", "r-gone-auth", ws, "cur|"+ws+"|"+lease))

			s.backfillBeforeWrite = func(authID string) {
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `DELETE FROM tr_gateway_authorization WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID},
					})
					return err
				}); err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			if res.ChangedBeforeWrite != 0 || res.Written != 0 || res.WouldWrite != 0 ||
				len(res.AfterCheckedAtIDs) != 0 ||
				!slices.Equal(res.LinkageMismatchIDs, []string{"r-gone-auth"}) {
				t.Fatalf("result: %+v", res)
			}
		})
	}

	t.Run("deleted auth whose reservation is also deleted or settled counts as changed_before_write", func(t *testing.T) {
		s, db := ownStore(t, "bfdelclean")
		ws := "ws-delclean"
		lease := NewLeaseID()
		seedLeaseOn(t, db, ws, lease, nil, nil)
		insertBackfillPair(t, db, "r-del-both", "a-del-both", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-del-both", "r-del-both", ws, testEnv("cur", ws, lease, "a-del-both")))
		insertBackfillPair(t, db, "r-del-set", "a-del-set", ws, false, false, &exp, &before, before, nil,
			envelopePayload("a-del-set", "r-del-set", ws, testEnv("cur", ws, lease, "a-del-set")))

		s.backfillBeforeWrite = func(authID string) {
			mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
			defer cancel()
			if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				if _, err := txn.Update(ctx, spanner.Statement{
					SQL:    `DELETE FROM tr_gateway_authorization WHERE authorization_id = @a`,
					Params: map[string]any{"a": authID},
				}); err != nil {
					return err
				}
				if authID == "a-del-both" {
					_, err := txn.Update(ctx, spanner.Statement{
						SQL: `DELETE FROM tr_reservation WHERE reservation_id = 'r-del-both'`,
					})
					return err
				}
				_, err := txn.Update(ctx, spanner.Statement{
					SQL: `UPDATE tr_reservation SET settled = TRUE WHERE reservation_id = 'r-del-set'`,
				})
				return err
			}); err != nil {
				t.Errorf("%s: %v", authID, err)
			}
		}
		t.Cleanup(func() { s.backfillBeforeWrite = nil })

		res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
			CheckedAt:    checkedAt,
			Apply:        true,
			OpenEnvelope: testOpener("cur"),
		})
		if err != nil {
			t.Fatal(err)
		}
		if res.ChangedBeforeWrite != 2 || res.Written != 0 || len(res.LinkageMismatchIDs) != 0 {
			t.Fatalf("result: %+v", res)
		}
	})
}

func TestBackfillLeaseIDsKeyIdentity(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)

	insertKeyPair := func(t *testing.T, db *spanner.Client, resID, authID, ws string, resKH *string, authKH string,
		resCreatedAt time.Time, leaseID, payload *string) {
		t.Helper()
		res := map[string]any{
			"reservation_id":   resID,
			"workspace_id":     ws,
			"credit_shard":     int64(0),
			"authorization_id": authID,
			"settled":          false,
			"expires_at":       exp,
			"created_at":       resCreatedAt,
		}
		if resKH != nil {
			res["key_hash"] = *resKH
		}
		auth := map[string]any{
			"authorization_id":       authID,
			"workspace_id":           ws,
			"key_hash":               authKH,
			"reservation_id":         resID,
			"model_id":               "m",
			"provider":               "p",
			"usage_type":             "Credits",
			"estimated_microdollars": int64(1),
			"settled":                false,
			"created_at":             before,
		}
		if leaseID != nil {
			auth["lease_id"] = *leaseID
		}
		if payload != nil {
			auth["payload"] = *payload
		}
		if _, err := db.Apply(ctx, []*spanner.Mutation{
			spanner.InsertMap("tr_reservation", res),
			spanner.InsertMap("tr_gateway_authorization", auth),
		}); err != nil {
			t.Fatal(err)
		}
	}

	t.Run("snapshot rejects K1/K2 payload and typed key_hash mismatches", func(t *testing.T) {
		s, db := ownStore(t, "bfkhsnap")
		ws := "ws-khsnap"
		lease := NewLeaseID()
		seedLeaseOn(t, db, ws, lease, nil, nil)
		env := "cur|" + ws + "|" + lease

		insertKeyPair(t, db, "r-k1-ok", "a-k1-ok", ws, strPtr("K1"), "K1", before, nil, envelopePayloadWithKey("a-k1-ok", "r-k1-ok", ws, "K1", testEnv("cur", ws, lease, "a-k1-ok")))
		insertKeyPair(t, db, "r-k1k2", "a-k1k2", ws, strPtr("K1"), "K1", before, nil, envelopePayloadWithKey("a-k1k2", "r-k1k2", ws, "K2", env))
		insertKeyPair(t, db, "r-k1k2-late", "a-k1k2-late", ws, strPtr("K1"), "K1", after, nil, envelopePayloadWithKey("a-k1k2-late", "r-k1k2-late", ws, "K2", env))
		insertKeyPair(t, db, "r-k1k2-set", "a-k1k2-set", ws, strPtr("K1"), "K1", before, &lease, envelopePayloadWithKey("a-k1k2-set", "r-k1k2-set", ws, "K2", env))
		insertKeyPair(t, db, "r-miss-pkh", "a-miss-pkh", ws, strPtr("K1"), "K1", before, nil,
			strPtr(`{"id":"a-miss-pkh","workspace_id":"`+ws+`","credit_reservation_id":"r-miss-pkh","fastpath_envelope":"`+env+`"}`))
		insertKeyPair(t, db, "r-res-k2", "a-res-k2", ws, strPtr("K2"), "K1", before, nil, envelopePayloadWithKey("a-res-k2", "r-res-k2", ws, "K1", env))
		insertKeyPair(t, db, "r-res-null-kh", "a-res-null-kh", ws, nil, "K1", before, nil, envelopePayloadWithKey("a-res-null-kh", "r-res-null-kh", ws, "K1", env))

		wantMismatch := []string{"a-k1k2", "a-k1k2-late", "a-k1k2-set", "a-miss-pkh", "a-res-k2", "a-res-null-kh"}
		for _, apply := range []bool{false, true} {
			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatalf("apply=%v: %v", apply, err)
			}
			wantWritten, wantWould := 0, 1
			if apply {
				wantWritten, wantWould = 1, 0
			}
			if res.Written != wantWritten || res.WouldWrite != wantWould || res.AlreadySet != 0 ||
				!slices.Equal(res.LinkageMismatchIDs, wantMismatch) ||
				!slices.Equal(res.AfterCheckedAtIDs, []string{"a-k1k2-late"}) {
				t.Fatalf("apply=%v: %+v", apply, res)
			}
		}
		if got := authLeaseIDOn(t, db, "a-k1-ok"); !got.Valid || got.StringVal != lease {
			t.Fatalf("a-k1-ok lease_id = %v, want %q", got, lease)
		}
		for _, id := range []string{"a-k1k2", "a-k1k2-late", "a-miss-pkh", "a-res-k2", "a-res-null-kh"} {
			if got := authLeaseIDOn(t, db, id); got.Valid {
				t.Fatalf("%s was written: %v", id, got)
			}
		}
	})

	t.Run("candidate transaction rejects key_hash changes", func(t *testing.T) {
		s, db := ownStore(t, "bfkhfresh")
		ws := "ws-khfresh"
		lease := NewLeaseID()
		seedLeaseOn(t, db, ws, lease, nil, nil)
		env := "cur|" + ws + "|" + lease

		for _, pair := range [][2]string{
			{"r-fresh-pkh", "a-fresh-pkh"},
			{"r-fresh-pkh-miss", "a-fresh-pkh-miss"},
			{"r-fresh-rkh", "a-fresh-rkh"},
			{"r-fresh-rkh-null", "a-fresh-rkh-null"},
			{"r-fresh-akh", "a-fresh-akh"},
			{"r-fresh-all-k2", "a-fresh-all-k2"},
			{"r-fresh-k1-ok", "a-fresh-k1-ok"},
		} {
			insertKeyPair(t, db, pair[0], pair[1], ws, strPtr("K1"), "K1", before, nil,
				envelopePayloadWithKey(pair[1], pair[0], ws, "K1", testEnv("cur", ws, lease, pair[1])))
		}

		s.backfillBeforeWrite = func(authID string) {
			mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
			defer cancel()
			_, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				switch authID {
				case "a-fresh-pkh":
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID, "p": *envelopePayloadWithKey(authID, "r-fresh-pkh", ws, "K2", env)},
					})
					return err
				case "a-fresh-pkh-miss":
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID, "p": `{"id":"a-fresh-pkh-miss","workspace_id":"` + ws + `","credit_reservation_id":"r-fresh-pkh-miss","fastpath_envelope":"` + env + `"}`},
					})
					return err
				case "a-fresh-rkh":
					_, err := txn.Update(ctx, spanner.Statement{
						SQL: `UPDATE tr_reservation SET key_hash = 'K2' WHERE reservation_id = 'r-fresh-rkh'`,
					})
					return err
				case "a-fresh-rkh-null":
					_, err := txn.Update(ctx, spanner.Statement{
						SQL: `UPDATE tr_reservation SET key_hash = NULL WHERE reservation_id = 'r-fresh-rkh-null'`,
					})
					return err
				case "a-fresh-akh":
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET key_hash = 'K2' WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID},
					})
					return err
				case "a-fresh-all-k2":
					if _, err := txn.Update(ctx, spanner.Statement{
						SQL: `UPDATE tr_reservation SET key_hash = 'K2' WHERE reservation_id = 'r-fresh-all-k2'`,
					}); err != nil {
						return err
					}
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET key_hash = 'K2', payload = @p WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID, "p": *envelopePayloadWithKey(authID, "r-fresh-all-k2", ws, "K2", env)},
					})
					return err
				}
				return nil
			})
			if err != nil {
				t.Errorf("%s: %v", authID, err)
			}
		}
		t.Cleanup(func() { s.backfillBeforeWrite = nil })

		res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
			CheckedAt:    checkedAt,
			Apply:        true,
			OpenEnvelope: testOpener("cur"),
		})
		if err != nil {
			t.Fatal(err)
		}
		wantMismatch := []string{"a-fresh-akh", "a-fresh-all-k2", "a-fresh-pkh", "a-fresh-pkh-miss", "a-fresh-rkh", "a-fresh-rkh-null"}
		if res.Written != 1 || res.ChangedBeforeWrite != 0 || !slices.Equal(res.LinkageMismatchIDs, wantMismatch) {
			t.Fatalf("result: %+v", res)
		}
		if got := authLeaseIDOn(t, db, "a-fresh-k1-ok"); !got.Valid || got.StringVal != lease {
			t.Fatalf("a-fresh-k1-ok lease_id = %v, want %q", got, lease)
		}
		for _, id := range wantMismatch {
			if got := authLeaseIDOn(t, db, id); got.Valid {
				t.Fatalf("%s was written: %v", id, got)
			}
		}
	})
}

func TestBackfillWalkStateRound7EndOfLifeAndHoldCollisions(t *testing.T) {
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	ws := "ws-unit-r7"
	lease := NewLeaseID()
	otherLease := NewLeaseID()
	ns := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	nt := func(v time.Time) spanner.NullTime { return spanner.NullTime{Time: v, Valid: true} }

	h1 := testHoldAuthFor(lease, "a-1")
	h2 := testHoldAuthFor(lease, "a-2")
	if h1 == h2 {
		t.Fatalf("expected distinct hold auth ids, got %q", h1)
	}
	for _, h := range []string{h1, h2} {
		gotLease, err := LeaseOfAuthorization(h)
		if err != nil || gotLease != lease {
			t.Fatalf("LeaseOfAuthorization(%q) = %q, %v; want %q", h, gotLease, err, lease)
		}
	}

	// parsePayload unit checks for unleased controls vs fastpath_end_of_life without envelope.
	for _, tc := range []struct {
		name       string
		payload    spanner.NullString
		wantLeased bool
		wantBad    bool
	}{
		{"null payload", spanner.NullString{}, false, false},
		{"empty payload", ns(""), false, false},
		{"unleased id only", ns(`{"id":"a-u1"}`), false, false},
		{"explicit null envelope", ns(`{"fastpath_envelope":null}`), false, false},
		{"eol without envelope", ns(`{"id":"a-1","workspace_id":"ws","key_hash":"kh","credit_reservation_id":"r-1","fastpath_end_of_life":"2026-10-19T05:00:00Z"}`), false, true},
		{"eol with null envelope", ns(`{"fastpath_envelope":null,"fastpath_end_of_life":"2026-10-19T05:00:00Z"}`), false, true},
		{"empty eol without envelope", ns(`{"fastpath_end_of_life":""}`), false, true},
		{"non-string eol without envelope", ns(`{"fastpath_end_of_life":123}`), false, true},
		{"null eol without envelope", ns(`{"fastpath_end_of_life":null}`), false, true},
		{"null eol with null envelope", ns(`{"fastpath_envelope":null,"fastpath_end_of_life":null}`), false, true},
		{"dup envelope set null with eol", ns(`{"fastpath_envelope":"cur|ws|l","fastpath_envelope":null,"fastpath_end_of_life":"2026-10-19T05:00:00Z"}`), false, true},
		{"dup envelope restored with eol", ns(`{"fastpath_envelope":null,"fastpath_end_of_life":"2026-10-19T05:00:00Z","fastpath_envelope":"cur|ws|l"}`), true, false},
		{"both envelope and eol", ns(`{"fastpath_envelope":"cur|ws|l","fastpath_end_of_life":"2026-10-19T05:00:00Z"}`), true, false},
		{"envelope only", ns(`{"fastpath_envelope":"cur|ws|l"}`), true, false},
	} {
		pp := parsePayload(tc.payload)
		if pp.leased != tc.wantLeased || pp.bad != tc.wantBad {
			t.Errorf("%s: got leased=%v bad=%v, want leased=%v bad=%v", tc.name, pp.leased, pp.bad, tc.wantLeased, tc.wantBad)
		}
	}

	sharedSetEnv := testEnv("cur", ws, lease, "shared-set")
	sharedTriEnv := testEnv("cur", ws, lease, "shared-tri")
	sharedCandEnv := testEnv("cur", ws, lease, "shared-cand")
	sharedWrongEnv := testEnv("cur", ws, lease, "shared-wrong")
	sharedSettledEnv := testEnv("cur", ws, lease, "shared-settled")

	type spec struct {
		page      int
		id        string
		createdAt spanner.NullTime
		settled   bool
		leaseID   spanner.NullString
		payload   spanner.NullString
	}
	specs := []spec{
		// EOL without envelope (early, late, null created_at, null envelope, already-set).
		{1, "eol-early", nt(before), false, spanner.NullString{}, ns(`{"id":"a-eol-early","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-eol-early","fastpath_end_of_life":"2026-12-15T13:00:00Z"}`)},
		{1, "eol-late", nt(after), false, spanner.NullString{}, ns(`{"fastpath_end_of_life":"2026-12-15T13:00:00Z"}`)},
		{1, "eol-nullts", spanner.NullTime{}, false, spanner.NullString{}, ns(`{"fastpath_end_of_life":"2026-12-15T13:00:00Z"}`)},
		{2, "eol-nullenv", nt(before), false, spanner.NullString{}, ns(`{"fastpath_envelope":null,"fastpath_end_of_life":"2026-12-15T13:00:00Z"}`)},
		{2, "eol-set", nt(before), false, ns(lease), ns(`{"fastpath_end_of_life":"2026-12-15T13:00:00Z"}`)},
		// Genuinely unleased controls.
		{1, "unleased-1", nt(before), false, spanner.NullString{}, ns(`{"id":"a-unleased-1"}`)},
		{2, "unleased-2", nt(after), false, spanner.NullString{}, ns(`{"fastpath_envelope":null}`)},
		{2, "unleased-3", nt(before), false, spanner.NullString{}, spanner.NullString{}},
		// Already-set collision across pages: AlreadySet removes a-set-dup-1 when a-set-dup-2 collides.
		{1, "set-dup-1", nt(before), false, ns(lease), ns(*envelopePayload("a-set-dup-1", "r-set-dup-1", ws, sharedSetEnv))},
		{2, "set-dup-2", nt(before), false, ns(lease), ns(*envelopePayload("a-set-dup-2", "r-set-dup-2", ws, sharedSetEnv))},
		// Three-way collision: already-set, early candidate, late candidate.
		{1, "tri-set", nt(before), false, ns(lease), ns(*envelopePayload("a-tri-set", "r-tri-set", ws, sharedTriEnv))},
		{1, "tri-cand", nt(before), false, spanner.NullString{}, ns(*envelopePayload("a-tri-cand", "r-tri-cand", ws, sharedTriEnv))},
		{2, "tri-late", nt(after), false, spanner.NullString{}, ns(*envelopePayload("a-tri-late", "r-tri-late", ws, sharedTriEnv))},
		// Candidate collision across pages: first is handled during streaming walk, second is blocked, both reported.
		{1, "cand-dup-1", nt(before), false, spanner.NullString{}, ns(*envelopePayload("a-cand-dup-1", "r-cand-dup-1", ws, sharedCandEnv))},
		{2, "cand-dup-2", nt(before), false, spanner.NullString{}, ns(*envelopePayload("a-cand-dup-2", "r-cand-dup-2", ws, sharedCandEnv))},
		// Already-set wrong lease_id still reserves its opened owner hold against a later matching row.
		{1, "wrong-dup", nt(before), false, ns(otherLease), ns(*envelopePayload("a-wrong-dup", "r-wrong-dup", ws, sharedWrongEnv))},
		{2, "ok-after-wrong", nt(before), false, ns(lease), ns(*envelopePayload("a-ok-after-wrong", "r-ok-after-wrong", ws, sharedWrongEnv))},
		// Settled row does not claim a hold against an open row.
		{1, "settled-hold", nt(before), true, ns(lease), ns(*envelopePayload("a-settled-hold", "r-settled-hold", ws, sharedSettledEnv))},
		{2, "open-after-settled", nt(before), false, spanner.NullString{}, ns(*envelopePayload("a-open-after-settled", "r-open-after-settled", ws, sharedSettledEnv))},
		// Distinct holds on the same lease stay valid.
		{1, "dist-set-1", nt(before), false, ns(lease), ns(*envelopePayload("a-dist-set-1", "r-dist-set-1", ws, testEnv("cur", ws, lease, "dist-set-1")))},
		{2, "dist-set-2", nt(before), false, ns(lease), ns(*envelopePayload("a-dist-set-2", "r-dist-set-2", ws, testEnv("cur", ws, lease, "dist-set-2")))},
		{1, "dist-cand-1", nt(before), false, spanner.NullString{}, ns(*envelopePayload("a-dist-cand-1", "r-dist-cand-1", ws, testEnv("cur", ws, lease, "dist-cand-1")))},
		{2, "dist-cand-2", nt(before), false, spanner.NullString{}, ns(*envelopePayload("a-dist-cand-2", "r-dist-cand-2", ws, testEnv("cur", ws, lease, "dist-cand-2")))},
	}

	st := newBackfillState(checkedAt, true, testOpener("cur"))
	leaseRetired := map[LeaseRef]bool{{Workspace: ws, LeaseID: lease}: false}
	var handled []string
	for _, pageNum := range []int{1, 2} {
		var rows []openReservation
		auths := map[string]walkedAuth{}
		links := map[string]authReservationLink{}
		for _, sp := range specs {
			if sp.page != pageNum {
				continue
			}
			rid, aid := "r-"+sp.id, "a-"+sp.id
			rows = append(rows, openReservation{
				reservationID:   rid,
				expiresAt:       nt(exp),
				authorizationID: ns(aid),
				createdAt:       sp.createdAt,
				workspaceID:     ns(ws),
				keyHash:         ns("kh"),
			})
			auths[aid] = walkedAuth{
				authorizationID: aid,
				workspaceID:     ws,
				keyHash:         "kh",
				reservationID:   ns(rid),
				settled:         sp.settled,
				leaseID:         sp.leaseID,
				payload:         sp.payload,
			}
			links[aid] = authReservationLink{count: 1, single: rid}
		}
		if err := st.processPage(rows, auths, links, leaseRetired, func(auth walkedAuth, _ openReservation, _ verifiedEnvelope, _ bool) error {
			handled = append(handled, auth.authorizationID)
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	}
	got := st.finish()
	wantUnopenable := []string{"a-eol-early", "a-eol-late", "a-eol-nullenv", "a-eol-nullts", "a-eol-set"}
	wantMismatch := []string{
		"a-cand-dup-1", "a-cand-dup-2",
		"a-ok-after-wrong",
		"a-set-dup-1", "a-set-dup-2",
		"a-tri-cand", "a-tri-late", "a-tri-set",
		"a-wrong-dup",
	}
	wantHandled := []string{"a-cand-dup-1", "a-dist-cand-1", "a-open-after-settled", "a-dist-cand-2"}
	if !slices.Equal(handled, wantHandled) {
		t.Fatalf("handled = %v, want %v", handled, wantHandled)
	}
	if got.Unleased != 3 || got.AlreadySet != 2 || got.SettledOrMissing != 1 ||
		!slices.Equal(got.UnopenableIDs, wantUnopenable) ||
		!slices.Equal(got.LinkageMismatchIDs, wantMismatch) ||
		!slices.Equal(got.AfterCheckedAtIDs, []string{"a-tri-late"}) {
		t.Fatalf("got = %+v", got)
	}
}

func TestBackfillLeaseIDsDeletedAuthClearedOrRepointed(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)
	retiredAt := checkedAt.Add(-2 * time.Hour)

	insertAuthRow := func(txn *spanner.ReadWriteTransaction, authID, ws, kh, resID string, settled bool, leaseID, payload *string) error {
		row := map[string]any{
			"authorization_id":       authID,
			"workspace_id":           ws,
			"key_hash":               kh,
			"reservation_id":         resID,
			"model_id":               "m",
			"provider":               "p",
			"usage_type":             "Credits",
			"estimated_microdollars": int64(1),
			"settled":                settled,
			"created_at":             before,
		}
		if leaseID != nil {
			row["lease_id"] = *leaseID
		}
		if payload != nil {
			row["payload"] = *payload
		}
		return txn.BufferWrite([]*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", row)})
	}

	for _, apply := range []bool{false, true} {
		mode := "dry"
		if apply {
			mode = "apply"
		}
		t.Run("deleted auth plus cleared NULL authorization_id blocks clean ("+mode+")", func(t *testing.T) {
			s, db := ownStore(t, "bfdelnull")
			ws := "ws-delnull"
			lease := NewLeaseID()
			seedLeaseOn(t, db, ws, lease, nil, nil)
			insertBackfillPair(t, db, "r-gone-auth", "a-gone-auth", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-gone-auth", "r-gone-auth", ws, testEnv("cur", ws, lease, "a-gone-auth")))

			s.backfillBeforeWrite = func(authID string) {
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					if _, err := txn.Update(ctx, spanner.Statement{
						SQL:    `DELETE FROM tr_gateway_authorization WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID},
					}); err != nil {
						return err
					}
					_, err := txn.Update(ctx, spanner.Statement{
						SQL: `UPDATE tr_reservation SET authorization_id = NULL WHERE reservation_id = 'r-gone-auth'`,
					})
					return err
				}); err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			if res.ChangedBeforeWrite != 0 || res.Written != 0 || res.WouldWrite != 0 ||
				!slices.Equal(res.LinkageMismatchIDs, []string{"r-gone-auth"}) {
				t.Fatalf("result: %+v", res)
			}
		})

		t.Run("deleted auth repointed checks replacement pairing and lease ("+mode+")", func(t *testing.T) {
			s, db := ownStore(t, "bfdelrep")
			ws := "ws-delrep"
			liveLease := NewLeaseID()
			otherLease := NewLeaseID()
			retiredLease := NewLeaseID()
			missingLease := NewLeaseID()
			seedLeaseOn(t, db, ws, liveLease, nil, nil)
			seedLeaseOn(t, db, ws, otherLease, nil, nil)
			seedLeaseOn(t, db, ws, retiredLease, &retiredAt, nil)

			ownerHoldEnv := testEnv("cur", ws, liveLease, "a-hold-owner")
			// Already-set open owner of ownerHoldEnv, seen first via NULL expires_at.
			insertBackfillPair(t, db, "r-hold-owner", "a-hold-owner", ws, false, false, nil, &before, before, &liveLease,
				envelopePayload("a-hold-owner", "r-hold-owner", ws, ownerHoldEnv))
			// Extra settled reservation used to break uniqueness for rep-dup-res.
			if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_reservation", map[string]any{
				"reservation_id": "r-extra-settled", "workspace_id": ws, "key_hash": "kh", "credit_shard": int64(0),
				"authorization_id": "a-rep-dup-res", "settled": true, "expires_at": exp, "created_at": before,
			})}); err != nil {
				t.Fatal(err)
			}

			names := []string{
				"empty", "absent", "settled", "wrong-fk", "dup-res", "wrong-ws", "wrong-kh",
				"bad-payload", "eol", "unfilled-lease", "wrong-lease", "retired-lease",
				"missing-lease", "hold-dup",
				"ok-unleased", "ok-leased", "ok-same-hold",
			}
			for _, name := range names {
				aid, rid := "a-"+name, "r-"+name
				insertBackfillPair(t, db, rid, aid, ws, false, false, &exp, &before, before, nil,
					envelopePayload(aid, rid, ws, testEnv("cur", ws, liveLease, aid)))
			}

			s.backfillBeforeWrite = func(authID string) {
				name := strings.TrimPrefix(authID, "a-")
				rid := "r-" + name
				repID := "a-rep-" + name
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				_, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					if _, err := txn.Update(ctx, spanner.Statement{
						SQL:    `DELETE FROM tr_gateway_authorization WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID},
					}); err != nil {
						return err
					}
					newAuthID := repID
					if name == "empty" {
						newAuthID = ""
					}
					if _, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_reservation SET authorization_id = @a WHERE reservation_id = @r`,
						Params: map[string]any{"a": newAuthID, "r": rid},
					}); err != nil {
						return err
					}
					switch name {
					case "empty", "absent":
						return nil
					case "settled":
						return insertAuthRow(txn, repID, ws, "kh", rid, true, nil, strPtr(`{"id":"`+repID+`"}`))
					case "wrong-fk":
						return insertAuthRow(txn, repID, ws, "kh", "r-other", false, nil, strPtr(`{"id":"`+repID+`"}`))
					case "dup-res":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, nil, strPtr(`{"id":"`+repID+`"}`))
					case "wrong-ws":
						return insertAuthRow(txn, repID, "ws-other", "kh", rid, false, nil, strPtr(`{"id":"`+repID+`"}`))
					case "wrong-kh":
						return insertAuthRow(txn, repID, ws, "other-kh", rid, false, nil, strPtr(`{"id":"`+repID+`"}`))
					case "bad-payload":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, &liveLease,
							envelopePayload(repID, "r-other", ws, testEnv("cur", ws, liveLease, repID)))
					case "eol":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, nil, strPtr(`{"fastpath_end_of_life":"2026-12-15T13:00:00Z"}`))
					case "unfilled-lease":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, nil,
							envelopePayload(repID, rid, ws, testEnv("cur", ws, liveLease, repID)))
					case "wrong-lease":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, &otherLease,
							envelopePayload(repID, rid, ws, testEnv("cur", ws, liveLease, repID)))
					case "retired-lease":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, &retiredLease,
							envelopePayload(repID, rid, ws, testEnv("cur", ws, retiredLease, repID)))
					case "missing-lease":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, &missingLease,
							envelopePayload(repID, rid, ws, testEnv("cur", ws, missingLease, repID)))
					case "hold-dup":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, &liveLease,
							envelopePayload(repID, rid, ws, ownerHoldEnv))
					case "ok-unleased":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, nil, strPtr(`{"id":"`+repID+`"}`))
					case "ok-leased":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, &liveLease,
							envelopePayload(repID, rid, ws, testEnv("cur", ws, liveLease, repID)))
					case "ok-same-hold":
						return insertAuthRow(txn, repID, ws, "kh", rid, false, &liveLease,
							envelopePayload(repID, rid, ws, testEnv("cur", ws, liveLease, authID)))
					}
					return nil
				})
				if err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			wantMismatch := []string{
				"a-hold-owner", "a-rep-hold-dup",
				"r-absent", "r-bad-payload", "r-dup-res", "r-empty", "r-eol", "r-hold-dup",
				"r-missing-lease", "r-retired-lease", "r-settled", "r-unfilled-lease",
				"r-wrong-fk", "r-wrong-kh", "r-wrong-lease", "r-wrong-ws",
			}
			if res.ChangedBeforeWrite != 3 || res.AlreadySet != 0 || res.Written != 0 || res.WouldWrite != 0 ||
				!slices.Equal(res.LinkageMismatchIDs, wantMismatch) {
				t.Fatalf("result: %+v\nwant mismatch: %v", res, wantMismatch)
			}
		})
	}
}

func TestBackfillLeaseIDsEndOfLifeWithoutEnvelope(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)

	for _, apply := range []bool{false, true} {
		mode := "dry"
		if apply {
			mode = "apply"
		}
		t.Run(mode, func(t *testing.T) {
			s, db := ownStore(t, "bfeol")
			ws := "ws-eol"
			lease := NewLeaseID()
			seedLeaseOn(t, db, ws, lease, nil, nil)

			withEOL := func(authID, resID, env string) *string {
				b, _ := json.Marshal(map[string]any{
					"id":                    authID,
					"workspace_id":          ws,
					"key_hash":              "kh",
					"credit_reservation_id": resID,
					"fastpath_envelope":     env,
					"fastpath_end_of_life":  "2026-12-15T14:00:00Z",
				})
				str := string(b)
				return &str
			}

			// Snapshot EOL-without-envelope rows (early, late, null envelope, null EOL value, already-set).
			insertBackfillPair(t, db, "r-eol-early", "a-eol-early", ws, false, false, &exp, &before, before, nil,
				strPtr(`{"id":"a-eol-early","workspace_id":"`+ws+`","key_hash":"kh","credit_reservation_id":"r-eol-early","fastpath_end_of_life":"2026-12-15T14:00:00Z"}`))
			insertBackfillPair(t, db, "r-eol-late", "a-eol-late", ws, false, false, &exp, &after, before, nil,
				strPtr(`{"id":"a-eol-late","workspace_id":"`+ws+`","key_hash":"kh","credit_reservation_id":"r-eol-late","fastpath_end_of_life":"2026-12-15T14:00:00Z"}`))
			insertBackfillPair(t, db, "r-eol-nullenv", "a-eol-nullenv", ws, false, false, &exp, &before, before, nil,
				strPtr(`{"fastpath_envelope":null,"fastpath_end_of_life":"2026-12-15T14:00:00Z"}`))
			insertBackfillPair(t, db, "r-eol-nullval", "a-eol-nullval", ws, false, false, &exp, &before, before, nil,
				strPtr(`{"fastpath_end_of_life":null}`))
			insertBackfillPair(t, db, "r-eol-set", "a-eol-set", ws, false, false, &exp, &before, before, &lease,
				strPtr(`{"fastpath_end_of_life":"2026-12-15T14:00:00Z"}`))

			// Genuinely unleased controls remain unleased.
			insertBackfillPair(t, db, "r-u1", "a-u1", ws, false, false, &exp, &before, before, nil, strPtr(`{"id":"a-u1"}`))
			insertBackfillPair(t, db, "r-u2", "a-u2", ws, false, false, &exp, &after, before, nil, strPtr(`{"fastpath_envelope":null}`))
			insertBackfillPair(t, db, "r-u3", "a-u3", ws, false, false, &exp, &before, before, nil, nil)

			// Candidate-transaction rows lose envelope before fresh read while retaining fastpath_end_of_life.
			insertBackfillPair(t, db, "r-cand-early", "a-cand-early", ws, false, false, &exp, &before, before, nil,
				withEOL("a-cand-early", "r-cand-early", testEnv("cur", ws, lease, "a-cand-early")))
			insertBackfillPair(t, db, "r-cand-late", "a-cand-late", ws, false, false, &exp, &after, before, nil,
				withEOL("a-cand-late", "r-cand-late", testEnv("cur", ws, lease, "a-cand-late")))
			// Control: valid leased row with both fastpath_envelope and fastpath_end_of_life is eligible/written.
			insertBackfillPair(t, db, "r-ok", "a-ok", ws, false, false, &exp, &before, before, nil,
				withEOL("a-ok", "r-ok", testEnv("cur", ws, lease, "a-ok")))

			s.backfillBeforeWrite = func(authID string) {
				if authID != "a-cand-early" && authID != "a-cand-late" {
					return
				}
				payload := `{"fastpath_end_of_life":"2026-12-15T14:00:00Z"}`
				if authID == "a-cand-late" {
					payload = `{"fastpath_envelope":null,"fastpath_end_of_life":"2026-12-15T14:00:00Z"}`
				}
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID, "p": payload},
					})
					return err
				}); err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			wantWritten, wantWould := 0, 1
			if apply {
				wantWritten, wantWould = 1, 0
			}
			wantUnopenable := []string{
				"a-cand-early", "a-cand-late", "a-eol-early", "a-eol-late",
				"a-eol-nullenv", "a-eol-nullval", "a-eol-set",
			}
			if res.Unleased != 3 || res.AlreadySet != 0 || res.Written != wantWritten || res.WouldWrite != wantWould ||
				!slices.Equal(res.UnopenableIDs, wantUnopenable) ||
				!slices.Equal(res.AfterCheckedAtIDs, []string{"a-cand-late"}) ||
				len(res.LinkageMismatchIDs) != 0 {
				t.Fatalf("result: %+v", res)
			}
			for _, id := range []string{"a-cand-early", "a-cand-late", "a-eol-early", "a-eol-late", "a-eol-nullenv", "a-eol-nullval", "a-u1", "a-u2", "a-u3"} {
				if got := authLeaseIDOn(t, db, id); got.Valid {
					t.Fatalf("%s was written: %v", id, got)
				}
			}
		})
	}
}

func TestBackfillLeaseIDsOwnerHoldCollisionAcrossPages(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)

	for _, apply := range []bool{false, true} {
		mode := "dry"
		if apply {
			mode = "apply"
		}
		t.Run(mode, func(t *testing.T) {
			s, db := ownStore(t, "bfhold")
			ws := "ws-hold"
			lease := NewLeaseID()
			seedLeaseOn(t, db, ws, lease, nil, nil)
			sharedEnv := testEnv("cur", ws, lease, "shared")

			// Already-set row in phase 1 (NULL expiry) shares one hold with two unwritten rows in phase 2.
			insertBackfillPair(t, db, "r-cur", "a-cur", ws, false, false, nil, &before, before, &lease,
				envelopePayload("a-cur", "r-cur", ws, sharedEnv))
			insertBackfillPair(t, db, "r-dup-1", "a-dup-1", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-dup-1", "r-dup-1", ws, sharedEnv))
			insertBackfillPair(t, db, "r-dup-2", "a-dup-2", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-dup-2", "r-dup-2", ws, sharedEnv))
			// Distinct holds on the same lease stay legitimate.
			insertBackfillPair(t, db, "r-ok-set", "a-ok-set", ws, false, false, nil, &before, before, &lease,
				envelopePayload("a-ok-set", "r-ok-set", ws, testEnv("cur", ws, lease, "a-ok-set")))
			insertBackfillPair(t, db, "r-ok-new", "a-ok-new", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-ok-new", "r-ok-new", ws, testEnv("cur", ws, lease, "a-ok-new")))

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt:    checkedAt,
				Apply:        apply,
				PageSize:     1,
				OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			wantWritten, wantWould := 0, 1
			if apply {
				wantWritten, wantWould = 1, 0
			}
			if res.Pages != 5 || res.AlreadySet != 1 || res.Written != wantWritten || res.WouldWrite != wantWould ||
				!slices.Equal(res.LinkageMismatchIDs, []string{"a-cur", "a-dup-1", "a-dup-2"}) {
				t.Fatalf("result: %+v", res)
			}
			for _, id := range []string{"a-dup-1", "a-dup-2"} {
				if got := authLeaseIDOn(t, db, id); got.Valid {
					t.Fatalf("colliding row %s was written: %v", id, got)
				}
			}
			if apply {
				if got := authLeaseIDOn(t, db, "a-ok-new"); !got.Valid || got.StringVal != lease {
					t.Fatalf("a-ok-new lease_id = %v, want %q", got, lease)
				}
			}
		})
	}
}

type memBackfillRes struct {
	openReservation
	settled bool
}

type memBackfillDB struct {
	res    map[string]memBackfillRes
	auths  map[string]walkedAuth
	leases map[LeaseRef]bool // true = retired
}

func newMemBackfillDB() *memBackfillDB {
	return &memBackfillDB{
		res:    map[string]memBackfillRes{},
		auths:  map[string]walkedAuth{},
		leases: map[LeaseRef]bool{},
	}
}

func (m *memBackfillDB) clone() *memBackfillDB {
	cp := newMemBackfillDB()
	for k, v := range m.res {
		cp.res[k] = v
	}
	for k, v := range m.auths {
		cp.auths[k] = v
	}
	for k, v := range m.leases {
		cp.leases[k] = v
	}
	return cp
}

func (m *memBackfillDB) readAuth(_ context.Context, authID string) (bool, walkedAuth, error) {
	a, ok := m.auths[authID]
	return ok, a, nil
}

func (m *memBackfillDB) readReservation(_ context.Context, reservationID string) (bool, freshReservation, error) {
	r, ok := m.res[reservationID]
	if !ok {
		return false, freshReservation{}, nil
	}
	return true, freshReservation{
		settled:      r.settled,
		createdAt:    r.createdAt,
		createdAtBad: r.createdAtBad,
		workspaceID:  r.workspaceID,
		keyHash:      r.keyHash,
		authID:       r.authorizationID,
	}, nil
}

func (m *memBackfillDB) readSingleReservationLink(_ context.Context, authID, wantResID string) (bool, error) {
	count := 0
	matched := false
	for _, r := range m.res {
		if r.authorizationID.Valid && r.authorizationID.StringVal == authID {
			count++
			if r.reservationID == wantResID {
				matched = true
			}
		}
	}
	return count == 1 && matched, nil
}

func (m *memBackfillDB) readLeaseRetired(_ context.Context, ref LeaseRef) (bool, bool, error) {
	retired, ok := m.leases[ref]
	return ok, retired, nil
}

func runMemBackfill(t *testing.T, live *memBackfillDB, checkedAt time.Time, apply bool, pageSize int,
	open OpenEnvelopeFunc, beforeFresh func(authID string)) (LeaseIDBackfillResult, *backfillState) {
	t.Helper()
	snap := live.clone()
	var nullRows, timedRows []openReservation
	for _, r := range snap.res {
		if r.settled {
			continue
		}
		if !r.expiresAt.Valid {
			nullRows = append(nullRows, r.openReservation)
		} else {
			timedRows = append(timedRows, r.openReservation)
		}
	}
	slices.SortFunc(nullRows, func(a, b openReservation) int { return strings.Compare(a.reservationID, b.reservationID) })
	slices.SortFunc(timedRows, func(a, b openReservation) int {
		if !a.expiresAt.Time.Equal(b.expiresAt.Time) {
			if a.expiresAt.Time.Before(b.expiresAt.Time) {
				return -1
			}
			return 1
		}
		return strings.Compare(a.reservationID, b.reservationID)
	})
	if pageSize <= 0 {
		pageSize = 1
	}
	allLinks := map[string]authReservationLink{}
	for _, r := range snap.res {
		if !r.authorizationID.Valid {
			continue
		}
		aid := r.authorizationID.StringVal
		link := allLinks[aid]
		link.count++
		if link.count == 1 {
			link.single = r.reservationID
		}
		allLinks[aid] = link
	}
	state := newBackfillState(checkedAt.UTC(), apply, open)
	handle := func(auth walkedAuth, walkedRes openReservation, env verifiedEnvelope, late bool) error {
		if beforeFresh != nil {
			beforeFresh(auth.authorizationID)
		}
		got, err := resolveCandidate(context.Background(), live, auth, walkedRes, env, open)
		if err != nil {
			return err
		}
		cleared := false
		if apply && !late && got.outcome == backfillEligible {
			cur := live.auths[auth.authorizationID]
			cur.leaseID = spanner.NullString{StringVal: got.ref.LeaseID, Valid: true}
			live.auths[auth.authorizationID] = cur
			if got.wasRetired {
				live.leases[got.ref] = false
				cleared = true
			}
		}
		state.recordResolution(auth.authorizationID, walkedRes.reservationID, got, apply, late, cleared)
		return nil
	}
	for _, phase := range [][]openReservation{nullRows, timedRows} {
		for i := 0; i < len(phase); i += pageSize {
			end := min(i+pageSize, len(phase))
			pageRows := phase[i:end]
			auths := map[string]walkedAuth{}
			links := map[string]authReservationLink{}
			for _, rr := range pageRows {
				if rr.authorizationID.Valid && rr.authorizationID.StringVal != "" {
					aid := rr.authorizationID.StringVal
					if a, ok := snap.auths[aid]; ok {
						auths[aid] = a
						links[aid] = allLinks[aid]
					}
				}
			}
			if err := state.processPage(pageRows, auths, links, snap.leases, handle); err != nil {
				t.Fatal(err)
			}
		}
	}
	return state.finish(), state
}

func TestBackfillRound8HoldObservations(t *testing.T) {
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)
	ws := "ws-r8-hold"
	lease := NewLeaseID()
	otherLease := NewLeaseID()
	retiredLease := NewLeaseID()
	missingLease := NewLeaseID()
	ns := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	nt := func(v time.Time) spanner.NullTime { return spanner.NullTime{Time: v, Valid: true} }
	envH := testEnv("cur", ws, lease, "shared-H")
	envH1 := testEnv("cur", ws, lease, "H1")
	envH2 := testEnv("cur", ws, lease, "H2")
	envH3 := testEnv("cur", ws, lease, "H3")
	envRetH2 := testEnv("cur", ws, retiredLease, "ret-H2")
	envMissH2 := testEnv("cur", ws, missingLease, "miss-H2")
	holdH := testHoldAuthFor(lease, "shared-H")
	otherEOL := "2026-12-15T16:00:00Z"

	addPair := func(db *memBackfillDB, rid, aid string, timed bool, leaseID spanner.NullString, payload spanner.NullString) {
		var e spanner.NullTime
		if timed {
			e = nt(exp)
		}
		db.res[rid] = memBackfillRes{openReservation: openReservation{
			reservationID: rid, expiresAt: e, authorizationID: ns(aid),
			createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
		}}
		db.auths[aid] = walkedAuth{
			authorizationID: aid, workspaceID: ws, keyHash: "kh",
			reservationID: ns(rid), leaseID: leaseID, payload: payload,
		}
	}

	type tc struct {
		name              string
		setup             func(db *memBackfillDB) func(authID string)
		wantMismatch      []string
		wantUnopenable    []string
		wantChanged       int
		wantAlready       int
		wantBUnwritten    bool
		checkSnapPreserve bool
	}
	cases := []tc{
		{
			name: "replacement_preserves_snapshot_claim_A_then_B",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH)))
				addPair(db, "R2", "B", true, ns(lease), ns(*envelopePayload("B", "R2", ws, envH)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r2 := db.res["R2"]
					r2.authorizationID = spanner.NullString{}
					db.res["R2"] = r2
					r1 := db.res["R1"]
					r1.authorizationID = ns("B")
					db.res["R1"] = r1
					b := db.auths["B"]
					b.reservationID = ns("R1")
					b.payload = ns(*envelopePayload("B", "R1", ws, envH))
					db.auths["B"] = b
				}
			},
			wantMismatch:      []string{"A", "B", "R1"},
			checkSnapPreserve: true,
		},
		{
			name: "replacement_preserves_snapshot_claim_B_then_A",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R2", "B", false, ns(lease), ns(*envelopePayload("B", "R2", ws, envH)))
				addPair(db, "R1", "A", true, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH)))
				return nil
			},
			wantMismatch: []string{"A", "B"},
		},
		{
			name: "replacement_unwritten_B_stays_unwritten",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("B")
					db.res["R1"] = r1
				}
			},
			wantMismatch:   []string{"A", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "fresh_mismatch_retains_H2_A_then_B",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					a := db.auths["A"]
					a.payload = ns(*envelopePayload("A", "R1", ws, envH2))
					db.auths["A"] = a
				}
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "fresh_mismatch_retains_H2_B_already_set_then_A",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R2", "B", false, ns(lease), ns(*envelopePayload("B", "R2", ws, envH2)))
				addPair(db, "R1", "A", true, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					a := db.auths["A"]
					a.payload = ns(*envelopePayload("A", "R1", ws, envH2))
					db.auths["A"] = a
				}
			},
			wantMismatch: []string{"A", "B"},
		},
		{
			name: "fresh_wrong_reservation_id_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					a := db.auths["A"]
					a.reservationID = ns("R-other")
					a.payload = ns(*envelopePayload("A", "R1", ws, envH2))
					db.auths["A"] = a
				}
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "fresh_deleted_reservation_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.res, "R1")
					a := db.auths["A"]
					a.payload = ns(*envelopePayload("A", "R1", ws, envH2))
					db.auths["A"] = a
				}
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "fresh_non_unique_link_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					db.res["R-extra"] = memBackfillRes{openReservation: openReservation{
						reservationID: "R-extra", authorizationID: ns("A"),
						createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
					}}
					a := db.auths["A"]
					a.payload = ns(*envelopePayload("A", "R1", ws, envH2))
					db.auths["A"] = a
				}
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "fresh_bad_payload_binding_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					a := db.auths["A"]
					a.payload = ns(*envelopePayload("A", "R-other", ws, envH2))
					db.auths["A"] = a
				}
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "fresh_wrong_workspace_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					a := db.auths["A"]
					a.workspaceID = "ws-other"
					a.payload = ns(*envelopePayload("A", "R1", "ws-other", envH2))
					db.auths["A"] = a
				}
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "fresh_eol_mismatch_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					a := db.auths["A"]
					a.payload = ns(*envelopePayloadWithEOL("A", "R1", ws, envH2, otherEOL))
					db.auths["A"] = a
				}
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_wrong_fk_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R-other"), leaseID: ns(lease),
						payload: ns(*envelopePayload("A-rep", "R1", ws, envH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_unfilled_lease_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"),
						payload:       ns(*envelopePayload("A-rep", "R1", ws, envH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_wrong_lease_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(otherLease),
						payload: ns(*envelopePayload("A-rep", "R1", ws, envH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_bad_payload_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(lease),
						payload: ns(*envelopePayload("A-rep", "R-other", ws, envH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_retired_lease_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envRetH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(retiredLease),
						payload: ns(*envelopePayload("A-rep", "R1", ws, envRetH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_missing_lease_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envMissH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(missingLease),
						payload: ns(*envelopePayload("A-rep", "R1", ws, envMissH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_non_unique_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.res["R-extra"] = memBackfillRes{
						openReservation: openReservation{
							reservationID: "R-extra", authorizationID: ns("A-rep"),
							createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
						},
						settled: true,
					}
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(lease),
						payload: ns(*envelopePayload("A-rep", "R1", ws, envH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_wrong_workspace_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					r1.workspaceID = ns("ws-other")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: "ws-other", keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(lease),
						payload: ns(*envelopePayload("A-rep", "R1", "ws-other", envH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "invalid_replacement_eol_mismatch_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(lease),
						payload: ns(*envelopePayloadWithEOL("A-rep", "R1", ws, envH2, otherEOL)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "valid_replacement_later_collides_with_snapshot_B",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(lease),
						payload: ns(*envelopePayload("A-rep", "R1", ws, envH2)),
					}
				}
			},
			wantMismatch:   []string{"A-rep", "B", "R1"},
			wantBUnwritten: true,
		},
		{
			name: "snapshot_wrong_own_res_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH2)))
				a := db.auths["A"]
				a.reservationID = ns("R-other")
				db.auths["A"] = a
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return nil
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "snapshot_already_set_bad_linkage_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, ns(lease), ns(*envelopePayload("A", "R-other", ws, envH2)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return nil
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "snapshot_unwritten_bad_linkage_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A-other", "R1", ws, envH2)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return nil
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "snapshot_wrong_workspace_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				db.res["R1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "R1", authorizationID: ns("A"),
					createdAt: nt(before), workspaceID: ns("ws-other"), keyHash: ns("kh"),
				}}
				db.auths["A"] = walkedAuth{
					authorizationID: "A", workspaceID: "ws-other", keyHash: "kh",
					reservationID: ns("R1"),
					payload:       ns(*envelopePayload("A", "R1", "ws-other", envH2)),
				}
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return nil
			},
			wantMismatch:   []string{"A", "B"},
			wantUnopenable: []string{"A"},
			wantBUnwritten: true,
		},
		{
			name: "snapshot_eol_mismatch_retains_H2",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayloadWithEOL("A", "R1", ws, envH2, otherEOL)))
				addPair(db, "R2", "B", true, spanner.NullString{}, ns(*envelopePayload("B", "R2", ws, envH2)))
				return nil
			},
			wantMismatch:   []string{"A", "B"},
			wantBUnwritten: true,
		},
		{
			name: "genuine_same_hold_replacement_allowed_and_keeps_snapshot_claimant",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH)))
				return func(authID string) {
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(lease),
						payload: ns(*envelopePayload("A-rep", "R1", ws, envH)),
					}
				}
			},
			wantChanged:       1,
			checkSnapPreserve: true,
		},
		{
			name: "three_way_collision_after_same_hold_replacement",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH)))
				addPair(db, "R3", "C", true, ns(lease), ns(*envelopePayload("C", "R3", ws, envH)))
				return func(authID string) {
					if authID != "A" {
						return
					}
					delete(db.auths, "A")
					r1 := db.res["R1"]
					r1.authorizationID = ns("A-rep")
					db.res["R1"] = r1
					db.auths["A-rep"] = walkedAuth{
						authorizationID: "A-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("R1"), leaseID: ns(lease),
						payload: ns(*envelopePayload("A-rep", "R1", ws, envH)),
					}
				}
			},
			wantMismatch:      []string{"A", "A-rep", "C", "R1"},
			checkSnapPreserve: true,
		},
		{
			name: "same_replacement_cannot_claim_two_deleted_rows_with_same_hold",
			setup: func(db *memBackfillDB) func(string) {
				addPair(db, "R1", "A", false, spanner.NullString{}, ns(*envelopePayload("A", "R1", ws, envH1)))
				addPair(db, "R2", "C", true, spanner.NullString{}, ns(*envelopePayload("C", "R2", ws, envH2)))
				return func(authID string) {
					delete(db.auths, authID)
					if authID == "A" {
						r1 := db.res["R1"]
						r1.authorizationID = ns("Rep")
						db.res["R1"] = r1
						db.auths["Rep"] = walkedAuth{
							authorizationID: "Rep", workspaceID: ws, keyHash: "kh",
							reservationID: ns("R1"), leaseID: ns(lease),
							payload: ns(*envelopePayload("Rep", "R1", ws, envH3)),
						}
					} else if authID == "C" {
						r1 := db.res["R1"]
						r1.authorizationID = spanner.NullString{}
						db.res["R1"] = r1
						r2 := db.res["R2"]
						r2.authorizationID = ns("Rep")
						db.res["R2"] = r2
						rep := db.auths["Rep"]
						rep.reservationID = ns("R2")
						rep.payload = ns(*envelopePayload("Rep", "R2", ws, envH3))
						db.auths["Rep"] = rep
					}
				}
			},
			wantMismatch: []string{"R1", "R2", "Rep"},
		},
	}

	for _, c := range cases {
		for _, apply := range []bool{false, true} {
			mode := "dry"
			if apply {
				mode = "apply"
			}
			t.Run(c.name+"/"+mode, func(t *testing.T) {
				db := newMemBackfillDB()
				db.leases[LeaseRef{Workspace: ws, LeaseID: lease}] = false
				db.leases[LeaseRef{Workspace: ws, LeaseID: otherLease}] = false
				db.leases[LeaseRef{Workspace: ws, LeaseID: retiredLease}] = true
				hook := c.setup(db)
				got, st := runMemBackfill(t, db, checkedAt, apply, 1, testOpener("cur"), hook)
				if got.Written != 0 || got.WouldWrite != 0 ||
					got.ChangedBeforeWrite != c.wantChanged || got.AlreadySet != c.wantAlready ||
					!slices.Equal(got.LinkageMismatchIDs, c.wantMismatch) ||
					!slices.Equal(got.UnopenableIDs, c.wantUnopenable) {
					t.Fatalf("got=%+v want mismatch=%v unopenable=%v changed=%d already=%d",
						got, c.wantMismatch, c.wantUnopenable, c.wantChanged, c.wantAlready)
				}
				if c.wantBUnwritten && db.auths["B"].leaseID.Valid {
					t.Fatalf("B was written: %v", db.auths["B"].leaseID)
				}
				if c.checkSnapPreserve && st.seenHolds[holdH] != "A" {
					t.Fatalf("seenHolds[H] = %q, want original snapshot claimant A", st.seenHolds[holdH])
				}
			})
		}
	}
}

func TestBackfillRound8UnleasedPayloadIdentity(t *testing.T) {
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)
	ws := "ws-r8-unleased"
	lease := NewLeaseID()
	ns := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	nt := func(v time.Time) spanner.NullTime { return spanner.NullTime{Time: v, Valid: true} }

	snapCases := []struct {
		name    string
		payload spanner.NullString
		wantOK  bool
	}{
		{"null_payload", spanner.NullString{}, true},
		{"empty_payload", ns(""), true},
		{"empty_object", ns(`{}`), true},
		{"legacy_id_only", ns(`{"id":"a-1"}`), true},
		{"explicit_null_envelope_only", ns(`{"fastpath_envelope":null}`), true},
		{"full_matching", ns(`{"id":"a-1","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-1","model_id":"m","provider":"p","usage_type":"Credits","estimated_microdollars":1,"settled":false,"settlement":"local"}`), true},
		{"full_matching_null_env", ns(`{"id":"a-1","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-1","fastpath_envelope":null}`), true},
		{"wrong_credit_reservation_id", ns(`{"id":"a-1","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-other"}`), false},
		{"wrong_credit_reservation_id_null_env", ns(`{"id":"a-1","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-other","fastpath_envelope":null}`), false},
		{"empty_credit_reservation_id", ns(`{"id":"a-1","credit_reservation_id":""}`), false},
		{"null_credit_reservation_id", ns(`{"id":"a-1","credit_reservation_id":null}`), false},
		{"int_credit_reservation_id", ns(`{"id":"a-1","credit_reservation_id":42}`), false},
		{"wrong_id", ns(`{"id":"a-other"}`), false},
		{"empty_id", ns(`{"id":""}`), false},
		{"null_id", ns(`{"id":null}`), false},
		{"int_id", ns(`{"id":7}`), false},
		{"wrong_workspace_id", ns(`{"workspace_id":"ws-other"}`), false},
		{"empty_workspace_id", ns(`{"workspace_id":""}`), false},
		{"null_workspace_id", ns(`{"workspace_id":null}`), false},
		{"int_workspace_id", ns(`{"workspace_id":9}`), false},
		{"wrong_key_hash", ns(`{"key_hash":"kh-other"}`), false},
		{"empty_key_hash", ns(`{"key_hash":""}`), false},
		{"null_key_hash", ns(`{"key_hash":null}`), false},
		{"int_key_hash", ns(`{"key_hash":3}`), false},
		{"dup_key_last_wrong", ns(`{"credit_reservation_id":"r-1","credit_reservation_id":"r-other"}`), false},
		{"dup_key_last_right", ns(`{"credit_reservation_id":"r-other","credit_reservation_id":"r-1"}`), true},
		{"different_case_ignored", ns(`{"Credit_Reservation_Id":"r-other","ID":"a-other"}`), true},
	}
	for _, tc := range snapCases {
		t.Run("snapshot/"+tc.name, func(t *testing.T) {
			db := newMemBackfillDB()
			db.res["r-1"] = memBackfillRes{openReservation: openReservation{
				reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
				createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
			}}
			db.auths["a-1"] = walkedAuth{
				authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
				reservationID: ns("r-1"), payload: tc.payload,
			}
			got, _ := runMemBackfill(t, db, checkedAt, false, 1, testOpener("cur"), nil)
			if tc.wantOK {
				if got.Unleased != 1 || len(got.LinkageMismatchIDs) != 0 {
					t.Fatalf("got=%+v, want unleased=1", got)
				}
			} else if got.Unleased != 0 || !slices.Equal(got.LinkageMismatchIDs, []string{"a-1"}) {
				t.Fatalf("got=%+v, want mismatch=[a-1]", got)
			}
		})
	}

	// Reviewer's should-fix 2 reproduction: unleased replacement with contradictory payload, plus rerun.
	repCases := []struct {
		name    string
		payload string
	}{
		{"wrong_credit_reservation_id", `{"id":"a-rep","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-other","model_id":"m","provider":"p","usage_type":"Credits","estimated_microdollars":1,"settled":false,"settlement":"local"}`},
		{"wrong_id", `{"id":"a-other"}`},
		{"wrong_workspace_id", `{"id":"a-rep","workspace_id":"ws-other"}`},
		{"wrong_key_hash", `{"id":"a-rep","key_hash":"kh-other"}`},
		{"null_credit_reservation_id", `{"id":"a-rep","credit_reservation_id":null}`},
		{"empty_credit_reservation_id", `{"id":"a-rep","credit_reservation_id":""}`},
	}
	for _, tc := range repCases {
		for _, apply := range []bool{false, true} {
			mode := "dry"
			if apply {
				mode = "apply"
			}
			t.Run("replacement/"+tc.name+"/"+mode, func(t *testing.T) {
				db := newMemBackfillDB()
				db.leases[LeaseRef{Workspace: ws, LeaseID: lease}] = false
				db.res["r-1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
					createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
				}}
				db.auths["a-1"] = walkedAuth{
					authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
					reservationID: ns("r-1"),
					payload:       ns(*envelopePayload("a-1", "r-1", ws, testEnv("cur", ws, lease, "a-1"))),
				}
				first, _ := runMemBackfill(t, db, checkedAt, apply, 1, testOpener("cur"), func(string) {
					delete(db.auths, "a-1")
					r1 := db.res["r-1"]
					r1.authorizationID = ns("a-rep")
					db.res["r-1"] = r1
					db.auths["a-rep"] = walkedAuth{
						authorizationID: "a-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("r-1"), payload: ns(tc.payload),
					}
				})
				if first.ChangedBeforeWrite != 0 || first.Unleased != 0 || !slices.Equal(first.LinkageMismatchIDs, []string{"r-1"}) {
					t.Fatalf("first=%+v, want mismatch=[r-1]", first)
				}
				rerun, _ := runMemBackfill(t, db, checkedAt, apply, 1, testOpener("cur"), nil)
				if rerun.Unleased != 0 || !slices.Equal(rerun.LinkageMismatchIDs, []string{"a-rep"}) {
					t.Fatalf("rerun=%+v, want mismatch=[a-rep]", rerun)
				}
			})
		}
	}

	// Class instance in resolveCandidate: concurrently settled row rewritten to unleased payload with wrong identity.
	t.Run("fresh_settled_unleased_contradiction", func(t *testing.T) {
		for _, badPayload := range []string{
			`{"id":"a-1","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-other"}`,
			`{"id":"a-other","fastpath_envelope":null}`,
			`{"workspace_id":"ws-other"}`,
			`{"key_hash":"kh-other"}`,
			`{"credit_reservation_id":null}`,
		} {
			db := newMemBackfillDB()
			db.leases[LeaseRef{Workspace: ws, LeaseID: lease}] = false
			db.res["r-1"] = memBackfillRes{openReservation: openReservation{
				reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
				createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
			}}
			db.auths["a-1"] = walkedAuth{
				authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
				reservationID: ns("r-1"),
				payload:       ns(*envelopePayload("a-1", "r-1", ws, testEnv("cur", ws, lease, "a-1"))),
			}
			got, _ := runMemBackfill(t, db, checkedAt, false, 1, testOpener("cur"), func(string) {
				r1 := db.res["r-1"]
				r1.settled = true
				db.res["r-1"] = r1
				a1 := db.auths["a-1"]
				a1.settled = true
				a1.payload = ns(badPayload)
				db.auths["a-1"] = a1
			})
			if got.ChangedBeforeWrite != 0 || !slices.Equal(got.LinkageMismatchIDs, []string{"a-1"}) {
				t.Fatalf("payload=%s got=%+v, want mismatch=[a-1]", badPayload, got)
			}
		}
	})

	// classifyOpenAuth does not read StringVal when auth.reservationID.Valid is false.
	t.Run("invalid_nullstring_reservation_id_rejected", func(t *testing.T) {
		rr := openReservation{reservationID: "r-1", workspaceID: ns(ws), keyHash: ns("kh")}
		auth := walkedAuth{
			authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
			reservationID: spanner.NullString{StringVal: "r-1", Valid: false},
			payload:       ns(`{"id":"a-1"}`),
		}
		if _, ok := classifyOpenAuth(rr, auth, authReservationLink{count: 1, single: "r-1"}); ok {
			t.Fatal("classifyOpenAuth accepted invalid NullString reservation_id")
		}
	})
}

func TestBackfillRound8EndOfLifeMatching(t *testing.T) {
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	ws := "ws-r8-eol"
	l1 := NewLeaseID()
	l2 := NewLeaseID()
	ns := func(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
	nt := func(v time.Time) spanner.NullTime { return spanner.NullTime{Time: v, Valid: true} }

	signedNano := time.Date(2026, 12, 15, 14, 0, 0, 123456999, time.UTC)
	signedWhole := time.Date(2026, 12, 15, 14, 0, 0, 999, time.UTC)

	eolCases := []struct {
		name    string
		jsonEOL string // empty means omit key
		signed  time.Time
		want    bool
	}{
		{"absent", "", signedNano, true},
		{"truncated_microseconds", `"2026-12-15T14:00:00.123456Z"`, signedNano, true},
		{"truncated_whole_second", `"2026-12-15T14:00:00Z"`, signedWhole, true},
		{"trailing_zero_microseconds", `"2026-12-15T14:00:00.000000Z"`, signedWhole, true},
		{"short_fraction_equal", `"2026-12-15T14:00:00.123Z"`, time.Date(2026, 12, 15, 14, 0, 0, 123000999, time.UTC), true},
		{"rounded_up_rejected", `"2026-12-15T14:00:00.123457Z"`, signedNano, false},
		{"one_micro_early", `"2026-12-15T14:00:00.123455Z"`, signedNano, false},
		{"one_micro_late", `"2026-12-15T14:00:00.123457Z"`, time.Date(2026, 12, 15, 14, 0, 0, 123456000, time.UTC), false},
		{"equivalent_non_utc_offset", `"2026-12-15T16:00:00.123456+02:00"`, signedNano, true},
		{"equivalent_plus_zero_offset", `"2026-12-15T14:00:00.123456+00:00"`, signedNano, true},
		{"wrong_offset", `"2026-12-15T16:00:00.123456+03:00"`, signedNano, false},
		{"payload_nanos_match_at_micro", `"2026-12-15T14:00:00.123456111Z"`, signedNano, true},
		{"null_value", `null`, signedNano, false},
		{"empty_string", `""`, signedNano, false},
		{"number_value", `123`, signedNano, false},
		{"bool_value", `true`, signedNano, false},
		{"unparseable", `"not-a-time"`, signedNano, false},
		{"missing_timezone", `"2026-12-15T14:00:00.123456"`, signedNano, false},
		{"zero_timestamp", `"0001-01-01T00:00:00Z"`, signedNano, false},
		{"zero_signed_instant", `"2026-12-15T14:00:00.123456Z"`, time.Time{}, false},
	}
	for _, tc := range eolCases {
		t.Run("match/"+tc.name, func(t *testing.T) {
			raw := `{"fastpath_envelope":"x"}`
			if tc.jsonEOL != "" {
				raw = `{"fastpath_envelope":"x","fastpath_end_of_life":` + tc.jsonEOL + `}`
			}
			pp := parsePayload(ns(raw))
			if got := endOfLifeMatches(pp.endOfLife, tc.signed); got != tc.want {
				t.Fatalf("got=%v want=%v (raw=%s signed=%s)", got, tc.want, raw, tc.signed)
			}
		})
	}

	t.Run("duplicate_eol_key_last_key_wins", func(t *testing.T) {
		ppWrong := parsePayload(ns(`{"fastpath_envelope":"x","fastpath_end_of_life":"2026-12-15T14:00:00.123456Z","fastpath_end_of_life":"2026-12-15T15:00:00Z"}`))
		if endOfLifeMatches(ppWrong.endOfLife, signedNano) {
			t.Fatal("accepted duplicate fastpath_end_of_life ending with wrong instant")
		}
		ppRight := parsePayload(ns(`{"fastpath_envelope":"x","fastpath_end_of_life":"2026-12-15T15:00:00Z","fastpath_end_of_life":"2026-12-15T14:00:00.123456Z"}`))
		if !endOfLifeMatches(ppRight.endOfLife, signedNano) {
			t.Fatal("rejected duplicate fastpath_end_of_life ending with matching instant")
		}
	})

	t.Run("zero_signed_eol_from_opener_is_unopenable", func(t *testing.T) {
		zeroOpener := func(string) (string, string, string, time.Time, bool) {
			return ws, l1, testHoldAuthFor(l1, "z"), time.Time{}, true
		}
		if _, ok := openEnvelope(zeroOpener, "any", ws); ok {
			t.Fatal("openEnvelope accepted zero EndOfLife")
		}
	})

	eol1 := time.Date(2026, 12, 15, 14, 0, 0, 123456789, time.UTC)
	eol2 := time.Date(2026, 12, 15, 15, 0, 0, 654321987, time.UTC)
	eol1NanoAlt := time.Date(2026, 12, 15, 14, 0, 0, 123456111, time.UTC)
	env1 := testEnvWithEOL("cur", ws, l1, "a-1", eol1)
	env2 := testEnvWithEOL("cur", ws, l2, "a-2", eol2)
	env1NanoAlt := testEnvWithEOL("cur", ws, l1, "a-1", eol1NanoAlt)

	// Reviewer's should-fix 3 reproduction: swapped envelopes, dry run, apply, and rerun.
	for _, apply := range []bool{false, true} {
		mode := "dry"
		if apply {
			mode = "apply"
		}
		t.Run("swapped_envelopes/"+mode, func(t *testing.T) {
			db := newMemBackfillDB()
			db.leases[LeaseRef{Workspace: ws, LeaseID: l1}] = false
			db.leases[LeaseRef{Workspace: ws, LeaseID: l2}] = false
			db.res["r-1"] = memBackfillRes{openReservation: openReservation{
				reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
				createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
			}}
			db.auths["a-1"] = walkedAuth{
				authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
				reservationID: ns("r-1"),
				payload:       ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env2, "2026-12-15T14:00:00.123456Z")),
			}
			db.res["r-2"] = memBackfillRes{openReservation: openReservation{
				reservationID: "r-2", expiresAt: nt(exp), authorizationID: ns("a-2"),
				createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
			}}
			db.auths["a-2"] = walkedAuth{
				authorizationID: "a-2", workspaceID: ws, keyHash: "kh",
				reservationID: ns("r-2"),
				payload:       ns(*envelopePayloadWithEOL("a-2", "r-2", ws, env1, "2026-12-15T15:00:00.654321Z")),
			}
			for _, pass := range []string{"first", "rerun"} {
				got, _ := runMemBackfill(t, db, checkedAt, apply, 1, testOpener("cur"), nil)
				if got.Written != 0 || got.WouldWrite != 0 || got.AlreadySet != 0 ||
					!slices.Equal(got.LinkageMismatchIDs, []string{"a-1", "a-2"}) {
					t.Fatalf("%s: got=%+v, want mismatch=[a-1 a-2]", pass, got)
				}
				if db.auths["a-1"].leaseID.Valid || db.auths["a-2"].leaseID.Valid {
					t.Fatalf("%s: swapped row was written", pass)
				}
			}
		})
	}

	flowCases := []struct {
		name         string
		setup        func(db *memBackfillDB) func(string)
		wantMismatch []string
		wantAfter    []string
		wantWritten  int
		wantWould    int
		wantAlready  int
		wantChanged  int
	}{
		{
			name: "matching_truncated_eol_written",
			setup: func(db *memBackfillDB) func(string) {
				db.res["r-1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
					createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
				}}
				db.auths["a-1"] = walkedAuth{
					authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
					reservationID: ns("r-1"),
					payload:       ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1, "2026-12-15T14:00:00.123456Z")),
				}
				return nil
			},
			wantWritten: 1,
			wantWould:   1,
		},
		{
			name: "already_set_eol_mismatch",
			setup: func(db *memBackfillDB) func(string) {
				db.res["r-1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
					createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
				}}
				db.auths["a-1"] = walkedAuth{
					authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
					reservationID: ns("r-1"), leaseID: ns(l1),
					payload: ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1, "2026-12-15T15:00:00.654321Z")),
				}
				return nil
			},
			wantMismatch: []string{"a-1"},
		},
		{
			name: "late_eol_mismatch_reports_both",
			setup: func(db *memBackfillDB) func(string) {
				db.res["r-1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
					createdAt: nt(after), workspaceID: ns(ws), keyHash: ns("kh"),
				}}
				db.auths["a-1"] = walkedAuth{
					authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
					reservationID: ns("r-1"),
					payload:       ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1, "2026-12-15T15:00:00.654321Z")),
				}
				return nil
			},
			wantMismatch: []string{"a-1"},
			wantAfter:    []string{"a-1"},
		},
		{
			name: "fresh_eol_tampered",
			setup: func(db *memBackfillDB) func(string) {
				db.res["r-1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
					createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
				}}
				db.auths["a-1"] = walkedAuth{
					authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
					reservationID: ns("r-1"),
					payload:       ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1, "2026-12-15T14:00:00.123456Z")),
				}
				return func(string) {
					a := db.auths["a-1"]
					a.payload = ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1, "2026-12-15T15:00:00.654321Z"))
					db.auths["a-1"] = a
				}
			},
			wantMismatch: []string{"a-1"},
		},
		{
			name: "fresh_envelope_eol_nanoseconds_changed",
			setup: func(db *memBackfillDB) func(string) {
				db.res["r-1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
					createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
				}}
				db.auths["a-1"] = walkedAuth{
					authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
					reservationID: ns("r-1"),
					payload:       ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1, "2026-12-15T14:00:00.123456Z")),
				}
				return func(string) {
					a := db.auths["a-1"]
					a.payload = ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1NanoAlt, "2026-12-15T14:00:00.123456Z"))
					db.auths["a-1"] = a
				}
			},
			wantMismatch: []string{"a-1"},
		},
		{
			name: "replacement_eol_mismatch",
			setup: func(db *memBackfillDB) func(string) {
				db.res["r-1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
					createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
				}}
				db.auths["a-1"] = walkedAuth{
					authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
					reservationID: ns("r-1"),
					payload:       ns(*envelopePayload("a-1", "r-1", ws, env1)),
				}
				return func(string) {
					delete(db.auths, "a-1")
					r1 := db.res["r-1"]
					r1.authorizationID = ns("a-rep")
					db.res["r-1"] = r1
					db.auths["a-rep"] = walkedAuth{
						authorizationID: "a-rep", workspaceID: ws, keyHash: "kh",
						reservationID: ns("r-1"), leaseID: ns(l2),
						payload: ns(*envelopePayloadWithEOL("a-rep", "r-1", ws, env2, "2026-12-15T14:00:00.123456Z")),
					}
				}
			},
			wantMismatch: []string{"r-1"},
		},
		{
			name: "fresh_settled_eol_tampered",
			setup: func(db *memBackfillDB) func(string) {
				db.res["r-1"] = memBackfillRes{openReservation: openReservation{
					reservationID: "r-1", expiresAt: nt(exp), authorizationID: ns("a-1"),
					createdAt: nt(before), workspaceID: ns(ws), keyHash: ns("kh"),
				}}
				db.auths["a-1"] = walkedAuth{
					authorizationID: "a-1", workspaceID: ws, keyHash: "kh",
					reservationID: ns("r-1"),
					payload:       ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1, "2026-12-15T14:00:00.123456Z")),
				}
				return func(string) {
					r1 := db.res["r-1"]
					r1.settled = true
					db.res["r-1"] = r1
					a1 := db.auths["a-1"]
					a1.settled = true
					a1.payload = ns(*envelopePayloadWithEOL("a-1", "r-1", ws, env1, "2026-12-15T15:00:00.654321Z"))
					db.auths["a-1"] = a1
				}
			},
			wantMismatch: []string{"a-1"},
		},
	}
	for _, tc := range flowCases {
		for _, apply := range []bool{false, true} {
			mode := "dry"
			if apply {
				mode = "apply"
			}
			t.Run("flow/"+tc.name+"/"+mode, func(t *testing.T) {
				db := newMemBackfillDB()
				db.leases[LeaseRef{Workspace: ws, LeaseID: l1}] = false
				db.leases[LeaseRef{Workspace: ws, LeaseID: l2}] = false
				hook := tc.setup(db)
				got, _ := runMemBackfill(t, db, checkedAt, apply, 1, testOpener("cur"), hook)
				ww, wd := 0, tc.wantWould
				if apply {
					ww, wd = tc.wantWritten, 0
				}
				if got.Written != ww || got.WouldWrite != wd || got.AlreadySet != tc.wantAlready ||
					got.ChangedBeforeWrite != tc.wantChanged ||
					!slices.Equal(got.LinkageMismatchIDs, tc.wantMismatch) ||
					!slices.Equal(got.AfterCheckedAtIDs, tc.wantAfter) {
					t.Fatalf("got=%+v", got)
				}
			})
		}
	}
}

func TestBackfillLeaseIDsRound8ReviewChecks(t *testing.T) {
	ctx := context.Background()
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)

	for _, apply := range []bool{false, true} {
		mode := "dry"
		if apply {
			mode = "apply"
		}
		t.Run("should_fix_1_replacement_does_not_erase_snapshot_hold/"+mode, func(t *testing.T) {
			for _, reverse := range []bool{false, true} {
				order := "A_then_B"
				if reverse {
					order = "B_then_A"
				}
				t.Run(order, func(t *testing.T) {
					s, db := ownStore(t, "bfr8sf1")
					ws := "ws-r8-sf1"
					lease := NewLeaseID()
					seedLeaseOn(t, db, ws, lease, nil, nil)
					sharedEnv := testEnv("cur", ws, lease, "shared-H")
					if !reverse {
						insertBackfillPair(t, db, "R1", "A", ws, false, false, nil, &before, before, nil,
							envelopePayload("A", "R1", ws, sharedEnv))
						insertBackfillPair(t, db, "R2", "B", ws, false, false, &exp, &before, before, &lease,
							envelopePayload("B", "R2", ws, sharedEnv))
					} else {
						insertBackfillPair(t, db, "R2", "B", ws, false, false, nil, &before, before, &lease,
							envelopePayload("B", "R2", ws, sharedEnv))
						insertBackfillPair(t, db, "R1", "A", ws, false, false, &exp, &before, before, nil,
							envelopePayload("A", "R1", ws, sharedEnv))
					}
					s.backfillBeforeWrite = func(authID string) {
						if authID != "A" {
							return
						}
						mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
						defer cancel()
						if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
							for _, st := range []spanner.Statement{
								{SQL: `DELETE FROM tr_gateway_authorization WHERE authorization_id = 'A'`},
								{SQL: `UPDATE tr_reservation SET authorization_id = NULL WHERE reservation_id = 'R2'`},
								{SQL: `UPDATE tr_reservation SET authorization_id = 'B' WHERE reservation_id = 'R1'`},
								{SQL: `UPDATE tr_gateway_authorization SET reservation_id = 'R1', payload = @p WHERE authorization_id = 'B'`,
									Params: map[string]any{"p": *envelopePayload("B", "R1", ws, sharedEnv)}},
							} {
								if _, err := txn.Update(ctx, st); err != nil {
									return err
								}
							}
							return nil
						}); err != nil {
							t.Errorf("mutate: %v", err)
						}
					}
					t.Cleanup(func() { s.backfillBeforeWrite = nil })

					res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
						CheckedAt: checkedAt, Apply: apply, PageSize: 1, OpenEnvelope: testOpener("cur"),
					})
					if err != nil {
						t.Fatal(err)
					}
					wantMismatch := []string{"A", "B", "R1"}
					if reverse {
						wantMismatch = []string{"A", "B"}
					}
					if res.ChangedBeforeWrite != 0 || res.AlreadySet != 0 || res.Written != 0 || res.WouldWrite != 0 ||
						!slices.Equal(res.LinkageMismatchIDs, wantMismatch) {
						t.Fatalf("result=%+v want mismatch=%v", res, wantMismatch)
					}
				})
			}
		})

		t.Run("should_fix_2_unleased_replacement_contradictory_payload/"+mode, func(t *testing.T) {
			s, db := ownStore(t, "bfr8sf2")
			ws := "ws-r8-sf2"
			lease := NewLeaseID()
			seedLeaseOn(t, db, ws, lease, nil, nil)
			insertBackfillPair(t, db, "r-1", "a-1", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-1", "r-1", ws, testEnv("cur", ws, lease, "a-1")))
			badUnleased := `{"id":"a-rep","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-other","model_id":"m","provider":"p","usage_type":"Credits","estimated_microdollars":1,"settled":false,"settlement":"local"}`
			s.backfillBeforeWrite = func(authID string) {
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					if _, err := txn.Update(ctx, spanner.Statement{SQL: `DELETE FROM tr_gateway_authorization WHERE authorization_id = 'a-1'`}); err != nil {
						return err
					}
					if _, err := txn.Update(ctx, spanner.Statement{SQL: `UPDATE tr_reservation SET authorization_id = 'a-rep' WHERE reservation_id = 'r-1'`}); err != nil {
						return err
					}
					return txn.BufferWrite([]*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", map[string]any{
						"authorization_id": "a-rep", "workspace_id": ws, "key_hash": "kh", "reservation_id": "r-1",
						"model_id": "m", "provider": "p", "usage_type": "Credits", "estimated_microdollars": int64(1),
						"settled": false, "created_at": before, "payload": badUnleased,
					})})
				}); err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			first, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt: checkedAt, Apply: apply, OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			if first.ChangedBeforeWrite != 0 || first.Unleased != 0 || first.Written != 0 ||
				!slices.Equal(first.LinkageMismatchIDs, []string{"r-1"}) {
				t.Fatalf("first=%+v", first)
			}
			rerun, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt: checkedAt, Apply: apply, OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			if rerun.Unleased != 0 || !slices.Equal(rerun.LinkageMismatchIDs, []string{"a-rep"}) {
				t.Fatalf("rerun=%+v", rerun)
			}
		})

		t.Run("should_fix_3_swapped_envelopes_blocked_and_rerun/"+mode, func(t *testing.T) {
			s, db := ownStore(t, "bfr8sf3")
			ws := "ws-r8-sf3"
			l1, l2 := NewLeaseID(), NewLeaseID()
			seedLeaseOn(t, db, ws, l1, nil, nil)
			seedLeaseOn(t, db, ws, l2, nil, nil)
			eol1 := time.Date(2026, 12, 15, 14, 0, 0, 123456789, time.UTC)
			eol2 := time.Date(2026, 12, 15, 15, 0, 0, 654321987, time.UTC)
			env1 := testEnvWithEOL("cur", ws, l1, "a-1", eol1)
			env2 := testEnvWithEOL("cur", ws, l2, "a-2", eol2)
			insertBackfillPair(t, db, "r-1", "a-1", ws, false, false, &exp, &before, before, nil,
				envelopePayloadWithEOL("a-1", "r-1", ws, env2, "2026-12-15T14:00:00.123456Z"))
			insertBackfillPair(t, db, "r-2", "a-2", ws, false, false, &exp, &before, before, nil,
				envelopePayloadWithEOL("a-2", "r-2", ws, env1, "2026-12-15T15:00:00.654321Z"))
			for _, pass := range []string{"first", "rerun"} {
				res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
					CheckedAt: checkedAt, Apply: apply, OpenEnvelope: testOpener("cur"),
				})
				if err != nil {
					t.Fatal(err)
				}
				if res.Written != 0 || res.WouldWrite != 0 || res.AlreadySet != 0 ||
					!slices.Equal(res.LinkageMismatchIDs, []string{"a-1", "a-2"}) {
					t.Fatalf("%s: res=%+v", pass, res)
				}
				for _, id := range []string{"a-1", "a-2"} {
					if got := authLeaseIDOn(t, db, id); got.Valid {
						t.Fatalf("%s: %s was written: %v", pass, id, got)
					}
				}
			}
		})

		t.Run("should_fix_4_fresh_mismatch_retains_H2_blocks_B/"+mode, func(t *testing.T) {
			s, db := ownStore(t, "bfr8sf4")
			ws := "ws-r8-sf4"
			lease := NewLeaseID()
			seedLeaseOn(t, db, ws, lease, nil, nil)
			envH1 := testEnv("cur", ws, lease, "H1")
			envH2 := testEnv("cur", ws, lease, "H2")
			insertBackfillPair(t, db, "r-a", "a-1", ws, false, false, nil, &before, before, nil,
				envelopePayload("a-1", "r-a", ws, envH1))
			insertBackfillPair(t, db, "r-b", "a-2", ws, false, false, &exp, &before, before, nil,
				envelopePayload("a-2", "r-b", ws, envH2))
			s.backfillBeforeWrite = func(authID string) {
				if authID != "a-1" {
					return
				}
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				if _, err := db.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = 'a-1'`,
						Params: map[string]any{"p": *envelopePayload("a-1", "r-a", ws, envH2)},
					})
					return err
				}); err != nil {
					t.Errorf("%s: %v", authID, err)
				}
			}
			t.Cleanup(func() { s.backfillBeforeWrite = nil })

			res, err := s.BackfillLeaseIDs(ctx, LeaseIDBackfillOptions{
				CheckedAt: checkedAt, Apply: apply, PageSize: 1, OpenEnvelope: testOpener("cur"),
			})
			if err != nil {
				t.Fatal(err)
			}
			if res.Written != 0 || res.WouldWrite != 0 || !slices.Equal(res.LinkageMismatchIDs, []string{"a-1", "a-2"}) {
				t.Fatalf("res=%+v", res)
			}
			for _, id := range []string{"a-1", "a-2"} {
				if got := authLeaseIDOn(t, db, id); got.Valid {
					t.Fatalf("%s was written: %v", id, got)
				}
			}
		})
	}
}
