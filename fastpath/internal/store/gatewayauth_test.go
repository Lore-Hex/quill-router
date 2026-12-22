package store

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path"
	"path/filepath"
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
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/structpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// The edge's leased insert (gatewayauth.go) against §8.4 of
// docs/design/fast-admission-e2-decide.md: the outcome every commit error
// proves, the rows byte for byte as Python writes them, the scope conflict
// against a row Python's own statements wrote, and the money-safety rule
// that nothing which may have applied is refunded.

// --- the table, without the emulator -------------------------------------

// insertTable is §8.4's table, code by code, for an error after the
// callback ran once. AlreadyExists is not an outcome yet: it is read back.
// Only codes the request alone determines are Failed; after a second run
// nothing is.
var insertTable = map[codes.Code]InsertOutcome{
	codes.Canceled:           Unknown,
	codes.Unknown:            Unknown,
	codes.InvalidArgument:    Failed,
	codes.DeadlineExceeded:   Unknown,
	codes.NotFound:           Unknown, // a re-sent commit of a forgotten transaction
	codes.PermissionDenied:   Unknown, // a re-sent commit refused its credentials
	codes.ResourceExhausted:  Unknown,
	codes.FailedPrecondition: Unknown, // a re-sent commit of a forgotten transaction
	codes.Aborted:            Failed,
	codes.OutOfRange:         Failed,
	codes.Unimplemented:      Failed,
	codes.Internal:           Unknown,
	codes.Unavailable:        Unknown,
	codes.DataLoss:           Unknown,
	codes.Unauthenticated:    Unknown, // a re-sent commit refused its credentials
}

// TestClassifyInsertIsTheContractTable: every gRPC code, raw, as the
// client's own error type and wrapped again, maps as §8.4 says after one
// run of the callback; after two, nothing is Failed; the context's end and
// an error with no status are Unknown; any error before the callback ran is
// Failed; no error is Inserted.
func TestClassifyInsertIsTheContractTable(t *testing.T) {
	if got, ae := ClassifyInsert(nil, 1); got != Inserted || ae {
		t.Errorf("no error: %v %v", got, ae)
	}
	for code := codes.Canceled; code <= codes.Unauthenticated; code++ {
		raw := status.Error(code, "injected")
		for name, err := range map[string]error{
			"raw":     raw,
			"spanner": spanner.ToSpannerError(raw),
			"wrapped": fmt.Errorf("commit: %w", spanner.ToSpannerError(raw)),
		} {
			for _, runs := range []int32{1, 2, 3} {
				got, alreadyExists := ClassifyInsert(err, runs)
				if code == codes.AlreadyExists {
					if !alreadyExists {
						t.Errorf("%v %s, %d runs: not read back", code, name, runs)
					}
					continue
				}
				want := insertTable[code]
				if runs > 1 {
					want = Unknown
				}
				if alreadyExists || got != want {
					t.Errorf("%v %s, %d runs: %v (read back %v), want %v", code, name, runs, got, alreadyExists, want)
				}
			}
			if got, _ := ClassifyInsert(err, 0); got != Failed {
				t.Errorf("%v %s before the callback ran: %v, want failed", code, name, got)
			}
		}
	}
	for name, err := range map[string]error{
		"deadline":         context.DeadlineExceeded,
		"canceled":         context.Canceled,
		"wrapped deadline": fmt.Errorf("x: %w", context.DeadlineExceeded),
		"client deadline":  spanner.ToSpannerError(context.DeadlineExceeded),
		"no status":        errors.New("connection reset"),
	} {
		if got, ae := ClassifyInsert(err, 1); got != Unknown || ae {
			t.Errorf("%s: %v %v, want unknown", name, got, ae)
		}
	}
}

// --- rows ----------------------------------------------------------------

// seedLeaseOn inserts a tr_lease row on db, open when retireAt is nil and
// closed+retired otherwise, with an optional admit_floor.
func seedLeaseOn(t *testing.T, db *spanner.Client, ws, leaseID string, retireAt, admitFloor *time.Time) {
	t.Helper()
	if err := seedLeaseErr(context.Background(), db, ws, leaseID, retireAt, admitFloor); err != nil {
		t.Fatal(err)
	}
}

func seedLeaseErr(ctx context.Context, db *spanner.Client, ws, leaseID string, retireAt, admitFloor *time.Time) error {
	now := time.Now().UTC().Truncate(time.Microsecond)
	row := map[string]any{
		"workspace_id":       ws,
		"lease_id":           leaseID,
		"region":             "us-central1",
		"workspace_shard":    int64(0),
		"owner_node":         "node-1",
		"owner_epoch":        int64(1),
		"state":              "open",
		"granted":            int64(100),
		"allocation":         int64(100),
		"expiry":             now.Add(time.Hour),
		"key_status_version": int64(1),
	}
	if retireAt != nil {
		row["state"] = "closed"
		row["expiry"] = now
		row["fence_time"] = now
		row["drained_by"] = "auditor"
		row["closed_at"] = *retireAt
		row["close_kind"] = "auditor"
		row["retire_at"] = *retireAt
	}
	if admitFloor != nil {
		row["admit_floor"] = *admitFloor
	}
	_, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_lease", row)})
	return err
}

// leasedRows are an authorization's two rows with ids no other test uses,
// backed by an open lease row on the shared emulator database when available.
func leasedRows(scope string) (gwauth.AuthorizationRow, gwauth.ReservationRow) {
	a, r := localRows()
	if scope != "" {
		r.IdempotencyScope = scope
	}
	if shared != nil {
		neverSent.end()
		if err := seedLeaseErr(context.Background(), shared, a.WorkspaceID, a.LeaseID, nil, nil); err != nil {
			panic(err)
		}
	}
	return a, r
}

// localRows are leasedRows with no lease behind them.
func localRows() (gwauth.AuthorizationRow, gwauth.ReservationRow) {
	ws, kh := storetest.UniqueID("ws"), storetest.UniqueID("kh")
	aid, rid, lid := storetest.UniqueID("gwa"), storetest.UniqueID("res"), NewLeaseID()
	scope := ws + "#" + kh + "#" + storetest.UniqueID("idem")
	at := time.Date(2026, 10, 19, 2, 0, 0, 123456000, time.UTC)
	return gwauth.AuthorizationRow{AuthorizationID: aid, WorkspaceID: ws, KeyHash: kh, ReservationID: rid,
			ModelID: "z-ai/glm-5.3", Provider: "wafer", UsageType: "Credits", EstimatedMicrodollars: 2640, CreatedAt: at,
			Payload: `{"id":"` + aid + `"}`, IdempotencyFingerprint: "fp", StageDBootKid: "kid", LeaseID: lid},
		gwauth.ReservationRow{ReservationID: rid, WorkspaceID: ws, KeyHash: kh, HoldUsageType: "Credits",
			AuthorizationID: aid, IdempotencyScope: scope, IdempotencyFingerprint: "fp",
			ExpiresAt: at.Add(7200 * time.Second)}
}

// landed reports whether the authorization's row and its reservation's are
// in the shared database, reading both strongly through the shared client
// (a test's faulty client may not read at all), and fails the test if one
// is without the other: the two inserts are one transaction.
func landed(t *testing.T, a gwauth.AuthorizationRow) bool {
	t.Helper()
	ctx := context.Background()
	ro := shared.ReadOnlyTransaction()
	defer ro.Close()
	_, errA := ro.ReadRow(ctx, "tr_gateway_authorization", spanner.Key{a.AuthorizationID}, []string{"authorization_id"})
	_, errR := ro.ReadRow(ctx, "tr_reservation", spanner.Key{a.ReservationID}, []string{"reservation_id"})
	for _, err := range []error{errA, errR} {
		if err != nil && !errors.Is(err, spanner.ErrRowNotFound) {
			t.Fatal(err)
		}
	}
	if (errA == nil) != (errR == nil) {
		t.Fatalf("one row of the two landed: authorization %v, reservation %v", errA, errR)
	}
	return errA == nil
}

// moneySafe fails the test if an outcome that refunds (ScopeTaken, Failed,
// LeaseMissing, LeaseRetired, AdmitFloor) follows a commit that applied, or
// one that answers (Inserted, Landed) follows one that did not.
func moneySafe(t *testing.T, name string, out InsertOutcome, applied bool) {
	t.Helper()
	switch {
	case applied && (out == ScopeTaken || out == Failed || out == LeaseMissing || out == LeaseRetired || out == AdmitFloor):
		t.Errorf("%s: the rows landed and the outcome is %v, which refunds their hold", name, out)
	case !applied && (out == Inserted || out == Landed):
		t.Errorf("%s: nothing landed and the outcome is %v, which answers", name, out)
	}
}

// --- Python's statements -------------------------------------------------

// pythonReservationSQL and pythonAuthorizationSQL are Python's inserts,
// verbatim: reservation_insert_statement (storage_gcp_counter_dml.py, the
// column list RESERVATION_COLUMNS, created_at the commit's timestamp) and
// _INSERT_GATEWAY_AUTHORIZATION_SQL (storage_gcp_request_records.py).
const (
	pythonReservationSQL = "INSERT INTO tr_reservation (reservation_id, workspace_id, key_hash, ws_shard, " +
		"credit_shard, key_shard, credit_reserved_micro, key_reserved_micro, hold_usage_type, authorization_id, " +
		"idempotency_scope, idempotency_fingerprint, expires_at, created_at) VALUES (@reservation_id, " +
		"@workspace_id, @key_hash, @ws_shard, @credit_shard, @key_shard, @credit_reserved_micro, " +
		"@key_reserved_micro, @hold_usage_type, @authorization_id, @idempotency_scope, " +
		"@idempotency_fingerprint, @expires_at, PENDING_COMMIT_TIMESTAMP())"
	pythonAuthorizationSQL = "INSERT INTO tr_gateway_authorization (" +
		"authorization_id, workspace_id, key_hash, reservation_id, model_id, " +
		"provider, usage_type, estimated_microdollars, settled, created_at, " +
		"terminal_at, payload, idempotency_fingerprint, finalization_outcome, " +
		"finalized_cost_microdollars, started_at, heartbeat_seq, heartbeat_at, " +
		"heartbeat_hash, selected_endpoint_id, delivered_usage, pricing_snapshot, " +
		"stage_d_boot_kid, invocation_nonce, gateway_request_id, lease_id, lease_mark" +
		") VALUES (" +
		"@authorization_id, @workspace_id, @key_hash, @reservation_id, @model_id, " +
		"@provider, @usage_type, @estimated_microdollars, false, @created_at, " +
		"NULL, @payload, @idempotency_fingerprint, @finalization_outcome, " +
		"@finalized_cost_microdollars, @started_at, @heartbeat_seq, @heartbeat_at, " +
		"@heartbeat_hash, @selected_endpoint_id, @delivered_usage, @pricing_snapshot, " +
		"@stage_d_boot_kid, @invocation_nonce, @gateway_request_id, @lease_id, @lease_mark" +
		")"
)

// pythonInsert writes the two rows as _authorize_gateway_leased does: its
// two statements in one batch, in one read-write transaction tagged as
// Python tags it.
func pythonInsert(ctx context.Context, c *spanner.Client, a gwauth.AuthorizationRow, r gwauth.ReservationRow) error {
	nonce := spanner.NullString{}
	if a.InvocationNonce != nil {
		nonce = spanner.NullString{StringVal: *a.InvocationNonce, Valid: true}
	}
	_, err := c.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.BatchUpdate(ctx, []spanner.Statement{
			{SQL: pythonReservationSQL, Params: map[string]any{
				"reservation_id": r.ReservationID, "workspace_id": r.WorkspaceID, "key_hash": r.KeyHash,
				"ws_shard": int64(0), "credit_shard": int64(0), "key_shard": int64(0),
				"credit_reserved_micro": int64(0), "key_reserved_micro": int64(0),
				"hold_usage_type": r.HoldUsageType, "authorization_id": r.AuthorizationID,
				"idempotency_scope": r.IdempotencyScope, "idempotency_fingerprint": r.IdempotencyFingerprint,
				"expires_at": r.ExpiresAt,
			}},
			{SQL: pythonAuthorizationSQL, Params: map[string]any{
				"authorization_id": a.AuthorizationID, "workspace_id": a.WorkspaceID, "key_hash": a.KeyHash,
				"reservation_id": a.ReservationID, "model_id": a.ModelID, "provider": a.Provider,
				"usage_type": a.UsageType, "estimated_microdollars": a.EstimatedMicrodollars,
				"created_at": a.CreatedAt, "payload": a.Payload,
				"idempotency_fingerprint":     spanner.NullString{StringVal: a.IdempotencyFingerprint, Valid: true},
				"finalization_outcome":        spanner.NullString{},
				"finalized_cost_microdollars": spanner.NullInt64{},
				"started_at":                  spanner.NullTime{},
				"heartbeat_seq":               nullInt(a.HeartbeatSeq),
				"heartbeat_at":                spanner.NullTime{},
				"heartbeat_hash":              spanner.NullString{},
				"selected_endpoint_id":        spanner.NullString{},
				"delivered_usage":             spanner.NullString{},
				"pricing_snapshot":            nullString(a.PricingSnapshot),
				"stage_d_boot_kid":            spanner.NullString{StringVal: a.StageDBootKid, Valid: true},
				"invocation_nonce":            nonce,
				"gateway_request_id":          nullString(a.GatewayRequestID),
				"lease_id":                    spanner.NullString{StringVal: a.LeaseID, Valid: a.LeaseID != ""},
				"lease_mark":                  spanner.NullString{StringVal: a.LeaseMark, Valid: a.LeaseMark != ""},
			}},
		})
		return err
	}, spanner.TransactionOptions{TransactionTag: "tr_authorize_leased"})
	return err
}

// --- the golden rows -----------------------------------------------------

// goldenCase is what this test reads of a P1 case
// (fastpath/testdata/authorize_cases_v1.json, §10.1): the rows Python wrote
// for an answered request.
type goldenCase struct {
	Name   string `json:"name"`
	Insert string `json:"insert"`
	Expect struct {
		Outcome          string               `json:"outcome"`
		AuthorizationRow goldenAuthorization  `json:"authorization_row"`
		ReservationRow   goldenReservationRow `json:"reservation_row"`
	} `json:"expect"`
}

type goldenAuthorization struct {
	AuthorizationID           string  `json:"authorization_id"`
	WorkspaceID               string  `json:"workspace_id"`
	KeyHash                   string  `json:"key_hash"`
	ReservationID             string  `json:"reservation_id"`
	ModelID                   string  `json:"model_id"`
	Provider                  string  `json:"provider"`
	UsageType                 string  `json:"usage_type"`
	EstimatedMicrodollars     int64   `json:"estimated_microdollars"`
	Settled                   bool    `json:"settled"`
	CreatedAtUS               int64   `json:"created_at_us"`
	TerminalAtUS              *int64  `json:"terminal_at_us"`
	Payload                   string  `json:"payload"`
	IdempotencyFingerprint    string  `json:"idempotency_fingerprint"`
	FinalizationOutcome       *string `json:"finalization_outcome"`
	FinalizedCostMicrodollars *int64  `json:"finalized_cost_microdollars"`
	StartedAtUS               *int64  `json:"started_at_us"`
	HeartbeatSeq              *int64  `json:"heartbeat_seq"`
	HeartbeatAtUS             *int64  `json:"heartbeat_at_us"`
	HeartbeatHash             *string `json:"heartbeat_hash"`
	SelectedEndpointID        *string `json:"selected_endpoint_id"`
	DeliveredUsage            *string `json:"delivered_usage"`
	PricingSnapshot           *string `json:"pricing_snapshot"`
	StageDBootKid             string  `json:"stage_d_boot_kid"`
	InvocationNonce           *string `json:"invocation_nonce"`
	GatewayRequestID          *string `json:"gateway_request_id"`
	LeaseMark                 string  `json:"lease_mark"`
}

type goldenReservationRow struct {
	ReservationID          string `json:"reservation_id"`
	WorkspaceID            string `json:"workspace_id"`
	KeyHash                string `json:"key_hash"`
	WsShard                int64  `json:"ws_shard"`
	CreditShard            int64  `json:"credit_shard"`
	KeyShard               int64  `json:"key_shard"`
	CreditReservedMicro    int64  `json:"credit_reserved_micro"`
	KeyReservedMicro       int64  `json:"key_reserved_micro"`
	HoldUsageType          string `json:"hold_usage_type"`
	AuthorizationID        string `json:"authorization_id"`
	IdempotencyScope       string `json:"idempotency_scope"`
	IdempotencyFingerprint string `json:"idempotency_fingerprint"`
	ExpiresAtUS            int64  `json:"expires_at_us"`
	// "commit_timestamp": the commit's own timestamp (§5), no instant the
	// golden can name.
	CreatedAt string `json:"created_at"`
}

