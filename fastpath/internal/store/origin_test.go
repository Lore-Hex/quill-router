package store

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

type stagedRPCLog struct {
	mu      sync.Mutex
	reads   []*spannerpb.ReadRequest
	sqls    []*spannerpb.ExecuteSqlRequest
	commits int
}

func newInstrumentedStore(t *testing.T) (*Store, *spanner.Client, *stagedRPCLog) {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	log := &stagedRPCLog{}
	begin := func(o *spannerpb.TransactionOptions) {
		if o.GetReadWrite() != nil {
			log.reads, log.sqls, log.commits = nil, nil, 0
		}
	}
	record := func(m any) {
		log.mu.Lock()
		defer log.mu.Unlock()
		switch r := m.(type) {
		case *spannerpb.BeginTransactionRequest:
			begin(r.GetOptions())
		case *spannerpb.ReadRequest:
			begin(r.GetTransaction().GetBegin())
			log.reads = append(log.reads, r)
		case *spannerpb.ExecuteSqlRequest:
			begin(r.GetTransaction().GetBegin())
			log.sqls = append(log.sqls, r)
		case *spannerpb.CommitRequest:
			log.commits++
		}
	}
	unary := func(ctx context.Context, method string, req, reply any, cc *grpc.ClientConn, invoker grpc.UnaryInvoker,
		opts ...grpc.CallOption) error {
		record(req)
		return invoker(ctx, method, req, reply, cc, opts...)
	}
	stream := func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		st, err := streamer(ctx, desc, cc, method, opts...)
		if err != nil {
			return st, err
		}
		return &appendCallStream{ClientStream: st, record: record}, nil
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
	return s, client, log
}

func (l *stagedRPCLog) reset() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.reads, l.sqls, l.commits = nil, nil, 0
}

func readStagedOrigins(t *testing.T, client *spanner.Client, auth string, digest []byte) []string {
	t.Helper()
	row, err := client.Single().ReadRow(context.Background(), "tr_lease_staged",
		spanner.Key{auth, digest}, []string{"origins"})
	if err != nil {
		t.Fatalf("read origins(%s): %v", auth, err)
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
		if !v.Valid {
			t.Fatalf("NULL element in origins at %d", i)
		}
		out[i] = v.StringVal
	}
	return out
}

