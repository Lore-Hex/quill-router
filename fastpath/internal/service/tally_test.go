package service

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/structpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// TestTheOwnerLineStatesTheTally: the owner's period line states each of
// the tally's figures, its waits in milliseconds and the acknowledgements'
// mean among them, and an empty period's mean as zero; then the settle
// log's calls and hedges.
func TestTheOwnerLineStatesTheTally(t *testing.T) {
	got := ownerTallyLine(owner.Tally{Acks: 4, AcksSlow: 1, AckTotal: 2 * time.Second, AckMax: 1200 * time.Millisecond,
		DepthMax: 7, PublishFailures: 2, Heartbeats: 9, HeartbeatsSlow: 3, HeartbeatMax: 1400 * time.Millisecond,
		Terminals: 5, TerminalsSlow: 1, TerminalMax: 1100 * time.Millisecond}, settlelog.Calls{Batches: 60, Hedges: 6, Won: 2,
		Withheld: 3, WithheldSize: 1})
	want := "fastpath owner: acks=4 ack_avg_ms=500 ack_max_ms=1200 acks_slow=1 depth_max=7 publish_failures=2 " +
		"heartbeats=9 heartbeat_max_ms=1400 heartbeats_slow=3 terminals=5 terminal_max_ms=1100 terminals_slow=1 " +
		"publish_calls=60 publish_hedges=6 hedges_won=2 hedges_withheld=3 hedges_withheld_size=1"
	if got != want {
		t.Fatalf("the line:\n%s\nwant\n%s", got, want)
	}
	if got := ownerTallyLine(owner.Tally{}, settlelog.Calls{}); got != "fastpath owner: acks=0 ack_avg_ms=0 "+
		"ack_max_ms=0 acks_slow=0 depth_max=0 publish_failures=0 heartbeats=0 heartbeat_max_ms=0 heartbeats_slow=0 "+
		"terminals=0 terminal_max_ms=0 terminals_slow=0 publish_calls=0 publish_hedges=0 hedges_won=0 "+
		"hedges_withheld=0 hedges_withheld_size=0" {
		t.Fatalf("an empty period's line: %s", got)
	}
}

func tallyMinuteEnd(t time.Time) time.Time {
	return t.UTC().Truncate(time.Minute).Add(time.Minute)
}

func parseStrictInt64Token(v string) (int64, error) {
	if v == "" || strings.ContainsAny(v, ".+-eE") {
		return 0, fmt.Errorf("non-canonical integer %q", v)
	}
	if len(v) > 1 && v[0] == '0' {
		return 0, fmt.Errorf("leading zero in %q", v)
	}
	return strconv.ParseInt(v, 10, 64)
}

var auditorTallyFieldOrder = []string{
	"window_end", "period_s", "rounds", "attempts", "successes", "failures", "skipped",
	"failure_classes", "stats_callbacks", "stats_missing_callbacks", "stats_nil", "underestimates",
	"late_attempts", "late_total", "in_flight", "accepted_entries", "committed_leases", "refusals",
	"malformed", "pending_count", "pending_bytes", "oldest_delivery_age_ms", "max_batch", "max_batch_ms",
	"max_round_ms", "est_bytes_sum", "est_bytes_max", "est_mut_sum", "est_mut_max", "actual_mut_sum",
	"actual_mut_max", "shape_manifest_100", "shape_charged_accounting", "shape_return_heavy",
}

// parseAuditorTallyLine parses the exact 34-field single-line output of
// auditorTallyLine.
func parseAuditorTallyLine(line string) (auditor.Tally, error) {
	const prefix = "fastpath auditor: "
	if !strings.HasPrefix(line, prefix) {
		return auditor.Tally{}, fmt.Errorf("missing prefix in %q", line)
	}
	if strings.ContainsAny(line, "\r\n") {
		return auditor.Tally{}, errors.New("tally line contains newline")
	}
	parts := strings.Split(strings.TrimPrefix(line, prefix), " ")
	if len(parts) != len(auditorTallyFieldOrder) {
		return auditor.Tally{}, fmt.Errorf("got %d fields, want %d in %q", len(parts), len(auditorTallyFieldOrder), line)
	}
	var out auditor.Tally
	for i, part := range parts {
		k, v, ok := strings.Cut(part, "=")
		if !ok || k != auditorTallyFieldOrder[i] {
			return auditor.Tally{}, fmt.Errorf("field %d is %q, want %s=...", i, part, auditorTallyFieldOrder[i])
		}
		switch k {
		case "window_end":
			if !strings.HasSuffix(v, "Z") {
				return auditor.Tally{}, fmt.Errorf("window_end %q is not UTC Z", v)
			}
			ts, err := time.Parse(time.RFC3339, v)
			if err != nil {
				return auditor.Tally{}, fmt.Errorf("window_end %q: %w", v, err)
			}
			out.WindowEnd = ts.UTC()
		case "failure_classes":
			if v != "none" {
				if strings.ContainsAny(v, " \t") || v == "" {
					return auditor.Tally{}, fmt.Errorf("bad failure_classes %q", v)
				}
				entries := strings.Split(v, ",")
				out.FailureClasses = make(map[string]int64, len(entries))
				prev := ""
				for j, entry := range entries {
					ck, cv, ok := strings.Cut(entry, ":")
					if !ok || ck == "" || strings.ContainsAny(ck, " \t") {
						return auditor.Tally{}, fmt.Errorf("bad failure_classes entry %q", entry)
					}
					if j > 0 && ck <= prev {
						return auditor.Tally{}, fmt.Errorf("unsorted or duplicate failure_classes in %q", v)
					}
					prev = ck
					n, err := parseStrictInt64Token(cv)
					if err != nil || n <= 0 {
						return auditor.Tally{}, fmt.Errorf("bad failure_classes count in %q", entry)
					}
					out.FailureClasses[ck] = n
				}
			}
		default:
			n, err := parseStrictInt64Token(v)
			if err != nil {
				return auditor.Tally{}, fmt.Errorf("field %s: %w", k, err)
			}
			switch k {
			case "period_s":
				out.PeriodSeconds = n
			case "rounds":
				out.Rounds = n
			case "attempts":
				out.Attempts = n
			case "successes":
				out.Successes = n
			case "failures":
				out.Failures = n
			case "skipped":
				out.Skipped = n
			case "stats_callbacks":
				out.StatsCallbacks = n
			case "stats_missing_callbacks":
				out.StatsMissingCallbacks = n
			case "stats_nil":
				out.StatsNil = n
			case "underestimates":
				out.Underestimates = n
			case "late_attempts":
				out.LateAttempts = n
			case "late_total":
				out.LateTotal = n
			case "in_flight":
				out.InFlight = n
			case "accepted_entries":
				out.AcceptedEntries = n
			case "committed_leases":
				out.CommittedLeases = n
			case "refusals":
				out.Refusals = n
			case "malformed":
				out.Malformed = n
			case "pending_count":
				out.PendingCount = n
			case "pending_bytes":
				out.PendingBytes = n
			case "oldest_delivery_age_ms":
				out.OldestDeliveryAgeMs = n
			case "max_batch":
				out.MaxBatch = n
			case "max_batch_ms":
				out.MaxBatchMs = n
			case "max_round_ms":
				out.MaxRoundMs = n
			case "est_bytes_sum":
				out.EstBytesSum = n
			case "est_bytes_max":
				out.EstBytesMax = n
			case "est_mut_sum":
				out.EstMutSum = n
			case "est_mut_max":
				out.EstMutMax = n
			case "actual_mut_sum":
				out.ActualMutSum = n
			case "actual_mut_max":
				out.ActualMutMax = n
			case "shape_manifest_100":
				out.ShapeManifest100 = n
			case "shape_charged_accounting":
				out.ShapeChargedAccounting = n
			case "shape_return_heavy":
				out.ShapeReturnHeavy = n
			}
		}
	}
	return out, nil
}

func extractAuditorTallyLines(logText string) ([]string, []auditor.Tally, error) {
	var raw []string
	var parsed []auditor.Tally
	for _, line := range strings.Split(logText, "\n") {
		idx := strings.Index(line, "fastpath auditor: ")
		if idx < 0 {
			continue
		}
		s := strings.TrimSuffix(line[idx:], "\r")
		tl, err := parseAuditorTallyLine(s)
		if err != nil {
			return nil, nil, err
		}
		raw = append(raw, s)
		parsed = append(parsed, tl)
	}
	return raw, parsed, nil
}

