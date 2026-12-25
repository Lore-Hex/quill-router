package main

import (
	"bytes"
	"compress/flate"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	monitoring "cloud.google.com/go/monitoring/apiv3/v2"
	"cloud.google.com/go/monitoring/apiv3/v2/monitoringpb"
	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"

	"github.com/Lore-Hex/quill-router/fastpath/internal/archive"
	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

const refillTestDB = "projects/test-proj/instances/test-inst/databases/test-db"

const refillTestAvroSchema = `{
  "type": "record",
  "name": "PubsubMessageWithMetadata",
  "namespace": "com.google.pubsub",
  "fields": [
    {"name": "subscription_name", "type": "string"},
    {"name": "message_id", "type": "string"},
    {"name": "publish_time", "type": {"type": "long", "logicalType": "timestamp-micros"}},
    {"name": "attributes", "type": {"type": "map", "values": "string"}},
    {"name": "data", "type": "bytes"}
  ]
}`

type testAvroMsg struct {
	id          string
	orderingKey string
	publishTime time.Time
	data        []byte
}

func appendAvroLong(dst []byte, n int64) []byte {
	u := uint64((n << 1) ^ (n >> 63))
	for u >= 0x80 {
		dst = append(dst, byte(u&0x7f)|0x80)
		u >>= 7
	}
	return append(dst, byte(u))
}

func appendAvroBytes(dst, b []byte) []byte {
	dst = appendAvroLong(dst, int64(len(b)))
	return append(dst, b...)
}

func appendAvroString(dst []byte, s string) []byte {
	dst = appendAvroLong(dst, int64(len(s)))
	return append(dst, s...)
}

func encodeTestAvroFile(t *testing.T, codec string, msgs []testAvroMsg) []byte {
	t.Helper()
	syncMarker := [16]byte{1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16}

	var out []byte
	out = append(out, 'O', 'b', 'j', 1)
	out = appendAvroLong(out, 2)
	out = appendAvroString(out, "avro.schema")
	out = appendAvroBytes(out, []byte(refillTestAvroSchema))
	out = appendAvroString(out, "avro.codec")
	out = appendAvroBytes(out, []byte(codec))
	out = appendAvroLong(out, 0)
	out = append(out, syncMarker[:]...)

	if len(msgs) == 0 {
		return out
	}

	var body []byte
	for _, m := range msgs {
		body = appendAvroString(body, "projects/test-proj/subscriptions/settle-log-archive")
		body = appendAvroString(body, m.id)
		body = appendAvroLong(body, m.publishTime.UnixMicro())
		body = appendAvroLong(body, 1)
		body = appendAvroString(body, "ordering_key")
		body = appendAvroString(body, m.orderingKey)
		body = appendAvroLong(body, 0)
		body = appendAvroBytes(body, m.data)
	}
	if codec == "deflate" {
		var comp bytes.Buffer
		w, err := flate.NewWriter(&comp, flate.DefaultCompression)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := w.Write(body); err != nil {
			t.Fatal(err)
		}
		if err := w.Close(); err != nil {
			t.Fatal(err)
		}
		body = comp.Bytes()
	}

	out = appendAvroLong(out, int64(len(msgs)))
	out = appendAvroLong(out, int64(len(body)))
	out = append(out, body...)
	out = append(out, syncMarker[:]...)
	return out
}

type memArchiveBucket struct {
	mu          sync.Mutex
	objects     map[string][]byte
	missingOpen map[string]bool
	onList      func(prefix, startOffset, endOffset string)
	onClose     func()
}

// closing calls onClose when a reader of it is closed.
type closing struct {
	io.Reader
	onClose func()
}

func (c closing) Close() error {
	if c.onClose != nil {
		c.onClose()
	}
	return nil
}

func (b *memArchiveBucket) List(_ context.Context, prefix, startOffset, endOffset string) ([]archive.Object, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.onList != nil {
		b.onList(prefix, startOffset, endOffset)
	}
	var out []archive.Object
	for name, data := range b.objects {
		if !strings.HasPrefix(name, prefix) {
			continue
		}
		if startOffset != "" && name < startOffset {
			continue
		}
		if endOffset != "" && name >= endOffset {
			continue
		}
		out = append(out, archive.Object{Name: name, Generation: 1, Size: uint64(len(data))})
	}
	return out, nil
}

func (b *memArchiveBucket) Open(_ context.Context, obj archive.Object) (io.ReadCloser, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.missingOpen[obj.Name] {
		return nil, fmt.Errorf("object %s not found", obj.Name)
	}
	data, ok := b.objects[obj.Name]
	if !ok {
		return nil, fmt.Errorf("object %s not found", obj.Name)
	}
	return closing{bytes.NewReader(data), b.onClose}, nil
}

type refillFixture struct {
	ws        string
	ref       store.LeaseRef
	grantedAt time.Time
	fenceTime time.Time
	tickPub   time.Time
	sampledAt time.Time
	readEndAt time.Time
	file1Name string
	file2Name string
	file1Data []byte
	file2Data []byte
	bucket    *memArchiveBucket
	store     *store.Store
}

func encodeRecord(t *testing.T, r record.Record) []byte {
	t.Helper()
	b, err := record.Encode(r)
	if err != nil {
		t.Fatalf("encode record %+v: %v", r, err)
	}
	return b
}

func newRefillFixture(t *testing.T, open opener) *refillFixture {
	t.Helper()
	return newRefillFixtureWithTick(t, open, store.MaxSkew)
}

// newRefillFixtureWithTick is a lease whose one tick in the archive carries the
// time tickAfterFence after its fence.
func newRefillFixtureWithTick(t *testing.T, open opener, tickAfterFence time.Duration) *refillFixture {
	t.Helper()
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	owner := store.Owner{Node: "node-refill", Epoch: 1}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member(owner.Node, owner.Epoch),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(1000), "trust_tier": int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}

	s, _, err := open(ctx, refillTestDB, service.Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	ref := store.LeaseRef{Workspace: ws, LeaseID: store.NewLeaseID()}
	if got, err := s.Grant(ctx, store.GrantRequest{
		Workspace: ws, LeaseID: ref.LeaseID, Region: "us-central1",
		Owner: owner, Amount: 500, KeyStatusVersion: 7,
	}); err != nil || got.Refused != "" {
		t.Fatalf("Grant: %+v %v", got, err)
	}

	// Commit owner sequence 1, then stop the lease at gap_seq 3 (missing seq 2).
	a1, err := store.NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	a2, err := store.NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	a3, err := store.NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	a4, err := store.NewAuthorizationID(ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	commitRes, _, err := s.Commit(ctx, []store.CommitRequest{{
		Ref: ref, ReadVersion: 0, AppliedSeq: 1, AuditOsum: 20,
		Money:   []store.MoneyOp{store.Book(20, 0)},
		Winners: []store.Winner{{AuthorizationID: a1, Kind: "settle", Charge: 20, RecordID: "r1"}},
	}})
	if err != nil || len(commitRes) != 1 || commitRes[0].Refused != "" {
		t.Fatalf("Commit seq 1: %+v %v", commitRes, err)
	}
	if ok, _, err := s.StopForGap(ctx, ref, commitRes[0].NewVersion, 3); err != nil || !ok {
		t.Fatalf("StopForGap: %v %v", ok, err)
	}
	if ok, _, err := s.OwnerMarkDraining(ctx, owner, ref); err != nil || !ok {
		t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
	}

	grantedAt, ok, err := s.GrantedAt(ctx, ref)
	if err != nil || !ok {
		t.Fatalf("GrantedAt: %v %v", ok, err)
	}
	row, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		t.Fatal(err)
	}
	fenceTickAt := row.FenceTime.Time.Add(tickAfterFence).UTC()
	tickPub := fenceTickAt.Add(time.Second).UTC().Truncate(time.Microsecond)
	sampledAt := tickPub.Add(10 * time.Minute).UTC().Truncate(time.Second)
	readEndAt := sampledAt.Add(15 * time.Second).UTC()

	digest := func(label string) []byte {
		b := make([]byte, record.DigestSize)
		copy(b, label)
		return b
	}

	r1 := record.Record{Version: record.Version, Lease: ref.LeaseID, Epoch: 1, Seq: 1, Kind: record.Settle, Auth: a1, Estimate: 30, Charge: 20, Digest: digest("d1")}
	r2 := record.Record{Version: record.Version, Lease: ref.LeaseID, Epoch: 1, Seq: 2, Kind: record.Settle, Auth: a2, Estimate: 40, Charge: 30, Digest: digest("d2")}
	r3 := record.Record{Version: record.Version, Lease: ref.LeaseID, Epoch: 1, Seq: 3, Kind: record.Settle, Auth: a3, Estimate: 50, Charge: 40, Digest: digest("d3")}
	r4 := record.Record{Version: record.Version, Lease: ref.LeaseID, Epoch: 1, Seq: 4, Kind: record.Refund, Auth: a4, Estimate: 25, Boot: digest("b4")}
	rTick := record.Record{Version: record.Version, Lease: ref.LeaseID, Kind: record.Tick, TickNumber: 10, TickAt: fenceTickAt}

	otherLease := store.NewLeaseID()
	file1Time := grantedAt.UTC().Truncate(time.Second)
	file2Time := tickPub.UTC().Truncate(time.Second)
	outsideTime := sampledAt.Add(20 * time.Minute).UTC().Truncate(time.Second)

	file1Name := fmt.Sprintf("settle-log/%s_part1", file1Time.Format("2006-01-02T15:04:05+00:00"))
	file2Name := fmt.Sprintf("settle-log/%s_part2.avro", file2Time.Format("2006-01-02T15:04:05+00:00"))
	outsideName := fmt.Sprintf("settle-log/%s_outside", outsideTime.Format("2006-01-02T15:04:05+00:00"))

	file1Data := encodeTestAvroFile(t, "null", []testAvroMsg{
		{id: "m1", orderingKey: ref.LeaseID, publishTime: grantedAt.Add(time.Second).Truncate(time.Microsecond), data: encodeRecord(t, r1)},
		{id: "m-other", orderingKey: otherLease, publishTime: grantedAt.Add(2 * time.Second).Truncate(time.Microsecond), data: []byte("not-this-lease")},
		{id: "m2", orderingKey: ref.LeaseID, publishTime: grantedAt.Add(3 * time.Second).Truncate(time.Microsecond), data: encodeRecord(t, r2)},
	})
	file2Data := encodeTestAvroFile(t, "deflate", []testAvroMsg{
		{id: "m3", orderingKey: ref.LeaseID, publishTime: grantedAt.Add(4 * time.Second).Truncate(time.Microsecond), data: encodeRecord(t, r3)},
		{id: "m4", orderingKey: ref.LeaseID, publishTime: grantedAt.Add(5 * time.Second).Truncate(time.Microsecond), data: encodeRecord(t, r4)},
		{id: "m-tick", orderingKey: ref.LeaseID, publishTime: tickPub, data: encodeRecord(t, rTick)},
	})

	bucket := &memArchiveBucket{
		objects: map[string][]byte{
			file1Name:   file1Data,
			file2Name:   file2Data,
			outsideName: []byte("corrupt outside window, must not be read"),
		},
	}

	return &refillFixture{
		ws:        ws,
		ref:       ref,
		grantedAt: grantedAt.UTC(),
		fenceTime: row.FenceTime.Time.UTC(),
		tickPub:   tickPub,
		sampledAt: sampledAt,
		readEndAt: readEndAt,
		file1Name: file1Name,
		file2Name: file2Name,
		file1Data: file1Data,
		file2Data: file2Data,
		bucket:    bucket,
		store:     s,
	}
}

func TestRefillRefusesBadArgsAndYesFlag(t *testing.T) {
	neverStore := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Fatal("store was opened")
		return nil, nil, nil
	}
	neverSample := func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
		t.Fatal("metric was sampled")
		return time.Time{}, 0, nil
	}
	neverBucket := func(context.Context, string) (archive.Bucket, error) {
		t.Fatal("bucket was opened")
		return nil, nil
	}
	env := runEnv{
		now:          time.Now,
		getenv:       func(string) string { return "" },
		in:           strings.NewReader("yes\n"),
		errOut:       &bytes.Buffer{},
		sampleMetric: neverSample,
		openBucket:   neverBucket,
	}

	validLease := store.NewLeaseID()
	cases := [][]string{
		{"-database", refillTestDB, "refill"},
		{"-database", refillTestDB, "refill", "ws1"},
		{"-database", refillTestDB, "refill", "ws1", validLease, "extra"},
		{"-database", refillTestDB, "-yes", "refill", "ws1", validLease},
		{"-database", refillTestDB, "refill", "-yes", "ws1", validLease},
		{"-database", refillTestDB, "refill", "ws1", "-yes"},
		{"-database", refillTestDB, "refill", "ws1", validLease, "-yes"},
		{"-database", refillTestDB, "refill", "-h", validLease},
		{"-database", refillTestDB, "refill", "ws bad", validLease},
		{"-database", refillTestDB, "refill", "ws1", "-h"},
		{"-database", refillTestDB, "refill", "ws1", "not-a-lease-id"},
		{"-database", refillTestDB, "refill", "ws1", strings.Repeat("!", 22)},
		{"-database", refillTestDB, "refill", "ws1", validLease + "A"},
		{"-database", "d", "refill", "ws1", validLease},
		{"-database", "projects/p/instances/i", "refill", "ws1", validLease},
		{"-database", "projects//instances/i/databases/d", "refill", "ws1", validLease},
		{"-database", refillTestDB, "-at", "2026-12-24T00:00:00Z", "refill", "ws1", validLease},
		{"-database", refillTestDB, "-t", "2026-12-24T00:00:00Z", "refill", "ws1", validLease},
		{"-database", refillTestDB, "-follow-wildcard", "refill", "ws1", validLease},
	}
	for _, args := range cases {
		var out bytes.Buffer
		code, err := env.run(context.Background(), args, &out, neverStore)
		if code != 2 || err == nil || out.Len() != 0 {
			t.Errorf("%q: code=%d err=%v out=%q; want 2, error, empty stdout", args, code, err, out.String())
		}
	}

	// A real base64url lease ID can begin with '-'; verify it passes validation
	// and reaches open.
	rawDash := make([]byte, 16)
	rawDash[0] = 0xf8 // 0b111110_00 -> first base64url character is '-' (index 62)
	dashLease := base64.RawURLEncoding.EncodeToString(rawDash)
	if !strings.HasPrefix(dashLease, "-") || len(dashLease) != 22 {
		t.Fatalf("unexpected dashLease %q", dashLease)
	}
	reachedOpen := false
	openSentinel := errors.New("reached open")
	code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", "ws1", dashLease},
		&bytes.Buffer{}, func(context.Context, string, store.Config) (*store.Store, func(), error) {
			reachedOpen = true
			return nil, nil, openSentinel
		})
	if !reachedOpen || code != 1 || !errors.Is(err, openSentinel) {
		t.Fatalf("dash lease %q: reachedOpen=%v code=%d err=%v", dashLease, reachedOpen, code, err)
	}
}

