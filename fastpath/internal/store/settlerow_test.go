package store

import (
	"context"
	"reflect"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func TestReadSettleRow(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()

	if _, found, err := s.ReadSettleRow(ctx, ""); err == nil || found {
		t.Fatalf("empty id: found=%v err=%v, want error", found, err)
	}
	missingID := storetest.UniqueID("gwa-miss")
	if got, found, err := s.ReadSettleRow(ctx, missingID); err != nil || found || !reflect.DeepEqual(got, SettleRow{}) {
		t.Fatalf("missing row: got=%+v found=%v err=%v", got, found, err)
	}

	minimalID := storetest.UniqueID("gwa-min")
	createdAt := time.Date(2026, 10, 14, 12, 0, 0, 123_456_000, time.UTC)
	fullID := storetest.UniqueID("gwa-full")
	startedAt := time.Date(2026, 10, 14, 12, 0, 1, 250_000_000, time.UTC)
	heartbeatAt := time.Date(2026, 10, 14, 12, 0, 2, 0, time.UTC)

	commitTS, err := s.client.Apply(ctx, []*spanner.Mutation{
		spanner.InsertMap("tr_gateway_authorization", map[string]any{
			"authorization_id":       minimalID,
			"workspace_id":           "ws-min",
			"key_hash":               "key-min",
			"model_id":               "lab/model-a",
			"provider":               "prov-a",
			"usage_type":             "Credits",
			"estimated_microdollars": int64(500),
			"settled":                false,
			"created_at":             createdAt,
		}),
		spanner.InsertMap("tr_gateway_authorization", map[string]any{
			"authorization_id":            fullID,
			"workspace_id":                "ws-full",
			"key_hash":                    "key-full",
			"reservation_id":              "res-full",
			"model_id":                    "lab/model-b",
			"provider":                    "prov-b",
			"usage_type":                  "Credits",
			"estimated_microdollars":      int64(2_000),
			"settled":                     true,
			"created_at":                  createdAt,
			"payload":                     `{"id":"` + fullID + `"}`,
			"idempotency_fingerprint":     "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
			"finalization_outcome":        "refunded",
			"finalized_cost_microdollars": int64(0),
			"started_at":                  startedAt,
			"heartbeat_seq":               int64(4),
			"heartbeat_at":                heartbeatAt,
			"heartbeat_hash":              "hb-hash-4",
			"selected_endpoint_id":        "lab/model-b@prov-b/prepaid",
			"delivered_usage":             `{"input_tokens":10,"output_tokens":5}`,
			"pricing_snapshot":            `{"v":1}`,
			"stage_d_boot_kid":            "boot-full",
			"invocation_nonce":            "nonce-full",
			"gateway_request_id":          "rlog_0123456789abcdef0123456789abcdef",
			"zero_reap_at":                spanner.CommitTimestamp,
			"finalized_generation_id":     "gen-full",
			"lease_mark":                  "settle",
			"lease_id":                    "lease-full-12345678901",
		}),
	})
	if err != nil {
		t.Fatal(err)
	}

	gotMin, found, err := s.ReadSettleRow(ctx, minimalID)
	if err != nil || !found {
		t.Fatalf("minimal row: found=%v err=%v", found, err)
	}
	wantMin := SettleRow{
		AuthorizationID:       minimalID,
		WorkspaceID:           "ws-min",
		KeyHash:               "key-min",
		ModelID:               "lab/model-a",
		Provider:              "prov-a",
		UsageType:             "Credits",
		EstimatedMicrodollars: 500,
		Settled:               false,
		CreatedAt:             createdAt,
	}
	if !reflect.DeepEqual(gotMin, wantMin) {
		t.Fatalf("minimal row mismatch:\ngot:  %+v\nwant: %+v", gotMin, wantMin)
	}
	if gotMin.CreatedAt.Location() != time.UTC {
		t.Fatalf("minimal CreatedAt location = %v, want UTC", gotMin.CreatedAt.Location())
	}

	gotFull, found, err := s.ReadSettleRow(ctx, fullID)
	if err != nil || !found {
		t.Fatalf("full row: found=%v err=%v", found, err)
	}
	wantFull := SettleRow{
		AuthorizationID:           fullID,
		WorkspaceID:               "ws-full",
		KeyHash:                   "key-full",
		ReservationID:             spanner.NullString{StringVal: "res-full", Valid: true},
		ModelID:                   "lab/model-b",
		Provider:                  "prov-b",
		UsageType:                 "Credits",
		EstimatedMicrodollars:     2_000,
		Settled:                   true,
		CreatedAt:                 createdAt,
		Payload:                   spanner.NullString{StringVal: `{"id":"` + fullID + `"}`, Valid: true},
		IdempotencyFingerprint:    spanner.NullString{StringVal: "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef", Valid: true},
		FinalizationOutcome:       spanner.NullString{StringVal: "refunded", Valid: true},
		FinalizedCostMicrodollars: spanner.NullInt64{Int64: 0, Valid: true},
		StartedAt:                 spanner.NullTime{Time: startedAt, Valid: true},
		HeartbeatSeq:              spanner.NullInt64{Int64: 4, Valid: true},
		HeartbeatAt:               spanner.NullTime{Time: heartbeatAt, Valid: true},
		HeartbeatHash:             spanner.NullString{StringVal: "hb-hash-4", Valid: true},
		SelectedEndpointID:        spanner.NullString{StringVal: "lab/model-b@prov-b/prepaid", Valid: true},
		DeliveredUsage:            spanner.NullString{StringVal: `{"input_tokens":10,"output_tokens":5}`, Valid: true},
		PricingSnapshot:           spanner.NullString{StringVal: `{"v":1}`, Valid: true},
		StageDBootKid:             spanner.NullString{StringVal: "boot-full", Valid: true},
		InvocationNonce:           spanner.NullString{StringVal: "nonce-full", Valid: true},
		GatewayRequestID:          spanner.NullString{StringVal: "rlog_0123456789abcdef0123456789abcdef", Valid: true},
		ZeroReapAt:                spanner.NullTime{Time: commitTS.UTC(), Valid: true},
		FinalizedGenerationID:     spanner.NullString{StringVal: "gen-full", Valid: true},
		LeaseMark:                 spanner.NullString{StringVal: "settle", Valid: true},
		LeaseID:                   spanner.NullString{StringVal: "lease-full-12345678901", Valid: true},
	}
	if !reflect.DeepEqual(gotFull, wantFull) {
		t.Fatalf("full row mismatch:\ngot:  %+v\nwant: %+v", gotFull, wantFull)
	}
	for _, tc := range []struct {
		name string
		at   time.Time
	}{
		{"CreatedAt", gotFull.CreatedAt},
		{"StartedAt", gotFull.StartedAt.Time},
		{"HeartbeatAt", gotFull.HeartbeatAt.Time},
		{"ZeroReapAt", gotFull.ZeroReapAt.Time},
	} {
		if tc.at.Location() != time.UTC {
			t.Fatalf("%s location = %v, want UTC", tc.name, tc.at.Location())
		}
	}

	// Strong read sees a subsequent DML update immediately.
	_, err = s.client.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: "UPDATE tr_gateway_authorization SET settled = true, heartbeat_seq = @seq, " +
				"finalization_outcome = @out, finalized_cost_microdollars = @cost " +
				"WHERE authorization_id = @id",
			Params: map[string]any{
				"id":   minimalID,
				"seq":  int64(2),
				"out":  "settled",
				"cost": int64(321),
			},
		})
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
	updated, found, err := s.ReadSettleRow(ctx, minimalID)
	if err != nil || !found {
		t.Fatalf("updated row: found=%v err=%v", found, err)
	}
	if !updated.Settled || updated.HeartbeatSeq != (spanner.NullInt64{Int64: 2, Valid: true}) ||
		updated.FinalizationOutcome != (spanner.NullString{StringVal: "settled", Valid: true}) ||
		updated.FinalizedCostMicrodollars != (spanner.NullInt64{Int64: 321, Valid: true}) {
		t.Fatalf("updated row did not reflect committed write: %+v", updated)
	}
}