// parseAlertLine strips the "<3>" journal priority prefix from a writeAlert
// output line, unmarshals its JSON body, and lifts logging.googleapis.com/labels
// into labels, matching the canary log reader's ingestion.
func parseAlertLine(line string) (labels map[string]string, subject, message string, err error) {
	line = strings.TrimSuffix(line, "\n")
	if strings.ContainsAny(line, "\r\n") {
		return nil, "", "", errors.New("alert line contains newline")
	}
	body, ok := strings.CutPrefix(line, "<3>")
	if !ok {
		return nil, "", "", fmt.Errorf("missing <3> prefix in %q", line)
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(body), &payload); err != nil {
		return nil, "", "", err
	}
	rawLabels, ok := payload["logging.googleapis.com/labels"].(map[string]any)
	if !ok {
		return nil, "", "", fmt.Errorf("missing logging.googleapis.com/labels in %q", line)
	}
	labels = make(map[string]string, len(rawLabels))
	for k, v := range rawLabels {
		sv, ok := v.(string)
		if !ok {
			return nil, "", "", fmt.Errorf("non-string label %q in %q", k, line)
		}
		labels[k] = sv
	}
	subject, ok = payload["subject"].(string)
	if !ok {
		return nil, "", "", fmt.Errorf("missing subject in %q", line)
	}
	message, ok = payload["message"].(string)
	if !ok {
		return nil, "", "", fmt.Errorf("missing message in %q", line)
	}
	return labels, subject, message, nil
}

func TestAuditorTallyLineAndGrace(t *testing.T) {
	if auditorTallyGrace != 20*time.Second {
		t.Fatalf("auditorTallyGrace = %v, want 20s", auditorTallyGrace)
	}
	if auditorTallyGrace <= auditor.StoreDeadline {
		t.Fatalf("auditorTallyGrace %v must exceed StoreDeadline %v", auditorTallyGrace, auditor.StoreDeadline)
	}

	// Quiet interval with a non-UTC WindowEnd still formats as UTC RFC3339.
	loc := time.FixedZone("UTC-5", -5*3600)
	quiet := auditor.Tally{
		WindowEnd:     time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC).In(loc),
		PeriodSeconds: 60,
		Rounds:        60,
	}
	gotQuiet := auditorTallyLine(quiet)
	if gotQuiet != quiet.Line() {
		t.Fatalf("auditorTallyLine diverged from Tally.Line:\n%s\nvs\n%s", gotQuiet, quiet.Line())
	}
	wantQuiet := "fastpath auditor: window_end=2026-12-16T01:10:00Z period_s=60 rounds=60 attempts=0 successes=0 " +
		"failures=0 skipped=0 failure_classes=none stats_callbacks=0 stats_missing_callbacks=0 stats_nil=0 " +
		"underestimates=0 late_attempts=0 late_total=0 in_flight=0 accepted_entries=0 committed_leases=0 " +
		"refusals=0 malformed=0 pending_count=0 pending_bytes=0 oldest_delivery_age_ms=0 max_batch=0 " +
		"max_batch_ms=0 max_round_ms=0 est_bytes_sum=0 est_bytes_max=0 est_mut_sum=0 est_mut_max=0 " +
		"actual_mut_sum=0 actual_mut_max=0 shape_manifest_100=0 shape_charged_accounting=0 shape_return_heavy=0"
	if gotQuiet != wantQuiet {
		t.Fatalf("quiet line:\n%s\nwant\n%s", gotQuiet, wantQuiet)
	}
	if !strings.Contains(gotQuiet, "fastpath auditor: window_end=") {
		t.Fatalf("quiet line missing filter predicate: %q", gotQuiet)
	}
	if parsed, err := parseAuditorTallyLine(gotQuiet); err != nil {
		t.Fatalf("parse quiet line: %v", err)
	} else {
		wantParsed := quiet
		wantParsed.WindowEnd = quiet.WindowEnd.UTC()
		if !reflect.DeepEqual(parsed, wantParsed) {
			t.Fatalf("parsed quiet = %+v, want %+v", parsed, wantParsed)
		}
	}

	// Active interval with all 34 fields and unsorted input failure_classes map.
	active := auditor.Tally{
		WindowEnd:              time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
		PeriodSeconds:          60,
		Rounds:                 58,
		Attempts:               12,
		Successes:              5,
		Failures:               5,
		Skipped:                2,
		FailureClasses:         map[string]int64{"malformed": 1, "local": 1, "InvalidArgument": 1, "DeadlineExceeded": 2},
		StatsCallbacks:         5,
		StatsMissingCallbacks:  1,
		StatsNil:               1,
		Underestimates:         1,
		LateAttempts:           2,
		LateTotal:              7,
		InFlight:               3,
		AcceptedEntries:        9,
		CommittedLeases:        6,
		Refusals:               2,
		Malformed:              1,
		PendingCount:           14,
		PendingBytes:           4096,
		OldestDeliveryAgeMs:    1250,
		MaxBatch:               4,
		MaxBatchMs:             310,
		MaxRoundMs:             840,
		EstBytesSum:            120000,
		EstBytesMax:            45000,
		EstMutSum:              2400,
		EstMutMax:              1839,
		ActualMutSum:           2100,
		ActualMutMax:           1800,
		ShapeManifest100:       1,
		ShapeChargedAccounting: 2,
		ShapeReturnHeavy:       3,
	}
	gotActive := auditorTallyLine(active)
	if gotActive != active.Line() {
		t.Fatalf("auditorTallyLine diverged from Tally.Line:\n%s\nvs\n%s", gotActive, active.Line())
	}
	wantActive := "fastpath auditor: window_end=2026-12-16T01:11:00Z period_s=60 rounds=58 attempts=12 successes=5 " +
		"failures=5 skipped=2 failure_classes=DeadlineExceeded:2,InvalidArgument:1,local:1,malformed:1 " +
		"stats_callbacks=5 stats_missing_callbacks=1 stats_nil=1 underestimates=1 late_attempts=2 late_total=7 " +
		"in_flight=3 accepted_entries=9 committed_leases=6 refusals=2 malformed=1 pending_count=14 " +
		"pending_bytes=4096 oldest_delivery_age_ms=1250 max_batch=4 max_batch_ms=310 max_round_ms=840 " +
		"est_bytes_sum=120000 est_bytes_max=45000 est_mut_sum=2400 est_mut_max=1839 actual_mut_sum=2100 " +
		"actual_mut_max=1800 shape_manifest_100=1 shape_charged_accounting=2 shape_return_heavy=3"
	if gotActive != wantActive {
		t.Fatalf("active line:\n%s\nwant\n%s", gotActive, wantActive)
	}
	if strings.ContainsAny(gotActive, ".\r\n") {
		t.Fatalf("active line contains float or newline: %q", gotActive)
	}
	if parsed, err := parseAuditorTallyLine(gotActive); err != nil || !reflect.DeepEqual(parsed, active) {
		t.Fatalf("parsed active = %+v (err=%v), want %+v", parsed, err, active)
	}
}

type stepClock struct {
	mu sync.Mutex
	t  time.Time
}

func (c *stepClock) now() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.t
}

func (c *stepClock) set(t time.Time) {
	c.mu.Lock()
	c.t = t
	c.mu.Unlock()
}

type timerReq struct {
	d       time.Duration
	ch      chan time.Time
	stopped *atomic.Bool
}

type fakeTimerQueue struct {
	created chan timerReq
}

func newFakeTimerQueue() *fakeTimerQueue {
	return &fakeTimerQueue{created: make(chan timerReq, 16)}
}

func (q *fakeTimerQueue) newTimer(d time.Duration) (<-chan time.Time, func()) {
	ch := make(chan time.Time, 1)
	stopped := &atomic.Bool{}
	q.created <- timerReq{d: d, ch: ch, stopped: stopped}
	return ch, func() { stopped.Store(true) }
}

func (q *fakeTimerQueue) next(t *testing.T) timerReq {
	t.Helper()
	select {
	case req := <-q.created:
		return req
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for timer creation")
		return timerReq{}
	}
}

type stubAuditorRecords struct{}

func (stubAuditorRecords) Publish(string, string, []byte) auditor.Waiter { return nil }

type stubDelivery struct {
	lease string
	data  []byte
	pub   time.Time
	acks  atomic.Int32
}

func (d *stubDelivery) Lease() string        { return d.lease }
func (d *stubDelivery) Data() []byte         { return d.data }
func (d *stubDelivery) Published() time.Time { return d.pub }
func (d *stubDelivery) Ack()                 { d.acks.Add(1) }

type stubAuditorSource struct {
	ch chan auditor.Delivery
}

func (s *stubAuditorSource) Receive(ctx context.Context, handle func(context.Context, auditor.Delivery)) error {
	for {
		select {
		case <-ctx.Done():
			return nil
		case d, ok := <-s.ch:
			if !ok {
				return nil
			}
			handle(ctx, d)
		}
	}
}

type stubAuditorStore struct {
	auditor.Store
	real   *store.Store
	ref    store.LeaseRef
	alloc  int64
	commit func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error)
}

func (s *stubAuditorStore) FindLease(context.Context, string) (store.LeaseRef, error) {
	return s.ref, nil
}

func (s *stubAuditorStore) Load(context.Context, store.LeaseRef) (store.Loaded, error) {
	return store.Loaded{
		Lease: store.Lease{
			Ref:        s.ref,
			State:      "open",
			Owner:      store.Owner{Node: "n1", Epoch: 1},
			Granted:    s.alloc,
			Allocation: s.alloc,
			Expiry:     time.Date(2026, 12, 16, 2, 0, 0, 0, time.UTC),
		},
	}, nil
}