// TestRefillGoesByItsLeasesRegion: the sample and the files that it reads are
// those of the lease's own region's archive.
func TestRefillGoesByItsLeasesRegion(t *testing.T) {
	open := onShared(t)
	f := newRefillFixture(t, open)
	for region, want := range map[string][]string{
		"us-central1": {"test-proj", "settle-log-archive", "tr-fastpath-archive-settle-log-test-proj"},
		"us-east4":    {"test-proj", "settle-log-archive-us-east4", "tr-fp-settle-log-us-east4-test-proj"},
	} {
		if _, err := shared.Apply(context.Background(), []*spanner.Mutation{spanner.UpdateMap("tr_lease", map[string]any{
			"workspace_id": f.ws, "lease_id": f.ref.LeaseID, "region": region})}); err != nil {
			t.Fatal(err)
		}
		var got []string
		env := runEnv{now: func() time.Time { return f.readEndAt }, getenv: func(string) string { return "" },
			in: strings.NewReader("no\n"), errOut: io.Discard,
			sampleMetric: func(_ context.Context, project, subscription string, _ time.Time) (time.Time, time.Duration, error) {
				got = append(got, project, subscription)
				return f.sampledAt, 30 * time.Second, nil
			},
			openBucket: func(_ context.Context, name string) (archive.Bucket, error) {
				got = append(got, name)
				return f.bucket, nil
			}}
		var stdout bytes.Buffer
		code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
		if code != 3 || err != nil || !strings.Contains(stdout.String(), "declined") || !slices.Equal(got, want) {
			t.Errorf("a lease of %s: code %d, %v, %s; read %q, want %q", region, code, err, stdout.String(), got, want)
		}
	}
}