type settleRowReadStream struct {
	grpc.ClientStream
	onSend func(any)
}

func (s settleRowReadStream) SendMsg(m any) error {
	s.onSend(m)
	return s.ClientStream.SendMsg(m)
}

func TestReadSettleRowUsesOneStrongTaggedPointRead(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	var mu sync.Mutex
	var reads []*spannerpb.ReadRequest
	var sqlCount int
	record := func(m any) {
		mu.Lock()
		defer mu.Unlock()
		switch r := m.(type) {
		case *spannerpb.ReadRequest:
			reads = append(reads, r)
		case *spannerpb.ExecuteSqlRequest:
			sqlCount++
		}
	}
	unary := func(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker,
		opts ...grpc.CallOption) error {
		record(req)
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	stream := func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		cs, err := streamer(ctx, desc, cc, method, opts...)
		if err != nil {
			return cs, err
		}
		return settleRowReadStream{ClientStream: cs, onSend: record}, nil
	}
	client, err := emulator.Client(context.Background(), "spike",
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(unary)),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(stream)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}

	id := storetest.UniqueID("gwa-tag")
	if _, found, err := s.ReadSettleRow(context.Background(), id); err != nil || found {
		t.Fatalf("ReadSettleRow(%s): found=%v err=%v", id, found, err)
	}
	mu.Lock()
	defer mu.Unlock()
	if sqlCount != 0 {
		t.Fatalf("saw %d ExecuteSqlRequest calls, want 0", sqlCount)
	}
	if len(reads) != 1 {
		t.Fatalf("saw %d ReadRequest calls, want 1", len(reads))
	}
	req := reads[0]
	if req.GetTable() != "tr_gateway_authorization" {
		t.Fatalf("table = %q, want tr_gateway_authorization", req.GetTable())
	}
	if got := req.GetRequestOptions().GetRequestTag(); got != "fastpath-read-settle-row" {
		t.Fatalf("RequestTag = %q, want fastpath-read-settle-row", got)
	}
	if !req.GetTransaction().GetSingleUse().GetReadOnly().GetStrong() {
		t.Fatalf("transaction = %v, want single-use strong read", req.GetTransaction())
	}
	if !reflect.DeepEqual(req.GetColumns(), settleRowColumns) {
		t.Fatalf("columns = %v, want %v", req.GetColumns(), settleRowColumns)
	}
	keys := req.GetKeySet().GetKeys()
	if len(keys) != 1 || len(keys[0].GetValues()) != 1 || keys[0].GetValues()[0].GetStringValue() != id {
		t.Fatalf("key set = %v, want single key %q", req.GetKeySet(), id)
	}
}