func (s *stubAuditorStore) ReadLease(ctx context.Context, ref store.LeaseRef) (store.Lease, time.Time, error) {
	loaded, err := s.Load(ctx, ref)
	return loaded.Lease, time.Date(2026, 12, 16, 1, 0, 0, 0, time.UTC), err
}

func (s *stubAuditorStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	if s.commit != nil {
		return s.commit(ctx, reqs)
	}
	return s.real.Commit(ctx, reqs)
}

func (s *stubAuditorStore) ScanUnretired(context.Context, store.LeaseRef, int) ([]store.LeaseRef, error) {
	return nil, nil
}

func newFakeCommitStore(t *testing.T, ref store.LeaseRef, alloc int64, extra ...option.ClientOption) (*storetest.FakeSpanner, *store.Store) {
	t.Helper()
	fake, client := storetest.StartFakeSpanner(t, extra...)
	leaseFields := []*sppb.StructType_Field{
		storetest.Field("state", sppb.TypeCode_STRING),
		storetest.Field("allocation", sppb.TypeCode_INT64),
		storetest.Field("consumed", sppb.TypeCode_INT64),
		storetest.Field("shortfall_total", sppb.TypeCode_INT64),
		storetest.Field("returned", sppb.TypeCode_INT64),
		storetest.Field("fault_usage", sppb.TypeCode_INT64),
		storetest.Field("commit_version", sppb.TypeCode_INT64),
		storetest.Field("audit_fault_seq", sppb.TypeCode_INT64),
		storetest.Field("gap_seq", sppb.TypeCode_INT64),
		storetest.Field("boundary_seq", sppb.TypeCode_INT64),
	}
	donorFields := []*sppb.StructType_Field{
		storetest.Field("credit_shard", sppb.TypeCode_INT64),
		storetest.Field("allocation", sppb.TypeCode_INT64),
		storetest.Field("consumed", sppb.TypeCode_INT64),
	}
	retFields := []*sppb.StructType_Field{
		storetest.Field("state", sppb.TypeCode_STRING),
		storetest.Field("commit_version", sppb.TypeCode_INT64),
	}
	fake.SetHandlers(storetest.FakeHandlers{
		StreamingRead: func(req *sppb.ReadRequest, stream sppb.Spanner_StreamingReadServer) error {
			row := []*structpb.Value{
				storetest.StrVal("open"),
				storetest.Int64Val(alloc),
				storetest.Int64Val(0),
				storetest.Int64Val(0),
				storetest.Int64Val(0),
				storetest.Int64Val(0),
				storetest.Int64Val(0),
				storetest.NullVal(),
				storetest.NullVal(),
				storetest.NullVal(),
			}
			return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), leaseFields), [][]*structpb.Value{row}, nil)
		},
		ExecuteStreamingSql: func(req *sppb.ExecuteSqlRequest, stream sppb.Spanner_ExecuteStreamingSqlServer) error {
			sql := strings.TrimSpace(req.GetSql())
			if strings.HasPrefix(sql, "SELECT") && strings.Contains(sql, "tr_lease_donor") {
				row := []*structpb.Value{
					storetest.Int64Val(0),
					storetest.Int64Val(alloc),
					storetest.Int64Val(0),
				}
				return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), donorFields), [][]*structpb.Value{row}, nil)
			}
			if strings.HasPrefix(sql, "UPDATE") && strings.Contains(sql, "tr_lease") {
				readVer := int64(0)
				if req.GetParams() != nil {
					if v, ok := req.GetParams().GetFields()["read"]; ok {
						readVer, _ = strconv.ParseInt(v.GetStringValue(), 10, 64)
					}
				}
				nextVer := readVer + 1
				state := "open"
				if req.GetParams() != nil {
					if v, ok := req.GetParams().GetFields()["listed"]; ok {
						if _, isStr := v.GetKind().(*structpb.Value_StringValue); isStr {
							state = "draining"
						}
					}
				}
				rowsAffected := int64(1)
				return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), retFields),
					[][]*structpb.Value{{storetest.StrVal(state), storetest.Int64Val(nextVer)}}, &rowsAffected)
			}
			return storetest.SendRows(stream, fake.BeginMetadata(req.GetTransaction(), nil), nil, nil)
		},
	})
	s, err := store.New(client, Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	return fake, s
}

func newTestAuditorRuntime(t *testing.T, st auditor.Store, clock func() time.Time, commitEvery time.Duration, alert func(string, string)) *auditor.Runtime {
	t.Helper()
	rt, err := auditor.New(auditor.Config{
		Store:        st,
		Skew:         2 * time.Second,
		CommitEvery:  commitEvery,
		MaxBatch:     100,
		Retry:        time.Hour,
		ForgetAfter:  10 * time.Minute,
		Grace:        time.Minute,
		MaxLife:      time.Hour,
		DrainOverdue: 10 * time.Minute,
		Records:      stubAuditorRecords{},
		Wait:         5 * time.Second,
		RetireEvery:  time.Hour,
		RetireLimit:  10,
		Clock:        clock,
		Alert:        alert,
	})
	if err != nil {
		t.Fatal(err)
	}
	return rt
}

func encodeRefundDelivery(t *testing.T, ref store.LeaseRef, seq int64, auth string, pub time.Time) *stubDelivery {
	t.Helper()
	data, err := record.Encode(record.Record{
		Version:  1,
		Lease:    ref.LeaseID,
		Epoch:    1,
		Seq:      seq,
		Kind:     record.Refund,
		Auth:     auth,
		Estimate: 40,
		Boot:     []byte("boot"),
	})
	if err != nil {
		t.Fatal(err)
	}
	return &stubDelivery{lease: ref.LeaseID, data: data, pub: pub}
}