// TestRefillReadsItsLeaseFirst: a lease that cannot be read, or is not there,
// ends the command, and nothing is read, asked or answered after it.
func TestRefillReadsItsLeaseFirst(t *testing.T) {
	for _, unread := range []error{errors.New("no answer"), store.ErrNoLease} {
		var out bytes.Buffer
		code, err := refillCommand(context.Background(), regionless{err: unread}, store.LeaseRef{Workspace: "ws1", LeaseID: "l1"},
			"test-proj", runEnv{}, &out)
		if code != 1 || !errors.Is(err, unread) || out.Len() != 0 {
			t.Errorf("%v: code %d, %v, answered %q", unread, code, err, out.String())
		}
	}
}

// regionless is a store that cannot read a lease's row, and does nothing else.
type regionless struct {
	refillStore
	err error
}

func (r regionless) ReadLease(context.Context, store.LeaseRef) (store.Lease, time.Time, error) {
	return store.Lease{}, time.Time{}, r.err
}

func TestRefillSucceedsAndSamplesBeforeListing(t *testing.T) {
	open := onShared(t)
	f := newRefillFixture(t, open)

	var (
		mu              sync.Mutex
		order           []string
		gotProject      string
		gotSubscription string
		gotBucketName   string
		gotPrefix       string
		gotNow          time.Time
	)
	f.bucket.onList = func(prefix, _, _ string) {
		mu.Lock()
		defer mu.Unlock()
		gotPrefix = prefix
		order = append(order, "list")
	}
	// The clock moves a second when each of the two files has been read, so the
	// end of the reading is right only if it is taken after the second.
	startedAt := f.readEndAt.Add(-2 * time.Second)
	clock := startedAt
	f.bucket.onClose = func() {
		mu.Lock()
		defer mu.Unlock()
		clock = clock.Add(time.Second)
	}

	var stderr, stdout bytes.Buffer
	env := runEnv{
		now: func() time.Time {
			mu.Lock()
			defer mu.Unlock()
			return clock
		},
		getenv: func(string) string { return "" },
		in:     strings.NewReader("yes\n"),
		errOut: &stderr,
		sampleMetric: func(_ context.Context, project, subscription string, now time.Time) (time.Time, time.Duration, error) {
			mu.Lock()
			gotProject = project
			gotSubscription = subscription
			gotNow = now
			order = append(order, "sample")
			mu.Unlock()
			return f.sampledAt, 30 * time.Second, nil
		},
		openBucket: func(_ context.Context, name string) (archive.Bucket, error) {
			mu.Lock()
			gotBucketName = name
			order = append(order, "openBucket")
			mu.Unlock()
			return f.bucket, nil
		},
	}

	code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
	if code != 0 || err != nil {
		t.Fatalf("refill: code=%d err=%v stdout=%q stderr=%q", code, err, stdout.String(), stderr.String())
	}

	// Verify sample happened before list, and bucket/prefix/subscription followed P.
	if len(order) != 3 || order[0] != "sample" || order[1] != "openBucket" || order[2] != "list" {
		t.Fatalf("call order = %v, want [sample openBucket list]", order)
	}
	if gotProject != "test-proj" || gotSubscription != "settle-log-archive" ||
		gotBucketName != "tr-fastpath-archive-settle-log-test-proj" || gotPrefix != "settle-log/" ||
		!gotNow.Equal(startedAt) {
		t.Fatalf("targets = (%q, %q, %q, %q) at %s", gotProject, gotSubscription, gotBucketName, gotPrefix, gotNow)
	}

	// Verify JSON answer on stdout.
	var got map[string]any
	if err := json.Unmarshal(stdout.Bytes(), &got); err != nil {
		t.Fatalf("invalid JSON %q: %v", stdout.String(), err)
	}
	if got["workspace"] != f.ws || got["lease"] != f.ref.LeaseID || got["done"] != true ||
		got["from_seq"] != float64(2) || got["to_seq"] != float64(4) || got["s"] != float64(4) ||
		got["tick_number"] != float64(10) || got["booked"] != float64(3) || got["winners"] != float64(3) ||
		got["commits"] != float64(1) {
		t.Fatalf("unexpected stdout JSON: %v", got)
	}
	if _, hasWhy := got["why_not"]; hasWhy {
		t.Fatalf("successful refill included why_not: %v", got)
	}

	// Verify stderr confirmation text carries all required details and timestamps.
	prompt := stderr.String()
	for _, want := range []string{
		f.ws,
		f.ref.LeaseID,
		"2 files",
		"6 messages",
		"5 for this lease",
		f.grantedAt.Format(time.RFC3339Nano),
		f.sampledAt.Format(time.RFC3339Nano),
		"Reading ended at: " + f.readEndAt.Format(time.RFC3339Nano),
		fmt.Sprintf("from the lease's grant (%s) to the sample (%s), nobody changed the settle log's topic or its archive subscription?",
			f.grantedAt.Format(time.RFC3339Nano), f.sampledAt.Format(time.RFC3339Nano)),
		fmt.Sprintf("from the lease's grant (%s) to the end of the reading (%s), nobody deleted or replaced an object of the archive?",
			f.grantedAt.Format(time.RFC3339Nano), f.readEndAt.Format(time.RFC3339Nano)),
	} {
		if !strings.Contains(prompt, want) {
			t.Errorf("confirm stderr missing %q:\n%s", want, prompt)
		}
	}

	// Verify Spanner state after refill.
	loaded, err := f.store.Load(context.Background(), f.ref)
	if err != nil {
		t.Fatal(err)
	}
	if loaded.Lease.GapSeq.Valid || !loaded.Lease.BoundarySeq.Valid || loaded.Lease.BoundarySeq.Int64 != 4 ||
		!loaded.Lease.BoundaryPublishTime.Time.Equal(f.tickPub) || loaded.Lease.AppliedSeq != 4 || loaded.Lease.LastTick != 10 {
		t.Fatalf("unexpected lease after refill: %+v", loaded.Lease)
	}
	if problems, err := f.store.CheckIdentity(context.Background(), f.ws); err != nil || len(problems) > 0 {
		t.Fatalf("CheckIdentity: %v %v", problems, err)
	}
	if problems, err := f.store.CheckWinners(context.Background(), f.ws); err != nil || len(problems) > 0 {
		t.Fatalf("CheckWinners: %v %v", problems, err)
	}

	// Running refill again on the already-refilled lease reports not done (exit 3).
	var out2 bytes.Buffer
	env.in = strings.NewReader("yes\n")
	code, err = env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &out2, open)
	if code != notDone || err != nil {
		t.Fatalf("second refill: code=%d err=%v out=%q", code, err, out2.String())
	}
	var got2 map[string]any
	if err := json.Unmarshal(out2.Bytes(), &got2); err != nil || got2["done"] != false || !strings.Contains(fmt.Sprint(got2["why_not"]), auditor.ErrRefillNoGap.Error()) {
		t.Fatalf("second refill JSON: %q %v", out2.String(), err)
	}
}