func TestReadSettleRowAt(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()

	if _, found, err := s.ReadSettleRowAt(ctx, "", time.Now().UTC()); err == nil || found {
		t.Fatalf("empty id: found=%v err=%v, want error", found, err)
	}
	if _, found, err := s.ReadSettleRowAt(ctx, "gwa-zero-ts", time.Time{}); err == nil || found {
		t.Fatalf("zero timestamp: found=%v err=%v, want error", found, err)
	}

	id := storetest.UniqueID("gwa-at")
	createdAt := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	openTS, err := s.client.Apply(ctx, []*spanner.Mutation{
		spanner.InsertMap("tr_gateway_authorization", map[string]any{
			"authorization_id":       id,
			"workspace_id":           "ws-made-up",
			"key_hash":               "key-made-up",
			"model_id":               "lab/model-a",
			"provider":               "prov-a",
			"usage_type":             "Credits",
			"estimated_microdollars": int64(500),
			"settled":                false,
			"created_at":             createdAt,
			"payload":                `{"id":"` + id + `","settled":false}`,
			"lease_mark":             "settle,hb",
			"lease_id":               "lease-made-up",
		}),
	})
	if err != nil {
		t.Fatal(err)
	}

	settledTS, err := s.client.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: "UPDATE tr_gateway_authorization SET settled = true, " +
				"finalization_outcome = @out, finalized_cost_microdollars = @cost, " +
				"payload = @payload WHERE authorization_id = @id",
			Params: map[string]any{
				"id":      id,
				"out":     "settled",
				"cost":    int64(150),
				"payload": `{"id":"` + id + `","settled":true}`,
			},
		})
		return err
	})
	if err != nil {
		t.Fatal(err)
	}

	// Before the insert: not found.
	if got, found, err := s.ReadSettleRowAt(ctx, id, openTS.Add(-time.Microsecond)); err != nil || found || !reflect.DeepEqual(got, SettleRow{}) {
		t.Fatalf("before insert: got=%+v found=%v err=%v", got, found, err)
	}
	// At the insert and just before settlement: open row.
	for _, tc := range []struct {
		name string
		at   time.Time
	}{
		{"at_open_commit", openTS},
		{"before_settle_commit", settledTS.Add(-time.Microsecond)},
	} {
		got, found, err := s.ReadSettleRowAt(ctx, id, tc.at)
		if err != nil || !found {
			t.Fatalf("%s: found=%v err=%v", tc.name, found, err)
		}
		if got.Settled || got.FinalizationOutcome.Valid || got.Payload.StringVal != `{"id":"`+id+`","settled":false}` {
			t.Fatalf("%s: want open row, got %+v", tc.name, got)
		}
		if got.CreatedAt.Location() != time.UTC {
			t.Fatalf("%s: CreatedAt location = %v, want UTC", tc.name, got.CreatedAt.Location())
		}
	}
	// At settlement commit: settled row, matching strong read.
	gotAtSettle, found, err := s.ReadSettleRowAt(ctx, id, settledTS)
	if err != nil || !found {
		t.Fatalf("at settle commit: found=%v err=%v", found, err)
	}
	gotStrong, found, err := s.ReadSettleRow(ctx, id)
	if err != nil || !found {
		t.Fatalf("strong read: found=%v err=%v", found, err)
	}
	if !gotAtSettle.Settled || gotAtSettle.FinalizationOutcome != (spanner.NullString{StringVal: "settled", Valid: true}) ||
		gotAtSettle.FinalizedCostMicrodollars != (spanner.NullInt64{Int64: 150, Valid: true}) ||
		!reflect.DeepEqual(gotAtSettle, gotStrong) {
		t.Fatalf("at settle mismatch:\ngot:    %+v\nstrong: %+v", gotAtSettle, gotStrong)
	}
}