// goldenAnswered is every P1 case Python answered, with the rows it wrote.
func goldenAnswered(t *testing.T) []goldenCase {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "authorize_cases_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Cases []goldenCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	var out []goldenCase
	for _, c := range file.Cases {
		if c.Expect.Outcome == "answer" {
			out = append(out, c)
		}
	}
	// 161 inserted and 2 read back when P1 merged; fewer would mean the
	// file's shape moved under this test.
	if len(out) < 100 {
		t.Fatalf("%d answered cases in the goldens", len(out))
	}
	return out
}

func fromUS(us int64) time.Time { return time.UnixMicro(us).UTC() }

// rows are the golden's two rows as the compose side hands them to the
// store.
func (g goldenCase) rows() (gwauth.AuthorizationRow, gwauth.ReservationRow) {
	a, r := g.Expect.AuthorizationRow, g.Expect.ReservationRow
	return gwauth.AuthorizationRow{AuthorizationID: a.AuthorizationID, WorkspaceID: a.WorkspaceID, KeyHash: a.KeyHash,
			ReservationID: a.ReservationID, ModelID: a.ModelID, Provider: a.Provider, UsageType: a.UsageType,
			EstimatedMicrodollars: a.EstimatedMicrodollars, CreatedAt: fromUS(a.CreatedAtUS), Payload: a.Payload,
			IdempotencyFingerprint: a.IdempotencyFingerprint, StageDBootKid: a.StageDBootKid,
			InvocationNonce: a.InvocationNonce, GatewayRequestID: a.GatewayRequestID,
			PricingSnapshot: a.PricingSnapshot, HeartbeatSeq: a.HeartbeatSeq, LeaseMark: a.LeaseMark},
		gwauth.ReservationRow{ReservationID: r.ReservationID, WorkspaceID: r.WorkspaceID, KeyHash: r.KeyHash,
			HoldUsageType: r.HoldUsageType, AuthorizationID: r.AuthorizationID, IdempotencyScope: r.IdempotencyScope,
			IdempotencyFingerprint: r.IdempotencyFingerprint, ExpiresAt: fromUS(r.ExpiresAtUS)}
}

func nullString(p *string) spanner.NullString {
	if p == nil {
		return spanner.NullString{}
	}
	return spanner.NullString{StringVal: *p, Valid: true}
}

func nullInt(p *int64) spanner.NullInt64 {
	if p == nil {
		return spanner.NullInt64{}
	}
	return spanner.NullInt64{Int64: *p, Valid: true}
}

func nullTime(us *int64) spanner.NullTime {
	if us == nil {
		return spanner.NullTime{}
	}
	return spanner.NullTime{Time: fromUS(*us), Valid: true}
}

func someString(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }
func someInt(v int64) spanner.NullInt64      { return spanner.NullInt64{Int64: v, Valid: true} }
func someTime(us int64) spanner.NullTime     { return spanner.NullTime{Time: fromUS(us), Valid: true} }

// want is every column of the golden's two rows as ReadAuthorizationForCompare
// returns them.
func (g goldenCase) want() AuthorizationForCompare {
	a, r := g.Expect.AuthorizationRow, g.Expect.ReservationRow
	return AuthorizationForCompare{
		Authorization: StoredAuthorization{
			AuthorizationID: a.AuthorizationID, WorkspaceID: a.WorkspaceID, KeyHash: a.KeyHash,
			ReservationID: someString(a.ReservationID), ModelID: a.ModelID, Provider: a.Provider,
			UsageType: a.UsageType, EstimatedMicrodollars: a.EstimatedMicrodollars, Settled: a.Settled,
			CreatedAt: fromUS(a.CreatedAtUS), TerminalAt: nullTime(a.TerminalAtUS), Payload: someString(a.Payload),
			IdempotencyFingerprint: someString(a.IdempotencyFingerprint),
			FinalizationOutcome:    nullString(a.FinalizationOutcome), FinalizedCostMicrodollars: nullInt(a.FinalizedCostMicrodollars),
			StartedAt: nullTime(a.StartedAtUS), HeartbeatSeq: nullInt(a.HeartbeatSeq), HeartbeatAt: nullTime(a.HeartbeatAtUS),
			HeartbeatHash: nullString(a.HeartbeatHash), SelectedEndpointID: nullString(a.SelectedEndpointID),
			DeliveredUsage: nullString(a.DeliveredUsage), PricingSnapshot: nullString(a.PricingSnapshot),
			StageDBootKid: someString(a.StageDBootKid), InvocationNonce: nullString(a.InvocationNonce),
			GatewayRequestID: nullString(a.GatewayRequestID),
			LeaseMark:        spanner.NullString{StringVal: a.LeaseMark, Valid: a.LeaseMark != ""},
		},
		Reservation: &StoredReservation{
			ReservationID: r.ReservationID, WorkspaceID: someString(r.WorkspaceID), KeyHash: someString(r.KeyHash),
			WsShard: someInt(r.WsShard), CreditShard: r.CreditShard, KeyShard: someInt(r.KeyShard),
			CreditReservedMicro: someInt(r.CreditReservedMicro), KeyReservedMicro: someInt(r.KeyReservedMicro),
			HoldUsageType: someString(r.HoldUsageType), AuthorizationID: someString(r.AuthorizationID),
			IdempotencyScope: someString(r.IdempotencyScope), IdempotencyFingerprint: someString(r.IdempotencyFingerprint),
			ExpiresAt: someTime(r.ExpiresAtUS),
			// Python's insert leaves these to their defaults and NULL.
			Settled: false,
			// created_at is the commit's timestamp: compareStored holds it
			// present and leaves its value out.
		},
	}
}

// compareStored holds every column of the two rows equal but the
// reservation's created_at, which must be present: it is the commit's
// timestamp (§5), and no two commits share one.
func compareStored(t *testing.T, name string, got, want AuthorizationForCompare) {
	t.Helper()
	if got.Authorization != want.Authorization {
		t.Errorf("%s: the authorization row\n got %+v\nwant %+v", name, got.Authorization, want.Authorization)
	}
	if got.Authorization.Payload.StringVal != want.Authorization.Payload.StringVal {
		t.Errorf("%s: the payload's bytes differ", name)
	}
	if got.Reservation == nil || want.Reservation == nil {
		t.Fatalf("%s: a reservation is missing: got %v, want %v", name, got.Reservation, want.Reservation)
	}
	if !got.Reservation.CreatedAt.Valid {
		t.Errorf("%s: the reservation's created_at is NULL, not the commit's timestamp", name)
	}
	g, w := *got.Reservation, *want.Reservation
	g.CreatedAt, w.CreatedAt = spanner.NullTime{}, spanner.NullTime{}
	if g != w {
		t.Errorf("%s: the reservation row\n got %+v\nwant %+v", name, g, w)
	}
}

// committedAt fails the test unless the reservation's created_at is the
// commit's timestamp: present, not the edge's reading, and within the
// emulator's clock of the commit (begun at before, read back just now),
// which may run some milliseconds from this machine's.
func committedAt(t *testing.T, name string, created spanner.NullTime, reading, before time.Time) {
	t.Helper()
	switch {
	case !created.Valid:
		t.Errorf("%s: the reservation's created_at is NULL, not the commit's timestamp", name)
	case created.Time.Equal(reading):
		t.Errorf("%s: the reservation's created_at is the reading %v, not the commit's timestamp", name, reading)
	case created.Time.Before(before.Add(-time.Minute)) || created.Time.After(time.Now().Add(time.Minute)):
		t.Errorf("%s: the reservation's created_at %v is not within a minute of the commit (begun %v)", name, created.Time, before)
	}
}

// typedColumnsWritten checks, one by one, what the whole-row comparison
// also holds: settled is false (the edge names the column, NOT NULL DEFAULT
// false, as Python's statement does), and each typed column the edge writes
// is there with its value, the nonce NULL exactly when none was sent. Settle
// cannot tell a NULL typed column from its payload's copy (Python falls back
// to the payload), so only a read-back sees a column the insert left out.
func typedColumnsWritten(t *testing.T, name string, got StoredAuthorization, a gwauth.AuthorizationRow) {
	t.Helper()
	if got.Settled {
		t.Errorf("%s: settled is true", name)
	}
	if got.IdempotencyFingerprint != someString(a.IdempotencyFingerprint) || a.IdempotencyFingerprint == "" {
		t.Errorf("%s: idempotency_fingerprint %+v, want %q", name, got.IdempotencyFingerprint, a.IdempotencyFingerprint)
	}
	if got.StageDBootKid != someString(a.StageDBootKid) || a.StageDBootKid == "" {
		t.Errorf("%s: stage_d_boot_kid %+v, want %q", name, got.StageDBootKid, a.StageDBootKid)
	}
	if got.InvocationNonce != nullString(a.InvocationNonce) {
		t.Errorf("%s: invocation_nonce %+v, want %+v", name, got.InvocationNonce, nullString(a.InvocationNonce))
	}
	if got.GatewayRequestID != nullString(a.GatewayRequestID) {
		t.Errorf("%s: gateway_request_id %+v, want %+v", name, got.GatewayRequestID, nullString(a.GatewayRequestID))
	}
	if got.PricingSnapshot != nullString(a.PricingSnapshot) || got.HeartbeatSeq != nullInt(a.HeartbeatSeq) {
		t.Errorf("%s: pricing_snapshot %+v, heartbeat_seq %+v", name, got.PricingSnapshot, got.HeartbeatSeq)
	}
}