func TestRefillOperatorDeclinesWritesNothing(t *testing.T) {
	open := onShared(t)
	for _, tc := range []struct {
		name  string
		input string
	}{
		{"no", "no\n"},
		{"empty EOF", ""},
		{"blank line", "\n"},
		{"uppercase YES", "YES\n"},
		{"trailing space", "yes \n"},
		{"leading space", " yes\n"},
		{"single y", "y\n"},
		{"yes without the end of its line", "yes"},
		{"yes and a carriage return without the end of its line", "yes\r"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newRefillFixture(t, open)
			before, err := f.store.Load(context.Background(), f.ref)
			if err != nil {
				t.Fatal(err)
			}

			var stderr, stdout bytes.Buffer
			env := runEnv{
				now:    func() time.Time { return f.readEndAt },
				getenv: func(string) string { return "" },
				in:     strings.NewReader(tc.input),
				errOut: &stderr,
				sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
					return f.sampledAt, 30 * time.Second, nil
				},
				openBucket: func(context.Context, string) (archive.Bucket, error) {
					return f.bucket, nil
				},
			}

			code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
			if code != notDone || err != nil {
				t.Fatalf("code=%d err=%v stdout=%q", code, err, stdout.String())
			}
			var got map[string]any
			if err := json.Unmarshal(stdout.Bytes(), &got); err != nil {
				t.Fatalf("invalid JSON %q: %v", stdout.String(), err)
			}
			if got["done"] != false || got["commits"] != float64(0) ||
				!strings.Contains(fmt.Sprint(got["why_not"]), errOperatorDeclined.Error()) {
				t.Fatalf("unexpected JSON: %v", got)
			}
			if stderr.Len() == 0 {
				t.Fatal("confirm prompt was not written to stderr")
			}

			after, err := f.store.Load(context.Background(), f.ref)
			if err != nil {
				t.Fatal(err)
			}
			if after.Lease != before.Lease {
				t.Fatalf("lease changed when operator declined:\nbefore: %+v\nafter:  %+v", before.Lease, after.Lease)
			}
		})
	}
}