func TestReadSettleRowAtUsesOneExactTimestampTaggedPointRead(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	var mu sync.Mutex
	var reads []*spannerpb.ReadRequest
	var sqlCount int
	record := func(m any) {
		mu.Lock()
		defer mu.Unlock()
		switch r := m.(type) {
		case *spannerpb.ReadRequest:
			reads = append(reads, r)
		case *spannerpb.ExecuteSqlRequest:
			sqlCount++
		}
	}
	unary := func(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker,
		opts ...grpc.CallOption) error {
		record(req)
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	stream := func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		cs, err := streamer(ctx, desc, cc, method, opts...)
		if err != nil {
			return cs, err
		}
		return settleRowReadStream{ClientStream: cs, onSend: record}, nil
	}
	client, err := emulator.Client(context.Background(), "spike",
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(unary)),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(stream)))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	id := storetest.UniqueID("gwa-at-tag")
	createdAt := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	at, err := shared.Apply(ctx, []*spanner.Mutation{
		spanner.InsertMap("tr_gateway_authorization", map[string]any{
			"authorization_id":       id,
			"workspace_id":           "ws-made-up",
			"key_hash":               "key-made-up",
			"model_id":               "lab/model-a",
			"provider":               "prov-a",
			"usage_type":             "Credits",
			"estimated_microdollars": int64(500),
			"settled":                false,
			"created_at":             createdAt,
			"payload":                `{"id":"` + id + `","settled":false}`,
			"lease_mark":             "settle,hb",
			"lease_id":               "lease-made-up",
		}),
	})
	if err != nil {
		t.Fatal(err)
	}
	got, found, err := s.ReadSettleRowAt(ctx, id, at)
	if err != nil || !found || got.AuthorizationID != id {
		t.Fatalf("ReadSettleRowAt(%s, %v): got=%+v found=%v err=%v", id, at, got, found, err)
	}
	mu.Lock()
	defer mu.Unlock()
	if sqlCount != 0 {
		t.Fatalf("saw %d ExecuteSqlRequest calls, want 0", sqlCount)
	}
	if len(reads) != 1 {
		t.Fatalf("saw %d ReadRequest calls, want 1", len(reads))
	}
	req := reads[0]
	if req.GetTable() != "tr_gateway_authorization" {
		t.Fatalf("table = %q, want tr_gateway_authorization", req.GetTable())
	}
	if got := req.GetRequestOptions().GetRequestTag(); got != "fastpath-read-settle-row-at" {
		t.Fatalf("RequestTag = %q, want fastpath-read-settle-row-at", got)
	}
	ro := req.GetTransaction().GetSingleUse().GetReadOnly()
	if ro == nil || ro.GetStrong() || ro.GetReadTimestamp() == nil || !ro.GetReadTimestamp().AsTime().Equal(at) {
		t.Fatalf("transaction = %v, want single-use exact ReadTimestamp %v", req.GetTransaction(), at)
	}
	if !reflect.DeepEqual(req.GetColumns(), settleRowColumns) {
		t.Fatalf("columns = %v, want %v", req.GetColumns(), settleRowColumns)
	}
	keys := req.GetKeySet().GetKeys()
	if len(keys) != 1 || len(keys[0].GetValues()) != 1 || keys[0].GetValues()[0].GetStringValue() != id {
		t.Fatalf("key set = %v, want single key %q", req.GetKeySet(), id)
	}
}
