package store

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/structpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

var testDigestStd = []byte{
	0xfb, 0xff, 0xfe, 0x00, 0x01, 0x02, 0x03, 0x04,
	0x05, 0x06, 0x07, 0x08, 0x09, 0x0a, 0x0b, 0x0c,
	0x0d, 0x0e, 0x0f, 0x10, 0x11, 0x12, 0x13, 0x14,
	0x15, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x1b, 0x1c,
}

const testDigestStdB64 = "+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="

func TestDispositionDigestFromPackAndRecord(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	req := grantOf(seedWorkspace(t, 1000), 500)
	req.LeaseID = NewLeaseID()
	if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
		t.Fatalf("grant: %+v %v", got, err)
	}
	ref := LeaseRef{req.Workspace, req.LeaseID}
	mint := func() string {
		t.Helper()
		a, err := NewAuthorizationID(ref.LeaseID)
		if err != nil {
			t.Fatal(err)
		}
		return a
	}

	reapDigest := []byte{
		0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0x18,
		0x19, 0x1a, 0x1b, 0x1c, 0x1d, 0x1e, 0x1f, 0x20,
		0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28,
		0x29, 0x2a, 0x2b, 0x2c, 0x2d, 0x2e, 0x2f, 0x30,
	}
	reapDigestB64 := base64.StdEncoding.EncodeToString(reapDigest)

	aSettle := mint()
	aReap := mint()
	aRefund := mint()
	aRelease := mint()
	aUnseen := mint()
	badWorks := []struct {
		name string
		work string
	}{
		{"len_31", `{"v":1,"digest":"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGw=="}`},
		{"len_33", `{"v":1,"digest":"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwd"}`},
		{"bad_b64", `{"v":1,"digest":"!//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="}`},
		{"urlsafe", `{"v":1,"digest":"-__-AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="}`},
		{"unpadded", `{"v":1,"digest":"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw"}`},
		{"empty_str", `{"v":1,"digest":""}`},
		{"null_val", `{"v":1,"digest":null}`},
		{"int_val", `{"v":1,"digest":123}`},
		{"v2", `{"v":2,"digest":"` + testDigestStdB64 + `"}`},
		{"missing_v", `{"digest":"` + testDigestStdB64 + `"}`},
		{"null_work", `null`},
		{"array_work", `[]`},
	}

	winners := []Winner{
		{AuthorizationID: aSettle, Kind: "settle", Charge: 5, RecordID: "o1",
			Work: json.RawMessage(`{"v":1,"est":10,"digest":"` + testDigestStdB64 + `"}`)},
		{AuthorizationID: aReap, Kind: "reap", Charge: 4, RecordID: "o3",
			Work: json.RawMessage(`{"v":1,"est":10,"digest":"` + reapDigestB64 + `","snap":2}`)},
		{AuthorizationID: aRefund, Kind: "refund", Charge: 0, RecordID: "o4",
			Work: json.RawMessage(`{"v":1,"est":10,"digest":"` + testDigestStdB64 + `"}`)},
		{AuthorizationID: aRelease, Kind: "release", Charge: 0, RecordID: "o5",
			Work: json.RawMessage(`{"v":1,"est":10,"digest":"` + testDigestStdB64 + `"}`)},
	}
	badAuths := make([]string, len(badWorks))
	for i, bw := range badWorks {
		badAuths[i] = mint()
		winners = append(winners, Winner{
			AuthorizationID: badAuths[i], Kind: "settle", Charge: 1,
			RecordID: fmt.Sprintf("o%d", 10+i), Work: json.RawMessage(bw.work),
		})
	}
	money := []MoneyOp{Book(5, 0), Book(4, 0)}
	for range badWorks {
		money = append(money, Book(1, 0))
	}
	commitOne(t, s, CommitRequest{Ref: ref, AppliedSeq: 50, Money: money, Winners: winners})

	if d, err := s.Disposition(ctx, aSettle); err != nil || d.From != "winner" || d.Outcome != "settled" || !bytes.Equal(d.Digest, testDigestStd) {
		t.Fatalf("settle from pack: %+v %v", d, err)
	}
	if d, err := s.Disposition(ctx, aReap); err != nil || d.From != "winner" || d.Outcome != "reaped_snapshot" || !bytes.Equal(d.Digest, reapDigest) {
		t.Fatalf("reap from pack: %+v %v", d, err)
	}
	if d, err := s.Disposition(ctx, aRefund); err != nil || d.Outcome != "refunded" || d.Digest != nil {
		t.Fatalf("refund from pack: %+v %v", d, err)
	}
	if d, err := s.Disposition(ctx, aRelease); err != nil || d.Outcome != "released" || d.Digest != nil {
		t.Fatalf("release from pack: %+v %v", d, err)
	}
	if d, err := s.Disposition(ctx, aUnseen); err != nil || d.Outcome != "pending" || d.Digest != nil {
		t.Fatalf("pending: %+v %v", d, err)
	}
	for i, bw := range badWorks {
		if d, err := s.Disposition(ctx, badAuths[i]); err != nil || d.From != "winner" || d.Outcome != "settled" || d.Digest != nil {
			t.Errorf("malformed settle work %s: %+v %v", bw.name, d, err)
		}
	}

	execLease(t, ref, closeIt)
	if d, err := s.Disposition(ctx, aUnseen); err != nil || d.Outcome != "released" || d.From != "closed" || d.Digest != nil {
		t.Fatalf("closed-auditor released: %+v %v", d, err)
	}

	// Remove the lease and its packs; Disposition reads tr_lease_record.
	execLease(t, ref, `DELETE FROM tr_lease_winners WHERE workspace_id = @w AND lease_id = @l`)
	execLease(t, ref, `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`)

	rSettled := mint()
	rReap := mint()
	rRefund := mint()
	rRelease := mint()
	rNull := mint()
	rShort := mint()
	reapBody := []byte(fmt.Sprintf(`{"v":1,"lease":%q,"a":%q,"est":10,"charge":0,"at":"2026-10-08T12:00:00Z"}`, ref.LeaseID, rReap))
	reapBodySum := sha256.Sum256(reapBody)
	if err := s.WriteRecords(ctx, []LeaseRecord{
		{AuthorizationID: rSettled, Kind: "generation", Ref: ref, Outcome: "settled", Cost: spanner.NullInt64{Int64: 5, Valid: true}, WinnerDigest: testDigestStd, Body: []byte(`{}`)},
		{AuthorizationID: rReap, Kind: "generation", Ref: ref, Outcome: "reaped_snapshot", Cost: spanner.NullInt64{Int64: 0, Valid: true}, WinnerDigest: reapBodySum[:], Body: reapBody},
		{AuthorizationID: rRefund, Kind: "disposition", Ref: ref, Outcome: "refunded", Cost: spanner.NullInt64{Int64: 0, Valid: true}, WinnerDigest: testDigestStd, Body: []byte(`{}`)},
		{AuthorizationID: rRelease, Kind: "disposition", Ref: ref, Outcome: "released", Cost: spanner.NullInt64{Int64: 0, Valid: true}, WinnerDigest: testDigestStd, Body: []byte(`{}`)},
		{AuthorizationID: rNull, Kind: "generation", Ref: ref, Outcome: "settled", Cost: spanner.NullInt64{Int64: 5, Valid: true}, Body: []byte(`{}`)},
		{AuthorizationID: rShort, Kind: "generation", Ref: ref, Outcome: "settled", Cost: spanner.NullInt64{Int64: 5, Valid: true}, WinnerDigest: make([]byte, 31), Body: []byte(`{}`)},
	}); err != nil {
		t.Fatal(err)
	}
	for name, read := range map[string]func(context.Context, string) (Disposition, error){
		"Disposition": s.Disposition, "WrittenDisposition": s.WrittenDisposition,
	} {
		if d, err := read(ctx, rSettled); err != nil || d.From != "record" || d.Outcome != "settled" || !bytes.Equal(d.Digest, testDigestStd) {
			t.Fatalf("settled from record, %s: %+v %v", name, d, err)
		}
	}
	if d, err := s.Disposition(ctx, rReap); err != nil || d.From != "record" || d.Outcome != "reaped_snapshot" || !bytes.Equal(d.Digest, reapBodySum[:]) {
		t.Fatalf("reap from record: %+v %v", d, err)
	}
	for name, a := range map[string]string{
		"refund": rRefund, "release": rRelease, "null_digest": rNull, "short_digest": rShort,
	} {
		if d, err := s.Disposition(ctx, a); err != nil || d.From != "record" || d.Digest != nil {
			t.Errorf("record %s: %+v %v", name, d, err)
		}
	}
}