// The tick is ten minutes older than the sample here, so an archive that is seven
// minutes behind has not passed it by the margin, and one with no lag has.
func TestRefillCountsTheArchivesLag(t *testing.T) {
	open := onShared(t)
	f := newRefillFixture(t, open)
	var stderr, stdout bytes.Buffer
	env := runEnv{
		now:    func() time.Time { return f.readEndAt },
		getenv: func(string) string { return "" },
		in:     strings.NewReader("yes\n"),
		errOut: &stderr,
		sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
			return f.sampledAt, 7 * time.Minute, nil
		},
		openBucket: func(context.Context, string) (archive.Bucket, error) { return f.bucket, nil },
	}
	code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
	if code != notDone || err != nil || !strings.Contains(stdout.String(), auditor.ErrRefillArchiveIncomplete.Error()) {
		t.Fatalf("code=%d err=%v stdout=%q, want the refusal of an archive that is behind", code, err, stdout.String())
	}
	if stderr.Len() != 0 {
		t.Fatalf("the operator was asked: %q", stderr.String())
	}
}

// A node may run with any skew allowance up to store.MaxSkew, and the command
// cannot know which.
func TestRefillTakesNoTickThatANodesOwnSkewMightRefuse(t *testing.T) {
	open := onShared(t)
	f := newRefillFixtureWithTick(t, open, store.MaxSkew-time.Microsecond)
	var stderr, stdout bytes.Buffer
	env := runEnv{
		now:    func() time.Time { return f.readEndAt },
		getenv: func(string) string { return "" },
		in:     strings.NewReader("yes\n"),
		errOut: &stderr,
		sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
			return f.sampledAt, 30 * time.Second, nil
		},
		openBucket: func(context.Context, string) (archive.Bucket, error) { return f.bucket, nil },
	}
	code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
	if code != notDone || err != nil || !strings.Contains(stdout.String(), auditor.ErrRefillNoFenceTick.Error()) {
		t.Fatalf("code=%d err=%v stdout=%q, want the refusal for want of a tick", code, err, stdout.String())
	}
	if stderr.Len() != 0 {
		t.Fatalf("the operator was asked: %q", stderr.String())
	}
}