func TestAuditorTallyLoopSchedulesEarlyWakeupAndQuietLines(t *testing.T) {
	// Exercise newRealTimer directly (fire and early stop).
	ch, stop := newRealTimer(5 * time.Millisecond)
	select {
	case <-ch:
	case <-time.After(2 * time.Second):
		t.Fatal("newRealTimer did not fire")
	}
	stop()
	_, stopLong := newRealTimer(time.Hour)
	stopLong()

	// Verify startup period_s clamping across 01:09:00Z -> 59, 01:09:59Z -> 1, 01:09:59.5Z -> 0.
	ref := store.LeaseRef{Workspace: "ws-loop", LeaseID: "L-loop"}
	for _, tc := range []struct {
		startedAt   time.Time
		wantPeriodS int64
	}{
		{time.Date(2026, 12, 16, 1, 9, 0, 0, time.UTC), 59},
		{time.Date(2026, 12, 16, 1, 9, 59, 0, time.UTC), 1},
		{time.Date(2026, 12, 16, 1, 9, 59, 500_000_000, time.UTC), 0},
	} {
		t.Run(fmt.Sprintf("period_%d", tc.wantPeriodS), func(t *testing.T) {
			clock := &stepClock{t: tc.startedAt}
			rt := newTestAuditorRuntime(t, &stubAuditorStore{ref: ref, alloc: 1000}, clock.now, time.Hour, nil)
			startupEnd := rt.InitTally(tc.startedAt)
			if !startupEnd.Equal(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC)) {
				t.Fatalf("startupEnd = %v", startupEnd)
			}
			q := newFakeTimerQueue()
			ctx, cancel := context.WithCancel(context.Background())
			auditorDone := make(chan struct{})
			var mu sync.Mutex
			var emitted []string
			done := make(chan struct{})
			go func() {
				runAuditorTally(ctx, rt, tc.startedAt, startupEnd, auditorDone, clock.now, q.newTimer, func(s string) {
					mu.Lock()
					emitted = append(emitted, s)
					mu.Unlock()
				})
				close(done)
			}()
			req := q.next(t)
			wantWait := startupEnd.Add(auditorTallyGrace).Sub(tc.startedAt)
			if req.d != wantWait {
				t.Fatalf("first timer = %v, want %v", req.d, wantWait)
			}
			clock.set(startupEnd.Add(auditorTallyGrace))
			req.ch <- clock.now()
			req2 := q.next(t)
			if req2.d != time.Minute {
				t.Fatalf("second timer = %v, want 1m", req2.d)
			}
			mu.Lock()
			if len(emitted) != 1 {
				mu.Unlock()
				t.Fatalf("emitted = %d, want 1", len(emitted))
			}
			firstLine := emitted[0]
			mu.Unlock()
			tl, err := parseAuditorTallyLine(firstLine)
			if err != nil {
				t.Fatal(err)
			}
			if tl.PeriodSeconds != tc.wantPeriodS || tl.Attempts != 0 {
				t.Fatalf("startup tally = %+v, want period_s=%d attempts=0", tl, tc.wantPeriodS)
			}
			cancel()
			close(auditorDone)
			<-done
		})
	}

	// Verify early wakeup loops without emitting until nextEnd + auditorTallyGrace,
	// and emits quiet lines (attempts=0).
	startedAt := time.Date(2026, 12, 16, 1, 9, 30, 0, time.UTC)
	clock := &stepClock{t: startedAt}
	rt := newTestAuditorRuntime(t, &stubAuditorStore{ref: ref, alloc: 1000}, clock.now, time.Hour, nil)
	startupEnd := rt.InitTally(startedAt)
	q := newFakeTimerQueue()
	ctx, cancel := context.WithCancel(context.Background())
	auditorDone := make(chan struct{})
	var mu sync.Mutex
	var emitted []string
	done := make(chan struct{})
	go func() {
		runAuditorTally(ctx, rt, startedAt, startupEnd, auditorDone, clock.now, q.newTimer, func(s string) {
			mu.Lock()
			emitted = append(emitted, s)
			mu.Unlock()
		})
		close(done)
	}()

	req1 := q.next(t)
	if req1.d != 50*time.Second {
		t.Fatalf("req1 = %v, want 50s", req1.d)
	}
	// Wake early at 01:10:15Z (5s before 01:10:20Z).
	clock.set(time.Date(2026, 12, 16, 1, 10, 15, 0, time.UTC))
	req1.ch <- clock.now()
	req2 := q.next(t)
	if req2.d != 5*time.Second {
		t.Fatalf("req2 after early wake = %v, want 5s", req2.d)
	}
	mu.Lock()
	if len(emitted) != 0 {
		mu.Unlock()
		t.Fatalf("emitted early before grace: %v", emitted)
	}
	mu.Unlock()

	// Reach 01:10:20Z -> emit startup-partial line (period_s=30, attempts=0).
	clock.set(time.Date(2026, 12, 16, 1, 10, 20, 0, time.UTC))
	req2.ch <- clock.now()
	req3 := q.next(t)
	if req3.d != time.Minute {
		t.Fatalf("req3 = %v, want 1m", req3.d)
	}
	// Reach 01:11:20Z -> emit quiet aligned line (period_s=60, attempts=0).
	clock.set(time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC))
	req3.ch <- clock.now()
	req4 := q.next(t)
	if req4.d != time.Minute {
		t.Fatalf("req4 = %v, want 1m", req4.d)
	}
	mu.Lock()
	got := slices.Clone(emitted)
	mu.Unlock()
	if len(got) != 2 {
		t.Fatalf("emitted %d lines, want 2: %v", len(got), got)
	}
	t0, err := parseAuditorTallyLine(got[0])
	if err != nil {
		t.Fatal(err)
	}
	t1, err := parseAuditorTallyLine(got[1])
	if err != nil {
		t.Fatal(err)
	}
	if t0.WindowEnd != time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC) || t0.PeriodSeconds != 30 || t0.Attempts != 0 {
		t.Fatalf("t0 = %+v", t0)
	}
	if t1.WindowEnd != time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC) || t1.PeriodSeconds != 60 || t1.Attempts != 0 {
		t.Fatalf("t1 = %+v", t1)
	}
	cancel()
	close(auditorDone)
	<-done
	if !req4.stopped.Load() {
		t.Fatal("pending timer was not stopped on cancellation")
	}
}

func TestAuditorTallyInitAcrossMinuteBoundary(t *testing.T) {
	ref := store.LeaseRef{Workspace: "ws-bound", LeaseID: "L-bound"}
	fake, realStore := newFakeCommitStore(t, ref, 1000)
	commitTS := time.Date(2026, 12, 16, 1, 9, 59, 500_000_000, time.UTC)
	fake.SetCommitResponse(commitTS, &sppb.CommitResponse_CommitStats{MutationCount: 38})

	startedAt := time.Date(2026, 12, 16, 1, 9, 59, 0, time.UTC)
	clock := &stepClock{t: startedAt}
	st := &stubAuditorStore{real: realStore, ref: ref, alloc: 1000}
	rt := newTestAuditorRuntime(t, st, clock.now, 10*time.Millisecond, nil)
	startupEnd := rt.InitTally(startedAt)
	if !startupEnd.Equal(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC)) {
		t.Fatalf("startupEnd = %v", startupEnd)
	}

	src := &stubAuditorSource{ch: make(chan auditor.Delivery, 1)}
	d := encodeRefundDelivery(t, ref, 1, "a1", startedAt)
	src.ch <- d
	runCtx, cancelRun := context.WithCancel(context.Background())
	runDone := make(chan struct{})
	go func() {
		defer close(runDone)
		_ = rt.Run(runCtx, src)
	}()
	// Wait for the commit at 01:09:59.5Z to finish before starting runAuditorTally.
	eventually(t, 5*time.Second, "refund committed and acked", func() (bool, error) {
		return d.acks.Load() == 1, nil
	})
	cancelRun()
	<-runDone

	// Start runAuditorTally at 01:10:01Z (past the minute boundary). It must
	// still use the captured startupEnd (01:10:00Z) and period_s=1.
	clock.set(time.Date(2026, 12, 16, 1, 10, 1, 0, time.UTC))
	q := newFakeTimerQueue()
	tallyCtx, cancelTally := context.WithCancel(context.Background())
	auditorDone := make(chan struct{})
	var mu sync.Mutex
	var emitted []string
	tallyDone := make(chan struct{})
	go func() {
		runAuditorTally(tallyCtx, rt, startedAt, startupEnd, auditorDone, clock.now, q.newTimer, func(s string) {
			mu.Lock()
			emitted = append(emitted, s)
			mu.Unlock()
		})
		close(tallyDone)
	}()
	req := q.next(t)
	if req.d != 19*time.Second {
		t.Fatalf("timer wait = %v, want 19s (01:10:20Z - 01:10:01Z)", req.d)
	}
	clock.set(time.Date(2026, 12, 16, 1, 10, 20, 0, time.UTC))
	req.ch <- clock.now()
	_ = q.next(t)
	mu.Lock()
	got := slices.Clone(emitted)
	mu.Unlock()
	if len(got) != 1 {
		t.Fatalf("emitted %d lines, want 1", len(got))
	}
	tl, err := parseAuditorTallyLine(got[0])
	if err != nil {
		t.Fatal(err)
	}
	if tl.WindowEnd != startupEnd || tl.PeriodSeconds != 1 || tl.Successes != 1 ||
		tl.LateAttempts != 0 || tl.LateTotal != 0 {
		t.Fatalf("startup tally = %+v, want window_end=%v period_s=1 successes=1 late=0", tl, startupEnd)
	}
	cancelTally()
	close(auditorDone)
	<-tallyDone
}

func TestAuditorTallyShutdownWaitsForAuditorDoneAndFlushes(t *testing.T) {
	ref := store.LeaseRef{Workspace: "ws-shut", LeaseID: "L-shut"}
	fake, realStore := newFakeCommitStore(t, ref, 1000)
	fake.SetCommitResponse(time.Date(2026, 12, 16, 1, 10, 50, 0, time.UTC),
		&sppb.CommitResponse_CommitStats{MutationCount: 38})

	startedAt := time.Date(2026, 12, 16, 1, 9, 30, 0, time.UTC)
	clock := &stepClock{t: startedAt}
	inCommit := make(chan struct{})
	releaseCommit := make(chan struct{})
	var entered sync.Once
	st := &stubAuditorStore{
		real:  realStore,
		ref:   ref,
		alloc: 1000,
		commit: func(cctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
			entered.Do(func() { close(inCommit) })
			<-releaseCommit
			// Ignore cancellation once released so the in-flight commit can
			// finish and publish its result after ctx cancels.
			return realStore.Commit(context.WithoutCancel(cctx), reqs)
		},
	}
	rt := newTestAuditorRuntime(t, st, clock.now, 10*time.Millisecond, nil)
	startupEnd := rt.InitTally(startedAt)
	auditorDone := make(chan struct{})
	src := &stubAuditorSource{ch: make(chan auditor.Delivery, 1)}
	q := newFakeTimerQueue()

	var mu sync.Mutex
	var emitted []string
	emit := func(s string) {
		mu.Lock()
		emitted = append(emitted, s)
		mu.Unlock()
	}

	ctx, cancel := context.WithCancel(context.Background())
	lifeDone := make(chan error, 1)
	go func() {
		lifeDone <- lifecycle(ctx, func(p *parts) {
			p.run("auditor", func(ctx context.Context) error {
				defer close(auditorDone)
				return rt.Run(ctx, src)
			})
			p.run("auditor tally", func(ctx context.Context) error {
				runAuditorTally(ctx, rt, startedAt, startupEnd, auditorDone, clock.now, q.newTimer, emit)
				return nil
			})
		})
	}()

	// Emit startup line 01:10:00Z first.
	req1 := q.next(t)
	clock.set(time.Date(2026, 12, 16, 1, 10, 20, 0, time.UTC))
	req1.ch <- clock.now()
	_ = q.next(t)

	// Start a commit in minute 01:11:00Z and block inside Commit.
	clock.set(time.Date(2026, 12, 16, 1, 10, 49, 0, time.UTC))
	src.ch <- encodeRefundDelivery(t, ref, 1, "a1", clock.now())
	select {
	case <-inCommit:
	case <-time.After(5 * time.Second):
		t.Fatal("commit did not start")
	}

	// Shutdown at 01:11:10Z: 01:11:00Z is complete-in-grace (period_s=60) and
	// 01:12:00Z is the partial final minute (period_s=10).
	clock.set(time.Date(2026, 12, 16, 1, 11, 10, 0, time.UTC))
	cancel()

	// While the commit is still blocked, auditorDone stays open and
	// runAuditorTally must not flush yet.
	time.Sleep(50 * time.Millisecond)
	select {
	case <-auditorDone:
		t.Fatal("auditorDone closed before in-flight commit finished")
	default:
	}
	mu.Lock()
	midCount := len(emitted)
	mu.Unlock()
	if midCount != 1 {
		t.Fatalf("emitted %d lines before auditorDone closed, want 1", midCount)
	}

	close(releaseCommit)
	select {
	case err := <-lifeDone:
		if err != nil {
			t.Fatalf("lifecycle returned %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("lifecycle did not finish")
	}

	mu.Lock()
	got := slices.Clone(emitted)
	mu.Unlock()
	if len(got) != 3 {
		t.Fatalf("emitted %d lines, want 3:\n%s", len(got), strings.Join(got, "\n"))
	}
	wantEnds := []time.Time{
		time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC),
		time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
		time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC),
	}
	wantPeriods := []int64{30, 60, 10}
	wantSucc := []int64{0, 1, 0}
	for i, line := range got {
		tl, err := parseAuditorTallyLine(line)
		if err != nil {
			t.Fatalf("line %d: %v", i, err)
		}
		if !tl.WindowEnd.Equal(wantEnds[i]) || tl.PeriodSeconds != wantPeriods[i] || tl.Successes != wantSucc[i] {
			t.Fatalf("line %d = %+v, want end=%v period=%d succ=%d", i, tl, wantEnds[i], wantPeriods[i], wantSucc[i])
		}
	}
}