func TestDispositionDigestAddsNoRead(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	fake, client := storetest.StartFakeSpanner(t)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	leaseID := NewLeaseID()
	ref := LeaseRef{Workspace: "ws-d", LeaseID: leaseID}
	auth, _ := NewAuthorizationID(leaseID)

	leasePresent := true
	var packBody []byte
	var recOutcome string
	var recDigest []byte
	var recBody []byte
	var sqls []string

	fake.SetHandlers(storetest.FakeHandlers{
		StreamingRead: func(req *sppb.ReadRequest, _ sppb.Spanner_StreamingReadServer) error {
			return status.Errorf(codes.InvalidArgument, "unexpected StreamingRead on %s", req.GetTable())
		},
		ExecuteStreamingSql: func(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
			sql := req.GetSql()
			sqls = append(sqls, sql)
			meta := fake.BeginMetadata(req.GetTransaction(), nil)
			switch {
			case strings.Contains(sql, "FROM tr_lease@{FORCE_INDEX=tr_lease_by_id}"):
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("workspace_id", sppb.TypeCode_STRING),
					storetest.Field("state", sppb.TypeCode_STRING),
					storetest.Field("close_kind", sppb.TypeCode_STRING),
				}}
				var rows [][]*structpb.Value
				if leasePresent {
					rows = append(rows, []*structpb.Value{storetest.StrVal(ref.Workspace), storetest.StrVal("draining"), storetest.NullVal()})
				}
				return storetest.SendRows(stream, meta, rows, nil)
			case strings.Contains(sql, "FROM tr_lease_winners"):
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("commit_version", sppb.TypeCode_INT64),
					storetest.Field("pack", sppb.TypeCode_BYTES),
					storetest.Field("winner_count", sppb.TypeCode_INT64),
					storetest.Field("work_done_at", sppb.TypeCode_TIMESTAMP),
				}}
				return storetest.SendRows(stream, meta, [][]*structpb.Value{{
					storetest.Int64Val(1), storetest.BytesVal(packBody), storetest.Int64Val(1), storetest.NullVal(),
				}}, nil)
			case strings.Contains(sql, "FROM tr_lease_record"):
				meta.RowType = &sppb.StructType{Fields: []*sppb.StructType_Field{
					storetest.Field("kind", sppb.TypeCode_STRING),
					storetest.Field("lease_id", sppb.TypeCode_STRING),
					storetest.Field("outcome", sppb.TypeCode_STRING),
					storetest.Field("cost", sppb.TypeCode_INT64),
					storetest.Field("winner_digest", sppb.TypeCode_BYTES),
					storetest.Field("body", sppb.TypeCode_BYTES),
				}}
				var rows [][]*structpb.Value
				if recOutcome != "" {
					rows = append(rows, []*structpb.Value{
						storetest.StrVal("generation"), storetest.StrVal(leaseID), storetest.StrVal(recOutcome),
						storetest.Int64Val(0), nullBytesVal(recDigest), nullBytesVal(recBody),
					})
				}
				return storetest.SendRows(stream, meta, rows, nil)
			default:
				return status.Errorf(codes.InvalidArgument, "unexpected SQL: %s", sql)
			}
		},
	})

	// Pack hit: exactly 2 SQL queries (tr_lease + tr_lease_winners) and 0 Read RPCs.
	packBody = fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"settle","charge":5,"record_id":"o1","work":{"v":1,"digest":%q}}]}`, auth, testDigestStdB64)
	sqls = nil
	fake.Reset()
	if d, err := s.Disposition(ctx, auth); err != nil || d.From != "winner" || d.Outcome != "settled" || !bytes.Equal(d.Digest, testDigestStd) {
		t.Fatalf("pack hit: %+v %v", d, err)
	}
	if len(sqls) != 2 || len(fake.Reads()) != 0 {
		t.Fatalf("pack hit ran %d SQL and %d reads, want 2 and 0", len(sqls), len(fake.Reads()))
	}

	// Reap pack hit returns digest; refund/release return nil even when work carries digest.
	packBody = fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":"reap","charge":4,"record_id":"o3","work":{"v":1,"est":10,"digest":%q,"snap":2}}]}`, auth, testDigestStdB64)
	if d, err := s.Disposition(ctx, auth); err != nil || d.Outcome != "reaped_snapshot" || !bytes.Equal(d.Digest, testDigestStd) {
		t.Fatalf("reap pack hit: %+v %v", d, err)
	}
	for _, kind := range []string{"refund", "release"} {
		packBody = fmt.Appendf(nil, `{"v":1,"winners":[{"a":%q,"kind":%q,"charge":0,"record_id":"o4","work":{"v":1,"digest":%q}}]}`, auth, kind, testDigestStdB64)
		if d, err := s.Disposition(ctx, auth); err != nil || d.Digest != nil {
			t.Errorf("%s pack hit: %+v %v", kind, d, err)
		}
	}

	// Malformed settle work in a pack never fails Disposition; it leaves Digest nil.
	rawFF := append([]byte(`{"v":1,"digest":"`), 0xff)
	rawFF = append(rawFF, []byte(`"}`)...)
	for name, work := range map[string][]byte{
		"len_31":     []byte(`{"v":1,"digest":"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGw=="}`),
		"len_33":     []byte(`{"v":1,"digest":"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwd"}`),
		"urlsafe":    []byte(`{"v":1,"digest":"-__-AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw="}`),
		"unpadded":   []byte(`{"v":1,"digest":"+//+AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxw"}`),
		"empty":      []byte(`{"v":1,"digest":""}`),
		"null_val":   []byte(`{"v":1,"digest":null}`),
		"int_val":    []byte(`{"v":1,"digest":123}`),
		"v2":         []byte(`{"v":2,"digest":"` + testDigestStdB64 + `"}`),
		"missing_v":  []byte(`{"digest":"` + testDigestStdB64 + `"}`),
		"null_work":  []byte(`null`),
		"array_work": []byte(`[]`),
		"raw_ff":     rawFF,
		"numbers":    []byte(`{"v":1,"digest":[` + strings.TrimSuffix(strings.Repeat("7,", 32), ",") + `]}`),
		"twice":      []byte(`{"v":1,"digest":"` + testDigestStdB64 + `","digest":"` + testDigestStdB64 + `"}`),
		"wrong_case": []byte(`{"v":1,"Digest":"` + testDigestStdB64 + `"}`),
		"other_case": []byte(`{"v":1,"digest":"` + testDigestStdB64 + `","Digest":"` + testDigestStdB64 + `"}`),
	} {
		var buf bytes.Buffer
		fmt.Fprintf(&buf, `{"v":1,"winners":[{"a":%q,"kind":"settle","charge":5,"record_id":"o1","work":`, auth)
		buf.Write(work)
		buf.WriteString(`}]}`)
		packBody = buf.Bytes()
		if d, err := s.Disposition(ctx, auth); err != nil || d.Outcome != "settled" || d.Digest != nil {
			t.Errorf("malformed settle work %s: %+v %v", name, d, err)
		}
	}

	// Lease gone -> record hit: exactly 2 SQL queries (tr_lease + tr_lease_record) and 0 Read RPCs.
	leasePresent = false
	recOutcome = "settled"
	recDigest = testDigestStd
	sqls = nil
	fake.Reset()
	if d, err := s.Disposition(ctx, auth); err != nil || d.From != "record" || d.Outcome != "settled" || !bytes.Equal(d.Digest, testDigestStd) {
		t.Fatalf("record hit: %+v %v", d, err)
	}
	if len(sqls) != 2 || len(fake.Reads()) != 0 {
		t.Fatalf("record hit ran %d SQL and %d reads, want 2 and 0", len(sqls), len(fake.Reads()))
	}
	reapBody := fmt.Appendf(nil, `{"v":1,"lease":%q,"a":%q,"est":10,"charge":0,"at":"2026-10-08T12:00:00Z"}`, leaseID, auth)
	reapSum := sha256.Sum256(reapBody)
	recOutcome, recDigest, recBody = "reaped_snapshot", reapSum[:], reapBody
	if d, err := s.Disposition(ctx, auth); err != nil || d.From != "record" || !bytes.Equal(d.Digest, reapSum[:]) {
		t.Fatalf("reap record hit: %+v %v", d, err)
	}
	recBody = nil
	for name, tc := range map[string]struct {
		outcome string
		digest  []byte
	}{
		"refund":  {"refunded", testDigestStd},
		"release": {"released", testDigestStd},
		"null":    {"settled", nil},
		"short":   {"settled", make([]byte, 31)},
	} {
		recOutcome, recDigest = tc.outcome, tc.digest
		if d, err := s.Disposition(ctx, auth); err != nil || d.From != "record" || d.Digest != nil {
			t.Errorf("record %s: %+v %v", name, d, err)
		}
	}
}