// TestLeasedInsertWritesP1sRowsByteForByte: each row Python wrote for an
// answered P1 case, given to the store as compose will give it, is read
// back with every column as the golden has it, the payload's bytes
// identical; and the same rows written by Python's own statements, into a
// database of their own, read back the same, column for column.
func TestLeasedInsertWritesP1sRowsByteForByte(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	goClient, err := emulator.Database(ctx, "gwauth-go", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer goClient.Close()
	pyClient, err := emulator.Database(ctx, "gwauth-python", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer pyClient.Close()
	goStore, err := New(goClient, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	pyStore, err := New(pyClient, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	nonces, streams, requestIDs, marked, secondMarked := 0, 0, 0, 0, 0
	leases := map[string]string{}
	for _, g := range goldenAnswered(t) {
		if g.Expect.ReservationRow.CreatedAt != "commit_timestamp" {
			t.Fatalf("%s: the golden reservation's created_at is %q, not the commit's timestamp", g.Name, g.Expect.ReservationRow.CreatedAt)
		}
		a, r := g.rows()
		leaseID, ok := leases[a.WorkspaceID]
		if !ok {
			leaseID = NewLeaseID()
			seedLeaseOn(t, goClient, a.WorkspaceID, leaseID, nil, nil)
			leases[a.WorkspaceID] = leaseID
		}
		a.LeaseID = leaseID
		if a.InvocationNonce != nil {
			nonces++
		}
		if a.GatewayRequestID != nil {
			requestIDs++
		}
		if a.LeaseMark != "" {
			marked++
			if a.LeaseMark == "settle,hb" {
				secondMarked++
			}
		}
		if a.PricingSnapshot != nil && a.HeartbeatSeq != nil && *a.HeartbeatSeq == 0 {
			streams++
		}
		before := time.Now()
		if out, _ := goStore.InsertLeasedAuthorization(ctx, a, r); out != Inserted {
			t.Fatalf("%s: %v", g.Name, out)
		}
		got, found, err := goStore.ReadAuthorizationForCompare(ctx, a.AuthorizationID)
		if err != nil || !found {
			t.Fatalf("%s: read back: %v %v", g.Name, found, err)
		}
		want := g.want()
		want.Authorization.LeaseID = someString(leaseID)
		compareStored(t, g.Name+" (the edge's insert)", got, want)
		committedAt(t, g.Name+" (the edge's insert)", got.Reservation.CreatedAt, a.CreatedAt, before)
		typedColumnsWritten(t, g.Name, got.Authorization, a)
		before = time.Now()
		if err := pythonInsert(ctx, pyClient, a, r); err != nil {
			t.Fatalf("%s: Python's statements: %v", g.Name, err)
		}
		py, found, err := pyStore.ReadAuthorizationForCompare(ctx, a.AuthorizationID)
		if err != nil || !found {
			t.Fatalf("%s: read back Python's: %v %v", g.Name, found, err)
		}
		compareStored(t, g.Name+" (Python's statements)", py, got)
		committedAt(t, g.Name+" (Python's statements)", py.Reservation.CreatedAt, a.CreatedAt, before)
	}
	if nonces == 0 {
		t.Error("no golden case sends an invocation nonce: the typed column's non-NULL value went untested")
	}
	if marked == 0 {
		t.Error("no golden case is marked: lease_mark went untested")
	}
	if secondMarked == 0 {
		t.Error("no golden case is second-marked: settle,hb lease_mark went untested")
	}
	if streams == 0 {
		t.Error("no golden case is a stream's: pricing_snapshot and heartbeat_seq went untested")
	}
	if requestIDs == 0 {
		t.Error("no golden case sends a request-log id: the typed column's non-NULL value went untested")
	}
	if _, found, err := goStore.ReadAuthorizationForCompare(ctx, "gwa-none"); found || err != nil {
		t.Errorf("an id with no row: %v %v", found, err)
	}
}

// --- AlreadyExists ---------------------------------------------------------

// TestScopeTakenByPythonsRow: Python's own statements land an authorization
// of a scope; the edge's insert of another authorization of the scope is
// ScopeTaken, lands nothing, and leaves Python's rows as they were. Of the
// same rows with a scope of their own, the insert is Inserted.
func TestScopeTakenByPythonsRow(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	pa, pr := leasedRows("")
	if err := pythonInsert(ctx, shared, pa, pr); err != nil {
		t.Fatal(err)
	}
	before, _, err := s.ReadAuthorizationForCompare(ctx, pa.AuthorizationID)
	if err != nil {
		t.Fatal(err)
	}
	ga, gr := leasedRows(pr.IdempotencyScope)
	if out, _ := s.InsertLeasedAuthorization(ctx, ga, gr); out != ScopeTaken {
		t.Fatalf("another authorization of Python's scope: %v, want scope_taken", out)
	}
	moneySafe(t, "scope taken", ScopeTaken, landed(t, ga))
	if landed(t, ga) {
		t.Error("the scope's second authorization landed")
	}
	after, _, err := s.ReadAuthorizationForCompare(ctx, pa.AuthorizationID)
	if err != nil {
		t.Fatal(err)
	}
	compareStored(t, "Python's rows", after, before)
	// The positive control: the same rows, a scope of their own.
	gr.IdempotencyScope = storetest.UniqueID("scope")
	if out, _ := s.InsertLeasedAuthorization(ctx, ga, gr); out != Inserted || !landed(t, ga) {
		t.Fatalf("the rows with a scope of their own: %v", out)
	}
}

// TestOurOwnRowIsLanded: inserting rows that are already there is
// AlreadyExists, and our authorization id has its row: Landed, not
// ScopeTaken, which would refund a hold the row uses.
func TestOurOwnRowIsLanded(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	a, r := leasedRows("")
	if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Inserted {
		t.Fatal(out)
	}
	if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Landed {
		t.Fatalf("the same rows again: %v, want landed", out)
	}
}

// TestLeasedInsertLeavesTerminalAtNull checks that an open leased insert
// leaves terminal_at NULL on both rows so Spanner's retention policy cannot
// delete an unsettled request.
func TestLeasedInsertLeavesTerminalAtNull(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	a, r := leasedRows("")
	if out, code := s.InsertLeasedAuthorization(ctx, a, r); out != Inserted {
		t.Fatalf("insert open leased authorization: %v (%v), want inserted", out, code)
	}
	got, found, err := s.ReadAuthorizationForCompare(ctx, a.AuthorizationID)
	if err != nil || !found || got.Reservation == nil {
		t.Fatalf("read back inserted rows: found=%v res=%v err=%v", found, got.Reservation, err)
	}
	if got.Authorization.TerminalAt.Valid {
		t.Fatalf("open authorization row has non-null terminal_at: %v", got.Authorization.TerminalAt.Time)
	}
	if got.Reservation.TerminalAt.Valid {
		t.Fatalf("open reservation row has non-null terminal_at: %v", got.Reservation.TerminalAt.Time)
	}
}

// TestAClockAheadOfTheCommitInserts: an edge whose clock runs an hour
// ahead of the emulator's inserts, on either path's statements, and the
// reservation's created_at is the commit's timestamp, while the
// authorization keeps the edge's reading. The control: the same reading
// written into the reservation's created_at is refused (FailedPrecondition,
// "Cannot write timestamps in the future"), which the insert reads as
// Unknown, a 503 that keeps its hold, on every authorize.
func TestAClockAheadOfTheCommitInserts(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	ahead := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
	rows := func() (gwauth.AuthorizationRow, gwauth.ReservationRow) {
		a, r := leasedRows("")
		a.CreatedAt, r.ExpiresAt = ahead, ahead.Add(7200*time.Second)
		return a, r
	}
	check := func(name string, a gwauth.AuthorizationRow, before time.Time) {
		t.Helper()
		got, found, err := s.ReadAuthorizationForCompare(ctx, a.AuthorizationID)
		if err != nil || !found || got.Reservation == nil {
			t.Fatalf("%s: read back: %v %v %v", name, found, err, got.Reservation)
		}
		committedAt(t, name, got.Reservation.CreatedAt, ahead, before)
		if !got.Authorization.CreatedAt.Equal(ahead) {
			t.Errorf("%s: the authorization's created_at %v, want the reading %v", name, got.Authorization.CreatedAt, ahead)
		}
	}

	before := time.Now()
	a, r := rows()
	if out, code := s.InsertLeasedAuthorization(ctx, a, r); out != Inserted {
		t.Fatalf("the edge's insert with its clock an hour ahead: %v (%v), want inserted", out, code)
	}
	check("the edge's insert", a, before)

	pa, pr := rows()
	if err := pythonInsert(ctx, shared, pa, pr); err != nil {
		t.Fatalf("Python's statements with the clock an hour ahead: %v", err)
	}
	check("Python's statements", pa, before)

	// The control: the reading itself, in the commit-timestamp column.
	ca, cr := rows()
	_, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Insert("tr_reservation",
		[]string{"reservation_id", "authorization_id", "created_at"}, []any{cr.ReservationID, ca.AuthorizationID, ahead})})
	if spanner.ErrCode(err) != codes.FailedPrecondition || !strings.Contains(err.Error(), "in the future") {
		t.Fatalf("the reading written into created_at: %v, want FailedPrecondition, a timestamp in the future", err)
	}
}

// TestRowsThatAreNotOneAuthorizationsSendNothing: mismatched rows are
// Failed before any transaction.
func TestRowsThatAreNotOneAuthorizationsSendNothing(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	for name, change := range map[string]func(*gwauth.AuthorizationRow, *gwauth.ReservationRow){
		"authorization id": func(a *gwauth.AuthorizationRow, r *gwauth.ReservationRow) { r.AuthorizationID = "gwa-other" },
		"reservation id":   func(a *gwauth.AuthorizationRow, r *gwauth.ReservationRow) { a.ReservationID = "res-other" },
		"workspace":        func(a *gwauth.AuthorizationRow, r *gwauth.ReservationRow) { r.WorkspaceID = "ws-other" },
		"key":              func(a *gwauth.AuthorizationRow, r *gwauth.ReservationRow) { r.KeyHash = "kh-other" },
		"scope":            func(a *gwauth.AuthorizationRow, r *gwauth.ReservationRow) { r.IdempotencyScope = "" },
		"lease id":         func(a *gwauth.AuthorizationRow, r *gwauth.ReservationRow) { a.LeaseID = "" },
	} {
		a, r := leasedRows("")
		change(&a, &r)
		if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Failed || landed(t, a) {
			t.Errorf("%s: %v", name, out)
		}
	}
}

// --- fault injection ---------------------------------------------------------

const (
	commitMethod           = "/google.spanner.v1.Spanner/Commit"
	createSessionMethod    = "/google.spanner.v1.Spanner/CreateSession"
	beginTransactionMethod = "/google.spanner.v1.Spanner/BeginTransaction"
	streamingReadMethod    = "/google.spanner.v1.Spanner/StreamingRead"
	executeStreamingMethod = "/google.spanner.v1.Spanner/ExecuteStreamingSql"
)

// fault decides, for each call a client makes, what happens: it may
// forward the call (invoke), answer instead of it, or both. A streaming
// call's invoke opens the stream.
type fault func(ctx context.Context, method string, call int, invoke func() error) error

// faultStore is a store of the shared database through a client of its own
// whose calls go through f; call counts each method's calls, from 1. The
// client closes when the test ends.
func faultStore(t *testing.T, f fault) (*Store, *spanner.Client) {
	t.Helper()
	s, c := openFaultStore(t, f)
	t.Cleanup(func() {
		neverSent.end() // a closed client can send no Rollback
		c.Close()
	})
	return s, c
}

// openFaultStore is faultStore's store, its client left open: closing a
// client while a transaction still waits for its session panics in the
// client library (a send on the closed session-request channel), and an
// insert that ended at its deadline leaves its transaction waiting, up to
// the client's own 30 s.
func openFaultStore(t *testing.T, f fault) (*Store, *spanner.Client) {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	var mu sync.Mutex
	calls := map[string]int{}
	interceptor := func(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn,
		invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
		mu.Lock()
		calls[method]++
		n := calls[method]
		mu.Unlock()
		var sent atomic.Bool
		err := f(ctx, method, n, func() error {
			sent.Store(true)
			return invoker(ctx, method, req, reply, cc, opts...)
		})
		if commit, ok := req.(*spannerpb.CommitRequest); ok && err != nil && !sent.Load() {
			neverSent.add(cc, commit)
			if status.Code(err) == codes.Aborted {
				// Spanner has ended the transaction it answers so, and the
				// client begins another.
				neverSent.end()
			}
		}
		return err
	}
	streamInterceptor := func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		mu.Lock()
		calls[method]++
		n := calls[method]
		mu.Unlock()
		var stream grpc.ClientStream
		err := f(ctx, method, n, func() error {
			var err error
			stream, err = streamer(ctx, desc, cc, method, opts...)
			return err
		})
		return stream, err
	}
	c, err := emulator.Client(context.Background(), "spike",
		option.WithGRPCDialOption(grpc.WithUnaryInterceptor(interceptor)),
		option.WithGRPCDialOption(grpc.WithStreamInterceptor(streamInterceptor)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(neverSent.end)
	s, err := New(c, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	return s, c
}

// neverSent are the commits a fault refused without sending them. Such a
// commit leaves its transaction open, since the client does not roll back
// after a commit's error, and the emulator runs one read-write transaction a
// database at a time: the next one is aborted, again and again, until the
// emulator gives the open one up, which can take minutes.
var neverSent unsentCommits

type unsentCommits struct {
	mu   sync.Mutex
	open map[string]unsentCommit // by transaction
}

type unsentCommit struct {
	cc  *grpc.ClientConn
	req *spannerpb.RollbackRequest
}

func (u *unsentCommits) add(cc *grpc.ClientConn, commit *spannerpb.CommitRequest) {
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.open == nil {
		u.open = map[string]unsentCommit{}
	}
	id := commit.GetTransactionId()
	u.open[string(id)] = unsentCommit{cc, &spannerpb.RollbackRequest{Session: commit.GetSession(), TransactionId: id}}
}

// end rolls back each one's transaction, so it must run before their client
// closes. An error is no matter: the client can have sent the commit again
// since.
func (u *unsentCommits) end() {
	u.mu.Lock()
	open := u.open
	u.open = nil
	u.mu.Unlock()
	for _, c := range open {
		ctx, cancel := context.WithTimeout(context.Background(), guard)
		_, _ = spannerpb.NewSpannerClient(c.cc).Rollback(ctx, c.req)
		cancel()
	}
}

// rollBackStore is a store of db's database through a client of its own, and
// a function that rolls back the last transaction its reads began: for a test
// that aborts a transaction from inside its callback. The client does not roll
// back after an Aborted, so the transaction would stay open, as neverSent says
// of a commit's.
func rollBackStore(t *testing.T, db *spanner.Client) (*Store, func() error) {
	t.Helper()
	var mu sync.Mutex
	var conn *grpc.ClientConn
	var last *spannerpb.RollbackRequest
	client, err := emulator.Client(context.Background(), path.Base(db.DatabaseName()),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(func(ctx context.Context, desc *grpc.StreamDesc,
			cc *grpc.ClientConn, method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
			st, err := streamer(ctx, desc, cc, method, opts...)
			if err != nil {
				return st, err
			}
			var session string
			return &rpcStream{
				ClientStream: st,
				note: func(m any) {
					if req, ok := m.(*spannerpb.ReadRequest); ok {
						session = req.GetSession()
					}
				},
				noteRecv: func(m any) {
					rs, ok := m.(*spannerpb.PartialResultSet)
					if id := rs.GetMetadata().GetTransaction().GetId(); ok && len(id) > 0 {
						mu.Lock()
						conn, last = cc, &spannerpb.RollbackRequest{Session: session, TransactionId: id}
						mu.Unlock()
					}
				},
			}, nil
		})))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	return s, func() error {
		mu.Lock()
		defer mu.Unlock()
		if last == nil {
			return errors.New("no transaction to roll back")
		}
		_, err := spannerpb.NewSpannerClient(conn).Rollback(context.Background(), last)
		return err
	}
}

// dropFirstCommitAnswer applies the first commit and answers it with code
// instead of its response: the answer lost on the way back.
func dropFirstCommitAnswer(code codes.Code, message string) fault {
	return func(ctx context.Context, method string, call int, invoke func() error) error {
		if method != commitMethod || call != 1 {
			return invoke()
		}
		if err := invoke(); err != nil {
			return err
		}
		return status.Error(code, message)
	}
}

// TestADroppedCommitAnswerIsNeverRefunded: the first commit applies and
// its answer is lost, replaced by each error a lost answer can arrive as.
// Whatever the client then does, retrying the commit, re-running the
// transaction into AlreadyExists, or giving up, the outcome is never one
// that refunds. A lost answer the client re-runs the transaction after
// (Aborted, and Internal of a reset stream) reports the second attempt's
// AlreadyExists, which the own-id check makes Landed; one the client gives
// up on is read back, and found, so Landed too.
func TestADroppedCommitAnswerIsNeverRefunded(t *testing.T) {
	for _, tc := range []struct {
		code    codes.Code
		message string
		want    InsertOutcome
	}{
		// The client re-runs the transaction: AlreadyExists of our own rows.
		{codes.Aborted, "lost", Landed},
		{codes.Internal, "stream terminated by RST_STREAM with error code: INTERNAL_ERROR", Landed},
		// The client retries the commit itself, of the same transaction,
		// which Spanner answers as it did the first.
		{codes.Unavailable, "lost", Inserted},
		{codes.ResourceExhausted, "lost", Inserted},
		// The client gives up: the outcome is not known, and the store's
		// read-back finds the row, ours.
		{codes.DeadlineExceeded, "lost", Landed},
		{codes.Canceled, "lost", Landed},
		{codes.Internal, "lost", Landed},
		{codes.Unknown, "lost", Landed},
		{codes.DataLoss, "lost", Landed},
	} {
		name := fmt.Sprintf("%v %q", tc.code, tc.message)
		s, _ := faultStore(t, dropFirstCommitAnswer(tc.code, tc.message))
		a, r := leasedRows("")
		out, _ := s.InsertLeasedAuthorization(context.Background(), a, r)
		applied := landed(t, a)
		if !applied {
			t.Errorf("%s: the first commit did not apply", name)
		}
		moneySafe(t, name, out, applied)
		if out != tc.want {
			t.Errorf("%s: %v, want %v", name, out, tc.want)
		}
	}
}

// TestTheRetriedCommitReportsAlreadyExists is the positive control of the
// test above: through the client alone, without the store, a commit whose
// first answer is lost to a reset stream reports AlreadyExists though its
// rows are its own. Classified by its code alone it would be ScopeTaken, and
// refunded.
func TestTheRetriedCommitReportsAlreadyExists(t *testing.T) {
	_, c := faultStore(t, dropFirstCommitAnswer(codes.Internal, "stream terminated by RST_STREAM"))
	a, r := leasedRows("")
	_, err := c.ReadWriteTransactionWithOptions(context.Background(),
		func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			return txn.BufferWrite(leasedMutations(a, r))
		}, spanner.TransactionOptions{TransactionTag: LeasedEdgeTag})
	if spanner.ErrCode(err) != codes.AlreadyExists || !landed(t, a) {
		t.Fatalf("the client's own answer: %v, landed %v", err, landed(t, a))
	}
	if out, alreadyExists := ClassifyInsert(err, 2); !alreadyExists {
		t.Fatalf("the error is not read back: %v", out)
	}
}

func TestLeasedInsertReportCodeDistinguishesOwnDeadline(t *testing.T) {
	for _, tc := range []struct {
		err, cause error
		want       codes.Code
	}{
		{context.Canceled, context.DeadlineExceeded, codes.DeadlineExceeded},
		{status.Error(codes.Canceled, "client stopped"), context.DeadlineExceeded, codes.DeadlineExceeded},
		{status.Error(codes.Canceled, "upstream stopped"), nil, codes.Canceled},
		{context.Canceled, context.Canceled, codes.Canceled},
		{nil, context.DeadlineExceeded, codes.OK},
		{status.Error(codes.AlreadyExists, "committed"), context.DeadlineExceeded, codes.AlreadyExists},
		{status.Error(codes.Aborted, "refused"), context.DeadlineExceeded, codes.Aborted},
	} {
		if got := leasedInsertReportCode(tc.err, tc.cause); got != tc.want {
			t.Errorf("error %v, cause %v: got %v, want %v", tc.err, tc.cause, got, tc.want)
		}
	}
}

// TestEachRefusedCommitsOutcome: the commit is answered with each code and
// never applied. The codes §8.4 says prove nothing applied are Failed; the
// rest are Unknown, NotFound, FailedPrecondition and the credential codes
// among them (a commit had been sent); AlreadyExists with no row of ours is
// ScopeTaken. The
// client retries Unavailable and Aborted itself until the deadline, which
// comes here while it re-sends one and then ends them as Unknown: within a deadline, an Aborted never reaches the
// store, so its Failed row of the table is the classifier's alone
// (TestClassifyInsertIsTheContractTable). Each outcome comes with the code
// the commit was refused with, by which the edge counts its Unknowns (G12);
// the codes the client retries to the deadline (Unavailable, Aborted,
// ResourceExhausted) with the deadline's.
func TestEachRefusedCommitsOutcome(t *testing.T) {
	cases := map[codes.Code]InsertOutcome{
		codes.InvalidArgument:    Failed,
		codes.FailedPrecondition: Unknown,
		codes.NotFound:           Unknown,
		codes.PermissionDenied:   Unknown,
		codes.Unauthenticated:    Unknown,
		codes.OutOfRange:         Failed,
		codes.Unimplemented:      Failed,
		codes.AlreadyExists:      ScopeTaken,
		codes.DeadlineExceeded:   Unknown,
		codes.Canceled:           Unknown,
		codes.Internal:           Unknown,
		codes.Unknown:            Unknown,
		codes.ResourceExhausted:  Unknown,
		codes.DataLoss:           Unknown,
		codes.Unavailable:        Unknown, // retried by the client to the deadline
		codes.Aborted:            Unknown, // retried by the client to the deadline
	}
	for code, want := range cases {
		deadline := newDeadline(t)
		deadlinesAre(t, map[time.Duration]*manualDeadline{InsertDeadline: deadline})
		s, _ := faultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
			if method != commitMethod {
				return invoke()
			}
			if call > 1 {
				return deadline.expireInsert(ctx)
			}
			return status.Error(code, "refused")
		})
		a, r := leasedRows("")
		out, got := s.InsertLeasedAuthorization(context.Background(), a, r)
		applied := landed(t, a)
		if applied {
			t.Errorf("%v: a refused commit applied", code)
		}
		moneySafe(t, code.String(), out, applied)
		if out != want {
			t.Errorf("%v: %v, want %v", code, out, want)
		}
		wantCode := code
		if code == codes.Unavailable || code == codes.Aborted || code == codes.ResourceExhausted {
			wantCode = codes.DeadlineExceeded
		}
		if got != wantCode {
			t.Errorf("%v: the code is %v, want %v", code, got, wantCode)
		}
	}
}