func TestStageRecordsOriginsAndCallCount(t *testing.T) {
	s, client, log := newInstrumentedStore(t)
	ctx := context.Background()
	live := wonLease(t, s)
	retired := wonLease(t, s)
	if _, err := client.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_lease",
		[]string{"workspace_id", "lease_id", "retire_at"},
		[]any{retired.Workspace, retired.LeaseID, time.Now().UTC()})}); err != nil {
		t.Fatal(err)
	}
	missing := LeaseRef{live.Workspace, NewLeaseID()}
	ts := time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC)

	mint := func(ref LeaseRef) string {
		t.Helper()
		a, err := NewAuthorizationID(ref.LeaseID)
		if err != nil {
			t.Fatal(err)
		}
		return a
	}
	rec := func(ref LeaseRef, auth, digest, msgID, origin string) StagedRecord {
		return StagedRecord{
			AuthorizationID: auth,
			Digest:          []byte(digest),
			Ref:             ref,
			Body:            []byte("body-" + digest),
			MessageID:       msgID,
			PublishTime:     ts,
			Origin:          origin,
		}
	}

	// 1. Batch with no origins: zero reads of tr_lease_staged, 1 read of tr_lease, 1 commit, 0 SQL.
	aNone := mint(live)
	log.reset()
	if errs, err := s.StageRecords(ctx, []StagedRecord{rec(live, aNone, "d-none", "m1", "")}); err != nil || errs[0] != nil {
		t.Fatalf("stage none: %v %v", errs, err)
	}
	log.mu.Lock()
	if len(log.reads) != 1 || log.reads[0].GetTable() != "tr_lease" || len(log.sqls) != 0 || log.commits != 1 {
		t.Fatalf("no-origin batch RPCs: reads=%d sqls=%d commits=%d", len(log.reads), len(log.sqls), log.commits)
	}
	log.mu.Unlock()
	if got := readStagedOrigins(t, client, aNone, []byte("d-none")); got != nil {
		t.Fatalf("no-origin origins = %v, want nil", got)
	}

	// 2. One with origin after one with none.
	if errs, err := s.StageRecords(ctx, []StagedRecord{rec(live, aNone, "d-none", "m2", "edge")}); err != nil || errs[0] != nil {
		t.Fatalf("stage edge after none: %v %v", errs, err)
	}
	if got := readStagedOrigins(t, client, aNone, []byte("d-none")); !slices.Equal(got, []string{"edge"}) {
		t.Fatalf("after edge: %v, want [edge]", got)
	}

	// 3. First message with origin, second with another, same origin twice, then none after one.
	aSeq := mint(live)
	for _, step := range []struct {
		msg    string
		origin string
		want   []string
	}{
		{"m1", "async_v1", []string{"async_v1"}},
		{"m2", "sync", []string{"async_v1", "sync"}},
		{"m3", "async_v1", []string{"async_v1", "sync"}},
		{"m4", "sync", []string{"async_v1", "sync"}},
		{"m5", "", []string{"async_v1", "sync"}},
	} {
		log.reset()
		if errs, err := s.StageRecords(ctx, []StagedRecord{rec(live, aSeq, "d-seq", step.msg, step.origin)}); err != nil || errs[0] != nil {
			t.Fatalf("%s (%q): %v %v", step.msg, step.origin, errs, err)
		}
		if step.origin == "" {
			log.mu.Lock()
			if len(log.reads) != 1 || log.reads[0].GetTable() != "tr_lease" {
				t.Fatalf("empty origin after existing read %d tables", len(log.reads))
			}
			log.mu.Unlock()
		}
		if got := readStagedOrigins(t, client, aSeq, []byte("d-seq")); !slices.Equal(got, step.want) {
			t.Fatalf("%s (%q): got %v, want %v", step.msg, step.origin, got, step.want)
		}
	}

	// 3b. A record is named by its authorization and its digest, both.
	aOther := mint(live)
	if errs, err := s.StageRecords(ctx, []StagedRecord{rec(live, aSeq, "d-seq-2", "m6", "edge"),
		rec(live, aOther, "d-seq", "m7", "drain")}); err != nil || errs[0] != nil || errs[1] != nil {
		t.Fatalf("stage the neighbours: %v %v", errs, err)
	}
	if errs, err := s.StageRecords(ctx, []StagedRecord{rec(live, aSeq, "d-seq", "m8", "older"),
		rec(live, aSeq, "d-seq-2", "m9", "older"), rec(live, aOther, "d-seq", "m10", "older")}); err != nil ||
		errs[0] != nil || errs[1] != nil || errs[2] != nil {
		t.Fatalf("stage the three: %v %v", errs, err)
	}
	for _, r := range []struct {
		auth, digest string
		want         []string
	}{
		{aSeq, "d-seq", []string{"async_v1", "sync", "older"}},
		{aSeq, "d-seq-2", []string{"edge", "older"}},
		{aOther, "d-seq", []string{"drain", "older"}},
	} {
		if got := readStagedOrigins(t, client, r.auth, []byte(r.digest)); !slices.Equal(got, r.want) {
			t.Fatalf("%s %s: origins %v, want %v", r.auth, r.digest, got, r.want)
		}
	}

	// 4. Two in one batch (different origins, duplicate origin, and mixed with empty in both orders),
	// plus another key with no origin that must NOT be read from tr_lease_staged,
	// plus a retired lease and a missing lease whose keys must NOT be read.
	aBatch := mint(live)
	aOrder1 := mint(live)
	aOrder2 := mint(live)
	aUntouched := mint(live)
	aRet := mint(retired)
	aMiss := mint(missing)
	if errs, err := s.StageRecords(ctx, []StagedRecord{rec(live, aUntouched, "du", "mu0", "drain")}); err != nil || errs[0] != nil {
		t.Fatal(errs, err)
	}
	log.reset()
	batch := []StagedRecord{
		rec(live, aBatch, "db", "mb1", "older"),
		rec(live, aBatch, "db", "mb2", "sync"),
		rec(live, aBatch, "db", "mb3", "older"),
		rec(live, aOrder1, "do1", "mo1", "async_v1"),
		rec(live, aOrder1, "do1", "mo2", ""),
		rec(live, aOrder2, "do2", "mo3", ""),
		rec(live, aOrder2, "do2", "mo4", "edge"),
		rec(live, aUntouched, "du", "mu1", ""),
		rec(retired, aRet, "dr", "mr1", "sync"),
		rec(missing, aMiss, "dm", "mm1", "sync"),
		rec(live, aBatch, "db-bad", "mbad", "BAD-ORIGIN"),
	}
	errs, err := s.StageRecords(ctx, batch)
	if err != nil {
		t.Fatal(err)
	}
	for i := range 8 {
		if errs[i] != nil {
			t.Fatalf("batch[%d]: %v", i, errs[i])
		}
	}
	if !errors.Is(errs[8], ErrRetired) || !errors.Is(errs[9], ErrNoLease) || errs[10] == nil {
		t.Fatalf("batch errors[8..10] = %v", errs[8:])
	}

	// Capture tr_lease_staged reads before calling readStagedOrigins on the same client.
	log.mu.Lock()
	var stagedReads []*spannerpb.ReadRequest
	for _, r := range log.reads {
		if r.GetTable() == "tr_lease_staged" {
			stagedReads = append(stagedReads, r)
		}
	}
	log.mu.Unlock()
	if got := readStagedOrigins(t, client, aBatch, []byte("db")); !slices.Equal(got, []string{"older", "sync"}) {
		t.Fatalf("aBatch origins = %v, want [older sync]", got)
	}
	if got := readStagedOrigins(t, client, aOrder1, []byte("do1")); !slices.Equal(got, []string{"async_v1"}) {
		t.Fatalf("aOrder1 origins = %v, want [async_v1]", got)
	}
	if got := readStagedOrigins(t, client, aOrder2, []byte("do2")); !slices.Equal(got, []string{"edge"}) {
		t.Fatalf("aOrder2 origins = %v, want [edge]", got)
	}
	if got := readStagedOrigins(t, client, aUntouched, []byte("du")); !slices.Equal(got, []string{"drain"}) {
		t.Fatalf("aUntouched origins = %v, want [drain]", got)
	}

	// Verify the tr_lease_staged read: inside the RW txn, full PK point keys, only key + origins,
	// deduplicated to the 3 eligible records with origins (never aUntouched, aRet, aMiss, or body).
	if len(stagedReads) != 1 {
		t.Fatalf("tr_lease_staged reads = %d, want 1", len(stagedReads))
	}
	sr := stagedReads[0]
	if sr.GetTransaction().GetId() == nil && sr.GetTransaction().GetBegin().GetReadWrite() == nil {
		t.Fatalf("tr_lease_staged read outside RW txn: %v", sr.GetTransaction())
	}
	if got := sr.GetRequestOptions().GetRequestTag(); got != stagingTag {
		t.Fatalf("request tag = %q, want %q", got, stagingTag)
	}
	wantCols := []string{"authorization_id", "record_digest", "origins"}
	if !slices.Equal(sr.GetColumns(), wantCols) {
		t.Fatalf("columns = %v, want %v", sr.GetColumns(), wantCols)
	}
	if len(sr.GetKeySet().GetRanges()) != 0 {
		t.Fatalf("expected point keys only, got ranges %v", sr.GetKeySet().GetRanges())
	}
	var gotKeys []string
	for _, k := range sr.GetKeySet().GetKeys() {
		vals := k.GetValues()
		if len(vals) != 2 {
			t.Fatalf("key length %d, want 2", len(vals))
		}
		gotKeys = append(gotKeys, vals[0].GetStringValue()+"|"+vals[1].GetStringValue())
	}
	wantKeys := []string{
		aBatch + "|" + base64.StdEncoding.EncodeToString([]byte("db")),
		aOrder1 + "|" + base64.StdEncoding.EncodeToString([]byte("do1")),
		aOrder2 + "|" + base64.StdEncoding.EncodeToString([]byte("do2")),
	}
	if !slices.Equal(gotKeys, wantKeys) {
		t.Fatalf("read keys = %v, want %v", gotKeys, wantKeys)
	}
}