func TestAuditorTallyWedgedStoreDoesNotBlockFlushAndFailStopExits(t *testing.T) {
	ref := store.LeaseRef{Workspace: "ws-wedge", LeaseID: "L-wedge"}
	_, realStore := newFakeCommitStore(t, ref, 1000)
	startedAt := time.Date(2026, 12, 16, 1, 9, 30, 0, time.UTC)
	clock := &stepClock{t: startedAt}

	inCommit := make(chan struct{})
	wedge := make(chan struct{})
	var entered sync.Once
	st := &stubAuditorStore{
		real:  realStore,
		ref:   ref,
		alloc: 1000,
		commit: func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
			entered.Do(func() { close(inCommit) })
			<-wedge
			return nil, time.Time{}, errors.New("released")
		},
	}
	rt := newTestAuditorRuntime(t, st, clock.now, 10*time.Millisecond, nil)
	startupEnd := rt.InitTally(startedAt)

	src := &stubAuditorSource{ch: make(chan auditor.Delivery, 1)}
	src.ch <- encodeRefundDelivery(t, ref, 1, "a1", startedAt)
	rtCtx, cancelRT := context.WithCancel(context.Background())
	rtDone := make(chan struct{})
	go func() {
		defer close(rtDone)
		_ = rt.Run(rtCtx, src)
	}()
	t.Cleanup(func() {
		cancelRT()
		select {
		case <-wedge:
		default:
			close(wedge)
		}
		<-rtDone
	})

	select {
	case <-inCommit:
	case <-time.After(5 * time.Second):
		t.Fatal("wedged commit did not enter Store.Commit")
	}

	logBuf := &lines{}
	saved := log.Writer()
	log.SetOutput(logBuf)
	t.Cleanup(func() { log.SetOutput(saved) })

	auditorDone := make(chan struct{})
	tallyDone := make(chan struct{})
	exited := make(chan int, 2)
	lifeDone := make(chan error, 1)
	var mu sync.Mutex
	var emitted []string
	clock.set(time.Date(2026, 12, 16, 1, 9, 45, 0, time.UTC))

	go func() {
		lifeDone <- lifecycle(context.Background(), func(p *parts) {
			p.exit, p.failStop = func(code int) { exited <- code }, 80*time.Millisecond
			p.run("wedged", func(context.Context) error {
				<-wedge
				return nil
			})
			p.run("auditor tally", func(ctx context.Context) error {
				defer close(tallyDone)
				runAuditorTally(ctx, rt, startedAt, startupEnd, auditorDone, clock.now, newFakeTimerQueue().newTimer,
					func(s string) {
						mu.Lock()
						emitted = append(emitted, s)
						mu.Unlock()
					})
				return nil
			})
			// Mirror Runtime.Run returning ErrCommitStalled immediately while the
			// wedged Store.Commit still holds the lease's mutex.
			p.run("auditor", func(context.Context) error {
				defer close(auditorDone)
				return auditor.ErrCommitStalled
			})
		})
	}()

	select {
	case <-tallyDone:
	case <-time.After(2 * time.Second):
		t.Fatal("auditor tally blocked on wedged store call's lease mutex")
	}
	mu.Lock()
	got := slices.Clone(emitted)
	mu.Unlock()
	if len(got) != 1 {
		t.Fatalf("emitted %d lines, want 1: %v", len(got), got)
	}
	tl, err := parseAuditorTallyLine(got[0])
	if err != nil {
		t.Fatal(err)
	}
	if tl.InFlight != 1 || tl.PeriodSeconds != 15 {
		t.Fatalf("flushed tally = %+v, want in_flight=1 period_s=15", tl)
	}

	select {
	case code := <-exited:
		if code != 1 {
			t.Fatalf("exit code = %d, want 1", code)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("FailStop did not exit failed process")
	}
	if !strings.Contains(logBuf.String(), "service: the process had not stopped") {
		t.Fatalf("log missing failStop predicate: %q", logBuf.String())
	}

	close(wedge)
	select {
	case err := <-lifeDone:
		if !errors.Is(err, auditor.ErrCommitStalled) {
			t.Fatalf("lifecycle err = %v, want ErrCommitStalled", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("lifecycle did not return after unblocking wedge")
	}
}

type canaryBucketStat struct {
	commitAttempts int64
	avgBytes       float64
}

type canaryGateInput struct {
	procStart   time.Time
	startUTC    time.Time
	endUTC      time.Time
	cutoffEmit  time.Time
	freezeUTC   time.Time
	decisionUTC time.Time
	collectUTC  time.Time
	priorDecUTC time.Time
	lines       []string
	alertLines  []string
	buckets     map[time.Time]canaryBucketStat
}

type canaryGateResult struct {
	cleared bool
	reasons []string
}

func (r canaryGateResult) hasReason(sub string) bool {
	return slices.ContainsFunc(r.reasons, func(s string) bool { return strings.Contains(s, sub) })
}

func evalCanaryGate(in canaryGateInput) canaryGateResult {
	var reasons []string
	fail := func(msg string) { reasons = append(reasons, msg) }
	done := func() canaryGateResult { return canaryGateResult{cleared: len(reasons) == 0, reasons: reasons} }
	if len(in.lines) == 0 {
		fail("missing lines")
		return done()
	}
	if in.freezeUTC.IsZero() {
		fail("missing FREEZE_UTC")
	}
	if in.decisionUTC.IsZero() || !in.decisionUTC.UTC().Equal(in.decisionUTC.UTC().Truncate(time.Minute)) {
		fail("DECISION_UTC not minute-aligned")
	}
	if !in.decisionUTC.IsZero() && in.collectUTC.Before(in.decisionUTC.Add(time.Minute)) {
		fail("COLLECT_UTC before DECISION_UTC + 1m")
	}
	if !in.priorDecUTC.IsZero() && in.decisionUTC.Before(in.priorDecUTC.Add(time.Minute)) {
		fail("DECISION_UTC before prior DECISION_UTC + 1m")
	}
	for _, al := range in.alertLines {
		labels, _, _, err := parseAlertLine(al)
		if err != nil {
			fail("alert parse error: " + err.Error())
			continue
		}
		kind := labels["fastpath_alert"]
		if kind == "" {
			fail("alert missing labels.fastpath_alert")
			continue
		}
		fail("unresolved alert: " + kind)
	}
	parsed := make([]auditor.Tally, 0, len(in.lines))
	seen := map[time.Time]bool{}
	for _, line := range in.lines {
		tl, err := parseAuditorTallyLine(line)
		if err != nil {
			fail("parse error: " + err.Error())
			return done()
		}
		if seen[tl.WindowEnd] {
			fail("duplicate window_end")
			continue
		}
		seen[tl.WindowEnd] = true
		if tl.Attempts != tl.Successes+tl.Failures+tl.Skipped {
			fail("attempts identity")
		}
		var classSum int64
		for _, v := range tl.FailureClasses {
			classSum += v
		}
		if classSum != tl.Failures {
			fail("failure_classes identity")
		}
		if tl.StatsCallbacks != tl.Successes {
			fail("stats_callbacks identity")
		}
		if tl.StatsMissingCallbacks != 0 || tl.StatsNil != 0 {
			fail("stats_nil or missing callback")
		}
		if tl.AcceptedEntries != tl.CommittedLeases+tl.Refusals+tl.Malformed {
			fail("accepted_entries identity")
		}
		if tl.LateAttempts < 0 || tl.InFlight < 0 {
			fail("negative late or in_flight")
		}
		if tl.Underestimates > 0 || tl.Failures > 0 || tl.Malformed > 0 || tl.Skipped > 0 || tl.Refusals > 0 {
			fail("disqualifying failure or refusal")
		}
		parsed = append(parsed, tl)
	}
	slices.SortFunc(parsed, func(a, b auditor.Tally) int { return a.WindowEnd.Compare(b.WindowEnd) })
	l0 := parsed[0]
	if l0.PeriodSeconds < 0 || l0.PeriodSeconds > 59 {
		fail("missing startup-partial line")
	}
	minStart := tallyMinuteEnd(in.procStart)
	if l0.WindowEnd.Before(minStart) || l0.WindowEnd.After(in.startUTC) {
		fail("L0 window_end out of range")
	}
	byEnd := make(map[time.Time]auditor.Tally, len(parsed))
	for i, tl := range parsed {
		if i == 0 {
			if tl.LateTotal != tl.LateAttempts {
				fail("L0 late_total")
			}
		} else if tl.LateTotal != parsed[i-1].LateTotal+tl.LateAttempts {
			fail("late_total monotonicity")
		}
		byEnd[tl.WindowEnd] = tl
	}
	for end := l0.WindowEnd; !end.After(in.decisionUTC); end = end.Add(time.Minute) {
		tl, ok := byEnd[end]
		if !ok {
			fail("missing line " + end.Format(time.RFC3339))
			continue
		}
		if end.After(l0.WindowEnd) && tl.PeriodSeconds != 60 {
			fail("non-startup period_s != 60")
		}
	}
	var cutoff time.Time
	firstAfterEnd := in.endUTC.Add(time.Minute)
	for _, tl := range parsed {
		if !tl.WindowEnd.Before(firstAfterEnd) && tl.InFlight == 0 {
			cutoff = tl.WindowEnd
			break
		}
	}
	if cutoff.IsZero() {
		fail("missing CUTOFF_UTC")
	} else {
		minDec := cutoff.Add(time.Minute)
		if !in.cutoffEmit.IsZero() && tallyMinuteEnd(in.cutoffEmit).After(minDec) {
			minDec = tallyMinuteEnd(in.cutoffEmit)
		}
		if !in.freezeUTC.IsZero() {
			if ft := in.freezeUTC.UTC().Truncate(time.Minute); ft.After(minDec) {
				minDec = ft
			}
		}
		if in.decisionUTC.Before(minDec) {
			fail("DECISION_UTC below freeze/cutoff bound")
		}
	}
	if dec, ok := byEnd[in.decisionUTC]; ok {
		if dec.InFlight != 0 {
			fail("DECISION_UTC in_flight > 0")
		}
		if dec.LateTotal != 0 {
			fail("late_total > 0")
		}
	} else if !cutoff.IsZero() && byEnd[cutoff].LateTotal != 0 {
		fail("late_total > 0")
	}
	var totalSucc, shapeCharged, shapeReturn int64
	for bEnd := in.startUTC.Add(10 * time.Minute); !bEnd.After(in.endUTC); bEnd = bEnd.Add(10 * time.Minute) {
		var bSucc, bInv, bEstBytes int64
		for end := bEnd.Add(-9 * time.Minute); !end.After(bEnd); end = end.Add(time.Minute) {
			tl := byEnd[end]
			bSucc += tl.Successes
			bInv += tl.Attempts - tl.Skipped
			bEstBytes += tl.EstBytesSum
			shapeCharged += tl.ShapeChargedAccounting
			shapeReturn += tl.ShapeReturnHeavy
		}
		totalSucc += bSucc
		st, has := in.buckets[bEnd]
		if bInv == 0 {
			if has && st.commitAttempts != 0 {
				fail("unexpected bucket row")
			}
			continue
		}
		if !has || st.commitAttempts < bSucc || st.commitAttempts > bInv {
			fail("bucket count mismatch")
		}
		if bSucc > 0 && st.avgBytes*float64(bSucc) > float64(bEstBytes) {
			fail("avg_bytes exceeds estimate")
		}
	}
	if totalSucc == 0 {
		fail("zero active buckets")
	}
	if shapeCharged == 0 || shapeReturn == 0 {
		fail("missing live-gate shape")
	}
	return done()
}

func buildEligibleCanaryInput(startUTC, endUTC, cutoffUTC, cutoffEmit, freezeUTC, decisionUTC, collectUTC time.Time,
	overrides map[time.Time]auditor.Tally) canaryGateInput {
	procStart := time.Date(2026, 12, 16, 0, 58, 30, 0, time.UTC)
	l0End := tallyMinuteEnd(procStart) // 00:59:00Z
	shapeMinute := startUTC.Add(2 * time.Minute)
	var rawLines []string
	buckets := map[time.Time]canaryBucketStat{}
	for end := l0End; !end.After(decisionUTC); end = end.Add(time.Minute) {
		tl := auditor.Tally{WindowEnd: end, PeriodSeconds: 60, Rounds: 60}
		if end.Equal(l0End) {
			tl.PeriodSeconds = 30
		}
		if end.After(endUTC) && end.Before(cutoffUTC) {
			tl.InFlight = 1
		}
		if end.Equal(shapeMinute) {
			tl.Attempts = 1
			tl.Successes = 1
			tl.StatsCallbacks = 1
			tl.AcceptedEntries = 1
			tl.CommittedLeases = 1
			tl.EstBytesSum = 20_000
			tl.EstBytesMax = 20_000
			tl.EstMutSum = 5_000
			tl.EstMutMax = 5_000
			tl.ActualMutSum = 200
			tl.ActualMutMax = 200
			tl.ShapeChargedAccounting = 1
			tl.ShapeReturnHeavy = 1
		}
		if ov, ok := overrides[end]; ok {
			tl = ov
		}
		if end.After(startUTC) && !end.After(endUTC) {
			offset := end.Sub(startUTC) - time.Minute
			bEnd := startUTC.Add((offset/(10*time.Minute) + 1) * 10 * time.Minute)
			st := buckets[bEnd]
			st.commitAttempts += tl.Successes
			st.avgBytes = 100
			buckets[bEnd] = st
		}
		rawLines = append(rawLines, auditorTallyLine(tl))
	}
	for bEnd, st := range buckets {
		if st.commitAttempts == 0 {
			delete(buckets, bEnd)
		}
	}
	return canaryGateInput{
		procStart:   procStart,
		startUTC:    startUTC,
		endUTC:      endUTC,
		cutoffEmit:  cutoffEmit,
		freezeUTC:   freezeUTC,
		decisionUTC: decisionUTC,
		collectUTC:  collectUTC,
		lines:       rawLines,
		buckets:     buckets,
	}
}

func TestCanaryGateCompletenessAndDecisionBoundary(t *testing.T) {
	at := func(h, m, s int) time.Time { return time.Date(2026, 12, 16, h, m, s, 0, time.UTC) }
	// COLLECT_UTC = 01:13:05Z has Truncate(1m) > DECISION_UTC (01:12:00Z),
	// while FREEZE_UTC = 01:11:25Z satisfies Truncate(1m) <= DECISION_UTC.
	okIn := buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 12, 0), at(1, 13, 5), nil)
	if res := evalCanaryGate(okIn); !res.cleared {
		t.Fatalf("expected valid sequence (with shape_manifest_100=0) to clear: %v", res.reasons)
	}

	dropAt := func(in canaryGateInput, end time.Time) canaryGateInput {
		out := in
		out.lines = nil
		want := end.Format(time.RFC3339)
		for _, l := range in.lines {
			if !strings.Contains(l, "window_end="+want+" ") {
				out.lines = append(out.lines, l)
			}
		}
		return out
	}

	cases := []struct {
		name string
		in   canaryGateInput
		want string
	}{
		{
			name: "missing startup-partial line",
			in:   dropAt(okIn, at(0, 59, 0)),
			want: "missing startup-partial line",
		},
		{
			name: "missing pre-window line",
			in:   dropAt(okIn, at(1, 0, 0)),
			want: "missing line 2026-12-16T01:00:00Z",
		},
		{
			name: "missing trailing line between END_UTC and CUTOFF_UTC",
			in: dropAt(buildEligibleCanaryInput(
				at(1, 0, 0), at(1, 10, 0), at(1, 12, 0), at(1, 12, 20), at(1, 12, 25), at(1, 13, 0), at(1, 14, 0), nil,
			), at(1, 11, 0)),
			want: "missing line 2026-12-16T01:11:00Z",
		},
		{
			name: "missing DECISION_UTC line",
			in:   dropAt(okIn, at(1, 12, 0)),
			want: "missing line 2026-12-16T01:12:00Z",
		},
		{
			name: "missing line strictly between CUTOFF_UTC and DECISION_UTC",
			in: dropAt(buildEligibleCanaryInput(
				at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 13, 0), at(1, 14, 0), nil,
			), at(1, 12, 0)),
			want: "missing line 2026-12-16T01:12:00Z",
		},
		{
			name: "missing FREEZE_UTC",
			in: func() canaryGateInput {
				c := okIn
				c.freezeUTC = time.Time{}
				return c
			}(),
			want: "missing FREEZE_UTC",
		},
		{
			name: "DECISION_UTC below CUTOFF_UTC + 1m",
			in: func() canaryGateInput {
				c := okIn
				c.decisionUTC = at(1, 11, 0)
				return c
			}(),
			want: "DECISION_UTC below freeze/cutoff bound",
		},
		{
			name: "DECISION_UTC below minuteEnd(cutoff_emit)",
			in: func() canaryGateInput {
				c := okIn
				c.cutoffEmit = at(1, 12, 5)
				return c
			}(),
			want: "DECISION_UTC below freeze/cutoff bound",
		},
		{
			name: "DECISION_UTC below FREEZE_UTC.Truncate(1m)",
			in: func() canaryGateInput {
				c := okIn
				c.freezeUTC = at(1, 13, 1)
				return c
			}(),
			want: "DECISION_UTC below freeze/cutoff bound",
		},
		{
			name: "in_flight > 0 on DECISION_UTC",
			in: buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 12, 0), at(1, 13, 0),
				map[time.Time]auditor.Tally{at(1, 12, 0): {WindowEnd: at(1, 12, 0), PeriodSeconds: 60, InFlight: 1}}),
			want: "DECISION_UTC in_flight > 0",
		},
		{
			name: "in_flight > 0 on extended 20m window DECISION_UTC",
			in: buildEligibleCanaryInput(at(1, 0, 0), at(1, 20, 0), at(1, 21, 0), at(1, 21, 20), at(1, 21, 25), at(1, 22, 0), at(1, 23, 0),
				map[time.Time]auditor.Tally{at(1, 22, 0): {WindowEnd: at(1, 22, 0), PeriodSeconds: 60, InFlight: 1}}),
			want: "DECISION_UTC in_flight > 0",
		},
		{
			name: "in_flight > 0 on fresh retry-excess observation DECISION_UTC",
			in: buildEligibleCanaryInput(at(1, 10, 0), at(1, 20, 0), at(1, 21, 0), at(1, 21, 20), at(1, 21, 25), at(1, 22, 0), at(1, 23, 0),
				map[time.Time]auditor.Tally{at(1, 22, 0): {WindowEnd: at(1, 22, 0), PeriodSeconds: 60, InFlight: 2}}),
			want: "DECISION_UTC in_flight > 0",
		},
		{
			name: "missing cutoff (in_flight > 0 on all lines >= END_UTC + 1m)",
			in: buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 15, 0), at(1, 15, 20), at(1, 11, 25), at(1, 12, 0), at(1, 13, 0),
				nil),
			want: "missing CUTOFF_UTC",
		},
		{
			name: "delayed cutoff with late_total == 1 on cutoff line",
			in: func() canaryGateInput {
				c := buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 12, 0), at(1, 12, 20), at(1, 12, 25), at(1, 13, 0), at(1, 14, 0),
					map[time.Time]auditor.Tally{
						at(1, 12, 0): {WindowEnd: at(1, 12, 0), PeriodSeconds: 60, LateAttempts: 1, LateTotal: 1},
						at(1, 13, 0): {WindowEnd: at(1, 13, 0), PeriodSeconds: 60, LateAttempts: 0, LateTotal: 1},
					})
				return c
			}(),
			want: "late_total > 0",
		},
		{
			name: "delayed cutoff with late_total == 1 on later late_attempts == 0 line",
			in: buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 13, 0), at(1, 14, 0),
				map[time.Time]auditor.Tally{
					at(1, 11, 0): {WindowEnd: at(1, 11, 0), PeriodSeconds: 60, LateAttempts: 1, LateTotal: 1},
					at(1, 12, 0): {WindowEnd: at(1, 12, 0), PeriodSeconds: 60, LateAttempts: 0, LateTotal: 1},
					at(1, 13, 0): {WindowEnd: at(1, 13, 0), PeriodSeconds: 60, LateAttempts: 0, LateTotal: 1},
				}),
			want: "late_total > 0",
		},
		{
			name: "duplicate window_end",
			in: func() canaryGateInput {
				c := okIn
				c.lines = append(slices.Clone(okIn.lines), okIn.lines[3])
				return c
			}(),
			want: "duplicate window_end",
		},
		{
			name: "broken late_total monotonicity",
			in: buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 12, 0), at(1, 13, 0),
				map[time.Time]auditor.Tally{
					at(1, 11, 0): {WindowEnd: at(1, 11, 0), PeriodSeconds: 60, LateAttempts: 1, LateTotal: 1},
					at(1, 12, 0): {WindowEnd: at(1, 12, 0), PeriodSeconds: 60, LateAttempts: 0, LateTotal: 0},
				}),
			want: "late_total monotonicity",
		},
		{
			name: "L0 late_total mismatch",
			in: buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 12, 0), at(1, 13, 0),
				map[time.Time]auditor.Tally{
					at(0, 59, 0): {WindowEnd: at(0, 59, 0), PeriodSeconds: 30, LateAttempts: 0, LateTotal: 1},
				}),
			want: "L0 late_total",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			res := evalCanaryGate(tc.in)
			if res.cleared || !res.hasReason(tc.want) {
				t.Fatalf("got cleared=%v reasons=%v, want hold containing %q", res.cleared, res.reasons, tc.want)
			}
		})
	}
}