func TestRefillMissingFile(t *testing.T) {
	open := onShared(t)

	t.Run("missing file leaves a record missing and exits 3", func(t *testing.T) {
		f := newRefillFixture(t, open)
		delete(f.bucket.objects, f.file1Name) // removes seq 2

		var stderr, stdout bytes.Buffer
		env := runEnv{
			now:    func() time.Time { return f.readEndAt },
			getenv: func(string) string { return "" },
			in:     strings.NewReader("yes\n"),
			errOut: &stderr,
			sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
				return f.sampledAt, 30 * time.Second, nil
			},
			openBucket: func(context.Context, string) (archive.Bucket, error) {
				return f.bucket, nil
			},
		}

		code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
		if code != notDone || err != nil {
			t.Fatalf("code=%d err=%v stdout=%q", code, err, stdout.String())
		}
		var got map[string]any
		if err := json.Unmarshal(stdout.Bytes(), &got); err != nil {
			t.Fatalf("invalid JSON %q: %v", stdout.String(), err)
		}
		why, _ := got["why_not"].(string)
		if got["done"] != false || !strings.Contains(why, "missing") {
			t.Fatalf("unexpected JSON: %v", got)
		}
		if stderr.Len() != 0 {
			t.Fatalf("operator prompted despite missing record: %q", stderr.String())
		}
		loaded, err := f.store.Load(context.Background(), f.ref)
		if err != nil || !loaded.Lease.GapSeq.Valid {
			t.Fatalf("lease modified: %+v %v", loaded.Lease, err)
		}
	})

	t.Run("listed object missing on open exits 1", func(t *testing.T) {
		f := newRefillFixture(t, open)
		f.bucket.missingOpen = map[string]bool{f.file1Name: true}

		var stderr, stdout bytes.Buffer
		env := runEnv{
			now:    func() time.Time { return f.readEndAt },
			getenv: func(string) string { return "" },
			in:     strings.NewReader("yes\n"),
			errOut: &stderr,
			sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
				return f.sampledAt, 30 * time.Second, nil
			},
			openBucket: func(context.Context, string) (archive.Bucket, error) {
				return f.bucket, nil
			},
		}

		code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
		if code != 1 || err == nil || stdout.Len() != 0 || stderr.Len() != 0 {
			t.Fatalf("code=%d err=%v stdout=%q stderr=%q; want 1 and error", code, err, stdout.String(), stderr.String())
		}
	})
}

type emptyMetricServer struct {
	monitoringpb.UnimplementedMetricServiceServer
	rpcErr error
}

func (e *emptyMetricServer) ListTimeSeries(context.Context, *monitoringpb.ListTimeSeriesRequest) (*monitoringpb.ListTimeSeriesResponse, error) {
	if e.rpcErr != nil {
		return nil, e.rpcErr
	}
	return &monitoringpb.ListTimeSeriesResponse{}, nil
}

func inMemoryMetricClient(t *testing.T, srv monitoringpb.MetricServiceServer) *monitoring.MetricClient {
	t.Helper()
	ln := bufconn.Listen(1 << 20)
	gs := grpc.NewServer()
	monitoringpb.RegisterMetricServiceServer(gs, srv)
	go func() { _ = gs.Serve(ln) }()
	t.Cleanup(func() {
		gs.Stop()
		_ = ln.Close()
	})
	client, err := monitoring.NewMetricClient(context.Background(),
		option.WithEndpoint("passthrough:///bufnet"),
		option.WithoutAuthentication(),
		option.WithGRPCDialOption(grpc.WithTransportCredentials(insecure.NewCredentials())),
		option.WithGRPCDialOption(grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			return ln.DialContext(ctx)
		})))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client
}