// Two stagers have the same record from two origins at once. The one whose
// commit is aborted reads the other's origin again, and keeps it.
func TestAStageThatLosesToAnotherKeepsBothOrigins(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	rival, client, _ := newInstrumentedStore(t)
	ref := wonLease(t, rival)
	auth, err := NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	stage := func(ctx context.Context, s *Store, origin string) error {
		errs, err := s.StageRecords(ctx, []StagedRecord{{AuthorizationID: auth, Digest: []byte("d"), Ref: ref,
			Body: []byte("body"), MessageID: "m-" + origin, PublishTime: time.Now().UTC(), Origin: origin}})
		return errors.Join(append(errs, err)...)
	}
	s, commits := abortedOnce(t, func(ctx context.Context) {
		if err := stage(ctx, rival, "edge"); err != nil {
			t.Errorf("the other stage: %v", err)
		}
	})
	if err := stage(context.Background(), s, "drain"); err != nil {
		t.Fatal(err)
	}
	if n := commits.Load(); n < 2 {
		t.Fatalf("%d commits, want the one aborted and a retry", n)
	}
	if got := readStagedOrigins(t, client, auth, []byte("d")); !slices.Equal(got, []string{"edge", "drain"}) {
		t.Fatalf("origins = %v, want [edge drain]", got)
	}
}