func TestCanaryGateM29CutoffGraceAttempt(t *testing.T) {
	at := func(h, m, s int) time.Time { return time.Date(2026, 12, 16, h, m, s, 0, time.UTC) }
	for _, kind := range []string{"failed", "zero_ts_malformed"} {
		t.Run(kind, func(t *testing.T) {
			ref := store.LeaseRef{Workspace: "ws-m29", LeaseID: "L-m29-" + kind}
			clock := &stepClock{t: at(1, 10, 30)}
			doneAttempt := make(chan struct{})
			var once sync.Once
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			st := &stubAuditorStore{
				ref:   ref,
				alloc: 1000,
				commit: func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
					clock.set(at(1, 11, 5)) // finishes during 01:11:00Z emission grace
					cancel()                // prevent recovery or a second commit tick before rt.Run exits
					defer once.Do(func() { close(doneAttempt) })
					if kind == "failed" {
						return nil, time.Time{}, status.Error(codes.Unavailable, "grace fail")
					}
					return []store.CommitResult{{Ref: ref, NewVersion: 1, State: "open"}}, time.Time{}, nil
				},
			}
			rt := newTestAuditorRuntime(t, st, clock.now, 10*time.Millisecond, nil)
			rt.InitTally(at(0, 58, 30))
			src := &stubAuditorSource{ch: make(chan auditor.Delivery, 1)}
			src.ch <- encodeRefundDelivery(t, ref, 1, "a1", at(1, 10, 29))
			runDone := make(chan struct{})
			go func() {
				defer close(runDone)
				_ = rt.Run(ctx, src)
			}()
			select {
			case <-doneAttempt:
			case <-time.After(5 * time.Second):
				t.Fatal("commit attempt did not run")
			}
			cancel()
			<-runDone

			tl11 := rt.TakeTally(at(1, 11, 0), at(1, 11, 20), 60, true)
			if tl11.InFlight != 0 || tl11.LateTotal != 0 || tl11.Failures != 0 || tl11.Malformed != 0 {
				t.Fatalf("01:11:00Z = %+v, want clean cutoff", tl11)
			}
			tl12 := rt.TakeTally(at(1, 12, 0), at(1, 12, 20), 60, true)
			if tl12.Failures != 1 || tl12.LateAttempts != 0 || tl12.LateTotal != 0 {
				t.Fatalf("01:12:00Z = %+v, want failures=1 late=0", tl12)
			}
			if kind == "zero_ts_malformed" && (tl12.Malformed != 1 || tl12.FailureClasses["malformed"] != 1) {
				t.Fatalf("01:12:00Z malformed = %+v", tl12)
			}
			in := buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 12, 0), at(1, 13, 0),
				map[time.Time]auditor.Tally{at(1, 11, 0): tl11, at(1, 12, 0): tl12})
			incomplete := in
			incomplete.lines = in.lines[:len(in.lines)-1]
			if res := evalCanaryGate(incomplete); res.cleared || !res.hasReason("missing line") {
				t.Fatalf("expected incomplete hold through 01:11:00Z, got %+v", res)
			}
			if res := evalCanaryGate(in); res.cleared || !res.hasReason("disqualifying failure") {
				t.Fatalf("expected failed hold once 01:12:00Z collected, got %+v", res)
			}
		})
	}
}