// TestNoSessionIsFailedAndRetriedOnce: before the callback runs nothing can
// have been sent, so any error is Failed, after one retry within the
// deadline, by the clock; and a client that waits for a session past the deadline does
// not hold the insert past it.
func TestNoSessionIsFailedAndRetriedOnce(t *testing.T) {
	for _, tc := range []struct {
		name    string
		code    codes.Code
		refused int
		// expired: the deadline comes while the insert waits for a session.
		expired bool
		// past: the deadline has come by the clock, and its context is yet
		// to learn of it.
		past bool
		want InsertOutcome
	}{
		// Refused when the client opens (it makes its session then, and
		// again at its first transaction) and at the first attempt: the
		// retry takes a session and inserts.
		{"refused once", codes.PermissionDenied, 2, false, false, Inserted},
		// The same with the deadline past at the first attempt's refusal:
		// no retry, which would insert.
		{"refused once, past the deadline", codes.PermissionDenied, 2, false, true, Failed},
		// Refused always: Failed at once, after the retry.
		{"refused always", codes.PermissionDenied, 1 << 30, false, false, Failed},
		// Unavailable always: the client retries the session for 30 s
		// without the deadline; the insert ends at its deadline, Failed.
		{"unavailable always", codes.Unavailable, 1 << 30, true, false, Failed},
	} {
		deadline := newDeadline(t)
		if tc.past {
			deadline.at = time.Now()
		}
		deadlinesAre(t, map[time.Duration]*manualDeadline{InsertDeadline: deadline})
		var answered atomic.Bool
		s, c := openFaultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
			if method == createSessionMethod && call <= tc.refused && !answered.Load() {
				return status.Error(tc.code, "no session")
			}
			return invoke()
		})
		a, r := leasedRows("")
		insert := func() InsertOutcome {
			out, _ := s.InsertLeasedAuthorization(context.Background(), a, r)
			return out
		}
		var out InsertOutcome
		if tc.expired {
			out = deadline.endOnTake(c, insert)
		} else {
			out = insert()
		}
		answered.Store(true)
		s.WaitLeasedInserts()
		c.Close()
		applied := landed(t, a)
		moneySafe(t, tc.name, out, applied)
		if out != tc.want {
			t.Errorf("%s: %v, want %v", tc.name, out, tc.want)
		}
	}
}

// --- the detached context ----------------------------------------------------

// TestTheInsertOutlivesTheRequest: a request context cancelled before the
// insert, past its deadline, or cancelled while the commit is in flight
// (the enclave hanging up) inserts all the same, and an AlreadyExists on
// such a context is read back all the same. The positive control: the same
// client, on the cancelled context directly, is Canceled.
func TestTheInsertOutlivesTheRequest(t *testing.T) {
	cancelled, cancel := context.WithCancel(context.Background())
	cancel()
	expired, cancelExpired := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancelExpired()
	var hangUp atomic.Pointer[context.CancelFunc]
	s, c := faultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
		if method == commitMethod {
			if f := hangUp.Swap(nil); f != nil {
				(*f)()
			}
		}
		return invoke()
	})
	for name, ctx := range map[string]context.Context{"cancelled": cancelled, "expired": expired} {
		a, r := leasedRows("")
		if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Inserted || !landed(t, a) {
			t.Errorf("%s: %v", name, out)
		}
		if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Landed {
			t.Errorf("%s: the read-back of our own rows: %v", name, out)
		}
	}
	request, hang := context.WithCancel(context.Background())
	hangUp.Store(&hang)
	a, r := leasedRows("")
	if out, _ := s.InsertLeasedAuthorization(request, a, r); out != Inserted || !landed(t, a) {
		t.Errorf("hung up mid-commit: %v", out)
	}
	if request.Err() == nil {
		t.Error("the request's context was never cancelled: the test hung nothing up")
	}
	// The positive control.
	a, r = leasedRows("")
	_, err := c.ReadWriteTransactionWithOptions(cancelled, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		return txn.BufferWrite(leasedMutations(a, r))
	}, spanner.TransactionOptions{})
	if spanner.ErrCode(err) != codes.Canceled || landed(t, a) {
		t.Errorf("the client on the cancelled context: %v", err)
	}
}

// TestTheDeadlinesAreTheInsertsOwn: a commit that never answers ends at
// the insert's deadline, and so does one whose call ignores the deadline (no
// grace past it, decision 12); its read-back, which never answers either,
// ends at the read-back's: Unknown after the two deadlines. The read-back
// after an AlreadyExists that arrives just before the insert's deadline has
// a deadline of its own, so it still finds our row once the insert's is
// spent; and a commit that lands with its answer lost past the deadline is
// read back, so the insert is Landed.
func TestTheDeadlinesAreTheInsertsOwn(t *testing.T) {
	ctx := context.Background()
	// insert runs one insert under two deadlines of its own, with its calls
	// going through f, and waits for its transaction to end. A read after a
	// commit is a read-back, which is under its own deadline and no other.
	type calls struct {
		commits, leaseStalls, readBackStalls atomic.Int32
		code                                 codes.Code // the insert's
	}
	insert := func(t *testing.T, a gwauth.AuthorizationRow, r gwauth.ReservationRow,
		f func(c *calls, insert, readBack *manualDeadline) fault) (InsertOutcome, *calls) {
		t.Helper()
		c, insert, readBack := &calls{}, newDeadline(t), newDeadline(t)
		deadlinesAre(t, map[time.Duration]*manualDeadline{InsertDeadline: insert, ReadBackDeadline: readBack})
		act := f(c, insert, readBack)
		s, _ := faultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
			switch method {
			case commitMethod:
				c.commits.Add(1)
			case streamingReadMethod:
				if bounds := boundsOf(ctx); c.commits.Load() > 0 && !slices.Equal(bounds, []time.Duration{ReadBackDeadline}) {
					t.Errorf("the read-back is bounded by %v, not by its own deadline alone", bounds)
				}
			}
			return act(ctx, method, call, invoke)
		})
		t.Cleanup(s.WaitLeasedInserts) // Before faultStore's, which closes the client.
		out, code := s.InsertLeasedAuthorization(ctx, a, r)
		c.code = code
		return out, c
	}

	t.Run("a commit that lands, its answer lost past the deadline", func(t *testing.T) {
		a, r := leasedRows("")
		out, c := insert(t, a, r, func(_ *calls, insert, _ *manualDeadline) fault {
			return func(ctx context.Context, method string, _ int, invoke func() error) error {
				if err := invoke(); err != nil || method != commitMethod {
					return err
				}
				return insert.expireInsert(ctx)
			}
		})
		if out != Landed || c.code != codes.DeadlineExceeded || c.commits.Load() != 1 || !landed(t, a) {
			t.Errorf("%v %v, commits=%d, landed %v; want landed, DeadlineExceeded and one",
				out, c.code, c.commits.Load(), landed(t, a))
		}
	})

	t.Run("a commit and a read-back that never answer", func(t *testing.T) {
		a, r := leasedRows("")
		out, c := insert(t, a, r, func(c *calls, insert, readBack *manualDeadline) fault {
			return func(ctx context.Context, method string, _ int, invoke func() error) error {
				switch {
				case method == commitMethod:
					return insert.expireInsert(ctx)
				case method == streamingReadMethod && c.commits.Load() > 0:
					c.readBackStalls.Add(1)
					return readBack.expire(ctx)
				}
				return invoke()
			}
		})
		if out != Unknown || c.commits.Load() != 1 || c.readBackStalls.Load() != 1 {
			t.Errorf("%v, commits=%d read-backs=%d", out, c.commits.Load(), c.readBackStalls.Load())
		}
		if landed(t, a) {
			t.Error("the held commit applied")
		}
	})

	t.Run("a tr_lease read that never answers", func(t *testing.T) {
		a, r := leasedRows("")
		out, c := insert(t, a, r, func(c *calls, insert, _ *manualDeadline) fault {
			return func(ctx context.Context, method string, _ int, invoke func() error) error {
				if method == streamingReadMethod && c.leaseStalls.Add(1) == 1 {
					return insert.expireInsert(ctx)
				}
				return invoke()
			}
		})
		if out != Unknown || c.leaseStalls.Load() < 1 || c.commits.Load() != 0 {
			t.Errorf("%v, lease reads=%d commits=%d", out, c.leaseStalls.Load(), c.commits.Load())
		}
		if landed(t, a) {
			t.Error("an insert whose tr_lease read stalled applied")
		}
	})

	t.Run("a commit that ignores the deadline", func(t *testing.T) {
		a, r := leasedRows("")
		answered := make(chan struct{})
		out, _ := insert(t, a, r, func(_ *calls, insert, _ *manualDeadline) fault {
			return func(_ context.Context, method string, _ int, invoke func() error) error {
				if method == commitMethod {
					insert.end()
					<-answered // Only once the insert has answered.
					return status.Error(codes.Unavailable, "late")
				}
				return invoke()
			}
		})
		close(answered)
		if out != Unknown {
			t.Errorf("%v, want unknown", out)
		}
	})

	t.Run("AlreadyExists just before the deadline", func(t *testing.T) {
		a, r := leasedRows("")
		if out, _ := spikeStore(t).InsertLeasedAuthorization(ctx, a, r); out != Inserted {
			t.Fatal(out)
		}
		out, c := insert(t, a, r, func(c *calls, insert, _ *manualDeadline) fault {
			return func(_ context.Context, method string, _ int, invoke func() error) error {
				switch {
				case method == commitMethod:
					return status.Error(codes.AlreadyExists, "row already exists")
				case method == streamingReadMethod && c.commits.Load() > 0:
					insert.end()
				}
				return invoke()
			}
		})
		if out != Landed || c.commits.Load() != 1 {
			t.Errorf("%v, commits=%d, want landed and one", out, c.commits.Load())
		}
	})
}

// localStream is a read of localStore's: of a lease's two columns, or of an
// authorization's row.
type localStream struct {
	ctx    context.Context
	answer func(ctx context.Context, call string) error
	call   string
	read   bool
}

func (s *localStream) Header() (metadata.MD, error) { return nil, nil }
func (s *localStream) Trailer() metadata.MD         { return nil }
func (s *localStream) CloseSend() error             { return nil }
func (s *localStream) Context() context.Context     { return s.ctx }
func (s *localStream) SendMsg(m any) error {
	s.call = "read-back"
	if m.(*spannerpb.ReadRequest).GetTable() == "tr_lease" {
		s.call = "lease"
	}
	return nil
}
func (s *localStream) RecvMsg(m any) error {
	if s.read {
		return io.EOF
	}
	s.read = true
	if err := s.answer(s.ctx, s.call); err != nil {
		return err
	}
	if s.call != "lease" {
		return io.EOF
	}
	timestamp := &spannerpb.Type{Code: spannerpb.TypeCode_TIMESTAMP}
	proto.Merge(m.(proto.Message), &spannerpb.PartialResultSet{
		Metadata: &spannerpb.ResultSetMetadata{
			RowType: &spannerpb.StructType{Fields: []*spannerpb.StructType_Field{
				{Name: "retire_at", Type: timestamp}, {Name: "admit_floor", Type: timestamp}}},
			Transaction: &spannerpb.Transaction{Id: []byte("t")},
		},
		Values: []*structpb.Value{structpb.NewNullValue(), structpb.NewNullValue()},
	})
	return nil
}

// localStore is a store whose calls are answered here: none leaves the
// process, so it runs in a synctest bubble. answer is asked before each of an
// insert's calls: "session", "lease" (the tr_lease read, which finds a lease
// with neither column set), "commit" and "read-back", which finds no row.
func localStore(t *testing.T, answer func(ctx context.Context, call string) error) *Store {
	t.Helper()
	unary := func(ctx context.Context, method string, _, reply any, _ *grpc.ClientConn, _ grpc.UnaryInvoker, _ ...grpc.CallOption) error {
		switch method {
		case createSessionMethod:
			if err := answer(ctx, "session"); err != nil {
				return err
			}
			proto.Merge(reply.(proto.Message), &spannerpb.Session{Name: "projects/p/instances/i/databases/d/sessions/s", Multiplexed: true})
			return nil
		case commitMethod:
			return answer(ctx, "commit")
		}
		return status.Error(codes.Unimplemented, method)
	}
	stream := func(ctx context.Context, _ *grpc.StreamDesc, _ *grpc.ClientConn, method string, _ grpc.Streamer, _ ...grpc.CallOption) (grpc.ClientStream, error) {
		if method != streamingReadMethod {
			return nil, status.Error(codes.Unimplemented, method)
		}
		return &localStream{ctx: ctx, answer: answer}, nil
	}
	c, err := spanner.NewClientWithConfig(context.Background(), "projects/p/instances/i/databases/d",
		spanner.ClientConfig{DisableNativeMetrics: true},
		option.WithEndpoint("passthrough:///local.invalid:1"), option.WithoutAuthentication(),
		option.WithGRPCDialOption(grpc.WithTransportCredentials(insecure.NewCredentials())),
		option.WithGRPCDialOption(grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			<-ctx.Done() // The client dials as it is made.
			return nil, ctx.Err()
		})),
		option.WithGRPCDialOption(grpc.WithUnaryInterceptor(unary)),
		option.WithGRPCDialOption(grpc.WithStreamInterceptor(stream)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	s, err := New(c, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	return s
}

// TestAnInsertTakesItsTwoDeadlinesAndNoMore: an insert with a call that never
// answers, whether the call heeds its context or not, is answered when its
// time is spent, on a fake clock: Failed at InsertDeadline when it never got a
// session, and otherwise Unknown at InsertDeadline and ReadBackDeadline
// together, the read-back's time starting when the insert's is spent.
func TestAnInsertTakesItsTwoDeadlinesAndNoMore(t *testing.T) {
	// With an emulator named the client does not ask where it runs, which on
	// a cloud machine is a request over connections made outside the bubble.
	t.Setenv("SPANNER_EMULATOR_HOST", "local.invalid:1")
	before := withTimeout
	withTimeout = context.WithTimeout
	defer func() { withTimeout = before }()
	for _, tc := range []struct {
		stuck string
		heeds bool
		want  InsertOutcome
		took  time.Duration
		calls []string
	}{
		{"session", false, Failed, InsertDeadline, []string{"session"}},
		{"lease", true, Unknown, InsertDeadline + ReadBackDeadline, []string{"session", "lease", "read-back"}},
		{"lease", false, Unknown, InsertDeadline + ReadBackDeadline, []string{"session", "lease", "read-back"}},
		{"commit", true, Unknown, InsertDeadline + ReadBackDeadline, []string{"session", "lease", "commit", "read-back"}},
		{"commit", false, Unknown, InsertDeadline + ReadBackDeadline, []string{"session", "lease", "commit", "read-back"}},
	} {
		t.Run(fmt.Sprintf("%s, heeding its context %v", tc.stuck, tc.heeds), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				answered := make(chan struct{})
				var mu sync.Mutex
				var calls []string
				s := localStore(t, func(ctx context.Context, call string) error {
					mu.Lock()
					calls = append(calls, call)
					mu.Unlock()
					switch {
					case call == "read-back" || (call == tc.stuck && tc.heeds):
						<-ctx.Done()
						return status.FromContextError(ctx.Err()).Err()
					case call == tc.stuck:
						<-answered
					}
					return nil
				})
				t.Cleanup(s.WaitLeasedInserts) // Before localStore's, which closes the client.
				a, r := localRows()
				began := time.Now()
				out, _ := s.InsertLeasedAuthorization(context.Background(), a, r)
				took := time.Since(began)
				mu.Lock()
				defer mu.Unlock()
				if out != tc.want || took != tc.took || !slices.Equal(calls, tc.calls) {
					t.Errorf("%v after %v, calls %q, want %v after %v, calls %q", out, took, calls, tc.want, tc.took, tc.calls)
				}
				close(answered)
			})
		})
	}
}