// What no writer could have stated is dropped whole.
func TestADrainRowsOrigin(t *testing.T) {
	at := func(s int) spanner.NullTime {
		return spanner.NullTime{Time: time.Date(2026, 10, 8, 12, 0, s, 0, time.UTC), Valid: true}
	}
	zero := spanner.NullTime{Valid: true}
	origin := spanner.NullString{StringVal: "edge", Valid: true}
	for name, tc := range map[string]struct {
		row  DrainRow
		want record.SettleOrigin
	}{
		"none":            {DrainRow{}, record.SettleOrigin{}},
		"an origin":       {DrainRow{Origin: origin}, record.SettleOrigin{Origin: "edge"}},
		"all three":       {DrainRow{Origin: origin, PublishBegan: at(1), PublishAcked: at(2)}, record.SettleOrigin{Origin: "edge", PublishBegan: at(1).Time, PublishAcked: at(2).Time}},
		"a bad origin":    {DrainRow{Origin: spanner.NullString{StringVal: "EDGE", Valid: true}}, record.SettleOrigin{}},
		"began alone":     {DrainRow{Origin: origin, PublishBegan: at(1)}, record.SettleOrigin{}},
		"acked alone":     {DrainRow{Origin: origin, PublishAcked: at(1)}, record.SettleOrigin{}},
		"backwards":       {DrainRow{Origin: origin, PublishBegan: at(2), PublishAcked: at(1)}, record.SettleOrigin{}},
		"zero and NULL":   {DrainRow{Origin: origin, PublishBegan: zero}, record.SettleOrigin{}},
		"NULL and zero":   {DrainRow{Origin: origin, PublishAcked: zero}, record.SettleOrigin{}},
		"zero and zero":   {DrainRow{Origin: origin, PublishBegan: zero, PublishAcked: zero}, record.SettleOrigin{}},
		"zero and a time": {DrainRow{Origin: origin, PublishBegan: zero, PublishAcked: at(1)}, record.SettleOrigin{}},
	} {
		if got := tc.row.SettleOrigin(); got != tc.want {
			t.Errorf("%s: %+v, want %+v", name, got, tc.want)
		}
	}
}