func TestCanaryGateM30PostCutoffDecisionSuspension(t *testing.T) {
	at := func(h, m, s int) time.Time { return time.Date(2026, 12, 16, h, m, s, 0, time.UTC) }
	ref := store.LeaseRef{Workspace: "ws-m30", LeaseID: "L-m30"}
	fake, realStore := newFakeCommitStore(t, ref, 1000)
	fake.SetCommitResponse(at(1, 11, 59), nil) // StatsPresent == false

	clock := &stepClock{t: at(1, 11, 20)}
	paused := make(chan struct{})
	resume := make(chan struct{})
	var once sync.Once
	st := &stubAuditorStore{
		real:  realStore,
		ref:   ref,
		alloc: 1000,
		commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
			// realStore.Commit invokes the per-call sink synchronously before returning.
			res, ts, err := realStore.Commit(ctx, reqs)
			clock.set(at(1, 12, 5))
			once.Do(func() { close(paused) })
			<-resume
			return res, ts, err
		},
	}
	rt := newTestAuditorRuntime(t, st, clock.now, 10*time.Millisecond, nil)
	rt.InitTally(at(0, 58, 30))
	tl11 := rt.TakeTally(at(1, 11, 0), at(1, 11, 20), 60, true)
	if tl11.InFlight != 0 || tl11.LateTotal != 0 || tl11.StatsNil != 0 || tl11.Failures != 0 || tl11.Malformed != 0 {
		t.Fatalf("01:11:00Z = %+v", tl11)
	}

	clock.set(at(1, 11, 58))
	src := &stubAuditorSource{ch: make(chan auditor.Delivery, 1)}
	d := encodeRefundDelivery(t, ref, 1, "a1", at(1, 11, 58))
	src.ch <- d
	ctx, cancel := context.WithCancel(context.Background())
	runDone := make(chan struct{})
	go func() {
		defer close(runDone)
		_ = rt.Run(ctx, src)
	}()
	t.Cleanup(func() {
		select {
		case <-resume:
		default:
			close(resume)
		}
		cancel()
		<-runDone
	})

	select {
	case <-paused:
	case <-time.After(5 * time.Second):
		t.Fatal("commit did not pause after sink")
	}

	// Emit DECISION_UTC = 01:12:00Z at 01:12:20Z while suspended.
	tl12 := rt.TakeTally(at(1, 12, 0), at(1, 12, 20), 60, true)
	if tl12.InFlight != 1 || tl12.StatsNil != 0 || tl12.LateAttempts != 0 || tl12.LateTotal != 0 {
		t.Fatalf("01:12:00Z = %+v, want in_flight=1 stats_nil=0 late=0", tl12)
	}

	// At COLLECT_UTC = 01:13:00Z (before resumption at 01:13:01Z, so before both
	// in-memory publication and summary emission), the gate holds solely on
	// DECISION_UTC in_flight == 1.
	in := buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 12, 0), at(1, 13, 0),
		map[time.Time]auditor.Tally{at(1, 11, 0): tl11, at(1, 12, 0): tl12})
	res := evalCanaryGate(in)
	if res.cleared || len(res.reasons) != 1 || !res.hasReason("DECISION_UTC in_flight > 0") {
		t.Fatalf("at 01:13:00Z expected sole hold on in_flight, got %+v", res)
	}

	// Resume at 01:13:01Z so recordAttempt routes the late attempt into 01:13:00Z.
	clock.set(at(1, 13, 1))
	close(resume)
	eventually(t, 5*time.Second, "resumed commit acked", func() (bool, error) {
		return d.acks.Load() == 1, nil
	})
	cancel()
	<-runDone

	tl13 := rt.TakeTally(at(1, 13, 0), at(1, 13, 20), 60, true)
	if tl13.InFlight != 0 || tl13.StatsNil != 1 || tl13.LateAttempts != 1 || tl13.LateTotal != 1 {
		t.Fatalf("01:13:00Z = %+v, want in_flight=0 stats_nil=1 late=1", tl13)
	}
	in2 := in
	in2.priorDecUTC = in.decisionUTC
	in2.decisionUTC = at(1, 13, 0)
	in2.freezeUTC = at(1, 13, 5)
	in2.collectUTC = at(1, 14, 0)
	in2.lines = append(slices.Clone(in.lines), auditorTallyLine(tl13))
	res2 := evalCanaryGate(in2)
	if res2.cleared || !res2.hasReason("stats_nil") || !res2.hasReason("late_total > 0") {
		t.Fatalf("at 01:14:00Z expected hold on stats_nil and late_total, got %+v", res2)
	}
}