func TestRefillMissingSampleAndMissingGrantedAt(t *testing.T) {
	open := onShared(t)

	t.Run("missing sample exits 3 without listing bucket", func(t *testing.T) {
		f := newRefillFixture(t, open)
		client := inMemoryMetricClient(t, &emptyMetricServer{})
		var stdout, stderr bytes.Buffer
		env := runEnv{
			now:    func() time.Time { return f.readEndAt },
			getenv: func(string) string { return "" },
			in:     strings.NewReader("yes\n"),
			errOut: &stderr,
			sampleMetric: func(ctx context.Context, project, subscription string, now time.Time) (time.Time, time.Duration, error) {
				return archive.Sample(ctx, client, project, subscription, now)
			},
			openBucket: func(context.Context, string) (archive.Bucket, error) {
				t.Fatal("bucket opened despite missing sample")
				return nil, nil
			},
		}

		code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
		if code != notDone || err != nil {
			t.Fatalf("code=%d err=%v stdout=%q", code, err, stdout.String())
		}
		var got map[string]any
		if err := json.Unmarshal(stdout.Bytes(), &got); err != nil {
			t.Fatalf("invalid JSON %q: %v", stdout.String(), err)
		}
		why, _ := got["why_not"].(string)
		if got["done"] != false || !strings.Contains(why, "sample is missing") {
			t.Fatalf("unexpected JSON: %v", got)
		}
	})

	t.Run("metric RPC error exits 1", func(t *testing.T) {
		f := newRefillFixture(t, open)
		client := inMemoryMetricClient(t, &emptyMetricServer{rpcErr: status.Error(codes.PermissionDenied, "denied")})
		var stdout bytes.Buffer
		env := runEnv{
			now:    func() time.Time { return f.readEndAt },
			getenv: func(string) string { return "" },
			in:     strings.NewReader("yes\n"),
			errOut: &bytes.Buffer{},
			sampleMetric: func(ctx context.Context, project, subscription string, now time.Time) (time.Time, time.Duration, error) {
				return archive.Sample(ctx, client, project, subscription, now)
			},
			openBucket: func(context.Context, string) (archive.Bucket, error) {
				t.Fatal("bucket opened despite metric RPC error")
				return nil, nil
			},
		}
		code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
		if code != 1 || err == nil || stdout.Len() != 0 {
			t.Fatalf("code=%d err=%v stdout=%q; want 1 and error", code, err, stdout.String())
		}
	})

	t.Run("NULL granted_at exits 3 before sampling or listing", func(t *testing.T) {
		f := newRefillFixture(t, open)
		if _, err := shared.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    "UPDATE tr_lease SET granted_at = NULL WHERE workspace_id = @w AND lease_id = @l",
				Params: map[string]any{"w": f.ws, "l": f.ref.LeaseID},
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}

		var stdout bytes.Buffer
		env := runEnv{
			now:    func() time.Time { return f.readEndAt },
			getenv: func(string) string { return "" },
			in:     strings.NewReader("yes\n"),
			errOut: &bytes.Buffer{},
			sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
				t.Fatal("metric sampled despite NULL granted_at")
				return time.Time{}, 0, nil
			},
			openBucket: func(context.Context, string) (archive.Bucket, error) {
				t.Fatal("bucket opened despite NULL granted_at")
				return nil, nil
			},
		}
		code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, &stdout, open)
		if code != notDone || err != nil {
			t.Fatalf("code=%d err=%v stdout=%q", code, err, stdout.String())
		}
		var got map[string]any
		if err := json.Unmarshal(stdout.Bytes(), &got); err != nil {
			t.Fatalf("invalid JSON %q: %v", stdout.String(), err)
		}
		why, _ := got["why_not"].(string)
		if got["done"] != false || !strings.Contains(why, "granted_at") {
			t.Fatalf("unexpected JSON: %v", got)
		}
	})
}

type notifyWriter struct {
	buf  bytes.Buffer
	once sync.Once
	done chan struct{}
}

func (n *notifyWriter) Write(p []byte) (int, error) {
	k, err := n.buf.Write(p)
	n.once.Do(func() { close(n.done) })
	return k, err
}

func TestRefillTimeoutCoversOperatorAnswer(t *testing.T) {
	open := onShared(t)
	f := newRefillFixture(t, open)

	pr, pw := io.Pipe()
	t.Cleanup(func() {
		_ = pw.Close()
		_ = pr.Close()
	})
	prompted := make(chan struct{})
	errOut := &notifyWriter{done: prompted}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	// The flag's limit has to reach the refill itself: its first call has it.
	var deadline time.Time
	env := runEnv{
		now:    func() time.Time { return f.readEndAt },
		getenv: func(string) string { return "" },
		in:     pr,
		errOut: errOut,
		sampleMetric: func(ctx context.Context, _, _ string, _ time.Time) (time.Time, time.Duration, error) {
			deadline, _ = ctx.Deadline()
			return f.sampledAt, 30 * time.Second, nil
		},
		openBucket: func(context.Context, string) (archive.Bucket, error) {
			return f.bucket, nil
		},
	}

	type outcome struct {
		code int
		out  string
		err  error
	}
	done := make(chan outcome, 1)
	before := time.Now()
	go func() {
		var stdout bytes.Buffer
		code, err := env.run(ctx, []string{"-database", refillTestDB, "-timeout", "10m", "refill", f.ws, f.ref.LeaseID}, &stdout, open)
		done <- outcome{code, stdout.String(), err}
	}()

	// Wait deterministically until the prompt has been written and confirm is
	// blocked waiting for stdin, then cancel ctx to simulate timeout expiry.
	select {
	case <-prompted:
	case got := <-done:
		t.Fatalf("command returned before the operator answered: %+v", got)
	}
	if after := time.Now(); deadline.Before(before.Add(10*time.Minute)) || deadline.After(after.Add(10*time.Minute)) {
		t.Fatalf("the refill's limit is %v, want ten minutes after a time from %v to %v", deadline, before, after)
	}
	cancel()

	got := <-done
	if got.code != 1 || got.err == nil || !errors.Is(got.err, context.Canceled) || got.out != "" {
		t.Fatalf("timed-out confirm: %+v; want code 1, context.Canceled, empty stdout", got)
	}
	loaded, err := f.store.Load(context.Background(), f.ref)
	if err != nil || !loaded.Lease.GapSeq.Valid {
		t.Fatalf("lease changed after confirm canceled: %+v %v", loaded.Lease, err)
	}

	// Also exercise the real -timeout flag and confirmRefill's deadline inside
	// synctest (bubble.Test) with zero real-time wait.
	t.Run("-timeout flag sets deadline and expires confirmRefill", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			wantEnd := time.Now().Add(5 * time.Second)
			sentinel := errors.New("checked deadline")
			var gotDeadline time.Time
			var hasDeadline bool
			env2 := runEnv{now: time.Now, getenv: func(string) string { return "" }}
			code, err := env2.run(context.Background(),
				[]string{"-database", refillTestDB, "-timeout", "5s", "refill", f.ws, f.ref.LeaseID},
				&bytes.Buffer{},
				func(ctx context.Context, _ string, _ store.Config) (*store.Store, func(), error) {
					gotDeadline, hasDeadline = ctx.Deadline()
					return nil, nil, sentinel
				})
			if code != 1 || !errors.Is(err, sentinel) || !hasDeadline || !gotDeadline.Equal(wantEnd) {
				t.Fatalf("code=%d err=%v deadline=(%v,%v), want (%v,true)", code, err, gotDeadline, hasDeadline, wantEnd)
			}

			// Verify confirmRefill itself stops at the context deadline when
			// stdin never produces a line.
			pr2, pw2 := io.Pipe()
			defer func() {
				_ = pw2.Close()
				_ = pr2.Close()
			}()
			tctx, tcancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer tcancel()
			cerr := confirmRefill(tctx, pr2, &bytes.Buffer{}, f.ref, f.grantedAt, f.sampledAt, f.readEndAt, 2, 6, 5)
			if !errors.Is(cerr, context.DeadlineExceeded) {
				t.Fatalf("confirmRefill timeout err = %v, want context.DeadlineExceeded", cerr)
			}
		})
	})
}