func TestAppendOriginAndRetryIdempotency(t *testing.T) {
	s, _, log := newInstrumentedStore(t)
	ctx := context.Background()
	ref := grantLease(t, s, 50, 100)
	began1 := time.Date(2026, 10, 8, 12, 0, 1, 100_000_000, time.UTC)
	acked1 := time.Date(2026, 10, 8, 12, 0, 1, 400_000_000, time.UTC)
	began2 := time.Date(2026, 10, 8, 12, 0, 5, 0, time.UTC)
	acked2 := time.Date(2026, 10, 8, 12, 0, 6, 0, time.UTC)

	first := terminal(ref, "a1", "r1", 15, 10)
	first.Origin, first.PublishBegan, first.PublishAcked = "async_v1", began1, acked1
	res1 := appendOK(t, s, first)

	// Retry with the same RecordID and a different origin and interval keeps the first and writes nothing.
	retry := terminal(ref, "a1", "r1", 15, 10)
	retry.Origin, retry.PublishBegan, retry.PublishAcked = "sync", began2, acked2
	log.reset()
	res2 := appendOK(t, s, retry)
	if !res2.HadRow || res2.Raise != res1.Raise || !res2.CommitTS.Equal(res1.CommitTS) {
		t.Fatalf("retry result = %+v, first = %+v", res2, res1)
	}
	log.mu.Lock()
	if len(log.sqls) != 0 {
		t.Fatalf("retry executed %d SQL statements, want 0", len(log.sqls))
	}
	log.mu.Unlock()

	// Settle without origin/interval leaves the three columns NULL.
	plain := terminal(ref, "a2", "r2", 8, 10)
	appendOK(t, s, plain)

	for _, name := range []string{"since", "hold"} {
		var rows []DrainRow
		var err error
		if name == "since" {
			rows, _, err = s.ReadDrainSince(ctx, ref, time.Time{})
		} else {
			rows, _, err = s.ReadHoldDrainRows(ctx, ref, "a1")
		}
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		var r1 *DrainRow
		var r2 *DrainRow
		for i := range rows {
			switch rows[i].RecordID {
			case "r1":
				r1 = &rows[i]
			case "r2":
				r2 = &rows[i]
			}
		}
		if r1 == nil || !r1.Origin.Valid || r1.Origin.StringVal != "async_v1" ||
			!r1.PublishBegan.Valid || !r1.PublishBegan.Time.Equal(began1) ||
			!r1.PublishAcked.Valid || !r1.PublishAcked.Time.Equal(acked1) {
			t.Fatalf("%s r1 = %+v, want async_v1 [%v, %v]", name, r1, began1, acked1)
		}
		if name == "since" && (r2 == nil || r2.Origin.Valid || r2.PublishBegan.Valid || r2.PublishAcked.Valid) {
			t.Fatalf("%s r2 = %+v, want NULL origin and interval", name, r2)
		}
	}

	// Refusals: refund with any of the three, settle with invalid origin or interval.
	plus2 := time.FixedZone("UTC+2", 2*3600)
	refTerm := DrainTerminal{Ref: ref, AuthorizationID: "ar", RecordID: "rr", Kind: "refund",
		Estimate: 10, Money: []byte(`{"cost":0}`), Cause: "test"}
	badCases := map[string]DrainTerminal{
		"refund with origin":   func(d DrainTerminal) DrainTerminal { d.Origin = "sync"; return d }(refTerm),
		"refund with interval": func(d DrainTerminal) DrainTerminal { d.PublishBegan, d.PublishAcked = began1, acked1; return d }(refTerm),
		"bad origin":           func(d DrainTerminal) DrainTerminal { d.Origin = "BAD"; return d }(plain),
		"long origin":          func(d DrainTerminal) DrainTerminal { d.Origin = strings.Repeat("a", 33); return d }(plain),
		"only began":           func(d DrainTerminal) DrainTerminal { d.PublishBegan = began1; return d }(plain),
		"only acked":           func(d DrainTerminal) DrainTerminal { d.PublishAcked = acked1; return d }(plain),
		"acked < began":        func(d DrainTerminal) DrainTerminal { d.PublishBegan, d.PublishAcked = acked1, began1; return d }(plain),
		"non-UTC": func(d DrainTerminal) DrainTerminal {
			d.PublishBegan, d.PublishAcked = began1.In(plus2), acked1
			return d
		}(plain),
	}
	for name, d := range badCases {
		if _, err := s.Append(ctx, d); err == nil {
			t.Errorf("%s: Append succeeded, want error", name)
		}
	}
}

func TestDispositionReadsDigestFromPackWithOriginFields(t *testing.T) {
	s := spikeStore(t)
	ctx := context.Background()
	req := grantOf(seedWorkspace(t, 100), 30)
	req.LeaseID = NewLeaseID()
	if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
		t.Fatalf("grant: %+v %v", got, err)
	}
	ref := LeaseRef{req.Workspace, req.LeaseID}
	a, err := NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	work := json.RawMessage(`{"v":1,"est":10,"digest":"` + testDigestStdB64 + `",` +
		`"origin":"async_v1","began":"2026-10-08T12:00:01.125Z","acked":"2026-10-08T12:00:01.375Z"}`)
	commitOne(t, s, CommitRequest{
		Ref:        ref,
		AppliedSeq: 1,
		Money:      []MoneyOp{Book(7, 0)},
		Winners:    []Winner{{AuthorizationID: a, Kind: "settle", Charge: 7, RecordID: "o1", Work: work}},
	})
	d, err := s.Disposition(ctx, a)
	if err != nil || d.From != "winner" || d.Outcome != "settled" || !bytes.Equal(d.Digest, testDigestStd) {
		t.Fatalf("Disposition = %+v %v, want digest %x", d, err, testDigestStd)
	}
	packs, _, err := s.LoadWinners(ctx, ref)
	if err != nil || len(packs) != 1 || len(packs[0].Winners) != 1 || string(packs[0].Winners[0].Work) != string(work) {
		t.Fatalf("LoadWinners = %+v %v, want raw work %s", packs, err, work)
	}
}