func TestCanaryGateS45RejectedCheckpointAlertHold(t *testing.T) {
	at := func(h, m, s int) time.Time { return time.Date(2026, 12, 16, h, m, s, 0, time.UTC) }
	ref := store.LeaseRef{Workspace: "ws-s45", LeaseID: "L-s45"}
	fake, realStore := newFakeCommitStore(t, ref, 100)
	fake.SetCommitResponse(at(1, 5, 10), &sppb.CommitResponse_CommitStats{MutationCount: 38})

	var alertBuf lines
	clock := &stepClock{t: at(1, 5, 10)}
	st := &stubAuditorStore{real: realStore, ref: ref, alloc: 100}
	rt := newTestAuditorRuntime(t, st, clock.now, 10*time.Millisecond, func(subject, what string) {
		writeAlert(&alertBuf, subject, what)
	})
	rt.InitTally(at(0, 58, 30))

	data, err := record.Encode(record.Record{
		Version:    1,
		Lease:      ref.LeaseID,
		Epoch:      1,
		Seq:        1,
		Kind:       record.Checkpoint,
		Checkpoint: &record.CheckpointOf{Return: 500, KeyStatus: 7},
	})
	if err != nil {
		t.Fatal(err)
	}
	src := &stubAuditorSource{ch: make(chan auditor.Delivery, 1)}
	d := &stubDelivery{lease: ref.LeaseID, data: data, pub: at(1, 5, 10)}
	src.ch <- d
	ctx, cancel := context.WithCancel(context.Background())
	runDone := make(chan struct{})
	go func() {
		defer close(runDone)
		_ = rt.Run(ctx, src)
	}()
	eventually(t, 5*time.Second, "rejected checkpoint committed", func() (bool, error) {
		return d.acks.Load() == 1, nil
	})
	cancel()
	<-runDone

	tl := rt.TakeTally(at(1, 6, 0), at(1, 6, 20), 60, true)
	if tl.Successes != 1 || tl.Failures != 0 || tl.Malformed != 0 || tl.Underestimates != 0 || tl.Refusals != 0 ||
		tl.StatsCallbacks != 1 || tl.StatsNil != 0 {
		t.Fatalf("rejected checkpoint tally = %+v, want clean success", tl)
	}
	alertLine := strings.TrimSpace(alertBuf.String())
	labels, _, _, err := parseAlertLine(alertLine)
	if err != nil || labels["fastpath_alert"] != "audit_fault" {
		t.Fatalf("writeAlert output = %q (err=%v, labels=%v), want audit_fault", alertLine, err, labels)
	}

	// Build reconciled window [01:00, 01:10) with tl at 01:06 and both required
	// live-gate shapes supplied on sibling minute 01:02 (matching bucket total = 2).
	base := buildEligibleCanaryInput(at(1, 0, 0), at(1, 10, 0), at(1, 11, 0), at(1, 11, 20), at(1, 11, 25), at(1, 12, 0), at(1, 13, 0),
		map[time.Time]auditor.Tally{at(1, 6, 0): tl})
	if base.buckets[at(1, 10, 0)].commitAttempts != 2 {
		t.Fatalf("bucket commitAttempts = %d, want 2", base.buckets[at(1, 10, 0)].commitAttempts)
	}
	if res := evalCanaryGate(base); !res.cleared {
		t.Fatalf("alert-free control failed to clear: %v", res.reasons)
	}

	for _, tc := range []struct {
		kind string
		line string
	}{
		{"audit_fault", alertLine},
		{"fault_usage", formatAlertLine("L-s45", auditor.AlertFaultUsage)},
		{"gap", formatAlertLine("L-s45", auditor.AlertGap)},
	} {
		withAlert := base
		withAlert.alertLines = []string{tc.line}
		res := evalCanaryGate(withAlert)
		if res.cleared || !res.hasReason("unresolved alert: "+tc.kind) {
			t.Fatalf("gate did not hold on %s: %+v", tc.kind, res)
		}
	}
}

func formatAlertLine(subject, what string) string {
	var buf bytes.Buffer
	writeAlert(&buf, subject, what)
	return strings.TrimSpace(buf.String())
}