// TestALostAnswerThenARefusalIsNeverFailed: the first commit applies and
// its answer is lost as an error after which the client re-runs the
// transaction (Aborted, or Internal of a reset stream); the re-run's
// BeginTransaction or Commit is then refused with each code that, after one
// run, would be Failed or proves nothing about the first commit. The rows
// landed, so the outcome must not refund: the error proves nothing, and the
// read-back finds the row, Landed. (The review of #2019 reproduced Failed
// here.)
func TestALostAnswerThenARefusalIsNeverFailed(t *testing.T) {
	for _, lost := range []struct {
		code    codes.Code
		message string
	}{{codes.Aborted, "lost"}, {codes.Internal, "stream terminated by RST_STREAM"}} {
		for _, second := range []string{streamingReadMethod, commitMethod} {
			for _, code := range []codes.Code{codes.Unauthenticated, codes.PermissionDenied,
				codes.FailedPrecondition, codes.NotFound, codes.InvalidArgument, codes.OutOfRange,
				codes.Unimplemented} {
				name := fmt.Sprintf("lost as %v, then %s %v", lost.code, second, code)
				var committed, refused atomic.Bool
				s, _ := faultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
					if method == commitMethod && !committed.Load() {
						committed.Store(true)
						if err := invoke(); err != nil {
							return err
						}
						return status.Error(lost.code, lost.message)
					}
					if method == second && committed.Load() && !refused.Swap(true) {
						return status.Error(code, "refused")
					}
					return invoke()
				})
				a, r := leasedRows("")
				out, _ := s.InsertLeasedAuthorization(context.Background(), a, r)
				if !committed.Load() {
					t.Errorf("%s: the first commit fault did not fire", name)
				}
				if !refused.Load() {
					t.Errorf("%s: the retry refusal fault did not fire", name)
				}
				applied := landed(t, a)
				if !applied {
					t.Errorf("%s: the first commit did not apply", name)
				}
				moneySafe(t, name, out, applied)
				if out != Landed {
					t.Errorf("%s: %v, want landed", name, out)
				}
			}
		}
	}
}

// TestAReSentCommitsRefusalIsReadBack: the first commit applies and its
// answer is lost as Unavailable, so the client re-sends the commit of the
// same transaction, and the re-send is refused: as a transaction Spanner
// has forgotten (NotFound, FailedPrecondition) or as credentials refused.
// No guarantee says the first did not apply, and it did: not Failed but
// read back, and found, Landed.
func TestAReSentCommitsRefusalIsReadBack(t *testing.T) {
	for _, code := range []codes.Code{codes.NotFound, codes.FailedPrecondition, codes.PermissionDenied,
		codes.Unauthenticated} {
		s, _ := faultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
			if method != commitMethod {
				return invoke()
			}
			if call == 1 {
				if err := invoke(); err != nil {
					return err
				}
				return status.Error(codes.Unavailable, "lost")
			}
			return status.Error(code, "transaction not found")
		})
		a, r := leasedRows("")
		out, _ := s.InsertLeasedAuthorization(context.Background(), a, r)
		applied := landed(t, a)
		moneySafe(t, code.String(), out, applied)
		if !applied || out != Landed {
			t.Errorf("%v: %v, applied %v; want landed, applied", code, out, applied)
		}
	}
}

// TestARowUnderOurIDNamingAnotherReservationIsNotOurs: a row already under
// our authorization id that names another reservation is not ours: the
// insert's AlreadyExists is ScopeTaken, not Landed, and nothing of ours
// lands, nor can it.
func TestARowUnderOurIDNamingAnotherReservationIsNotOurs(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	theirs, theirReservation := leasedRows("")
	a, r := leasedRows("")
	theirs.AuthorizationID, theirReservation.AuthorizationID = a.AuthorizationID, a.AuthorizationID
	if err := pythonInsert(ctx, shared, theirs, theirReservation); err != nil {
		t.Fatal(err)
	}
	if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != ScopeTaken {
		t.Fatalf("%v, want scope_taken", out)
	}
	if _, err := shared.Single().ReadRow(ctx, "tr_reservation", spanner.Key{r.ReservationID},
		[]string{"reservation_id"}); !errors.Is(err, spanner.ErrRowNotFound) {
		t.Errorf("our reservation: %v", err)
	}
	got, _, err := s.ReadAuthorizationForCompare(ctx, a.AuthorizationID)
	if err != nil || got.Authorization.ReservationID.StringVal != theirReservation.ReservationID {
		t.Errorf("the row under our id: %+v %v", got.Authorization, err)
	}
}

// TestADeadlineAfterTheCallbackBeganIsNeverFailed: the deadline comes
// just after the callback marked its transaction begun and before anything
// else it does. A commit may follow, so the outcome is never Failed (which
// refunds): it is Unknown, read back. (A run counted after the mark left a
// window in which the deadline read no run, and Failed.)
func TestADeadlineAfterTheCallbackBeganIsNeverFailed(t *testing.T) {
	s := spikeStore(t)
	deadline, answered := newDeadline(t), make(chan struct{})
	deadlinesAre(t, map[time.Duration]*manualDeadline{InsertDeadline: deadline})
	leasedBegun = func() {
		deadline.end()
		<-answered // The callback goes on only once the insert has answered.
	}
	defer func() { leasedBegun = func() {} }()
	a, r := leasedRows("")
	out, _ := s.InsertLeasedAuthorization(context.Background(), a, r)
	close(answered)
	s.WaitLeasedInserts()
	moneySafe(t, "begun at the deadline", out, landed(t, a))
	if out != Unknown {
		t.Errorf("%v, want unknown", out)
	}
}

// --- the client's session ------------------------------------------------

// lateSession is a fault that holds every session until the test lets one be
// made, and records every BeginTransaction and Commit, and when a session is
// made.
type lateSession struct {
	let  chan struct{} // closed: sessions are made
	deaf bool          // a creation is held past its own deadline too
	mu   sync.Mutex
	made bool
	sent []string
}

func newLateSession() *lateSession {
	return &lateSession{let: make(chan struct{})}
}

func (l *lateSession) fault(ctx context.Context, method string, call int, invoke func() error) error {
	switch method {
	case createSessionMethod:
		ended := ctx.Done()
		if l.deaf {
			ended = nil
		}
		select {
		case <-l.let:
		case <-ended:
			return status.FromContextError(ctx.Err()).Err()
		}
		err := invoke()
		l.mu.Lock()
		l.made = l.made || err == nil
		l.mu.Unlock()
		return err
	case beginTransactionMethod, commitMethod, streamingReadMethod:
		l.mu.Lock()
		l.sent = append(l.sent, method)
		l.mu.Unlock()
	}
	return invoke()
}

func (l *lateSession) seen() (made bool, sent []string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.made, append([]string(nil), l.sent...)
}

// clientGoroutine is the state of the goroutine that runs a method of the
// client's session manager ("chan send", "select"), or "" when none does.
func clientGoroutine(c *spanner.Client, method string) string {
	manager := reflect.ValueOf(c).Elem().FieldByName("sm").Pointer()
	running := fmt.Sprintf("(*sessionManager).%s(%#x", method, manager)
	buf := make([]byte, 1<<24)
	for _, g := range strings.Split(string(buf[:runtime.Stack(buf, true)]), "\n\n") {
		if strings.Contains(g, running) {
			state, _, _ := strings.Cut(g[strings.Index(g, "[")+1:], "]")
			state, _, _ = strings.Cut(state, ",")
			return state
		}
	}
	return ""
}

// sessionWorkerRuns is whether the client's session worker still runs.
func sessionWorkerRuns(c *spanner.Client) bool {
	return clientGoroutine(c, "createMultiplexedSession") != ""
}

// awaitTake returns once a take of the client's session waits: for the
// session worker to hear it ("chan send"), while that makes the client's
// first session or gives it up after 30 s, or for the session the worker then
// makes for it ("select"). It returns too once the caller of the take, which
// closes returned, is done and no take will wait.
func awaitTake(c *spanner.Client, returned <-chan struct{}) {
	for {
		select {
		case <-returned:
			return
		default:
		}
		if state := clientGoroutine(c, "takeMultiplexed"); state == "chan send" || state == "select" {
			return
		}
		runtime.Gosched()
	}
}

// endOnTake runs an insert, ends its deadline once its take of the client's
// session waits, and gives what it answered.
func (d *manualDeadline) endOnTake(c *spanner.Client, insert func() InsertOutcome) InsertOutcome {
	returned := make(chan struct{})
	var out InsertOutcome
	go func() {
		defer close(returned)
		out = insert()
	}()
	awaitTake(c, returned)
	d.end()
	<-returned
	return out
}

// waitInserts is WaitLeasedInserts, bounded so a test cannot hang on it.
func waitInserts(t *testing.T, s *Store) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		s.WaitLeasedInserts()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(70 * time.Second):
		t.Fatal("the leased inserts' transactions did not end")
	}
}

// TestARowNotOursColumnForColumnIsNeverAnswered: a row under our
// authorization id that names our reservation but not our content (no
// commit of ours writes one) is not Landed: the edge answers a 200 only for
// a row whose content it read back as its own. It is Unknown (the 503, the
// hold kept), not ScopeTaken either, which would refund.
func TestARowNotOursColumnForColumnIsNeverAnswered(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	for name, change := range map[string]func(*gwauth.AuthorizationRow){
		"payload":     func(a *gwauth.AuthorizationRow) { a.Payload = `{"id":"another"}` },
		"estimate":    func(a *gwauth.AuthorizationRow) { a.EstimatedMicrodollars++ },
		"fingerprint": func(a *gwauth.AuthorizationRow) { a.IdempotencyFingerprint = "another" },
		"boot":        func(a *gwauth.AuthorizationRow) { a.StageDBootKid = "another" },
		"model":       func(a *gwauth.AuthorizationRow) { a.ModelID = "another/model" },
		"provider":    func(a *gwauth.AuthorizationRow) { a.Provider = "another" },
		"usage type":  func(a *gwauth.AuthorizationRow) { a.UsageType = "BYOK" },
		"created at":  func(a *gwauth.AuthorizationRow) { a.CreatedAt = a.CreatedAt.Add(time.Microsecond) },
		"nonce": func(a *gwauth.AuthorizationRow) {
			nonce := "n"
			a.InvocationNonce = &nonce
		},
		"request id": func(a *gwauth.AuthorizationRow) {
			id := "rlog_" + strings.Repeat("ab", 16)
			a.GatewayRequestID = &id
		},
	} {
		a, r := leasedRows("")
		theirs := a
		change(&theirs)
		if err := pythonInsert(ctx, shared, theirs, r); err != nil {
			t.Fatal(err)
		}
		if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Unknown {
			t.Errorf("%s: %v, want unknown", name, out)
		}
	}
	// Our rows as written, then a column ours leaves NULL set (or one ours
	// sets made NULL where ours is empty): not ours either.
	for column, value := range map[string]string{
		"terminal_at": "CURRENT_TIMESTAMP()", "gateway_request_id": "'x'", "finalization_outcome": "'settled'",
		"finalized_cost_microdollars": "1", "started_at": "CURRENT_TIMESTAMP()", "heartbeat_seq": "1",
		"heartbeat_at": "CURRENT_TIMESTAMP()", "heartbeat_hash": "'h'", "selected_endpoint_id": "'e'",
		"delivered_usage": "'{}'", "pricing_snapshot": "'{}'", "stage_d_boot_kid": "NULL",
	} {
		a, r := leasedRows("")
		if column == "stage_d_boot_kid" {
			a.StageDBootKid = ""
		}
		if err := pythonInsert(ctx, shared, a, r); err != nil {
			t.Fatal(err)
		}
		if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{SQL: "UPDATE tr_gateway_authorization SET " + column + " = " +
				value + " WHERE authorization_id = @id", Params: map[string]any{"id": a.AuthorizationID}})
			return err
		}); err != nil {
			t.Fatal(err)
		}
		if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Unknown {
			t.Errorf("%s set: %v, want unknown", column, out)
		}
	}
	// A stream's row (docs/design/fast-admission-streams.md section 8.4):
	// its pricing snapshot and heartbeat_seq 0 are ours only as we wrote
	// them; a heartbeat's seq, another snapshot or none is not ours.
	other, one := `{"v":2}`, int64(1)
	for name, change := range map[string]func(*gwauth.AuthorizationRow){
		"another snapshot": func(a *gwauth.AuthorizationRow) { a.PricingSnapshot = &other },
		"no snapshot":      func(a *gwauth.AuthorizationRow) { a.PricingSnapshot = nil },
		"a heartbeat":      func(a *gwauth.AuthorizationRow) { a.HeartbeatSeq = &one },
		"no heartbeat_seq": func(a *gwauth.AuthorizationRow) { a.HeartbeatSeq = nil },
	} {
		a, r := streamRows()
		theirs := a
		change(&theirs)
		if err := pythonInsert(ctx, shared, theirs, r); err != nil {
			t.Fatal(err)
		}
		if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Unknown {
			t.Errorf("stream, %s: %v, want unknown", name, out)
		}
	}
	// And a row without either is not a stream's of ours.
	a, r := leasedRows("")
	stream := a
	snapshot, zero := `{"v":1}`, int64(0)
	stream.PricingSnapshot, stream.HeartbeatSeq = &snapshot, &zero
	if err := pythonInsert(ctx, shared, stream, r); err != nil {
		t.Fatal(err)
	}
	if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Unknown {
		t.Errorf("a stream's row for ours: %v, want unknown", out)
	}
	// The positive controls: our own rows are Landed, a stream's too.
	a, r = leasedRows("")
	if err := pythonInsert(ctx, shared, a, r); err != nil {
		t.Fatal(err)
	}
	if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Landed {
		t.Errorf("our own rows: %v, want landed", out)
	}
	a, r = streamRows()
	if err := pythonInsert(ctx, shared, a, r); err != nil {
		t.Fatal(err)
	}
	if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Landed {
		t.Errorf("our own stream rows: %v, want landed", out)
	}
	// The enclave's request-log id, which every authorize of its carries:
	// our rows with the id are ours only as we wrote them (stored without
	// one, or with another, is not ours), and as written they are Landed.
	id, otherID := "rlog_"+strings.Repeat("ab", 16), "rlog_"+strings.Repeat("cd", 16)
	for name, stored := range map[string]*string{"none": nil, "another": &otherID} {
		a, r = leasedRows("")
		a.GatewayRequestID = &id
		theirs := a
		theirs.GatewayRequestID = stored
		if err := pythonInsert(ctx, shared, theirs, r); err != nil {
			t.Fatal(err)
		}
		if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Unknown {
			t.Errorf("our request id, %s stored: %v, want unknown", name, out)
		}
	}
	a, r = leasedRows("")
	a.GatewayRequestID = &id
	if err := pythonInsert(ctx, shared, a, r); err != nil {
		t.Fatal(err)
	}
	if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Landed {
		t.Errorf("our own rows with a request id: %v, want landed", out)
	}
}

// streamRows are leasedRows for a stream Stage D lets in: its pricing
// snapshot and heartbeat_seq 0.
func streamRows() (gwauth.AuthorizationRow, gwauth.ReservationRow) {
	a, r := leasedRows("")
	snapshot, zero := `{"candidates":[],"kind":"endpoint","v":1}`, int64(0)
	a.PricingSnapshot, a.HeartbeatSeq = &snapshot, &zero
	return a, r
}

// TestASessionAfterTheDeadlineSendsNothing: the client cannot make a
// session until after the insert's deadline, so the insert is Failed at the
// deadline with its transaction still waiting. When the session comes the
// transaction takes it on a context that has not ended, so the client's
// session worker, which exits for good when it serves an ended one, still
// runs; its callback then refuses, so nothing is sent at all, on any
// context: no BeginTransaction, no Commit, no row. The positive control:
// the waiting transaction got its session and its callback ran and refused
// (refusedLate), so the test saw something late.
func TestASessionAfterTheDeadlineSendsNothing(t *testing.T) {
	late, deadline := newLateSession(), newDeadline(t)
	deadlinesAre(t, map[time.Duration]*manualDeadline{InsertDeadline: deadline})
	s, c := openFaultStore(t, late.fault)
	a, r := leasedRows("")
	if out := deadline.endOnTake(c, func() InsertOutcome {
		out, _ := s.InsertLeasedAuthorization(context.Background(), a, r)
		return out
	}); out != Failed {
		t.Fatalf("%v, want failed", out)
	}
	close(late.let)
	waitInserts(t, s)
	defer c.Close()
	made, sent := late.seen()
	if !made || s.leased.refusedLate.Load() != 1 {
		t.Fatalf("session made %v, late refusals %d: the waiting transaction never took its session",
			made, s.leased.refusedLate.Load())
	}
	if len(sent) != 0 {
		t.Errorf("sent after Failed: %v", sent)
	}
	if landed(t, a) {
		t.Error("the rows of a Failed insert landed")
	}
	if !sessionWorkerRuns(c) {
		t.Error("the session worker is gone: a session take was served on an ended context")
	}
	// The client is whole: the next insert takes the session and inserts.
	deadlinesAre(t, nil)
	a, r = leasedRows("")
	if out, _ := s.InsertLeasedAuthorization(context.Background(), a, r); out != Inserted || !landed(t, a) {
		t.Errorf("after the late session: %v", out)
	}
}