type commitHookStore struct {
	refillStore
	onCommit func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error)
}

func (c commitHookStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	return c.onCommit(ctx, reqs)
}

func TestRefillCommitExitCodes(t *testing.T) {
	open := onShared(t)

	t.Run("ErrRefillCommitUnknown exits 1", func(t *testing.T) {
		f := newRefillFixture(t, open)
		boom := errors.New("rpc lost")
		wrapped := commitHookStore{
			refillStore: f.store,
			onCommit: func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
				return nil, time.Time{}, boom
			},
		}
		env := runEnv{
			now:    func() time.Time { return f.readEndAt },
			getenv: func(string) string { return "" },
			in:     strings.NewReader("yes\n"),
			errOut: &bytes.Buffer{},
			sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
				return f.sampledAt, 30 * time.Second, nil
			},
			openBucket: func(context.Context, string) (archive.Bucket, error) {
				return f.bucket, nil
			},
		}
		var stdout bytes.Buffer
		code, err := refillCommand(context.Background(), wrapped, f.ref, "test-proj", env, &stdout)
		if code != 1 || !errors.Is(err, auditor.ErrRefillCommitUnknown) || !errors.Is(err, boom) || stdout.Len() != 0 {
			t.Fatalf("code=%d err=%v stdout=%q; want 1 and ErrRefillCommitUnknown", code, err, stdout.String())
		}
	})

	t.Run("ErrRefillChanged exits 3", func(t *testing.T) {
		f := newRefillFixture(t, open)
		wrapped := commitHookStore{
			refillStore: f.store,
			onCommit: func(_ context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
				return []store.CommitResult{{Ref: reqs[0].Ref, Refused: store.RefusedVersion}}, f.readEndAt, nil
			},
		}
		env := runEnv{
			now:    func() time.Time { return f.readEndAt },
			getenv: func(string) string { return "" },
			in:     strings.NewReader("yes\n"),
			errOut: &bytes.Buffer{},
			sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
				return f.sampledAt, 30 * time.Second, nil
			},
			openBucket: func(context.Context, string) (archive.Bucket, error) {
				return f.bucket, nil
			},
		}
		var stdout bytes.Buffer
		code, err := refillCommand(context.Background(), wrapped, f.ref, "test-proj", env, &stdout)
		if code != notDone || err != nil {
			t.Fatalf("code=%d err=%v stdout=%q; want 3", code, err, stdout.String())
		}
		var got map[string]any
		if err := json.Unmarshal(stdout.Bytes(), &got); err != nil || got["done"] != false || !strings.Contains(fmt.Sprint(got["why_not"]), "changed") {
			t.Fatalf("unexpected JSON: %q %v", stdout.String(), err)
		}
	})

	t.Run("unwritable stdout exits 1", func(t *testing.T) {
		f := newRefillFixture(t, open)
		env := runEnv{
			now:    func() time.Time { return f.readEndAt },
			getenv: func(string) string { return "" },
			in:     strings.NewReader("no\n"),
			errOut: &bytes.Buffer{},
			sampleMetric: func(context.Context, string, string, time.Time) (time.Time, time.Duration, error) {
				return f.sampledAt, 30 * time.Second, nil
			},
			openBucket: func(context.Context, string) (archive.Bucket, error) {
				return f.bucket, nil
			},
		}
		code, err := env.run(context.Background(), []string{"-database", refillTestDB, "refill", f.ws, f.ref.LeaseID}, full{}, open)
		if code != 1 || err == nil {
			t.Fatalf("unwritable stdout: code=%d err=%v; want 1 and error", code, err)
		}
	})
}