// TestAWarmedSessionNeverWaits: WarmSession waits for a client that cannot
// make a session yet, on a context that outlasts the two creations of 30 s
// its take can wait behind, so the session worker still runs; then every
// insert takes the session at once and inserts, and none is left waiting.
func TestAWarmedSessionNeverWaits(t *testing.T) {
	// The warm-up's query is the one query here; no bound but the warm-up's
	// own may cut it short.
	var warmups, cut atomic.Int32
	late := newLateSession()
	s, c := openFaultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
		if method == executeStreamingMethod {
			warmups.Add(1)
			if !underOnly(ctx, WarmSessionWait) {
				cut.Add(1)
			}
		}
		return late.fault(ctx, method, call, invoke)
	})
	var madeThen bool
	var err error
	warmed := make(chan struct{})
	go func() {
		defer close(warmed)
		err = s.WarmSession()
		madeThen, _ = late.seen()
	}()
	awaitTake(c, warmed)
	close(late.let)
	<-warmed
	defer func() {
		waitInserts(t, s)
		c.Close()
	}()
	if err != nil || !madeThen {
		t.Fatalf("warmed: %v, session made %v", err, madeThen)
	}
	if warmups.Load() != 1 || cut.Load() != 0 {
		t.Errorf("%d warm-up queries, %d not bounded by WarmSessionWait alone", warmups.Load(), cut.Load())
	}
	if WarmSessionWait <= 2*30*time.Second {
		t.Errorf("the warm-up is bounded by %v, within the two creations it can wait behind", WarmSessionWait)
	}
	if !sessionWorkerRuns(c) {
		t.Error("the session worker is gone")
	}
	var wg sync.WaitGroup
	outs := make([]InsertOutcome, 3)
	for i := range outs {
		wg.Add(1)
		go func() {
			defer wg.Done()
			a, r := leasedRows("")
			outs[i], _ = s.InsertLeasedAuthorization(context.Background(), a, r)
		}()
	}
	wg.Wait()
	waitInserts(t, s)
	for i, out := range outs {
		if out != Inserted {
			t.Errorf("insert %d after the warm-up: %v", i, out)
		}
	}
	if n := s.leased.refusedLate.Load(); n != 0 {
		t.Errorf("%d transactions waited for a session after the warm-up", n)
	}
}

// closeEarly runs TestTheClientClosesAfterItsWaitingInsert's positive
// control in a process of its own: the client closed while an insert's
// transaction waits for its session panics, which ends the process.
const closeEarly = "FASTPATH_STORE_CLOSE_EARLY"

// TestTheClientClosesAfterItsWaitingInsert (§8.4): closing the client while
// an insert's transaction still waits for its session panics in the client
// library (a send on its closed session-request channel), so the process
// closes it only after WaitLeasedInserts. Here the client closes after the
// wait and nothing panics; the positive control, in a process of its own,
// closes it without waiting and the process dies of that panic.
func TestTheClientClosesAfterItsWaitingInsert(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	late, deadline := newLateSession(), newDeadline(t)
	// The control's first creation is held through the close, so its take is
	// still a send on the channel that closes, however long this takes.
	late.deaf = os.Getenv(closeEarly) == "1"
	deadlinesAre(t, map[time.Duration]*manualDeadline{InsertDeadline: deadline})
	s, c := openFaultStore(t, late.fault)
	a, r := leasedRows("")
	if out := deadline.endOnTake(c, func() InsertOutcome {
		out, _ := s.InsertLeasedAuthorization(context.Background(), a, r)
		return out
	}); out != Failed {
		t.Fatalf("%v, want failed", out)
	}
	if late.deaf {
		c.Close()
		select {} // The waiting insert's panic ends the process.
	}
	close(late.let)
	waitInserts(t, s)
	c.Close()

	cmd := exec.Command(os.Args[0], "-test.run=^TestTheClientClosesAfterItsWaitingInsert$", "-test.count=1", "-test.timeout=5m")
	cmd.Env = append(os.Environ(), closeEarly+"=1")
	out, err := cmd.CombinedOutput()
	if err == nil || !strings.Contains(string(out), "send on closed channel") {
		t.Fatalf("closing the client under a waiting insert: %v\n%s", err, out)
	}
}

// --- the money-safety invariants under concurrency (§8.4) -----------------

// scopeRows counts the reservations of a scope, and of those the ones whose
// authorization row is there too.
func scopeRows(t *testing.T, scope string) (reservations, authorizations int) {
	t.Helper()
	err := shared.Single().Query(context.Background(), spanner.Statement{
		SQL: `SELECT r.authorization_id, a.authorization_id IS NOT NULL FROM tr_reservation r
		      LEFT JOIN tr_gateway_authorization a ON a.authorization_id = r.authorization_id
		      WHERE r.idempotency_scope = @scope`,
		Params: map[string]any{"scope": scope},
	}).Do(func(row *spanner.Row) error {
		var id spanner.NullString
		var paired bool
		if err := row.Columns(&id, &paired); err != nil {
			return err
		}
		reservations++
		if paired {
			authorizations++
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return reservations, authorizations
}

// TestOneIdempotencyKeyTwiceAtOnce: authorizations of one scope (the same
// idempotency key twice, with the same body or not) inserted at once: one
// lands, Inserted; every other is ScopeTaken, refunds, and lands nothing.
// No two holds answer for one scope, and none answers without its rows.
func TestOneIdempotencyKeyTwiceAtOnce(t *testing.T) {
	s := spikeStore(t)
	for round := 0; round < 5; round++ {
		scope := storetest.UniqueID("ws") + "#kh#" + storetest.UniqueID("idem")
		const n = 6
		outs := make([]InsertOutcome, n)
		rows := make([]gwauth.AuthorizationRow, n)
		var wg sync.WaitGroup
		start := make(chan struct{})
		for i := range outs {
			a, r := leasedRows(scope)
			rows[i] = a
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				outs[i], _ = s.InsertLeasedAuthorization(context.Background(), a, r)
			}()
		}
		close(start)
		wg.Wait()
		inserted := 0
		for i, out := range outs {
			applied := landed(t, rows[i])
			moneySafe(t, fmt.Sprintf("round %d insert %d", round, i), out, applied)
			switch out {
			case Inserted:
				inserted++
			case ScopeTaken:
			default:
				t.Errorf("round %d insert %d: %v, want inserted or scope_taken", round, i, out)
			}
		}
		if res, auths := scopeRows(t, scope); inserted != 1 || res != 1 || auths != 1 {
			t.Errorf("round %d: %d inserted, %d reservations and %d authorizations of the scope; want one each",
				round, inserted, res, auths)
		}
	}
}

// TestARetryAfterUnknownNeverHoldsTwice: an insert whose commit applied but
// whose answer and read-back were both lost is Unknown (the 503, the hold
// kept); the enclave's retry of the same idempotency key, under new ids,
// is ScopeTaken (refund, and Python replays the first). An insert whose
// commit never applied is Unknown too when its read-back is lost, and then
// the retry inserts. Either way the scope holds one reservation, and no
// refund follows a commit that applied.
func TestARetryAfterUnknownNeverHoldsTwice(t *testing.T) {
	for _, applies := range []bool{true, false} {
		var commits atomic.Int32
		readBack := newDeadline(t)
		deadlinesAre(t, map[time.Duration]*manualDeadline{ReadBackDeadline: readBack})
		s, _ := faultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
			switch method {
			case commitMethod:
				if commits.Add(1) == 1 {
					if applies {
						if err := invoke(); err != nil {
							return err
						}
					}
					return status.Error(codes.DeadlineExceeded, "lost")
				}
			case streamingReadMethod:
				if commits.Load() > 0 {
					return readBack.expire(ctx)
				}
			}
			return invoke()
		})
		scope := storetest.UniqueID("ws") + "#kh#" + storetest.UniqueID("idem")
		first, firstReservation := leasedRows(scope)
		out, _ := s.InsertLeasedAuthorization(context.Background(), first, firstReservation)
		applied := landed(t, first)
		moneySafe(t, "the first", out, applied)
		if out != Unknown || applied != applies {
			t.Fatalf("applies %v: the first insert %v, landed %v; want unknown", applies, out, applied)
		}
		// The retry, through a store whose read-back works.
		deadlinesAre(t, nil)
		retry, retryReservation := leasedRows(scope)
		want := ScopeTaken
		if !applies {
			want = Inserted
		}
		out, _ = spikeStore(t).InsertLeasedAuthorization(context.Background(), retry, retryReservation)
		moneySafe(t, "the retry", out, landed(t, retry))
		if out != want {
			t.Errorf("applies %v: the retry %v, want %v", applies, out, want)
		}
		if res, auths := scopeRows(t, scope); res != 1 || auths != 1 {
			t.Errorf("applies %v: %d reservations, %d authorizations of the scope; want one", applies, res, auths)
		}
	}
}

// TestPythonAndTheEdgeRaceForAScope: Python's leased insert and the edge's
// of one scope at once: exactly one lands; the edge's is Inserted exactly
// when Python's failed, and otherwise ScopeTaken with nothing of its own.
func TestPythonAndTheEdgeRaceForAScope(t *testing.T) {
	s := spikeStore(t)
	for round := 0; round < 8; round++ {
		scope := storetest.UniqueID("ws") + "#kh#" + storetest.UniqueID("idem")
		pa, pr := leasedRows(scope)
		ga, gr := leasedRows(scope)
		var pyErr error
		var out InsertOutcome
		var wg sync.WaitGroup
		wg.Add(2)
		go func() { defer wg.Done(); pyErr = pythonInsert(context.Background(), shared, pa, pr) }()
		go func() { defer wg.Done(); out, _ = s.InsertLeasedAuthorization(context.Background(), ga, gr) }()
		wg.Wait()
		ours := landed(t, ga)
		moneySafe(t, fmt.Sprintf("round %d", round), out, ours)
		if (out == Inserted) != (pyErr != nil) || (out != Inserted && out != ScopeTaken) || landed(t, pa) == ours {
			t.Errorf("round %d: edge %v (landed %v), Python %v", round, out, ours, pyErr)
		}
		if res, auths := scopeRows(t, scope); res != 1 || auths != 1 {
			t.Errorf("round %d: %d reservations, %d authorizations of the scope", round, res, auths)
		}
	}
}

// --- lease_id, tr_lease guard, run-count classification, and retirement race ---

// leasedRowsFor builds an authorization and reservation pair targeting an
// existing lease ref without creating a new tr_lease row.
func leasedRowsFor(ref LeaseRef) (gwauth.AuthorizationRow, gwauth.ReservationRow) {
	kh := storetest.UniqueID("kh")
	aid, rid := storetest.UniqueID("gwa"), storetest.UniqueID("res")
	scope := ref.Workspace + "#" + kh + "#" + storetest.UniqueID("idem")
	at := time.Date(2026, 10, 19, 2, 0, 0, 123456000, time.UTC)
	return gwauth.AuthorizationRow{
			AuthorizationID: aid, WorkspaceID: ref.Workspace, KeyHash: kh, ReservationID: rid,
			ModelID: "z-ai/glm-5.3", Provider: "wafer", UsageType: "Credits", EstimatedMicrodollars: 2640,
			CreatedAt: at, Payload: `{"id":"` + aid + `"}`, IdempotencyFingerprint: "fp",
			StageDBootKid: "kid", LeaseID: ref.LeaseID,
		},
		gwauth.ReservationRow{
			ReservationID: rid, WorkspaceID: ref.Workspace, KeyHash: kh, HoldUsageType: "Credits",
			AuthorizationID: aid, IdempotencyScope: scope, IdempotencyFingerprint: "fp",
			ExpiresAt: at.Add(7200 * time.Second),
		}
}

// TestLeasedInsertWritesLeaseIDAndChecksLease verifies that InsertLeasedAuthorization:
//   - writes lease_id on the row and indexes it in tr_gateway_authorization_by_lease;
//   - admits when admit_floor equals or precedes created_at;
//   - refuses with LeaseMissing, LeaseRetired, or AdmitFloor with nothing written
//     when the lease row is absent, retire_at is set, or admit_floor is after created_at;
//   - performs one keyed read of tr_lease(retire_at, admit_floor) in the same
//     read-write transaction as the commit, and sends no commit when refused.
func TestLeasedInsertWritesLeaseIDAndChecksLease(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()

	t.Run("open lease writes lease_id and index entry", func(t *testing.T) {
		a, r := leasedRows("")
		if out, code := s.InsertLeasedAuthorization(ctx, a, r); out != Inserted || code != codes.OK {
			t.Fatalf("open lease insert: %v (%v), want inserted", out, code)
		}
		got, found, err := s.ReadAuthorizationForCompare(ctx, a.AuthorizationID)
		if err != nil || !found {
			t.Fatalf("read back: found=%v err=%v", found, err)
		}
		if !got.Authorization.LeaseID.Valid || got.Authorization.LeaseID.StringVal != a.LeaseID {
			t.Fatalf("stored lease_id = %+v, want %q", got.Authorization.LeaseID, a.LeaseID)
		}
		var idxAuth string
		var idxCreated time.Time
		var count int
		if err := shared.Single().ReadWithOptions(ctx, "tr_gateway_authorization",
			spanner.Key{a.LeaseID, false}.AsPrefix(), []string{"authorization_id", "created_at"},
			&spanner.ReadOptions{Index: authByLeaseIndex}).Do(func(row *spanner.Row) error {
			count++
			return row.Columns(&idxAuth, &idxCreated)
		}); err != nil {
			t.Fatal(err)
		}
		if count != 1 || idxAuth != a.AuthorizationID || !idxCreated.Equal(a.CreatedAt) {
			t.Fatalf("index entry: count=%d auth=%q created=%v, want 1 %q %v",
				count, idxAuth, idxCreated, a.AuthorizationID, a.CreatedAt)
		}
	})

	t.Run("admit_floor equal to or before created_at admits", func(t *testing.T) {
		for _, tc := range []struct {
			name    string
			created time.Time
			offset  time.Duration
		}{
			{"equal", time.Date(2026, 10, 19, 2, 0, 0, 123456000, time.UTC), 0},
			{"equal sub-microsecond", time.Date(2026, 10, 19, 2, 0, 0, 123456789, time.UTC), 0},
			{"before", time.Date(2026, 10, 19, 2, 0, 0, 123456000, time.UTC), -time.Nanosecond},
		} {
			ref := LeaseRef{Workspace: storetest.UniqueID("ws"), LeaseID: NewLeaseID()}
			a, r := leasedRowsFor(ref)
			a.CreatedAt = tc.created
			floor := a.CreatedAt.Add(tc.offset)
			seedLeaseOn(t, shared, ref.Workspace, ref.LeaseID, nil, &floor)
			out, code := s.InsertLeasedAuthorization(ctx, a, r)
			if out != Inserted || code != codes.OK || !landed(t, a) {
				t.Fatalf("%s: out=%v code=%v landed=%v, want inserted", tc.name, out, code, landed(t, a))
			}
			got, found, err := s.ReadAuthorizationForCompare(ctx, a.AuthorizationID)
			if err != nil || !found || !got.Authorization.LeaseID.Valid || got.Authorization.LeaseID.StringVal != ref.LeaseID {
				t.Fatalf("%s: read back lease_id=%+v found=%v err=%v", tc.name, got.Authorization.LeaseID, found, err)
			}
			if !got.Authorization.CreatedAt.Equal(tc.created) || got.Authorization.CreatedAt.Nanosecond() != tc.created.Nanosecond() {
				t.Fatalf("%s: persisted created_at=%s (ns=%d), want %s (ns=%d)",
					tc.name, got.Authorization.CreatedAt.Format(time.RFC3339Nano), got.Authorization.CreatedAt.Nanosecond(),
					tc.created.Format(time.RFC3339Nano), tc.created.Nanosecond())
			}
			if tc.offset == 0 && !got.Authorization.CreatedAt.Equal(floor) {
				t.Fatalf("%s: persisted created_at=%s != floor=%s",
					tc.name, got.Authorization.CreatedAt.Format(time.RFC3339Nano), floor.Format(time.RFC3339Nano))
			}
		}
	})

	t.Run("missing, retired, and floor after created_at refuse with nothing written", func(t *testing.T) {
		for _, tc := range []struct {
			name    string
			created time.Time
			seed    func(ref LeaseRef, createdAt time.Time)
			want    InsertOutcome
		}{
			{
				name: "missing lease",
				seed: func(LeaseRef, time.Time) {},
				want: LeaseMissing,
			},
			{
				name: "retired lease",
				seed: func(ref LeaseRef, createdAt time.Time) {
					ret := createdAt.Add(-time.Minute)
					seedLeaseOn(t, shared, ref.Workspace, ref.LeaseID, &ret, nil)
				},
				want: LeaseRetired,
			},
			{
				name: "floor 1us after created_at",
				seed: func(ref LeaseRef, createdAt time.Time) {
					floor := createdAt.Add(time.Microsecond)
					seedLeaseOn(t, shared, ref.Workspace, ref.LeaseID, nil, &floor)
				},
				want: AdmitFloor,
			},
			{
				name: "floor 1ns after created_at",
				seed: func(ref LeaseRef, createdAt time.Time) {
					floor := createdAt.Add(time.Nanosecond)
					seedLeaseOn(t, shared, ref.Workspace, ref.LeaseID, nil, &floor)
				},
				want: AdmitFloor,
			},
			{
				name:    "floor 1ns after sub-microsecond created_at",
				created: time.Date(2026, 10, 19, 2, 0, 0, 123456789, time.UTC),
				seed: func(ref LeaseRef, createdAt time.Time) {
					floor := createdAt.Add(time.Nanosecond)
					seedLeaseOn(t, shared, ref.Workspace, ref.LeaseID, nil, &floor)
				},
				want: AdmitFloor,
			},
		} {
			ref := LeaseRef{Workspace: storetest.UniqueID("ws"), LeaseID: NewLeaseID()}
			a, r := leasedRowsFor(ref)
			if !tc.created.IsZero() {
				a.CreatedAt = tc.created
			}
			tc.seed(ref, a.CreatedAt)
			out, _ := s.InsertLeasedAuthorization(ctx, a, r)
			applied := landed(t, a)
			moneySafe(t, tc.name, out, applied)
			if out != tc.want || applied {
				t.Errorf("%s: out=%v landed=%v, want %v and nothing written", tc.name, out, applied, tc.want)
			}
		}
	})

	t.Run("one keyed tr_lease read in the same transaction", func(t *testing.T) {
		var mu sync.Mutex
		var reads []*spannerpb.ReadRequest
		var readTxnIDs [][]byte
		var commits []*spannerpb.CommitRequest
		note := func(m any) {
			mu.Lock()
			defer mu.Unlock()
			switch req := m.(type) {
			case *spannerpb.ReadRequest:
				if req.GetRequestOptions().GetRequestTag() == LeasedEdgeTag {
					reads = append(reads, proto.Clone(req).(*spannerpb.ReadRequest))
				}
			case *spannerpb.CommitRequest:
				commits = append(commits, proto.Clone(req).(*spannerpb.CommitRequest))
			}
		}
		reset := func() ([]*spannerpb.ReadRequest, [][]byte, []*spannerpb.CommitRequest) {
			mu.Lock()
			defer mu.Unlock()
			r, ids, c := reads, readTxnIDs, commits
			reads, readTxnIDs, commits = nil, nil, nil
			return r, ids, c
		}
		client, err := emulator.Client(ctx, "spike",
			option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(func(ctx context.Context, method string,
				req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
				note(req)
				return invoker(ctx, method, req, reply, cc, opts...)
			})),
			option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(func(ctx context.Context, desc *grpc.StreamDesc,
				cc *grpc.ClientConn, method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
				st, err := streamer(ctx, desc, cc, method, opts...)
				if err != nil {
					return st, err
				}
				var taggedRead atomic.Bool
				return &rpcStream{
					ClientStream: st,
					note: func(m any) {
						if req, ok := m.(*spannerpb.ReadRequest); ok && req.GetRequestOptions().GetRequestTag() == LeasedEdgeTag {
							taggedRead.Store(true)
						}
						note(m)
					},
					noteRecv: func(m any) {
						if !taggedRead.Load() {
							return
						}
						if prs, ok := m.(*spannerpb.PartialResultSet); ok {
							if tid := prs.GetMetadata().GetTransaction().GetId(); len(tid) > 0 {
								mu.Lock()
								readTxnIDs = append(readTxnIDs, append([]byte(nil), tid...))
								mu.Unlock()
							}
						}
					},
				}, nil
			})))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(client.Close)
		traced, err := New(client, testConfig())
		if err != nil {
			t.Fatal(err)
		}

		// Admitted path: one keyed tr_lease read (inline begin) + one commit
		// carrying the exact transaction ID returned by the streaming read.
		a, r := leasedRows("")
		reset()
		if out, _ := traced.InsertLeasedAuthorization(ctx, a, r); out != Inserted {
			t.Fatalf("traced open insert: %v", out)
		}
		gotReads, gotReadTxnIDs, gotCommits := reset()
		if len(gotReads) != 1 || len(gotReadTxnIDs) != 1 || len(gotCommits) != 1 {
			t.Fatalf("open insert: %d reads, %d read txn ids, %d commits, want 1, 1, 1",
				len(gotReads), len(gotReadTxnIDs), len(gotCommits))
		}
		rd := gotReads[0]
		if rd.GetTable() != "tr_lease" || strings.Join(rd.GetColumns(), ",") != "retire_at,admit_floor" {
			t.Fatalf("read table=%q cols=%v, want tr_lease [retire_at admit_floor]", rd.GetTable(), rd.GetColumns())
		}
		keys := rd.GetKeySet().GetKeys()
		if len(keys) != 1 || len(keys[0].GetValues()) != 2 ||
			keys[0].GetValues()[0].GetStringValue() != a.WorkspaceID ||
			keys[0].GetValues()[1].GetStringValue() != a.LeaseID {
			t.Fatalf("read key=%v, want [%q %q]", keys, a.WorkspaceID, a.LeaseID)
		}
		commitTxnID := gotCommits[0].GetTransactionId()
		if rd.GetTransaction().GetBegin().GetReadWrite() == nil ||
			len(gotReadTxnIDs[0]) == 0 ||
			!bytes.Equal(gotReadTxnIDs[0], commitTxnID) {
			t.Fatalf("read txn=%v readTxnID=%x commitTxnID=%x, want inline RW begin and identical txn id",
				rd.GetTransaction(), gotReadTxnIDs[0], commitTxnID)
		}
		if gotCommits[0].GetRequestOptions().GetTransactionTag() != LeasedEdgeTag ||
			len(gotCommits[0].GetMutations()) != 2 {
			t.Fatalf("commit tag=%q mutations=%d, want %q and 2",
				gotCommits[0].GetRequestOptions().GetTransactionTag(), len(gotCommits[0].GetMutations()), LeasedEdgeTag)
		}

		// Refused path: one keyed tr_lease read and zero commits.
		ref := LeaseRef{Workspace: storetest.UniqueID("ws"), LeaseID: NewLeaseID()}
		ra, rr := leasedRowsFor(ref)
		ret := ra.CreatedAt
		seedLeaseOn(t, shared, ref.Workspace, ref.LeaseID, &ret, nil)
		reset()
		if out, _ := traced.InsertLeasedAuthorization(ctx, ra, rr); out != LeaseRetired {
			t.Fatalf("traced retired insert: %v", out)
		}
		gotReads, gotReadTxnIDs, gotCommits = reset()
		if len(gotReads) != 1 || len(gotReadTxnIDs) != 1 || len(gotCommits) != 0 {
			t.Fatalf("refused insert: %d reads, %d read txn ids, %d commits, want 1, 1, 0",
				len(gotReads), len(gotReadTxnIDs), len(gotCommits))
		}
	})
}

// TestLeaseRefusalClassificationByRunCount verifies that a lease refusal on
// callback run 1 returns its refusal outcome directly, while a refusal on a
// later run is classified Unknown and read back so a commit from an earlier
// run is never refunded.
func TestLeaseRefusalClassificationByRunCount(t *testing.T) {
	for _, tc := range []struct {
		name string
		err  error
		want InsertOutcome
	}{
		{"lease_missing", errLeaseMissing, LeaseMissing},
		{"lease_retired", errLeaseRetired, LeaseRetired},
		{"admit_floor", errAdmitFloor, AdmitFloor},
	} {
		for form, err := range map[string]error{
			"raw":     tc.err,
			"spanner": spanner.ToSpannerError(tc.err),
			"wrapped": fmt.Errorf("tx: %w", tc.err),
		} {
			if got, ae := ClassifyInsert(err, 0); got != Failed || ae {
				t.Errorf("%s %s run 0: (%v, %v), want (failed, false)", tc.name, form, got, ae)
			}
			if got, ae := ClassifyInsert(err, 1); got != tc.want || ae {
				t.Errorf("%s %s run 1: (%v, %v), want (%v, false)", tc.name, form, got, ae, tc.want)
			}
			for _, runs := range []int32{2, 3} {
				if got, ae := ClassifyInsert(err, runs); got != Unknown || ae {
					t.Errorf("%s %s run %d: (%v, %v), want (unknown, false)", tc.name, form, runs, got, ae)
				}
			}
		}
	}

	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()

	type retryCounts struct {
		runs      atomic.Int32
		commits   atomic.Int32
		guardRead atomic.Int32
		readBack  atomic.Int32
	}
	countedStore := func(t *testing.T, onFirstCommit func(invoke func() error, rollBack func()) error) (*Store, *retryCounts) {
		t.Helper()
		counts := &retryCounts{}
		prevBegun := leasedBegun
		leasedBegun = func() {
			counts.runs.Add(1)
			prevBegun()
		}
		client, err := emulator.Client(ctx, "spike",
			option.WithGRPCDialOption(grpc.WithUnaryInterceptor(func(ictx context.Context, method string,
				req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
				invoke := func() error { return invoker(ictx, method, req, reply, cc, opts...) }
				if method == commitMethod && counts.commits.Add(1) == 1 {
					return onFirstCommit(invoke, func() {
						neverSent.add(cc, req.(*spannerpb.CommitRequest))
						neverSent.end()
					})
				}
				return invoke()
			})),
			option.WithGRPCDialOption(grpc.WithStreamInterceptor(func(ictx context.Context, desc *grpc.StreamDesc,
				cc *grpc.ClientConn, method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
				st, err := streamer(ictx, desc, cc, method, opts...)
				if err != nil {
					return st, err
				}
				return &rpcStream{
					ClientStream: st,
					note: func(m any) {
						req, ok := m.(*spannerpb.ReadRequest)
						if !ok || req.GetRequestOptions().GetRequestTag() != LeasedEdgeTag {
							return
						}
						switch req.GetTable() {
						case "tr_lease":
							counts.guardRead.Add(1)
						case "tr_gateway_authorization":
							counts.readBack.Add(1)
						}
					},
				}, nil
			})))
		if err != nil {
			leasedBegun = prevBegun
			t.Fatal(err)
		}
		s, err := New(client, testConfig())
		if err != nil {
			leasedBegun = prevBegun
			client.Close()
			t.Fatal(err)
		}
		t.Cleanup(func() {
			s.WaitLeasedInserts()
			leasedBegun = prevBegun
			client.Close()
		})
		return s, counts
	}
	assertCounts := func(t *testing.T, s *Store, c *retryCounts, wantRuns, wantCommits, wantGuard, wantReadBack int32) {
		t.Helper()
		s.WaitLeasedInserts()
		if got := c.runs.Load(); got != wantRuns {
			t.Errorf("callback runs=%d, want %d (retries=%d)", got, wantRuns, wantRuns-1)
		}
		if got := c.commits.Load(); got != wantCommits {
			t.Errorf("commits=%d, want %d", got, wantCommits)
		}
		if got := c.guardRead.Load(); got != wantGuard {
			t.Errorf("guard reads=%d, want %d", got, wantGuard)
		}
		if got := c.readBack.Load(); got != wantReadBack {
			t.Errorf("read-back reads=%d, want %d", got, wantReadBack)
		}
	}

	// Run 1 commits and its reply is lost as Aborted; before run 2, a census
	// raises admit_floor past created_at. Run 2 hits errAdmitFloor -> Unknown
	// -> read-back finds our open row -> Landed (never AdmitFloor).
	t.Run("run 1 lands then census raises floor before run 2", func(t *testing.T) {
		a, r := leasedRows("")
		s, counts := countedStore(t, func(invoke func() error, _ func()) error {
			if err := invoke(); err != nil {
				return err
			}
			if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_lease",
				[]string{"workspace_id", "lease_id", "admit_floor"},
				[]any{a.WorkspaceID, a.LeaseID, a.CreatedAt.Add(time.Second)})}); err != nil {
				return err
			}
			return status.Error(codes.Aborted, "lost commit reply")
		})
		out, _ := s.InsertLeasedAuthorization(ctx, a, r)
		applied := landed(t, a)
		moneySafe(t, "floor after run 1 commit", out, applied)
		if !applied || out != Landed {
			t.Fatalf("got out=%v applied=%v, want landed and applied", out, applied)
		}
		assertCounts(t, s, counts, 2, 1, 2, 1)
	})

	// Run 1 commits and its reply is lost as Aborted; before run 2, the row
	// settles and the lease retires. Run 2 hits errLeaseRetired -> Unknown ->
	// read-back sees settled row (!isOurs) -> Unknown (never LeaseRetired).
	t.Run("run 1 lands, row settles and lease retires before run 2", func(t *testing.T) {
		a, r := leasedRows("")
		s, counts := countedStore(t, func(invoke func() error, _ func()) error {
			if err := invoke(); err != nil {
				return err
			}
			settleAuthRowOn(t, shared, a.AuthorizationID)
			if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_lease",
				[]string{"workspace_id", "lease_id", "retire_at"},
				[]any{a.WorkspaceID, a.LeaseID, a.CreatedAt.Add(time.Minute)})}); err != nil {
				return err
			}
			return status.Error(codes.Aborted, "lost commit reply")
		})
		out, _ := s.InsertLeasedAuthorization(ctx, a, r)
		applied := landed(t, a)
		moneySafe(t, "settled and retired after run 1 commit", out, applied)
		if !applied || out != Unknown {
			t.Fatalf("got out=%v applied=%v, want unknown and applied", out, applied)
		}
		assertCounts(t, s, counts, 2, 1, 2, 1)
	})

	// Run 1 aborts before applying, then the lease retires before run 2. Run 2
	// hits errLeaseRetired -> Unknown -> read-back finds nothing -> Unknown.
	t.Run("run 1 aborts without applying then lease retires before run 2", func(t *testing.T) {
		a, r := leasedRows("")
		s, counts := countedStore(t, func(_ func() error, rollBack func()) error {
			rollBack()
			if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_lease",
				[]string{"workspace_id", "lease_id", "retire_at"},
				[]any{a.WorkspaceID, a.LeaseID, a.CreatedAt.Add(time.Minute)})}); err != nil {
				return err
			}
			return status.Error(codes.Aborted, "aborted before commit")
		})
		out, _ := s.InsertLeasedAuthorization(ctx, a, r)
		applied := landed(t, a)
		moneySafe(t, "retired after run 1 abort", out, applied)
		if applied || out != Unknown {
			t.Fatalf("got out=%v applied=%v, want unknown and not applied", out, applied)
		}
		assertCounts(t, s, counts, 2, 1, 2, 1)
	})
}

// TestIsOursChecksLeaseID verifies that isOurs requires lease_id to match and
// rejects rows with a different or NULL lease_id both directly and on
// read-back in InsertLeasedAuthorization.
func TestIsOursChecksLeaseID(t *testing.T) {
	a, r := leasedRows("")
	match := StoredAuthorization{
		AuthorizationID:        a.AuthorizationID,
		WorkspaceID:            a.WorkspaceID,
		KeyHash:                a.KeyHash,
		ReservationID:          spanner.NullString{StringVal: a.ReservationID, Valid: true},
		ModelID:                a.ModelID,
		Provider:               a.Provider,
		UsageType:              a.UsageType,
		EstimatedMicrodollars:  a.EstimatedMicrodollars,
		Settled:                false,
		CreatedAt:              a.CreatedAt,
		Payload:                spanner.NullString{StringVal: a.Payload, Valid: true},
		IdempotencyFingerprint: spanner.NullString{StringVal: a.IdempotencyFingerprint, Valid: true},
		StageDBootKid:          spanner.NullString{StringVal: a.StageDBootKid, Valid: true},
		LeaseID:                spanner.NullString{StringVal: a.LeaseID, Valid: true},
	}
	if !isOurs(a, match) {
		t.Fatal("identical stored row was not ours")
	}
	diff := match
	diff.LeaseID = spanner.NullString{StringVal: NewLeaseID(), Valid: true}
	if isOurs(a, diff) {
		t.Fatal("row with different lease_id read as ours")
	}
	nullLease := match
	nullLease.LeaseID = spanner.NullString{Valid: false}
	if isOurs(a, nullLease) {
		t.Fatal("row with NULL lease_id read as ours")
	}
	// Nor is one that is marked otherwise: it would have another write its records.
	marked := match
	marked.LeaseMark = someString("settle")
	if isOurs(a, marked) {
		t.Fatal("a marked row read as our unmarked one")
	}
	ourMark := a
	ourMark.LeaseMark = "settle"
	if !isOurs(ourMark, marked) || isOurs(ourMark, match) {
		t.Fatal("our marked row is not the one that has the mark")
	}

	if emulator == nil {
		t.Skip(skipped)
	}
	s := spikeStore(t)
	ctx := context.Background()

	// Seed a row with our AuthorizationID and ReservationID but a different
	// lease_id; readOurRow classifies it rowDoubt (not rowOurs), so both
	// AlreadyExists and Unknown read-back return Unknown (never Landed).
	theirs := a
	theirs.LeaseID = NewLeaseID()
	if err := pythonInsert(ctx, shared, theirs, r); err != nil {
		t.Fatal(err)
	}
	if row, err := s.readOurRow(a); err != nil || row != rowDoubt {
		t.Fatalf("readOurRow with different lease_id: row=%v err=%v, want rowDoubt", row, err)
	}
	if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != Unknown {
		t.Fatalf("AlreadyExists with different lease_id: %v, want unknown", out)
	}

	// Same differing lease_id on Unknown read-back must remain Unknown (not Landed).
	faulty, _ := faultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
		if method == commitMethod {
			return status.Error(codes.Internal, "injected")
		}
		return invoke()
	})
	if out, _ := faulty.InsertLeasedAuthorization(ctx, a, r); out != Unknown {
		t.Fatalf("Unknown read-back with different lease_id: %v, want unknown", out)
	}

	// Positive control: a row with our exact lease_id reads back as rowOurs / Landed.
	oursA, oursR := leasedRows("")
	if err := pythonInsert(ctx, shared, oursA, oursR); err != nil {
		t.Fatal(err)
	}
	if row, err := s.readOurRow(oursA); err != nil || row != rowOurs {
		t.Fatalf("readOurRow with matching lease_id: row=%v err=%v, want rowOurs", row, err)
	}
	if out, _ := s.InsertLeasedAuthorization(ctx, oursA, oursR); out != Landed {
		t.Fatalf("AlreadyExists with matching lease_id: %v, want landed", out)
	}
	if out, _ := faulty.InsertLeasedAuthorization(ctx, oursA, oursR); out != Landed {
		t.Fatalf("Unknown read-back with matching lease_id: %v, want landed", out)
	}
}

// TestIsOursChecksLeaseMark: a row with another mark than the one this
// authorize would write, or with none where it writes one, is not one the edge
// wrote, so a retried authorize is not answered from it.
func TestIsOursChecksLeaseMark(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	faulty, _ := faultStore(t, func(ctx context.Context, method string, call int, invoke func() error) error {
		if method == commitMethod {
			return status.Error(codes.Internal, "injected")
		}
		return invoke()
	})
	a, r := leasedRows("")
	if err := pythonInsert(ctx, shared, a, r); err != nil {
		t.Fatal(err)
	}
	for _, step := range []struct {
		mark spanner.NullString
		row  rowUnderOurID
		out  InsertOutcome
	}{
		{spanner.NullString{}, rowOurs, Landed},
		{spanner.NullString{StringVal: "auditor", Valid: true}, rowDoubt, Unknown},
		{spanner.NullString{StringVal: "settle,hb", Valid: true}, rowDoubt, Unknown},
		{spanner.NullString{Valid: true}, rowDoubt, Unknown}, // an empty mark is still a mark
		{spanner.NullString{}, rowOurs, Landed},
	} {
		if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
			[]string{"authorization_id", "lease_mark"}, []any{a.AuthorizationID, step.mark})}); err != nil {
			t.Fatal(err)
		}
		if row, err := s.readOurRow(a); err != nil || row != step.row {
			t.Errorf("mark %v: readOurRow: row=%v err=%v, want %v", step.mark, row, err, step.row)
		}
		if out, _ := s.InsertLeasedAuthorization(ctx, a, r); out != step.out {
			t.Errorf("mark %v: the row exists: %v, want %v", step.mark, out, step.out)
		}
		if out, _ := faulty.InsertLeasedAuthorization(ctx, a, r); out != step.out {
			t.Errorf("mark %v: the commit's answer is lost: %v, want %v", step.mark, out, step.out)
		}
		got, found, err := s.ReadAuthorizationForCompare(ctx, a.AuthorizationID)
		if err != nil || !found || got.Authorization.LeaseMark != step.mark {
			t.Errorf("mark %v: read for the shadow as %v (found %v, %v)", step.mark, got.Authorization.LeaseMark, found, err)
		}
	}
}

// TestRetirementRacingLeasedInsert orders Store.InsertLeasedAuthorization
// against CloseLease, MarkPackDone, and RetireLease using channels (never
// sleeps), asserting both serializable outcomes and conflict-retry races end
// in strictly one of "row written, lease not retired" or "lease retired, no row".
func TestRetirementRacingLeasedInsert(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()

	type retirePath struct {
		name  string
		setup func(t *testing.T) (LeaseRef, func() error)
	}
	paths := []retirePath{
		{
			name: "CloseLease",
			setup: func(t *testing.T) (LeaseRef, func() error) {
				ref, v, read := withPacks(t, s, 2)
				for pv := int64(1); pv <= 2; pv++ {
					if ok, err := s.MarkPackDone(ctx, ref, pv); err != nil || !ok {
						t.Fatalf("mark pack %d: %v %v", pv, ok, err)
					}
				}
				return ref, func() error {
					c, err := s.CloseLease(ctx, ref, v, read, time.Now())
					if err != nil {
						return err
					}
					if c.Refused != "" {
						return status.Errorf(codes.FailedPrecondition, "refused: %s", c.Refused)
					}
					return nil
				}
			},
		},
		{
			name: "MarkPackDone",
			setup: func(t *testing.T) (LeaseRef, func() error) {
				ref, v, read := withPacks(t, s, 2)
				if ok, err := s.MarkPackDone(ctx, ref, 1); err != nil || !ok {
					t.Fatalf("mark pack 1: %v %v", ok, err)
				}
				closeOf(t, s, ref, v, read)
				return ref, func() error {
					ok, err := s.MarkPackDone(ctx, ref, 2)
					if err != nil {
						return err
					}
					if !ok {
						return status.Error(codes.FailedPrecondition, "pack not marked")
					}
					return nil
				}
			},
		},
		{
			name: "RetireLease",
			setup: func(t *testing.T) (LeaseRef, func() error) {
				ref, v, read := withPacks(t, s, 2)
				tmp := storetest.UniqueID("gwa")
				insertAuthRowOn(t, shared, tmp, ref.Workspace, &ref.LeaseID, false)
				closeOf(t, s, ref, v, read)
				for pv := int64(1); pv <= 2; pv++ {
					if ok, err := s.MarkPackDone(ctx, ref, pv); err != nil || !ok {
						t.Fatalf("mark pack %d: %v %v", pv, ok, err)
					}
				}
				settleAuthRowOn(t, shared, tmp)
				return ref, func() error {
					_, err := s.RetireLease(ctx, ref)
					return err
				}
			},
		},
	}

	for _, p := range paths {
		t.Run(p.name+"/insert before retirement", func(t *testing.T) {
			ref, retire := p.setup(t)
			a, r := leasedRowsFor(ref)
			insertDone := make(chan struct{})
			var mu sync.Mutex
			var order []string
			var out InsertOutcome
			var retireErr error
			var wg sync.WaitGroup
			wg.Add(2)
			go func() {
				defer wg.Done()
				out, _ = s.InsertLeasedAuthorization(ctx, a, r)
				mu.Lock()
				order = append(order, "insert")
				mu.Unlock()
				close(insertDone)
			}()
			go func() {
				defer wg.Done()
				<-insertDone
				retireErr = retire()
				mu.Lock()
				order = append(order, "retire")
				mu.Unlock()
			}()
			wg.Wait()
			if retireErr != nil {
				t.Fatalf("retireErr=%v", retireErr)
			}
			if len(order) != 2 || order[0] != "insert" || order[1] != "retire" {
				t.Fatalf("order=%v, want [insert retire]", order)
			}
			rowWritten := landed(t, a)
			retired := leaseRetireAt(t, shared, ref).Valid
			moneySafe(t, p.name+" insert first", out, rowWritten)
			if out != Inserted || !rowWritten || retired {
				t.Fatalf("out=%v rowWritten=%v retired=%v, want inserted, row written, lease not retired",
					out, rowWritten, retired)
			}
		})

		t.Run(p.name+"/retirement before insert", func(t *testing.T) {
			ref, retire := p.setup(t)
			a, r := leasedRowsFor(ref)
			retireDone := make(chan struct{})
			var mu sync.Mutex
			var order []string
			var out InsertOutcome
			var retireErr error
			var wg sync.WaitGroup
			wg.Add(2)
			go func() {
				defer wg.Done()
				retireErr = retire()
				mu.Lock()
				order = append(order, "retire")
				mu.Unlock()
				close(retireDone)
			}()
			go func() {
				defer wg.Done()
				<-retireDone
				out, _ = s.InsertLeasedAuthorization(ctx, a, r)
				mu.Lock()
				order = append(order, "insert")
				mu.Unlock()
			}()
			wg.Wait()
			if retireErr != nil {
				t.Fatalf("retireErr=%v", retireErr)
			}
			if len(order) != 2 || order[0] != "retire" || order[1] != "insert" {
				t.Fatalf("order=%v, want [retire insert]", order)
			}
			rowWritten := landed(t, a)
			retired := leaseRetireAt(t, shared, ref).Valid
			moneySafe(t, p.name+" retire first", out, rowWritten)
			if out != LeaseRetired || rowWritten || !retired {
				t.Fatalf("out=%v rowWritten=%v retired=%v, want lease_retired, no row, lease retired",
					out, rowWritten, retired)
			}
		})
	}

	// Conflict-retry order A: RetireLease sees no open row on attempt 1, aborts
	// on conflict, InsertLeasedAuthorization commits before attempt 2, and
	// attempt 2 finds the open row and refuses to retire.
	t.Run("retire aborts on conflict then sees edge insert", func(t *testing.T) {
		iso, db := ownStore(t, "raceins")
		ref := grantOn(t, iso, db, storetest.UniqueID("ws"))
		v, read := drainAndCommitOn(t, iso, ref)
		tmp := storetest.UniqueID("gwa")
		insertAuthRowOn(t, db, tmp, ref.Workspace, &ref.LeaseID, false)
		if c, err := iso.CloseLease(ctx, ref, v, read, time.Now()); err != nil || c.Refused != "" {
			t.Fatalf("close: %+v %v", c, err)
		}
		if ok, err := iso.MarkPackDone(ctx, ref, v); err != nil || !ok {
			t.Fatalf("mark pack: %v %v", ok, err)
		}
		settleAuthRowOn(t, db, tmp)

		a, r := leasedRowsFor(ref)
		retiring, rollBack := rollBackStore(t, db)
		var attempts atomic.Int32
		runInsert := make(chan bool, 1)
		insertDone := make(chan InsertOutcome, 1)
		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			if !<-runInsert {
				return
			}
			out, _ := iso.InsertLeasedAuthorization(ctx, a, r)
			insertDone <- out
		}()
		retiring.retireChecked = func() error {
			if attempts.Load() == 1 {
				if err := rollBack(); err != nil {
					return err
				}
				return status.Error(codes.Aborted, "simulated conflict")
			}
			return nil
		}
		var insertOut InsertOutcome
		retiring.retireAttempt = func() error {
			if attempts.Add(1) == 2 {
				runInsert <- true
				insertOut = <-insertDone
			}
			return nil
		}
		res, err := retiring.RetireLease(ctx, ref)
		close(runInsert)
		wg.Wait()
		if err != nil {
			t.Fatal(err)
		}
		_, readErr := db.Single().ReadRow(ctx, "tr_gateway_authorization",
			spanner.Key{a.AuthorizationID}, []string{"authorization_id"})
		rowWritten := readErr == nil
		retired := leaseRetireAt(t, db, ref).Valid
		if attempts.Load() != 2 || insertOut != Inserted || !rowWritten || retired ||
			res.Outcome != RetireOpenRow || res.OpenAuthorizationID != a.AuthorizationID {
			t.Fatalf("attempts=%d insertOut=%v rowWritten=%v retired=%v retireRes=%+v",
				attempts.Load(), insertOut, rowWritten, retired, res)
		}
	})

	// Conflict-retry order B: InsertLeasedAuthorization passes tr_lease read on
	// attempt 1, aborts before commit, RetireLease commits before attempt 2,
	// and attempt 2 sees retire_at set and writes nothing.
	t.Run("insert aborts on conflict then sees retirement", func(t *testing.T) {
		ref, v, read := withPacks(t, s, 2)
		tmp := storetest.UniqueID("gwa")
		insertAuthRowOn(t, shared, tmp, ref.Workspace, &ref.LeaseID, false)
		closeOf(t, s, ref, v, read)
		for pv := int64(1); pv <= 2; pv++ {
			if ok, err := s.MarkPackDone(ctx, ref, pv); err != nil || !ok {
				t.Fatalf("mark pack %d: %v %v", pv, ok, err)
			}
		}
		settleAuthRowOn(t, shared, tmp)

		waitCtx, cancelWait := context.WithTimeout(ctx, guard)
		defer cancelWait()
		runRetire := make(chan struct{}, 1)
		retireDone := make(chan RetireResult, 1)
		retireErrCh := make(chan error, 1)
		var retireRan atomic.Bool
		var wg sync.WaitGroup
		wg.Add(1)
		go func() {
			defer wg.Done()
			select {
			case <-runRetire:
			case <-waitCtx.Done():
				retireErrCh <- waitCtx.Err()
				return
			}
			retireRan.Store(true)
			res, err := s.RetireLease(waitCtx, ref)
			retireErrCh <- err
			retireDone <- res
		}()

		var leaseReads, commitCalls atomic.Int32
		client, err := emulator.Client(ctx, "spike",
			option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(func(fctx context.Context, method string,
				req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
				if method == commitMethod && commitCalls.Add(1) == 1 {
					// Roll back attempt 1's transaction on the emulator before
					// starting RetireLease: the emulator allows only one active
					// read-write transaction per database at a time, so leaving
					// attempt 1 open while waiting for RetireLease deadlocks.
					if cr, ok := req.(*spannerpb.CommitRequest); ok && len(cr.GetTransactionId()) > 0 {
						_, _ = spannerpb.NewSpannerClient(cc).Rollback(waitCtx, &spannerpb.RollbackRequest{
							Session:       cr.GetSession(),
							TransactionId: cr.GetTransactionId(),
						})
					}
					runRetire <- struct{}{}
					select {
					case <-retireDone:
					case <-fctx.Done():
						return status.FromContextError(fctx.Err()).Err()
					case <-waitCtx.Done():
						return status.Error(codes.DeadlineExceeded, "retire wait timed out")
					}
					return status.Error(codes.Aborted, "simulated conflict")
				}
				return invoker(fctx, method, req, reply, cc, opts...)
			})),
			option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(func(fctx context.Context, desc *grpc.StreamDesc,
				cc *grpc.ClientConn, method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
				st, err := streamer(fctx, desc, cc, method, opts...)
				if err != nil {
					return st, err
				}
				return &rpcStream{ClientStream: st, note: func(m any) {
					if rd, ok := m.(*spannerpb.ReadRequest); ok && rd.GetTable() == "tr_lease" {
						leaseReads.Add(1)
					}
				}}, nil
			})))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(client.Close)
		fs, err := New(client, testConfig())
		if err != nil {
			t.Fatal(err)
		}
		a, r := leasedRowsFor(ref)
		out, _ := fs.InsertLeasedAuthorization(ctx, a, r)
		cancelWait()
		wg.Wait()
		if !retireRan.Load() {
			t.Fatal("commit interceptor never ran; RetireLease was not triggered")
		}
		if err := <-retireErrCh; err != nil {
			t.Fatal(err)
		}
		if leaseReads.Load() != 2 || commitCalls.Load() != 1 {
			t.Fatalf("leaseReads=%d commitCalls=%d, want 2 lease reads and 1 commit attempt",
				leaseReads.Load(), commitCalls.Load())
		}
		rowWritten := landed(t, a)
		retired := leaseRetireAt(t, shared, ref).Valid
		moneySafe(t, "insert aborted then retired", out, rowWritten)
		if out != Unknown || rowWritten || !retired {
			t.Fatalf("out=%v rowWritten=%v retired=%v, want unknown, no row, lease retired",
				out, rowWritten, retired)
		}
	})
}
