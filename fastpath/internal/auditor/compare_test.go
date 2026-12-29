package auditor

import (
	"bytes"
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

type compareAlert struct {
	subject string
	what    string
}

type fakeCompareStore struct {
	pageHolds int // packs a page ends after for its bytes, or 0
	mu        sync.Mutex
	packs     []store.DonePack
	records   map[string]store.LeaseRecord
	auths     map[string]store.CompareAuthRow
	res       map[string]store.CompareReservationRow
	gens      map[string]store.CompareGenerationRow

	packsErr error
	// packsBefore is how many packs a page that fails gives first.
	packsBefore int
	recErr      error
	authErr     error
	resErr      error
	genErr      error

	onDonePacks   func(call int)
	onReadRecords func(call int, ids []string)
	packCalls     int
	recCalls      int
	callOrder     []string
	readRecIDs    [][]string
	readAuthIDs   [][]string
	readResIDs    [][]string
	readGenIDs    [][]string
	// onRead is called as each read answers, with which it was.
	onRead func(read string)
}

func newFakeCompareStore() *fakeCompareStore {
	return &fakeCompareStore{
		records: map[string]store.LeaseRecord{},
		auths:   map[string]store.CompareAuthRow{},
		res:     map[string]store.CompareReservationRow{},
		gens:    map[string]store.CompareGenerationRow{},
	}
}

// told is what happens as a read answers, which onRead says.
func (s *fakeCompareStore) told(read string) {
	if s.onRead != nil {
		s.onRead(read)
	}
}

func (s *fakeCompareStore) DonePacks(_ context.Context, start, end time.Time, after *store.DonePackCursor, limit int) ([]store.DonePack, bool, error) {
	s.mu.Lock()
	s.packCalls++
	call := s.packCalls
	s.callOrder = append(s.callOrder, "packs")
	hook := s.onDonePacks
	defer s.told("packs")
	err, before := s.packsErr, s.packsBefore
	var matching []store.DonePack
	for _, p := range s.packs {
		t := p.WorkDoneAt.UTC()
		if t.Before(start.UTC()) || !t.Before(end.UTC()) {
			continue
		}
		if after != nil {
			c := cmp.Or(
				t.Compare(after.WorkDoneAt.UTC()),
				strings.Compare(p.Ref.Workspace, after.Ref.Workspace),
				strings.Compare(p.Ref.LeaseID, after.Ref.LeaseID),
				cmp.Compare(p.CommitVersion, after.CommitVersion),
			)
			if c <= 0 {
				continue
			}
		}
		matching = append(matching, p)
	}
	s.mu.Unlock()
	if hook != nil {
		hook(call)
	}
	slices.SortFunc(matching, func(a, b store.DonePack) int {
		return cmp.Or(
			a.WorkDoneAt.UTC().Compare(b.WorkDoneAt.UTC()),
			strings.Compare(a.Ref.Workspace, b.Ref.Workspace),
			strings.Compare(a.Ref.LeaseID, b.Ref.LeaseID),
			cmp.Compare(a.CommitVersion, b.CommitVersion),
		)
	})
	if err != nil {
		return matching[:min(before, len(matching))], false, err
	}
	// As the store does: a page ends at its limit, or before it at the bytes it
	// may hold, and either way may have another after it.
	if s.pageHolds > 0 {
		limit = min(limit, s.pageHolds)
	}
	matching = matching[:min(len(matching), limit)]
	return matching, len(matching) == limit, nil
}

func (s *fakeCompareStore) ReadLeaseRecords(_ context.Context, authIDs []string) (map[string]store.LeaseRecord, error) {
	s.mu.Lock()
	s.recCalls++
	call := s.recCalls
	s.callOrder = append(s.callOrder, "records")
	s.readRecIDs = append(s.readRecIDs, slices.Clone(authIDs))
	hook := s.onReadRecords
	defer s.told("records")
	err := s.recErr
	out := map[string]store.LeaseRecord{}
	for _, id := range authIDs {
		if r, ok := s.records[id]; ok {
			out[id] = r
		}
	}
	s.mu.Unlock()
	if hook != nil {
		hook(call, authIDs)
	}
	if err != nil {
		return nil, err
	}
	return out, nil
}

func (s *fakeCompareStore) ReadCompareAuthorizations(_ context.Context, ids []string) (map[string]store.CompareAuthRow, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.callOrder = append(s.callOrder, "auths")
	defer s.told("auths")
	s.readAuthIDs = append(s.readAuthIDs, slices.Clone(ids))
	if s.authErr != nil {
		return nil, s.authErr
	}
	out := map[string]store.CompareAuthRow{}
	for _, id := range ids {
		if r, ok := s.auths[id]; ok {
			out[id] = r
		}
	}
	return out, nil
}

func (s *fakeCompareStore) ReadCompareReservations(_ context.Context, ids []string) (map[string]store.CompareReservationRow, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.callOrder = append(s.callOrder, "res")
	defer s.told("res")
	s.readResIDs = append(s.readResIDs, slices.Clone(ids))
	if s.resErr != nil {
		return nil, s.resErr
	}
	out := map[string]store.CompareReservationRow{}
	for _, id := range ids {
		if r, ok := s.res[id]; ok {
			out[id] = r
		}
	}
	return out, nil
}

func (s *fakeCompareStore) ReadCompareGenerations(_ context.Context, ids []string) (map[string]store.CompareGenerationRow, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.callOrder = append(s.callOrder, "gens")
	defer s.told("gens")
	s.readGenIDs = append(s.readGenIDs, slices.Clone(ids))
	if s.genErr != nil {
		return nil, s.genErr
	}
	out := map[string]store.CompareGenerationRow{}
	for _, id := range ids {
		if r, ok := s.gens[id]; ok {
			out[id] = r
		}
	}
	return out, nil
}

type compareFixture struct {
	clock   *fakeClock
	store   *fakeCompareStore
	members *fakeMembers
	mu      sync.Mutex
	alerts  []compareAlert
	lines   []string
	// shorts are the lines that name a short record of Python's.
	shorts []string
	sleeps []time.Duration
}

func newCompareFixture(now time.Time) *compareFixture {
	f := &compareFixture{
		clock:   &fakeClock{t: now},
		store:   newFakeCompareStore(),
		members: &fakeMembers{},
	}
	f.members.read = f.clock.now
	f.members.serving([]string{"node-a"})
	return f
}

// heldTest is what the lease held for every request of these tests: no more than
// the request's own estimate, as it can be.
const heldTest = 90

// sealFor and openTest are the envelopes of these tests, which name what they
// were sealed for in the clear, but for what was held and the end of life: every
// record of these tests has that one, cut to what Python's time holds. One for a
// request that streams ends in streamsToo, after what it was admitted with, if
// its row is marked (sealedRow).
func sealFor(leaseAuth string, lease store.LeaseRef) string {
	return strings.Join([]string{"SEALED", leaseAuth, lease.Workspace, lease.LeaseID}, "|")
}

func sealedRow(leaseAuth string, rec vectorRecord) string {
	return sealFor(leaseAuth, store.LeaseRef{Workspace: rec.WorkspaceID, LeaseID: "l-1"}) + "|" + rec.admission()
}

const streamsToo = "|streams"

func openTest(sealed string) (SealedHold, bool) {
	sealed, stream := strings.CutSuffix(sealed, streamsToo)
	parts := strings.Split(sealed, "|")
	if len(parts) < 4 || len(parts) > 5 || parts[0] != "SEALED" {
		return SealedHold{}, false
	}
	return SealedHold{Admission: strings.Join(parts[4:], ""),
		Auth: parts[1], Lease: store.LeaseRef{Workspace: parts[2], LeaseID: parts[3]},
		Estimate: heldTest, Stream: stream, EndOfLife: time.Date(2026, 10, 14, 14, 0, 0, 999, time.UTC)}, true
}

func (f *compareFixture) comparer(t *testing.T, self string, changes ...func(*CompareConfig)) *Comparer {
	t.Helper()
	cfg := CompareConfig{
		Store:     f.store,
		Members:   f.members,
		Self:      self,
		Open:      openTest,
		Window:    10 * time.Minute,
		Delay:     10 * time.Minute,
		Check:     time.Minute,
		Lookback:  0,
		PageSize:  100,
		BatchSize: 100,
		Rate:      200,
		Deadline:  time.Minute,
		Clock:     f.clock.now,
		since:     func(read time.Time) time.Duration { return f.clock.now().Sub(read) },
		Alert: func(subject, what string) {
			f.mu.Lock()
			defer f.mu.Unlock()
			f.alerts = append(f.alerts, compareAlert{subject: subject, what: what})
		},
		sleep: func(ctx context.Context, d time.Duration) error {
			f.mu.Lock()
			f.sleeps = append(f.sleeps, d)
			f.mu.Unlock()
			if d > 0 {
				f.clock.advance(d)
			}
			return ctx.Err()
		},
		logf: func(format string, args ...any) {
			f.mu.Lock()
			defer f.mu.Unlock()
			if line := fmt.Sprintf(format, args...); format == CompareShortLine {
				f.shorts = append(f.shorts, line)
			} else {
				f.lines = append(f.lines, line)
			}
		},
	}
	for _, change := range changes {
		change(&cfg)
	}
	c, err := NewComparer(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return c
}

type vectorCase struct {
	Name   string `json:"name"`
	Origin string `json:"origin"`
	Wire   string `json:"wire"`
	Record string `json:"record"`
}

func loadFullRecordVectors(t *testing.T) []vectorCase {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("..", "..", "testdata", "full_records_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var out []vectorCase
	if err := json.Unmarshal(b, &out); err != nil {
		t.Fatal(err)
	}
	if len(out) != 26 {
		t.Fatalf("loaded %d full record vectors, want 26", len(out))
	}
	return out
}

// The rows of the tests: work done 10 seconds past noon, 5 after its settle
// began, read 20 minutes past.
var (
	compareDone  = time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
	compareBegan = compareDone.Add(-5 * time.Second)
	compareNow   = time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
)

// counted is a summary line's figures.
type counted struct {
	start, end                                                             time.Time
	settles, compared, equal, differing                                    int
	fields                                                                 string
	harmless, recordMissing, rowMissing, short                             int
	reaps, refunds, releases, timed, untimed, over30s, over2m, p99, maxLag int
	shortTimed, shortLate, shortLoad                                       int
	untold                                                                 int
	incomplete                                                             bool
}

func (c counted) line() string {
	if c.start.IsZero() {
		c.start = time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	}
	if c.end.IsZero() {
		c.end = c.start.Add(10 * time.Minute)
	}
	named := "none"
	if c.harmless > 0 {
		named = fmt.Sprintf("generation_created_at=%d", c.harmless)
	}
	return fmt.Sprintf("fastpath record compare: window_start=%s window_end=%s settles=%d compared=%d equal=%d "+
		"differing=%d diff_fields=%s harmless=%d harmless_names=%s record_missing=%d row_missing=%d short=%d "+
		"reaps=%d refunds=%d releases=%d timed=%d untimed=%d over_30s=%d over_2m=%d p99_ms=%d max_ms=%d "+
		"short_timed=%d short_over_30s=%d short_load=%d untold=%d complete=%t",
		c.start.Format(time.RFC3339), c.end.Format(time.RFC3339), c.settles, c.compared, c.equal,
		c.differing, cmp.Or(c.fields, "none"), c.harmless, named, c.recordMissing, c.rowMissing, c.short,
		c.reaps, c.refunds, c.releases, c.timed, c.untimed, c.over30s, c.over2m, c.p99, c.maxLag,
		c.shortTimed, c.shortLate, c.shortLoad, c.untold, !c.incomplete)
}

// one is a window of one settle, timed at 5 seconds.
func one(c counted) string {
	c.settles, c.timed, c.p99, c.maxLag = 1, 1, 5000, 5000
	return c.line()
}

// vectorRecord is a version 1 record as the tests write its rows from it.
type vectorRecord struct {
	AuthorizationID string  `json:"authorization_id"`
	WorkspaceID     string  `json:"workspace_id"`
	KeyHash         string  `json:"key_hash"`
	ReservationID   *string `json:"reservation_id"`
	Charge          int64   `json:"charge"`
	UsageType       string  `json:"usage_type"`
	Authorization   struct {
		Payload          string  `json:"payload"`
		Outcome          string  `json:"finalization_outcome"`
		Cost             int64   `json:"finalized_cost_microdollars"`
		GatewayRequestID *string `json:"gateway_request_id"`
	} `json:"authorization"`
	Generation *struct {
		GenerationID string    `json:"generation_id"`
		WorkspaceID  string    `json:"workspace_id"`
		KeyHash      string    `json:"key_hash"`
		CreatedAt    time.Time `json:"created_at"`
		Payload      string    `json:"payload"`
	} `json:"generation"`
}

func parseVector(t *testing.T, raw string) vectorRecord {
	t.Helper()
	var rec vectorRecord
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		t.Fatal(err)
	}
	return rec
}

// admission is what the settle's row was admitted with, by its payload.
func (r vectorRecord) admission() string {
	var a admitted
	if err := json.Unmarshal([]byte(r.Authorization.Payload), &a); err != nil || a.IdempotencyKey == nil || a.Fingerprint == nil {
		return ""
	}
	return marks.Admission(r.AuthorizationID, *r.ReservationID, gwauth.ScopeOf(r.WorkspaceID, r.KeyHash, *a.IdempotencyKey),
		*a.Fingerprint, a.Estimate)
}

func nullable(p *string) spanner.NullString {
	if p == nil {
		return spanner.NullString{}
	}
	return text(*p)
}

func text(s string) spanner.NullString { return spanner.NullString{StringVal: s, Valid: true} }

// wonWork is a settle's pending work: its record's digest, and when a front
// door published it, if it says, with the origin that a full one was sent with.
func wonWork(body []byte, began time.Time, origin string) json.RawMessage {
	digest := sha256.Sum256(body)
	work := Work{V: 1, Estimate: heldTest, Digest: digest[:], PublishBegan: began}
	if !began.IsZero() {
		// The time that counts is when it began.
		work.PublishAcked = began.Add(time.Millisecond)
	}
	if !began.IsZero() && bytes.Contains(body, []byte(`"v":`)) {
		work.Origin = origin
	}
	return encoded(work)
}

// seedSettle has the lease say a settle won with the record raw, and Python's
// rows agree with it, the generation's time too. The record and the row carry
// the envelope sealed for the winner.
func seedSettle(t *testing.T, s *fakeCompareStore, leaseAuth, raw string, ver int64, done, began time.Time) vectorRecord {
	t.Helper()
	rec := parseVector(t, raw)
	lease := store.LeaseRef{Workspace: rec.WorkspaceID, LeaseID: "l-1"}
	raw = strings.ReplaceAll(raw, "ENVELOPE", sealFor(leaseAuth, lease))
	rec = parseVector(t, raw)
	s.packs = append(s.packs, store.DonePack{Ref: lease, CommitVersion: ver, WorkDoneAt: done,
		Winners: []store.Winner{{AuthorizationID: leaseAuth, Kind: "settle", Charge: rec.Charge, RecordID: "o1"}}})
	s.won(leaseAuth, raw, began)
	admitted := admission(t, rec.Authorization.Payload)
	row := store.CompareAuthRow{
		AuthorizationID:           rec.AuthorizationID,
		WorkspaceID:               rec.WorkspaceID,
		KeyHash:                   rec.KeyHash,
		ReservationID:             nullable(rec.ReservationID),
		LeaseID:                   text(lease.LeaseID),
		ModelID:                   admitted.ModelID,
		Provider:                  admitted.Provider,
		UsageType:                 admitted.UsageType,
		EstimatedMicrodollars:     admitted.Estimate,
		CreatedAt:                 admitted.CreatedAt,
		Settled:                   true,
		FinalizationOutcome:       text(rec.Authorization.Outcome),
		FinalizedCostMicrodollars: spanner.NullInt64{Int64: rec.Authorization.Cost, Valid: true},
		GatewayRequestID:          nullable(rec.Authorization.GatewayRequestID),
		IdempotencyFingerprint:    nullable(admitted.Fingerprint),
		PricingSnapshot:           nullable(admitted.Pricing),
		StageDBootKid:             nullable(admitted.Boot),
		InvocationNonce:           nullable(admitted.Nonce),
		Payload:                   text(rec.Authorization.Payload),
	}
	s.auths[rec.AuthorizationID] = row
	res := store.CompareReservationRow{
		ReservationID:          *rec.ReservationID,
		AuthorizationID:        text(rec.AuthorizationID),
		WorkspaceID:            text(rec.WorkspaceID),
		KeyHash:                text(rec.KeyHash),
		IdempotencyFingerprint: nullable(admitted.Fingerprint),
		CreditReservedMicro:    spanner.NullInt64{Int64: 0, Valid: true},
		KeyReservedMicro:       spanner.NullInt64{Int64: 0, Valid: true},
		HoldUsageType:          text(admitted.UsageType),
		Settled:                true,
		ActualMicro:            spanner.NullInt64{Int64: 0, Valid: true},
		SettledUsageType:       text(rec.UsageType),
	}
	if admitted.IdempotencyKey != nil {
		res.IdempotencyScope = text(gwauth.ScopeOf(rec.WorkspaceID, rec.KeyHash, *admitted.IdempotencyKey))
	}
	s.res[*rec.ReservationID] = res
	if g := rec.Generation; g != nil {
		s.gens[g.GenerationID] = store.CompareGenerationRow{
			GenerationID: g.GenerationID, WorkspaceID: g.WorkspaceID, KeyHash: g.KeyHash,
			CreatedAt: g.CreatedAt, Payload: g.Payload,
		}
	}
	return rec
}

// admitted is what an authorization's payload states of its admission, which
// Python writes to columns too.
type admitted struct {
	CreatedAt time.Time `json:"created_at"`
	ModelID   string    `json:"model_id"`
	Provider  string    `json:"provider"`
	UsageType string    `json:"usage_type"`
	Estimate  int64     `json:"estimated_microdollars"`

	IdempotencyKey *string `json:"idempotency_key"`
	Fingerprint    *string `json:"idempotency_fingerprint"`
	Pricing        *string `json:"pricing_snapshot"`
	Boot           *string `json:"stage_d_boot_kid"`
	Nonce          *string `json:"invocation_nonce"`
}

func admission(t *testing.T, payload string) admitted {
	t.Helper()
	var a admitted
	if err := json.Unmarshal([]byte(payload), &a); err != nil || a.CreatedAt.IsZero() || a.ModelID == "" || a.Provider == "" ||
		a.UsageType == "" || a.Estimate == 0 {
		t.Fatalf("no admission in %s: %v", payload, err)
	}
	return a
}

// body is the record a settle won with.
func (s *fakeCompareStore) body(leaseAuth string) string { return string(s.records[leaseAuth].Body) }

// write has the settle won with another record.
func (s *fakeCompareStore) write(leaseAuth, body string) { s.won(leaseAuth, body, compareBegan) }

// won has the settle won with the record body: the pack states its digest, and
// the node writes its row as Pending does.
func (s *fakeCompareStore) won(leaseAuth, body string, began time.Time) {
	digest := sha256.Sum256([]byte(body))
	for _, p := range s.packs {
		for i, w := range p.Winners {
			if w.AuthorizationID == leaseAuth {
				p.Winners[i].Work = wonWork([]byte(body), began, "older")
				s.records[leaseAuth] = store.LeaseRecord{AuthorizationID: leaseAuth, Kind: "generation", Ref: p.Ref, Outcome: "settled",
					Cost: spanner.NullInt64{Int64: w.Charge, Valid: true}, WinnerDigest: digest[:], BootBinding: bootOf([]byte(body)),
					Body: []byte(body)}
			}
		}
	}
}

// edited is a JSON object changed by change.
func edited(t *testing.T, raw string, change func(map[string]any)) string {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.UseNumber()
	var obj map[string]any
	if err := dec.Decode(&obj); err != nil {
		t.Fatal(err)
	}
	change(obj)
	b, err := json.Marshal(obj)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// part is a member of the record that is an object.
func part(rec map[string]any, name string) map[string]any { return rec[name].(map[string]any) }

// inPayload changes a payload inside a record, the authorization's or the
// generation's.
func inPayload(t *testing.T, rec map[string]any, name string, change func(map[string]any)) {
	t.Helper()
	of := part(rec, name)
	of["payload"] = edited(t, of["payload"].(string), change)
}

// onlySettle seeds the settle of a vector and runs its window.
func onlySettle(t *testing.T, raw string, change func(f *compareFixture, rec vectorRecord)) *compareFixture {
	t.Helper()
	f := newCompareFixture(compareNow)
	rec := seedSettle(t, f.store, "lease-1", raw, 1, compareDone, compareBegan)
	if change != nil {
		change(f, rec)
	}
	f.comparer(t, "node-a").round(context.Background())
	return f
}

func (f *compareFixture) want(t *testing.T, line string, alerts ...compareAlert) {
	t.Helper()
	if !slices.Equal(f.lines, []string{line}) {
		t.Errorf("lines =\n%q, want\n%q", f.lines, line)
	}
	if !slices.Equal(f.alerts, alerts) {
		t.Errorf("alerts =\n%+v, want\n%+v", f.alerts, alerts)
	}
}

// secret stands for what no line and no alert may say.
const secret = "SECRET-SENTINEL-VALUE-999"

// wantDiffs checks a lone settle that differs in exactly the named fields.
func (f *compareFixture) wantDiffs(t *testing.T, subject string, fields ...string) {
	t.Helper()
	counts := slices.Clone(fields)
	slices.Sort(counts)
	for i := range counts {
		counts[i] += "=1"
	}
	f.want(t, one(counted{compared: 1, differing: 1, fields: strings.Join(counts, ",")}),
		compareAlert{subject + " diff=" + strings.Join(fields, ","), AlertRecordCompareDiff})
	if said := fmt.Sprint(f.lines, f.alerts); strings.Contains(said, secret) {
		t.Errorf("a value was written: %s", said)
	}
}

// ownKeyVector is of a request that was let in to the customer's own provider
// key. No lease does that: it is there for how each part of a record is written.
const ownKeyVector = "byok_zero_lease_charge"

func TestCompareFindsEveryVectorEqual(t *testing.T) {
	origins := map[string]bool{}
	for _, vc := range loadFullRecordVectors(t) {
		t.Run(vc.Name, func(t *testing.T) {
			f := onlySettle(t, vc.Record, func(f *compareFixture, rec vectorRecord) {
				winner := &f.store.packs[0].Winners[0]
				winner.Work = wonWork([]byte(f.store.body("lease-1")), compareBegan, vc.Origin)
				_, _, kept, err := store.SettleWork(winner.Work)
				if err != nil || kept.Origin != vc.Origin {
					t.Fatalf("the winner keeps the origin %q, %v, want the vector's %q", kept.Origin, err, vc.Origin)
				}
				origins[kept.Origin] = true
				if got := generationIDForAuthorization(rec.AuthorizationID); got != rec.Generation.GenerationID {
					t.Fatalf("generationIDForAuthorization(%q) = %q, want %q", rec.AuthorizationID, got, rec.Generation.GenerationID)
				}
				for which, payload := range map[string]string{
					"authorization": rec.Authorization.Payload, "generation": rec.Generation.Payload,
				} {
					listed := map[string]map[string]bool{"authorization": authorizationMembers, "generation": generationMembers}[which]
					members, ok := decodePayload(payload)
					if !ok {
						t.Fatalf("the %s's payload does not decode", which)
					}
					for k := range members {
						if !listed[k] {
							t.Errorf("Python gives the %s's payload %s, which %sMembers does not list", which, k, which)
						}
					}
				}
			})
			if vc.Name == ownKeyVector {
				const payload = "record.authorization.payload."
				f.wantDiffs(t, "gwa-vec-byok lease_auth=lease-1", payload+"endpoint_id", payload+"candidate_endpoint_ids")
				return
			}
			f.want(t, one(counted{compared: 1, equal: 1}))
		})
	}

	if !maps.Equal(origins, map[string]bool{"older": true, "sync": true, "async_v1": true, "drain": true}) {
		t.Errorf("the vectors' origins are %v", origins)
	}

	// Spanner's PARSE_JSON writes raw UTF-8, not ASCII escapes, and its own
	// order of members.
	t.Run("as_spanner_writes_it", func(t *testing.T) {
		for _, vc := range loadFullRecordVectors(t) {
			if vc.Name != "non_ascii_header_and_tag" {
				continue
			}
			f := onlySettle(t, vc.Record, func(f *compareFixture, rec vectorRecord) {
				row := f.store.auths[rec.AuthorizationID]
				row.Payload.StringVal = edited(t, row.Payload.StringVal, func(map[string]any) {})
				if strings.Contains(row.Payload.StringVal, `\u00fc`) || row.Payload.StringVal == rec.Authorization.Payload {
					t.Fatalf("the row's payload is as the record's: %s", row.Payload.StringVal)
				}
				f.store.auths[rec.AuthorizationID] = row
			})
			f.want(t, one(counted{compared: 1, equal: 1}))
		}
	})
}

func TestCompareJSONValues(t *testing.T) {
	for _, tc := range []struct {
		a, b string
		want bool
	}{
		{"0", "0.0", false},
		{"-0", "0", true},
		{"-0", "0.0", false},
		{"-0.0", "0.0", true},
		{"0.5", "5e-1", true},
		{"2e2", "200.0", true},
		{"2E2", "200", false},
		{"9007199254740992", "9007199254740993", false},
		{"0", `"0"`, false},
		{"null", "null", true},
		{"null", "false", false},
		{"null", "[]", false},
		{"true", "true", true},
		{`"a"`, `"b"`, false},
		{`[1,2]`, `[1,2.0]`, false},
		{`[1,2.0]`, `[1,2e0]`, true},
		{`[1,2]`, `[2,1]`, false},
		{`{"a":1,"b":{"c":[null]}}`, `{"b":{"c":[null]},"a":1}`, true},
		{`{"a":1}`, `{"a":1,"b":null}`, false},
		{`{"a":null}`, `{"b":null}`, false},
		{"1e99999", "1e99998", false},
	} {
		wrap := func(v string) any {
			obj, ok := decodePayload(`{"v":` + v + `}`)
			if !ok {
				if v == "1e99999" || v == "1e99998" {
					return json.Number(v) // no double holds it, so no payload does
				}
				t.Fatalf("%s does not decode", v)
			}
			return obj["v"]
		}
		if got := jsonEqual(wrap(tc.a), wrap(tc.b)); got != tc.want {
			t.Errorf("jsonEqual(%s, %s) = %t", tc.a, tc.b, got)
		}
		if got := jsonEqual(wrap(tc.b), wrap(tc.a)); got != tc.want {
			t.Errorf("jsonEqual(%s, %s) = %t", tc.b, tc.a, got)
		}
	}
}

// Each of Python's columns and payload members, changed by itself, is the one
// field reported, and no value is.
func TestCompareReportsEachFieldOfARow(t *testing.T) {
	vectors := loadFullRecordVectors(t)
	older := vectors[0].Record
	const subject = "gwa-vec-older lease_auth=lease-1"
	auth := func(change func(*store.CompareAuthRow)) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			row := f.store.auths[rec.AuthorizationID]
			change(&row)
			f.store.auths[rec.AuthorizationID] = row
		}
	}
	res := func(change func(*store.CompareReservationRow)) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			row := f.store.res[*rec.ReservationID]
			change(&row)
			f.store.res[*rec.ReservationID] = row
		}
	}
	gen := func(change func(*store.CompareGenerationRow)) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			row := f.store.gens[rec.Generation.GenerationID]
			change(&row)
			f.store.gens[rec.Generation.GenerationID] = row
		}
	}
	null, secretText := spanner.NullString{}, text(secret)
	for _, tc := range []struct {
		name, field string
		change      func(*compareFixture, vectorRecord)
	}{
		{"auth_workspace", "authorization.workspace_id", auth(func(r *store.CompareAuthRow) { r.WorkspaceID = secret })},
		{"auth_key", "authorization.key_hash", auth(func(r *store.CompareAuthRow) { r.KeyHash = secret })},
		{"auth_lease", "authorization.lease_id", auth(func(r *store.CompareAuthRow) { r.LeaseID = secretText })},
		{"auth_lease_null", "authorization.lease_id", auth(func(r *store.CompareAuthRow) { r.LeaseID = null })},
		{"auth_model", "authorization.model_id", auth(func(r *store.CompareAuthRow) { r.ModelID = secret })},
		{"auth_provider", "authorization.provider", auth(func(r *store.CompareAuthRow) { r.Provider = secret })},
		{"auth_usage_type", "authorization.usage_type", auth(func(r *store.CompareAuthRow) { r.UsageType = "BYOK" })},
		{"auth_estimate", "authorization.estimated_microdollars", auth(func(r *store.CompareAuthRow) { r.EstimatedMicrodollars++ })},
		{"auth_fingerprint", "authorization.idempotency_fingerprint", auth(func(r *store.CompareAuthRow) { r.IdempotencyFingerprint = secretText })},
		{"auth_fingerprint_empty", "authorization.idempotency_fingerprint", auth(func(r *store.CompareAuthRow) { r.IdempotencyFingerprint = text("") })},
		{"auth_created_past_the_microsecond", "authorization.created_at",
			auth(func(r *store.CompareAuthRow) { r.CreatedAt = r.CreatedAt.Add(time.Nanosecond) })},
		{"auth_pricing", "authorization.pricing_snapshot", auth(func(r *store.CompareAuthRow) { r.PricingSnapshot = secretText })},
		{"auth_pricing_empty", "authorization.pricing_snapshot", auth(func(r *store.CompareAuthRow) { r.PricingSnapshot = text("") })},
		{"auth_outcome", "authorization.finalization_outcome", auth(func(r *store.CompareAuthRow) { r.FinalizationOutcome = secretText })},
		{"auth_outcome_null", "authorization.finalization_outcome", auth(func(r *store.CompareAuthRow) { r.FinalizationOutcome = null })},
		{"auth_cost", "authorization.finalized_cost_microdollars", auth(func(r *store.CompareAuthRow) { r.FinalizedCostMicrodollars.Int64 = 999 })},
		{"auth_cost_null", "authorization.finalized_cost_microdollars", auth(func(r *store.CompareAuthRow) { r.FinalizedCostMicrodollars = spanner.NullInt64{} })},
		{"auth_request", "authorization.gateway_request_id", auth(func(r *store.CompareAuthRow) { r.GatewayRequestID = secretText })},
		{"auth_request_null", "authorization.gateway_request_id", auth(func(r *store.CompareAuthRow) { r.GatewayRequestID = null })},
		{"auth_boot", "authorization.stage_d_boot_kid", auth(func(r *store.CompareAuthRow) { r.StageDBootKid = secretText })},
		{"auth_boot_empty", "authorization.stage_d_boot_kid", auth(func(r *store.CompareAuthRow) { r.StageDBootKid = text("") })},
		{"auth_nonce", "authorization.invocation_nonce", auth(func(r *store.CompareAuthRow) { r.InvocationNonce = secretText })},
		{"auth_nonce_empty", "authorization.invocation_nonce", auth(func(r *store.CompareAuthRow) { r.InvocationNonce = text("") })},
		{"auth_generation", "authorization.finalized_generation_id", auth(func(r *store.CompareAuthRow) { r.FinalizedGenerationID = secretText })},
		{"auth_generation_empty", "authorization.finalized_generation_id", auth(func(r *store.CompareAuthRow) { r.FinalizedGenerationID = text("") })},
		{"auth_reaped", "authorization.zero_reap_at", auth(func(r *store.CompareAuthRow) {
			r.ZeroReapAt = spanner.NullTime{Time: compareDone, Valid: true}
		})},
		{"auth_time_in_the_payload_too_fine", "authorization.payload.created_at", auth(func(r *store.CompareAuthRow) {
			r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { p["created_at"] = "2026-10-14T12:00:00.0000000001Z" })
		})},
		{"auth_names_no_generation", "authorization.payload.finalized_generation_id", auth(func(r *store.CompareAuthRow) {
			r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { delete(p, "finalized_generation_id") })
		})},
		{"auth_payload_null", "authorization.payload", auth(func(r *store.CompareAuthRow) { r.Payload = null })},
		{"auth_payload_broken", "authorization.payload", auth(func(r *store.CompareAuthRow) { r.Payload = text("{broken") })},
		{"auth_payload_member_twice", "authorization.payload", auth(func(r *store.CompareAuthRow) {
			r.Payload.StringVal = strings.Replace(r.Payload.StringVal, "{", `{"settled":false,`, 1)
		})},
		{"auth_payload_member_gone", "authorization.payload.app_id", auth(func(r *store.CompareAuthRow) {
			r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { delete(p, "app_id") })
		})},
		{"auth_payload_members_unlisted", "authorization.payload.unlisted", auth(func(r *store.CompareAuthRow) {
			r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) {
				p[secret], p["ws_"+secret] = nil, 1
			})
		})},
		{"res_authorization", "reservation.authorization_id", res(func(r *store.CompareReservationRow) { r.AuthorizationID = secretText })},
		{"res_workspace", "reservation.workspace_id", res(func(r *store.CompareReservationRow) { r.WorkspaceID = secretText })},
		{"res_key", "reservation.key_hash", res(func(r *store.CompareReservationRow) { r.KeyHash = secretText })},
		{"res_scope", "reservation.idempotency_scope", res(func(r *store.CompareReservationRow) { r.IdempotencyScope = secretText })},
		{"res_fingerprint", "reservation.idempotency_fingerprint",
			res(func(r *store.CompareReservationRow) { r.IdempotencyFingerprint = secretText })},
		{"res_credit", "reservation.credit_reserved_micro", res(func(r *store.CompareReservationRow) { r.CreditReservedMicro.Int64 = 1 })},
		{"res_credit_null", "reservation.credit_reserved_micro",
			res(func(r *store.CompareReservationRow) { r.CreditReservedMicro = spanner.NullInt64{} })},
		{"res_key_credit", "reservation.key_reserved_micro", res(func(r *store.CompareReservationRow) { r.KeyReservedMicro.Int64 = 1 })},
		{"res_key_credit_null", "reservation.key_reserved_micro",
			res(func(r *store.CompareReservationRow) { r.KeyReservedMicro = spanner.NullInt64{} })},
		{"res_hold", "reservation.hold_usage_type", res(func(r *store.CompareReservationRow) { r.HoldUsageType = text("BYOK") })},
		{"res_hold_null", "reservation.hold_usage_type", res(func(r *store.CompareReservationRow) { r.HoldUsageType = null })},
		{"res_charged", "reservation.actual_micro", res(func(r *store.CompareReservationRow) { r.ActualMicro.Int64 = 200 })},
		{"res_charge_null", "reservation.actual_micro", res(func(r *store.CompareReservationRow) { r.ActualMicro = spanner.NullInt64{} })},
		{"res_usage_type", "reservation.settled_usage_type", res(func(r *store.CompareReservationRow) { r.SettledUsageType = text("BYOK") })},
		{"res_usage_type_null", "reservation.settled_usage_type", res(func(r *store.CompareReservationRow) { r.SettledUsageType = null })},
		{"gen_workspace", "generation.workspace_id", gen(func(r *store.CompareGenerationRow) { r.WorkspaceID = secret })},
		{"gen_key", "generation.key_hash", gen(func(r *store.CompareGenerationRow) { r.KeyHash = secret })},
		{"gen_payload_broken_at_the_authorizations_time", "generation.payload", gen(func(r *store.CompareGenerationRow) {
			r.Payload, r.CreatedAt = "not-json", time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
		})},
		{"gen_payload_broken", "generation.payload", gen(func(r *store.CompareGenerationRow) { r.Payload = "not-json" })},
		{"gen_time_in_the_column", "generation.created_at", gen(func(r *store.CompareGenerationRow) {
			r.CreatedAt = time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
		})},
	} {
		t.Run(tc.name, func(t *testing.T) { onlySettle(t, older, tc.change).wantDiffs(t, subject, tc.field) })
	}

	// Whatever reservation a payload names, there is one, which is the
	// authorization's: the name alone is wrong.
	named := func(change func(*compareFixture, vectorRecord)) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			f.store.res[secret] = f.store.res[*rec.ReservationID]
			change(f, rec)
		}
	}
	rec := parseVector(t, older)
	for prefix, payload := range map[string]string{
		"authorization.payload.": rec.Authorization.Payload, "generation.payload.": rec.Generation.Payload,
	} {
		changed, _ := decodePayload(payload)
		for k := range changed {
			t.Run(prefix+k, func(t *testing.T) {
				put := func(p map[string]any) { p[k] = secret }
				change := auth(func(r *store.CompareAuthRow) { r.Payload.StringVal = edited(t, r.Payload.StringVal, put) })
				if strings.HasPrefix(prefix, "generation") {
					change = gen(func(r *store.CompareGenerationRow) { r.Payload = edited(t, r.Payload, put) })
				}
				onlySettle(t, older, named(change)).wantDiffs(t, subject, prefix+k)
			})
		}
	}

	// With no payload to read, the column's time is still held.
	t.Run("gen_payload_broken_and_another_time", func(t *testing.T) {
		onlySettle(t, older, gen(func(r *store.CompareGenerationRow) {
			r.Payload, r.CreatedAt = "not-json", time.Date(2026, 10, 14, 12, 0, 7, 0, time.UTC)
		})).wantDiffs(t, subject, "generation.payload", "generation.created_at")
	})

	// What a record's payload says again is held to the rest of the record and
	// to the lease, though Python's row says the same as the payload.
	inBoth := func(which string, change func(map[string]any)) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			if which == "authorization" {
				auth(func(r *store.CompareAuthRow) { r.Payload.StringVal = edited(t, r.Payload.StringVal, change) })(f, rec)
			} else {
				gen(func(r *store.CompareGenerationRow) { r.Payload = edited(t, r.Payload, change) })(f, rec)
			}
			f.store.write("lease-1", edited(t, f.store.body("lease-1"),
				func(r map[string]any) { inPayload(t, r, which, change) }))
		}
	}
	for which, members := range map[string][]string{
		"authorization": {"id", "workspace_id", "key_hash", "credit_reservation_id", "estimated_microdollars", "settled",
			"finalization_outcome", "finalized_cost_microdollars", "finalized_usage_type", "gateway_request_id",
			"finalized_generation_id", "finalized_provider", "finalized_model_id", "finalized_region", "finalized_input_tokens",
			"finalized_output_tokens", "finalized_reasoning_tokens", "finalized_cached_input_tokens"},
		"generation": {"id", "workspace_id", "key_hash", "total_cost_microdollars", "usage_type", "requested_model", "app_id",
			"tags"},
	} {
		for _, member := range members {
			for how, change := range map[string]func(map[string]any){
				"another": func(p map[string]any) { p[member] = secret },
				"none":    func(p map[string]any) { delete(p, member) },
			} {
				t.Run(which+"_in_both_payloads/"+member+"/"+how, func(t *testing.T) {
					onlySettle(t, older, named(inBoth(which, change))).wantDiffs(t, subject, "record."+which+".payload."+member)
				})
			}
		}
	}
	// Python names the authorization's provider where the generation has none,
	// whoever served the request. Each that builds a settle's generation names one.
	for how, change := range map[string]func(map[string]any){
		"none":  func(p map[string]any) { delete(p, "provider") },
		"empty": func(p map[string]any) { p["provider"] = "" },
	} {
		t.Run("a_generation_without_a_provider/"+how, func(t *testing.T) {
			onlySettle(t, older, inBoth("generation", change)).
				wantDiffs(t, subject, "record.generation.payload.provider", "record.authorization.payload.finalized_provider")
		})
	}

	// Both that write the row write each of these columns from its payload.
	columns := func(r *store.CompareAuthRow) map[string]*spanner.NullString {
		return map[string]*spanner.NullString{"stage_d_boot_kid": &r.StageDBootKid, "invocation_nonce": &r.InvocationNonce,
			"idempotency_fingerprint": &r.IdempotencyFingerprint, "pricing_snapshot": &r.PricingSnapshot}
	}
	priced := vectors[slices.IndexFunc(vectors, func(v vectorCase) bool { return v.Name == "estimated_usage" })].Record
	for column := range columns(&store.CompareAuthRow{}) {
		t.Run("auth_column_null/"+column, func(t *testing.T) {
			onlySettle(t, priced, auth(func(r *store.CompareAuthRow) {
				if !columns(r)[column].Valid {
					t.Fatal("the request has none")
				}
				*columns(r)[column] = null
			})).wantDiffs(t, "gwa-vec-estimated-usage lease_auth=lease-1", "authorization."+column)
		})
	}
	// Its own too.
	t.Run("auth_column_finalized_generation_id", func(t *testing.T) {
		onlySettle(t, older, auth(func(r *store.CompareAuthRow) {
			p, _ := decodePayload(r.Payload.StringVal)
			r.FinalizedGenerationID = text(p["finalized_generation_id"].(string))
		})).wantDiffs(t, subject, "authorization.finalized_generation_id")
	})
	// A settle that left them out of its record and of Python's payload.
	t.Run("auth_columns_the_payloads_lost", func(t *testing.T) {
		onlySettle(t, older, auth(func(r *store.CompareAuthRow) {
			r.IdempotencyFingerprint, r.PricingSnapshot = text(strings.Repeat("1", 64)), text(`{"v":1}`)
		})).wantDiffs(t, subject, "authorization.idempotency_fingerprint", "authorization.pricing_snapshot")
	})

	// Python cannot read a generation that lacks one of these.
	for _, member := range generationRequired {
		for how, change := range map[string]func(map[string]any){
			"none": func(p map[string]any) { delete(p, member) },
			"null": func(p map[string]any) { p[member] = nil },
		} {
			t.Run("a_generation_without/"+member+"/"+how, func(t *testing.T) {
				onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
					inBoth("generation", change)(f, rec)
					for of, finalized := range map[string]string{"model": "finalized_model_id", "tokens_prompt": "finalized_input_tokens",
						"tokens_completion": "finalized_output_tokens"} {
						if of == member { // as it would be copied
							inBoth("authorization", func(p map[string]any) { p[finalized] = nil })(f, rec)
						}
					}
				}).wantDiffs(t, subject, "record.generation.payload."+member)
			})
		}
	}

	// The generation's attribution is the authorization's, whatever both of its
	// own copies say.
	t.Run("attribution", func(t *testing.T) {
		attributed := func(admitted, generated map[string]any, fields ...string) {
			t.Helper()
			put := func(of map[string]any) func(map[string]any) {
				return func(p map[string]any) {
					for k, v := range of {
						if p[k] = v; v == "gone" {
							delete(p, k)
						}
					}
				}
			}
			f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				inBoth("authorization", put(admitted))(f, rec)
				inBoth("generation", put(generated))(f, rec)
			})
			if len(fields) == 0 {
				f.want(t, one(counted{compared: 1, equal: 1}))
			} else {
				f.wantDiffs(t, subject, fields...)
			}
		}
		type m = map[string]any
		attributed(m{"requested_model_id": "asked", "app_id": "app-1", "tags": m{"a": "b"}},
			m{"requested_model": "asked", "app_id": "app-1", "tags": m{"a": "b"}})
		attributed(m{"requested_model_id": nil, "app_id": "gone", "tags": "gone"}, m{"requested_model": "", "app_id": "", "tags": m{}})
		attributed(m{"requested_model_id": "", "app_id": ""}, m{"requested_model": "", "app_id": ""})
		attributed(m{"app_id": "app-1"}, m{"app_id": ""}, "record.generation.payload.app_id")
		attributed(m{"requested_model_id": "asked"}, m{"requested_model": ""}, "record.generation.payload.requested_model")
		attributed(m{"tags": m{"a": "b"}}, m{"tags": m{}}, "record.generation.payload.tags")
		attributed(m{"region": "r-1", "finalized_region": "r-2"}, m{"region": "r-2"}, "record.generation.payload.region")
		attributed(m{"region": nil, "finalized_region": nil}, m{"region": nil})
	})

	// A lease admits nothing that another than the customer is owed for, or
	// that is held for more than its tokens, though every copy agrees.
	t.Run("what_no_lease_admits", func(t *testing.T) {
		for which, members := range map[string]map[string][]any{
			"authorization": {
				"key_reserved_microdollars": {1, -1, "", "0", false, nil}, "app_markup_basis_points": {1, "0", nil},
				"custom_model_markup_basis_points": {1, "0", nil}, "rampart_fee_basis_points": {1, json.Number("0.0"), nil},
				"additional_cost_reservation_microdollars": {1, []any{}, nil}, "native_batch_eligible": {true, 0, ""},
				"settlement": {"home", 0}, "custom_model_id": {secret, 0, ""}, "user_provided_model_id": {secret, false, ""},
			},
			"generation": {"app_markup_microdollars": {1, -1, "0", nil}, "custom_model_markup_microdollars": {1, "0", nil},
				"custom_model_id": {secret, 0}},
		} {
			for member, wrong := range members {
				for _, v := range wrong {
					onlySettle(t, older, inBoth(which, func(p map[string]any) { p[member] = v })).
						wantDiffs(t, subject, "record."+which+".payload."+member)
				}
				var right []any
				switch member {
				case "native_batch_eligible":
					right = []any{nil, false}
				case "settlement":
					right = []any{nil, "", "local"}
				case "custom_model_id", "user_provided_model_id":
					// Python asks of the admission's whether they are there, and an
					// empty one is.
					if right = []any{nil}; which == "generation" {
						right = append(right, "")
					}
				default:
					right = []any{0}
				}
				for _, v := range right {
					onlySettle(t, older, inBoth(which, func(p map[string]any) { p[member] = v })).
						want(t, one(counted{compared: 1, equal: 1}))
				}
				onlySettle(t, older, inBoth(which, func(p map[string]any) { delete(p, member) })).
					want(t, one(counted{compared: 1, equal: 1}))
			}
		}
	})

	// What served the request is finalized, though another came first of those
	// it was admitted to; and it is one of them.
	t.Run("another_served", func(t *testing.T) {
		served := func(model, provider string, endpoints, models any, fields ...string) {
			t.Helper()
			f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				inBoth("generation", func(p map[string]any) { p["model"], p["provider"] = model, provider })(f, rec)
				inBoth("authorization", func(p map[string]any) {
					p["finalized_model_id"], p["finalized_provider"] = model, provider
					p["candidate_endpoint_ids"], p["candidate_model_ids"] = endpoints, models
				})(f, rec)
			})
			if len(fields) == 0 {
				f.want(t, one(counted{compared: 1, equal: 1}))
			} else {
				f.wantDiffs(t, subject, fields...)
			}
		}
		const lab, first, model, provider = "fixture-lab/model-v1", "fixture-lab/model-v1@fixture-provider/prepaid", "lab/m@v:2", "other"
		const second, firstIs = "lab/m@v:2@other/prepaid", "record.authorization.payload.endpoint_id"
		const candidates, modelIDs = "record.authorization.payload.candidate_endpoint_ids", "record.authorization.payload.candidate_model_ids"
		both := []any{lab, model}
		served(lab, "fixture-provider", []any{first}, []any{lab})
		served(lab, "fixture-provider", []any{first, second}, both)
		served(model, provider, []any{first, second}, both)
		// Each has its candidates, the first of them its own, and their models.
		for _, none := range []any{nil, []any{}, first} {
			served(lab, "fixture-provider", none, []any{lab}, candidates)
			served(lab, "fixture-provider", []any{first}, none, modelIDs, candidates)
		}
		served(lab, "fixture-provider", []any{second, first}, []any{model, lab}, firstIs, modelIDs)
		served(lab, "fixture-provider", []any{first, second}, []any{lab}, candidates)
		served(lab, "fixture-provider", []any{first, second}, []any{lab, lab}, candidates)
		served(lab, "fixture-provider", []any{first}, both, candidates)
		// None is the customer's own, for then the lease would charge nothing.
		served(model, provider, []any{first, "lab/m@v:2@other/byok"}, both, candidates)
		for _, other := range []any{"lab/m@v:2@other/prepaid/", "a-lab/m@v:2@other/prepaid", 1} {
			served(model, provider, []any{first, other}, both, candidates)
		}
		for _, named := range []any{"lab/m@v:2", "@other/prepaid", "other/prepaid", nil} {
			served(lab, "fixture-provider", []any{first, named}, both, candidates)
		}
		// One settled by its model alone can be served where the catalog of the day
		// has that model, but by no other model.
		served(model, "fixture-provider", []any{first, second}, both)
		served(lab, provider, []any{first, second}, both)
		served("lab/m", provider, []any{first, second}, both, modelIDs)
		// Both that admit a request name its first candidate three ways.
		for member, fields := range map[string][]string{"endpoint_id": {firstIs}, "model_id": {firstIs, modelIDs, "authorization.model_id"},
			"provider": {firstIs, "authorization.provider"}} {
			onlySettle(t, older, inBoth("authorization", func(p map[string]any) { p[member] = second })).wantDiffs(t, subject, fields...)
		}
		for member, fields := range map[string][]string{"model": {"record.authorization.payload.finalized_model_id", modelIDs},
			"provider": {"record.authorization.payload.finalized_provider"}} {
			onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				inBoth("authorization", func(p map[string]any) { p["finalized_"+member+map[string]string{"model": "_id"}[member]] = "another" })(f, rec)
			}).wantDiffs(t, subject, fields[0])
			onlySettle(t, older, inBoth("generation", func(p map[string]any) { p[member] = "another" })).wantDiffs(t, subject, fields...)
		}
	})

	// A request id has the gateway's form in every copy, or is in none.
	t.Run("a_request_id_of_another_form", func(t *testing.T) {
		for _, id := range []any{"", "rlog_", "rlog_0123456789ABCDEF0123456789abcdef", "log_0123456789abcdef0123456789abcdef", " rlog_0123456789abcdef0123456789abcdef",
			"rlog_0123456789abcdef0123456789abcde", "rlog_0123456789abcdef0123456789abcdef0", "rlog_0123456789abcdef0123456789abcdef\n", secret} {
			onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				put := func(p map[string]any) { p["gateway_request_id"] = id }
				inBoth("generation", put)(f, rec)
				inBoth("authorization", put)(f, rec)
				f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { put(part(r, "authorization")) }))
				auth(func(r *store.CompareAuthRow) { r.GatewayRequestID = text(id.(string)) })(f, rec)
			}).wantDiffs(t, subject, "record.authorization.gateway_request_id", "record.generation.payload.gateway_request_id")
		}
	})

	// An authorization admitted without a request id takes its generation's.
	t.Run("a_request_id_only_the_generation_has", func(t *testing.T) {
		sync := loadFullRecordVectors(t)[2].Record
		if rec := parseVector(t, sync); rec.Authorization.GatewayRequestID != nil {
			t.Fatalf("it has %s", *rec.Authorization.GatewayRequestID)
		}
		onlySettle(t, sync, inBoth("generation", func(p map[string]any) { p["gateway_request_id"] = "rlog_0123456789abcdef0123456789abcdef" })).
			wantDiffs(t, "gwa-vec-sync lease_auth=lease-1", "record.authorization.payload.gateway_request_id")
	})

	// A gateway request id that the settle did not have is not an empty one.
	t.Run("auth_request_empty", func(t *testing.T) {
		sync := loadFullRecordVectors(t)[2].Record
		onlySettle(t, sync, auth(func(r *store.CompareAuthRow) { r.GatewayRequestID = text("") })).
			wantDiffs(t, "gwa-vec-sync lease_auth=lease-1", "authorization.gateway_request_id")
	})
}

// A record is held to the pack, to its own shape and to itself before any row.
func TestCompareReportsWhatIsWrongWithARecord(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	const row, pack = "gwa-vec-older lease_auth=lease-1", "lease-1"
	change := func(change func(map[string]any)) func(*testing.T, string) string {
		return func(t *testing.T, raw string) string { return edited(t, raw, change) }
	}
	replace := func(old, new string) func(*testing.T, string) string {
		return func(t *testing.T, raw string) string {
			if strings.Count(raw, old) == 0 {
				t.Fatalf("the record has no %s", old)
			}
			return strings.Replace(raw, old, new, 1)
		}
	}
	for _, tc := range []struct {
		name    string
		edit    func(*testing.T, string) string
		subject string
		fields  []string
	}{
		{"empty", change(func(r map[string]any) { clear(r) }), pack, []string{"record.v"}},
		{"not_json", func(*testing.T, string) string { return "{nope" }, pack, []string{"record.body"}},
		{"not_an_object", func(*testing.T, string) string { return "[1]" }, pack, []string{"record.body"}},
		{"not_utf8", replace(`"Credits"`, "\"Cred\xffits\""), pack, []string{"record.body"}},
		{"a_lone_surrogate", replace(`"Credits"`, `"\ud800"`), pack, []string{"record.body"}},
		{"charge_twice", replace(`"charge":200`, `"charge":201,"charge":200`), pack, []string{"record.body"}},
		{"version_twice", replace(`"v":1`, `"v":1,"v":2`), pack, []string{"record.body"}},
		{"a_payload_member_twice", replace(`\"tokens_prompt\":`, `\"tokens_prompt\":7,\"tokens_prompt\":`), row,
			[]string{"record.generation.payload"}},
		{"no_version", change(func(r map[string]any) { delete(r, "v") }), pack, []string{"record.v"}},
		{"version_null", change(func(r map[string]any) { r["v"] = nil }), pack, []string{"record.v"}},
		{"version_2", change(func(r map[string]any) { r["v"] = 2 }), pack, []string{"record.v"}},
		{"another_kind", change(func(r map[string]any) { r["kind"] = "refund" }), row, []string{"record.kind"}},
		{"a_member_in_another_case", replace(`"charge":`, `"Charge":`), row, []string{"record.charge", "record.unlisted"}},
		{"a_member_more", change(func(r map[string]any) { r[secret] = 1 }), row, []string{"record.unlisted"}},
		{"no_activity", change(func(r map[string]any) { delete(r, "activity") }), row, []string{"record.activity"}},
		// Nothing says whose rows to read.
		{"no_id_of_an_authorization", change(func(r map[string]any) {
			r["authorization_id"], part(r, "authorization")["authorization_id"] = "", 1
			inPayload(t, r, "authorization", func(p map[string]any) { p["id"] = nil })
		}), pack, []string{"record.authorization_id", "record.authorization.authorization_id"}},
		// One of its three places for that does.
		{"no_authorization_id", change(func(r map[string]any) { r["authorization_id"] = "" }), row, []string{"record.authorization_id"}},
		{"no_authorization", change(func(r map[string]any) { r["authorization"] = nil }), row, []string{"record.authorization"}},
		{"an_authorization_that_is_no_object", change(func(r map[string]any) { r["authorization"] = 1 }), row,
			[]string{"record.authorization"}},
		{"no_admission", change(func(r map[string]any) { part(r, "authorization")["payload"] = "" }), row,
			[]string{"record.authorization.payload"}},
		{"a_generation_that_is_no_object", change(func(r map[string]any) { r["generation"] = 1 }), row,
			[]string{"record.generation"}},
		{"no_request_id", change(func(r map[string]any) { delete(part(r, "authorization"), "gateway_request_id") }), row,
			[]string{"record.authorization.gateway_request_id", "record.authorization.payload.gateway_request_id",
				"authorization.gateway_request_id"}},
		{"a_reservation_that_is_no_text", change(func(r map[string]any) { r["reservation_id"] = 1 }), row,
			[]string{"record.reservation_id", "record.authorization.payload.credit_reservation_id", "authorization.reservation_id"}},
		{"charge_not_whole", change(func(r map[string]any) { r["charge"] = json.Number("200.0") }), row, []string{"record.charge"}},
		{"charge_null", change(func(r map[string]any) { r["charge"] = nil }), row, []string{"record.charge"}},
		{"another_charge", change(func(r map[string]any) { r["charge"] = 201 }), row, []string{"record.charge"}},
		{"another_cost", change(func(r map[string]any) { part(r, "authorization")["finalized_cost_microdollars"] = 201 }), row,
			[]string{"record.authorization.finalized_cost_microdollars"}},
		{"another_outcome", change(func(r map[string]any) { part(r, "authorization")["finalization_outcome"] = "refunded" }), row,
			[]string{"record.authorization.finalization_outcome"}},
		{"another_outcome_everywhere", change(func(r map[string]any) {
			part(r, "authorization")["finalization_outcome"] = "refunded"
			inPayload(t, r, "authorization", func(p map[string]any) { p["finalization_outcome"] = "refunded" })
		}), row, []string{"record.authorization.finalization_outcome", "record.authorization.payload.finalization_outcome",
			"authorization.payload.finalization_outcome"}},
		{"another_workspace", change(func(r map[string]any) { r["workspace_id"] = secret }), row,
			[]string{"record.workspace_id"}},
		{"another_key", change(func(r map[string]any) { r["key_hash"] = secret }), row,
			[]string{"record.generation.key_hash", "record.generation.payload.key_hash", "record.authorization.payload.key_hash",
				"record.key_usage.key_hash", "authorization.key_hash", "reservation.key_hash", "reservation.idempotency_scope",
				"generation.key_hash"}},
		{"another_usage_type", change(func(r map[string]any) { r["usage_type"] = "BYOK" }), row,
			[]string{"record.usage_type", "record.generation.payload.usage_type", "record.authorization.payload.finalized_usage_type",
				"reservation.settled_usage_type"}},
		{"no_usage_type_of_pythons", change(func(r map[string]any) { r["usage_type"] = "credits" }), row,
			[]string{"record.usage_type", "record.generation.payload.usage_type", "record.authorization.payload.finalized_usage_type",
				"reservation.settled_usage_type"}},
		{"another_estimate", change(func(r map[string]any) { r["estimate"] = 1 }), row,
			[]string{"record.authorization.payload.estimated_microdollars", "authorization.estimated_microdollars"}},
		{"another_boot", change(func(r map[string]any) { r["boot"] = "YW5vdGhlcg==" }), row, []string{"record.boot"}},
		{"no_boot", change(func(r map[string]any) { r["boot"] = "" }), row, []string{"record.boot"}},
		{"boot_null", change(func(r map[string]any) { r["boot"] = nil }), row, []string{"record.boot"}},
		{"estimate_not_whole", change(func(r map[string]any) { r["estimate"] = "1000" }), row,
			[]string{"record.estimate", "record.authorization.payload.estimated_microdollars", "authorization.estimated_microdollars"}},
		{"another_time_in_its_payload", change(func(r map[string]any) {
			inPayload(t, r, "authorization", func(p map[string]any) { p["created_at"] = "2026-10-14T11:59:59Z" })
		}), row, []string{"record.authorization.payload.created_at"}},
		{"no_key_usage", change(func(r map[string]any) { r["key_usage"] = nil }), row, []string{"record.key_usage"}},
		{"another_keys_usage", change(func(r map[string]any) { part(r, "key_usage")["key_hash"] = secret }), row,
			[]string{"record.key_usage.key_hash"}},
		{"another_amount_of_usage", change(func(r map[string]any) { part(r, "key_usage")["amount"] = 201 }), row,
			[]string{"record.key_usage.amount"}},
		// Python writes a whole number in one way, and another is not read as one.
		{"an_amount_of_usage_not_whole", change(func(r map[string]any) { part(r, "key_usage")["amount"] = json.Number("2e2") }), row,
			[]string{"record.key_usage.amount"}},
		{"a_cost_not_whole", change(func(r map[string]any) {
			inPayload(t, r, "generation", func(p map[string]any) { p["total_cost_microdollars"] = json.Number("200.0") })
		}), row, []string{"record.generation.payload.total_cost_microdollars", "generation.payload.total_cost_microdollars"}},
		{"a_key_usage_member_more", change(func(r map[string]any) { part(r, "key_usage")[secret] = 1 }), row,
			[]string{"record.key_usage.unlisted"}},
		{"activity_null", change(func(r map[string]any) { r["activity"] = nil }), row, []string{"record.activity"}},
		{"anothers_activity", change(func(r map[string]any) { part(r, "activity")["event_id"] = secret }), row,
			[]string{"record.activity.event_id"}},
		{"another_event", change(func(r map[string]any) { part(r, "activity")["event_kind"] = secret }), row,
			[]string{"record.activity.event_kind"}},
		{"an_activity_without_a_shard", change(func(r map[string]any) { delete(part(r, "activity"), "shard") }), row,
			[]string{"record.activity.shard"}},
		{"no_benchmark", change(func(r map[string]any) { r["benchmark"] = nil }), row, []string{"record.benchmark"}},
		{"anothers_benchmark", change(func(r map[string]any) { part(r, "benchmark")["event_id"] = secret }), row,
			[]string{"record.benchmark.event_id"}},
		{"a_benchmark_that_is_no_object", change(func(r map[string]any) { r["benchmark"] = 1 }), row,
			[]string{"record.benchmark"}},
		{"another_authorization_inside", change(func(r map[string]any) { part(r, "authorization")["authorization_id"] = secret }), row,
			[]string{"record.authorization.authorization_id"}},
		{"another_generation_id", change(func(r map[string]any) { part(r, "generation")["generation_id"] = secret }), row,
			[]string{"record.generation.generation_id"}},
		{"no_generation", change(func(r map[string]any) { r["generation"] = nil }), row,
			[]string{"record.generation"}},
		// The end is the authorization's time and the elapsed milliseconds.
		{"another_end", change(func(r map[string]any) { r["finished_at"] = "2026-10-14T12:00:09Z" }), row,
			[]string{"record.generation.created_at", "record.finished_at", "record.generation.payload.created_at"}},
		{"an_end_too_fine", replace(`"finished_at":"2026-10-14T12:00:01.500000Z"`, `"finished_at":"2026-10-14T12:00:01.5000000001Z"`), row,
			[]string{"record.generation.created_at", "record.finished_at", "record.generation.payload.created_at"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			onlySettle(t, older, func(f *compareFixture, _ vectorRecord) {
				f.store.write("lease-1", tc.edit(t, f.store.body("lease-1")))
			}).wantDiffs(t, tc.subject, tc.fields...)
		})
	}

	// The monitor's own requests are not measured.
	t.Run("a_benchmark_of_the_monitors", func(t *testing.T) {
		monitors := loadFullRecordVectors(t)[8]
		f := onlySettle(t, monitors.Record, func(f *compareFixture, rec vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
				if monitors.Name != "synthetic_request" || r["benchmark"] != nil {
					t.Fatalf("%s is measured: %v", monitors.Name, r["benchmark"])
				}
				r["benchmark"] = map[string]any{"shard": 1, "event_id": "bench-" + uuidOf(rec.Generation.GenerationID), "payload": "{}"}
			}))
		})
		f.wantDiffs(t, parseVector(t, monitors.Record).AuthorizationID+" lease_auth=lease-1", "record.benchmark")
	})

	// A settle with no charge uses nothing of its key.
	t.Run("key_usage_of_no_charge", func(t *testing.T) {
		free := loadFullRecordVectors(t)[7]
		if rec := parseVector(t, free.Record); free.Name != "zero_charge_credits" || rec.Charge != 0 {
			t.Fatalf("%s charges %d", free.Name, rec.Charge)
		}
		onlySettle(t, free.Record, func(f *compareFixture, rec vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
				r["key_usage"] = map[string]any{"key_hash": rec.KeyHash, "amount": 0, "book_to_byok": false}
			}))
		}).wantDiffs(t, parseVector(t, free.Record).AuthorizationID+" lease_auth=lease-1", "record.key_usage")
	})

	// A generation that Python's row names and nobody has is missing, whatever
	// the record says of it.
	t.Run("a_generation_nowhere_but_in_pythons_row", func(t *testing.T) {
		sync := loadFullRecordVectors(t)[2]
		f := onlySettle(t, sync.Record, func(f *compareFixture, rec vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
				r["generation"], r["activity"], r["benchmark"] = nil, nil, nil
				r["finished_at"] = "2026-10-14T12:00:00Z"
			}))
			delete(f.store.gens, rec.Generation.GenerationID)
		})
		f.want(t, one(counted{rowMissing: 1, fields: "record.activity=1,record.generation=1"}),
			compareAlert{"gwa-vec-sync lease_auth=lease-1 row_missing=generation diff=record.generation,record.activity",
				AlertRecordCompareDiff})
	})

	// An end nobody settled at, in the record and in Python's generation, the
	// authorization's time in the row or not.
	for _, at := range []string{"2026-10-14T12:00:00Z", "2026-10-14T12:00:09Z"} {
		t.Run("an_end_made_up_everywhere/"+at, func(t *testing.T) {
			f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				const end = "2026-10-14T12:00:09Z"
				f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
					r["finished_at"], part(r, "generation")["created_at"] = end, end
					inPayload(t, r, "generation", func(p map[string]any) { p["created_at"] = end })
				}))
				g := f.store.gens[rec.Generation.GenerationID]
				g.CreatedAt, _ = time.Parse(time.RFC3339, at)
				g.Payload = edited(t, g.Payload, func(p map[string]any) { p["created_at"] = at })
				f.store.gens[rec.Generation.GenerationID] = g
			})
			fields := []string{"record.finished_at"}
			if at != "2026-10-14T12:00:00Z" {
				fields = append(fields, "generation.created_at", "generation.payload.created_at")
			}
			f.wantDiffs(t, row, fields...)
		})
	}

	// Elapsed time that is no whole number says no end at all, so none is right.
	t.Run("an_elapsed_time_that_says_no_end", func(t *testing.T) {
		onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
			const at = "2026-10-14T12:00:00Z"
			untimed := func(p map[string]any) { p["elapsed_milliseconds"], p["created_at"] = json.Number("1500.5"), at }
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
				r["finished_at"], part(r, "generation")["created_at"] = at, at
				inPayload(t, r, "generation", untimed)
			}))
			g := f.store.gens[rec.Generation.GenerationID]
			g.CreatedAt, _ = time.Parse(time.RFC3339, at)
			g.Payload = edited(t, g.Payload, untimed)
			f.store.gens[rec.Generation.GenerationID] = g
		}).wantDiffs(t, row, "record.finished_at")
	})
}

// A member that is missing, of the wrong kind or not known hides nothing else:
// what differs in Python's rows, or is not there, is told beside it. Only its
// version, which says what its members are, cannot be done without.
func TestCompareReadsOnPastAWrongMember(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	seen := 0
	for _, name := range append(recordMembers(), secret, "authorization."+secret, "generation."+secret,
		"activity."+secret, "benchmark."+secret, "key_usage."+secret) {
		for how, value := range wrongMembers {
			reads := name != "v"
			if !reads {
				seen++
			}
			t.Run(name+"/"+how, func(t *testing.T) {
				f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
					f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { misstate(t, r, name, value) }))
					gen := f.store.gens[rec.Generation.GenerationID]
					gen.Payload = edited(t, gen.Payload, func(p map[string]any) { p["finish_reason"] = secret })
					gen.WorkspaceID = secret
					f.store.gens[rec.Generation.GenerationID] = gen
					delete(f.store.res, *rec.ReservationID)
				})
				if len(f.alerts) != 1 {
					t.Fatalf("alerts = %v", f.alerts)
				}
				missing, diff, _ := strings.Cut(f.alerts[0].subject, " diff=")
				named := strings.Split(diff, ",")
				if wrong := "record." + strings.Replace(name, secret, "unlisted", 1); !slices.Contains(named, wrong) {
					t.Errorf("%v, want %s", named, wrong)
				}
				if got := slices.Contains(named, "generation.workspace_id"); got != reads {
					t.Errorf("%v, want Python's generation compared: %t", named, reads)
				}
				if got, want := slices.Contains(named, "generation.payload.finish_reason"), reads && name != "generation" &&
					name != "generation.payload"; got != want {
					t.Errorf("%v, want the generation's payload compared: %t", named, want)
				}
				if got := strings.HasSuffix(missing, " row_missing=reservation"); got != reads {
					t.Errorf("%q, want the missing reservation told of: %t", missing, reads)
				}
				if said := fmt.Sprint(f.lines, f.alerts); strings.Contains(said, secret) {
					t.Errorf("a value was written: %s", said)
				}
			})
		}
	}
	if seen != len(wrongMembers) {
		t.Errorf("%d of the member nothing can be done without", seen)
	}
}

// wrongMembers are how a member of a record can be wrong whatever its kind: not
// there, or a list, which none is.
var wrongMembers = map[string]any{"left_out": nil, "of_another_kind": []any{}}

// recordMembers are the members of a version 1 record, those of an object after
// its name and a dot.
func recordMembers() []string {
	all := slices.Clone(recordFields)
	for within, fields := range map[string][]string{"authorization": recordAuthorizationFields, "generation": recordGenerationFields,
		"activity": recordActivityFields, "benchmark": recordBenchmarkFields, "key_usage": recordKeyUsageFields} {
		for _, field := range fields {
			all = append(all, within+"."+field)
		}
	}
	slices.Sort(all)
	return all
}

// misstate makes a member of a record wrong as wrongMembers does: value in its
// place, or nothing for nil. One that the record has not is added as null.
func misstate(t *testing.T, r map[string]any, name string, value any) {
	t.Helper()
	within, field, inside := strings.Cut(name, ".")
	if !inside {
		field = name
	} else {
		r = part(r, within)
	}
	if _, has := r[field]; has == (field == secret) {
		t.Fatalf("the record has %s: %t", name, has)
	}
	if r[field] = value; value == nil && field != secret {
		delete(r, field)
	}
}

// Every member of a record that is wrong is named, whichever others are. Only
// another version, whose members are not known, has none of its own named.
func TestCompareNamesEveryWrongMember(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	members := recordMembers()
	pairs := 0
	for i, first := range members {
		for _, second := range members[i+1:] {
			if first == "v" || second == "v" || strings.HasPrefix(second, first+".") {
				continue
			}
			pairs++
			for how, value := range wrongMembers {
				body := []byte(edited(t, older, func(r map[string]any) {
					misstate(t, r, first, value)
					misstate(t, r, second, value)
				}))
				digest := sha256.Sum256(body)
				read := readFullRecord(store.LeaseRecord{Body: body}, true, packSettle{digest: digest[:]})
				for _, name := range []string{first, second} {
					if !slices.Contains(read.diffs.list, "record."+name) {
						t.Errorf("%s and %s %s: %v", first, second, how, read.diffs.list)
					}
				}
			}
		}
	}
	// Of the 35 members but v, 5 are objects, with 20 of them inside.
	if len(members) != 36 || pairs != 35*34/2-20 {
		t.Errorf("%d pairs of %d members", pairs, len(members))
	}
}

// shortRecord is the control plane's record without a version.
func shortRecord(authorizationID, workspace string, charge int64) string {
	return fmt.Sprintf(`{"boot":"AAAA","kind":"settle","authorization_id":%q,"workspace_id":%q,"generation_id":%q,`+
		`"model":"m","charge":%d,"estimate":%d}`, authorizationID, workspace, generationIDForAuthorization(authorizationID), charge, heldTest)
}

// A repeated terminal is answered from the columns of the lease's record once
// the pack is gone, so each is held to the pack, whatever record it is beside.
func TestCompareHoldsTheLeasesRowToThePack(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	short := shortRecord("gwa-vec-older", "ws-vec-1", 200)
	for name, change := range map[string]func(*store.LeaseRecord){
		"workspace_id":  func(r *store.LeaseRecord) { r.Ref.Workspace = secret },
		"lease_id":      func(r *store.LeaseRecord) { r.Ref.LeaseID = secret },
		"outcome":       func(r *store.LeaseRecord) { r.Outcome = "reaped_snapshot" },
		"cost":          func(r *store.LeaseRecord) { r.Cost.Int64 = 201 },
		"cost/null":     func(r *store.LeaseRecord) { r.Cost = spanner.NullInt64{} },
		"winner_digest": func(r *store.LeaseRecord) { r.WinnerDigest = bytes.Repeat([]byte{1}, sha256.Size) },
		"winner_digest/null": func(r *store.LeaseRecord) {
			r.WinnerDigest = nil
		},
		"boot_binding":      func(r *store.LeaseRecord) { r.BootBinding = []byte(secret) },
		"boot_binding/null": func(r *store.LeaseRecord) { r.BootBinding = nil },
	} {
		field, _, _ := strings.Cut(name, "/")
		for _, body := range []string{older, short} {
			t.Run(fmt.Sprintf("%s/full=%t", name, body == older), func(t *testing.T) {
				onlySettle(t, older, func(f *compareFixture, _ vectorRecord) {
					if body != older {
						f.store.write("lease-1", body)
					}
					row := f.store.records["lease-1"]
					change(&row)
					f.store.records["lease-1"] = row
				}).wantDiffs(t, map[bool]string{true: "gwa-vec-older lease_auth=lease-1", false: "lease-1"}[body == older],
					"lease_record."+field)
			})
		}
	}
	onlySettle(t, older, func(f *compareFixture, _ vectorRecord) { f.store.write("lease-1", short) }).
		want(t, one(counted{short: 1, shortTimed: 1}))

	// A wrong answer is told beside the rows that it reached: here a repeat was
	// told 201, so Python settled for that, and wrote no generation.
	f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
		record := f.store.records["lease-1"]
		record.Cost.Int64 = 201
		f.store.records["lease-1"] = record
		row := f.store.auths[rec.AuthorizationID]
		row.FinalizedCostMicrodollars.Int64 = 201
		row.Payload.StringVal = edited(t, row.Payload.StringVal, func(p map[string]any) { p["finalized_cost_microdollars"] = 201 })
		f.store.auths[rec.AuthorizationID] = row
		delete(f.store.gens, rec.Generation.GenerationID)
	})
	f.want(t, one(counted{rowMissing: 1, fields: "authorization.finalized_cost_microdollars=1," +
		"authorization.payload.finalized_cost_microdollars=1,lease_record.cost=1"}),
		compareAlert{"gwa-vec-older lease_auth=lease-1 row_missing=generation diff=lease_record.cost," +
			"authorization.finalized_cost_microdollars,authorization.payload.finalized_cost_microdollars", AlertRecordCompareDiff})

	// With another body there is nothing to compare, but for its row.
	onlySettle(t, older, func(f *compareFixture, _ vectorRecord) {
		record := f.store.records["lease-1"]
		record.Cost.Int64, record.Body = 201, append([]byte(" "), record.Body...)
		f.store.records["lease-1"] = record
	}).wantDiffs(t, "lease-1", "lease_record.cost", "record.digest")
}

// Every settle has a generation, one that charges nothing too. One that has none
// is told of though every copy agrees that it has none, and though Python has
// one after all, which is then held to the rest of the record.
func TestCompareOfASettleWithNoGeneration(t *testing.T) {
	vectors := loadFullRecordVectors(t)
	for _, vc := range []vectorCase{vectors[0], vectors[5], vectors[7]} {
		t.Run(vc.Name, func(t *testing.T) {
			none := func(python func(map[string]store.CompareGenerationRow, string)) *compareFixture {
				return onlySettle(t, vc.Record, func(f *compareFixture, rec vectorRecord) {
					finalize := func(p map[string]any) {
						p["finalized_generation_id"], p["finalized_input_tokens"], p["finalized_output_tokens"] = nil, 0, 0
					}
					f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
						inPayload(t, r, "authorization", finalize)
						r["generation"], r["activity"], r["benchmark"] = nil, nil, nil
						r["finished_at"] = "2026-10-14T12:00:00Z"
					}))
					row := f.store.auths[rec.AuthorizationID]
					row.Payload.StringVal = edited(t, row.Payload.StringVal, finalize)
					f.store.auths[rec.AuthorizationID] = row
					python(f.store.gens, rec.Generation.GenerationID)
				})
			}
			subject := parseVector(t, vc.Record).AuthorizationID + " lease_auth=lease-1"
			none(func(gens map[string]store.CompareGenerationRow, id string) { delete(gens, id) }).
				want(t, one(counted{rowMissing: 1, fields: "record.activity=1," +
					"record.authorization.payload.finalized_generation_id=1,record.generation=1"}),
					compareAlert{subject + " row_missing=generation diff=record.generation,record.activity," +
						"record.authorization.payload.finalized_generation_id", AlertRecordCompareDiff})
			none(func(gens map[string]store.CompareGenerationRow, id string) {
				gen := gens[id]
				gen.WorkspaceID, gen.KeyHash, gen.Payload = secret, secret, secret
				gens[id] = gen
			}).wantDiffs(t, subject, "record.generation", "record.activity", "record.authorization.payload.finalized_generation_id",
				"generation.workspace_id", "generation.key_hash", "generation.payload")
		})
	}
}

// Python has not settled the row yet: what its settle is to write is not there,
// or is already what the record has. A request id admitted with it stays.
func TestCompareOfARowNotSettled(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	const subject = "gwa-vec-older lease_auth=lease-1 row_missing=authorization_unsettled"
	open := func(change func(*store.CompareAuthRow, map[string]any)) *compareFixture {
		return onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
			row := f.store.auths[rec.AuthorizationID]
			row.Settled, row.FinalizationOutcome, row.FinalizedCostMicrodollars = false, spanner.NullString{}, spanner.NullInt64{}
			row.GatewayRequestID = spanner.NullString{}
			row.Payload.StringVal = edited(t, row.Payload.StringVal, func(p map[string]any) {
				p["settled"] = false
				for _, f := range settledFields {
					p[f] = nil
				}
				if change != nil {
					change(&row, p)
				}
			})
			f.store.auths[rec.AuthorizationID] = row
		})
	}
	same := func(f *compareFixture) {
		t.Helper()
		f.want(t, one(counted{rowMissing: 1}), compareAlert{subject, AlertRecordCompareDiff})
	}
	differs := func(f *compareFixture, field string) {
		t.Helper()
		f.want(t, one(counted{rowMissing: 1, fields: field + "=1"}), compareAlert{subject + " diff=" + field, AlertRecordCompareDiff})
	}
	same(open(nil))
	rec := parseVector(t, older)
	if rec.Authorization.GatewayRequestID == nil {
		t.Fatal("the record has no request id")
	}
	same(open(func(r *store.CompareAuthRow, p map[string]any) {
		r.GatewayRequestID, p["gateway_request_id"] = text(*rec.Authorization.GatewayRequestID), *rec.Authorization.GatewayRequestID
	}))
	differs(open(func(r *store.CompareAuthRow, _ map[string]any) { r.GatewayRequestID = text(secret) }), "authorization.gateway_request_id")
	same(open(func(r *store.CompareAuthRow, _ map[string]any) { r.FinalizationOutcome = text("settled") }))
	differs(open(func(r *store.CompareAuthRow, _ map[string]any) { r.FinalizationOutcome = text("refunded") }), "authorization.finalization_outcome")
	same(open(func(r *store.CompareAuthRow, _ map[string]any) {
		r.FinalizedCostMicrodollars = spanner.NullInt64{Int64: rec.Charge, Valid: true}
	}))
	differs(open(func(r *store.CompareAuthRow, _ map[string]any) {
		r.FinalizedCostMicrodollars = spanner.NullInt64{Valid: true}
	}),
		"authorization.finalized_cost_microdollars")
	settled, _ := decodePayload(rec.Authorization.Payload)
	for _, member := range settledFields {
		same(open(func(_ *store.CompareAuthRow, p map[string]any) { p[member] = settled[member] }))
		differs(open(func(_ *store.CompareAuthRow, p map[string]any) { p[member] = secret }), "authorization.payload."+member)
	}
	differs(open(func(_ *store.CompareAuthRow, p map[string]any) { p["app_id"] = secret }), "authorization.payload.app_id")
}

// What a record names is never what chooses the rows it is compared with.
func TestCompareTakesNoRecordForAnother(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	otherID := generationIDForAuthorization("gwa-other")
	// two seeds A, the vector, and B, another settle that costs the same.
	two := func(t *testing.T, workspace string) (*compareFixture, string, string) {
		f := newCompareFixture(compareNow)
		seedSettle(t, f.store, "lease-a", older, 1, compareDone, compareBegan)
		id := parseVector(t, older).Generation.GenerationID
		b := strings.NewReplacer("gwa-vec-older", "gwa-other", id, otherID, uuidOf(id), uuidOf(otherID), "ws-vec-1", workspace).Replace(older)
		seedSettle(t, f.store, "lease-b", b, 2, compareDone, compareBegan)
		return f, f.store.body("lease-a"), f.store.body("lease-b")
	}
	run := func(t *testing.T, f *compareFixture, subject string, fields ...string) {
		t.Helper()
		f.comparer(t, "node-a").round(context.Background())
		want := []compareAlert{{subject + " diff=" + strings.Join(fields, ","), AlertRecordCompareDiff}}
		if !slices.Equal(f.alerts, want) || len(f.lines) != 1 || !strings.Contains(f.lines[0], " compared=2 equal=1 differing=1 ") {
			t.Fatalf("lines = %q\nalerts = %+v\nwant %+v", f.lines, f.alerts, want)
		}
	}
	t.Run("both_are_equal", func(t *testing.T) {
		f, _, _ := two(t, "ws-vec-2")
		f.comparer(t, "node-a").round(context.Background())
		f.want(t, counted{settles: 2, compared: 2, equal: 2, timed: 2, p99: 5000, maxLag: 5000}.line())
	})
	t.Run("not_the_record_that_won", func(t *testing.T) {
		f, _, b := two(t, "ws-vec-2")
		won := f.store.records["lease-a"]
		won.Body = []byte(b)
		f.store.records["lease-a"] = won
		run(t, f, "lease-a", "record.digest")
	})
	t.Run("a_record_of_another_workspace_won", func(t *testing.T) {
		f, _, b := two(t, "ws-vec-2")
		f.store.write("lease-a", b)
		run(t, f, "gwa-other lease_auth=lease-a", "record.workspace_id", "record.generation.workspace_id",
			"record.generation.payload.workspace_id", "record.authorization.payload.fastpath_envelope",
			"record.authorization.payload.workspace_id", "authorization.workspace_id", "reservation.workspace_id",
			"reservation.idempotency_scope", "generation.workspace_id")
	})
	t.Run("a_record_of_the_same_workspace_won", func(t *testing.T) {
		f, _, b := two(t, "ws-vec-1")
		f.store.write("lease-a", b)
		run(t, f, "gwa-other lease_auth=lease-a", "record.authorization.payload.fastpath_envelope")
	})
	t.Run("another_leases_envelope", func(t *testing.T) {
		f, _, b := two(t, "ws-vec-1")
		f.store.packs[1].Ref.LeaseID = "l-2"
		f.store.write("lease-b", b)
		run(t, f, "gwa-other lease_auth=lease-b", "record.authorization.payload.fastpath_envelope", "authorization.lease_id")
	})
	t.Run("no_reservation_in_the_record", func(t *testing.T) {
		f, a, _ := two(t, "ws-vec-1")
		f.store.write("lease-a", edited(t, a, func(r map[string]any) { r["reservation_id"] = nil }))
		res := f.store.res["res-gwa-vec-older"]
		res.ActualMicro.Int64 = 200
		f.store.res["res-gwa-vec-older"] = res
		run(t, f, "gwa-vec-older lease_auth=lease-a", "record.reservation_id", "record.authorization.payload.credit_reservation_id",
			"authorization.reservation_id", "reservation.actual_micro")
	})
	t.Run("anothers_reservation_in_the_record", func(t *testing.T) {
		f, a, _ := two(t, "ws-vec-1")
		f.store.write("lease-a", edited(t, a, func(r map[string]any) { r["reservation_id"] = "res-gwa-other" }))
		run(t, f, "gwa-vec-older lease_auth=lease-a", "record.authorization.payload.credit_reservation_id",
			"authorization.reservation_id")
	})
	t.Run("anothers_reservation_in_both", func(t *testing.T) {
		f, a, _ := two(t, "ws-vec-1")
		f.store.write("lease-a", edited(t, a, func(r map[string]any) { r["reservation_id"] = "res-gwa-other" }))
		row := f.store.auths["gwa-vec-older"]
		row.ReservationID = text("res-gwa-other")
		f.store.auths["gwa-vec-older"] = row
		run(t, f, "gwa-vec-older lease_auth=lease-a", "record.authorization.payload.credit_reservation_id",
			"reservation.authorization_id", "reservation.idempotency_scope")
	})
	// The record has three places for its authorization's id. Where one or two are
	// wrong, its own is the one whose row has the envelope sealed for it, and that
	// one's rows are compared, not another's.
	places := []struct {
		name string
		set  func(map[string]any, any)
	}{
		{"authorization_id", func(r map[string]any, id any) { r["authorization_id"] = id }},
		{"authorization.authorization_id", func(r map[string]any, id any) { part(r, "authorization")["authorization_id"] = id }},
		{"authorization.payload.id", func(r map[string]any, id any) {
			inPayload(t, r, "authorization", func(p map[string]any) { p["id"] = id })
		}},
	}
	for wrong := 1; wrong < 1<<len(places)-1; wrong++ {
		for how, id := range map[string]any{"anothers": "gwa-other", "nobodys": secret, "none": ""} {
			t.Run(fmt.Sprintf("wrong_ids/%03b/%s", wrong, how), func(t *testing.T) {
				f, a, _ := two(t, "ws-vec-1")
				var fields []string
				f.store.write("lease-a", edited(t, a, func(r map[string]any) {
					for i, place := range places {
						if wrong&(1<<i) != 0 {
							place.set(r, id)
							fields = append(fields, "record."+place.name)
						}
					}
				}))
				if slices.Contains(fields, "record.authorization.payload.id") {
					fields = append(fields, "authorization.payload.id")
				}
				row := f.store.res["res-gwa-vec-older"]
				row.CreditReservedMicro.Int64 = 1
				f.store.res["res-gwa-vec-older"] = row
				run(t, f, "gwa-vec-older lease_auth=lease-a", append(fields, "reservation.credit_reserved_micro")...)
			})
		}
	}
	t.Run("anothers_generation", func(t *testing.T) {
		f, a, b := two(t, "ws-vec-1")
		f.store.write("lease-a", edited(t, a, func(r map[string]any) {
			edited(t, b, func(other map[string]any) { r["generation"] = other["generation"] })
		}))
		run(t, f, "gwa-vec-older lease_auth=lease-a", "record.generation.generation_id", "record.generation.payload.id", "generation.payload.id")
	})
	t.Run("anothers_generation_and_none_of_its_own", func(t *testing.T) {
		f, a, b := two(t, "ws-vec-1")
		f.store.write("lease-a", edited(t, a, func(r map[string]any) {
			edited(t, b, func(other map[string]any) { r["generation"] = other["generation"] })
		}))
		delete(f.store.gens, generationIDForAuthorization("gwa-vec-older"))
		f.comparer(t, "node-a").round(context.Background())
		want := []compareAlert{{"gwa-vec-older lease_auth=lease-a row_missing=generation " +
			"diff=record.generation.generation_id,record.generation.payload.id", AlertRecordCompareDiff}}
		if !slices.Equal(f.alerts, want) {
			t.Fatalf("alerts = %+v, want %+v", f.alerts, want)
		}
	})
}

// An id that only the record has is never told: it may be anything.
func TestCompareNamesAnAuthorizationOnlyOnceARowHasIt(t *testing.T) {
	onlySettle(t, loadFullRecordVectors(t)[0].Record, func(f *compareFixture, _ vectorRecord) {
		f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
			r["authorization_id"], part(r, "authorization")["authorization_id"] = secret, secret
			inPayload(t, r, "authorization", func(p map[string]any) { p["id"] = secret })
		}))
	}).want(t, one(counted{rowMissing: 1, fields: "record.activity.event_id=1,record.authorization.payload.finalized_generation_id=1," +
		"record.benchmark.event_id=1,record.generation.generation_id=1,record.generation.payload.id=1"}),
		compareAlert{"lease-1 row_missing=authorization,generation diff=record.generation.generation_id,record.generation.payload.id," +
			"record.authorization.payload.finalized_generation_id,record.activity.event_id,record.benchmark.event_id",
			AlertRecordCompareDiff})
}

// The books' charge is a third side: every other copy agreeing on another is
// still a difference.
func TestCompareHoldsTheChargeToTheLeasesBooks(t *testing.T) {
	onlySettle(t, loadFullRecordVectors(t)[0].Record, func(f *compareFixture, _ vectorRecord) {
		f.store.packs[0].Winners[0].Charge = 201
		f.store.write("lease-1", f.store.body("lease-1"))
	}).wantDiffs(t, "gwa-vec-older lease_auth=lease-1", "record.charge", "record.authorization.finalized_cost_microdollars",
		"record.generation.payload.total_cost_microdollars", "record.authorization.payload.finalized_cost_microdollars",
		"record.key_usage.amount",
		"authorization.finalized_cost_microdollars")
}

// Python's settled UPDATE copies the row's live heartbeat columns into its
// payload, which no record carries: each is passed over in the row, and is a
// difference in a record, whatever the row has.
func TestComparePassesOverTheRowsHeartbeats(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	live := func(p map[string]any) { p["heartbeat"] = nil }
	for _, field := range []string{
		"heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at", "selected_endpoint_id", "delivered_usage",
	} {
		live = func(p map[string]any) { p[field] = "live" }
		inRow := func(f *compareFixture, rec vectorRecord) {
			row := f.store.auths[rec.AuthorizationID]
			row.Payload.StringVal = edited(t, row.Payload.StringVal, live)
			f.store.auths[rec.AuthorizationID] = row
		}
		inRecord := func(f *compareFixture, _ vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"),
				func(r map[string]any) { inPayload(t, r, "authorization", live) }))
		}
		t.Run(field+"/row", func(t *testing.T) { onlySettle(t, older, inRow).want(t, one(counted{compared: 1, equal: 1})) })
		for name, change := range map[string]func(*compareFixture, vectorRecord){
			"record": inRecord,
			"both":   func(f *compareFixture, rec vectorRecord) { inRow(f, rec); inRecord(f, rec) },
		} {
			t.Run(field+"/"+name, func(t *testing.T) {
				onlySettle(t, older, change).wantDiffs(t, "gwa-vec-older lease_auth=lease-1", "record.authorization.payload."+field)
			})
		}
	}
}

// Python gives the generation its authorization's time. Only that one, in the
// column and the payload both, is harmless, and only by itself.
func TestCompareExcusesTheAuthorizationsTimeAlone(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	const subject = "gwa-vec-older lease_auth=lease-1"
	noon := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	at := func(column time.Time, stated string) func(f *compareFixture, rec vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			g := f.store.gens[rec.Generation.GenerationID]
			g.CreatedAt = column
			g.Payload = edited(t, g.Payload, func(p map[string]any) { p["created_at"] = stated })
			f.store.gens[rec.Generation.GenerationID] = g
		}
	}
	onlySettle(t, older, at(noon, "2026-10-14T12:00:00Z")).want(t, one(counted{compared: 1, harmless: 1}))
	// The payload's time is Python's text, to the last digit.
	onlySettle(t, older, at(noon, "2026-10-14T12:00:00.0000000001Z")).
		wantDiffs(t, subject, "generation.created_at", "generation.payload.created_at")
	// The authorization's time is its column's, whatever the payloads and the
	// record say.
	onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
		at(noon, "2026-10-14T12:00:00Z")(f, rec)
		row := f.store.auths[rec.AuthorizationID]
		row.CreatedAt = noon.Add(5 * time.Second)
		f.store.auths[rec.AuthorizationID] = row
	}).wantDiffs(t, subject, "record.authorization.payload.created_at", "record.finished_at", "authorization.payload.created_at",
		"generation.created_at", "generation.payload.created_at")
	for name, change := range map[string]func(*compareFixture, vectorRecord){
		"another_in_both":       at(noon.Add(7*time.Second), "2026-10-14T12:00:07Z"),
		"another_in_the_column": at(noon.Add(7*time.Second), "2026-10-14T12:00:00Z"),
		"another_in_the_body":   at(noon, "2026-10-14T12:00:07Z"),
	} {
		t.Run(name, func(t *testing.T) {
			onlySettle(t, older, change).wantDiffs(t, subject, "generation.created_at", "generation.payload.created_at")
		})
	}
	t.Run("beside_a_difference", func(t *testing.T) {
		onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
			at(noon, "2026-10-14T12:00:00Z")(f, rec)
			g := f.store.gens[rec.Generation.GenerationID]
			g.KeyHash = secret
			f.store.gens[rec.Generation.GenerationID] = g
		}).wantDiffs(t, subject, "generation.key_hash")
	})
}

// The end is Python's: the authorization's time and the elapsed milliseconds,
// or that time alone where a datetime cannot hold the sum.
func TestCompareWorksOutAnEndAsPythonDoes(t *testing.T) {
	for _, tc := range []struct {
		created string
		elapsed any
		want    string
	}{
		{"2026-10-14T12:00:00Z", json.Number("1500"), "2026-10-14T12:00:01.5Z"},
		{"2026-10-14T12:00:00.000001Z", json.Number("1"), "2026-10-14T12:00:00.001001Z"},
		{"2026-10-14T12:00:00Z", nil, "2026-10-14T12:00:00Z"},
		{"2026-10-14T12:00:00Z", json.Number("0"), "2026-10-14T12:00:00Z"},
		{"2026-10-14T12:00:00Z", json.Number("-5"), "2026-10-14T12:00:00Z"},
		{"9999-12-31T23:59:58.999999Z", json.Number("1000"), "9999-12-31T23:59:59.999999Z"},
		{"9999-12-31T23:59:58.999999Z", json.Number("1001"), "9999-12-31T23:59:58.999999Z"},
		{"2026-10-14T12:00:00Z", json.Number("99999999999999999999999999"), "2026-10-14T12:00:00Z"},
		{"2026-10-14T12:00:00Z", json.Number("1.5"), ""},
		{"2026-10-14T12:00:00Z", "1500", ""},
	} {
		created, stated := createdIn(map[string]any{"created_at": tc.created})
		if !stated {
			t.Fatalf("%s is not as Python writes it", tc.created)
		}
		finished, ok := endOf(map[string]any{"elapsed_milliseconds": tc.elapsed}, created)
		if ok != (tc.want != "") || (ok && finished.Format(time.RFC3339Nano) != tc.want) {
			t.Errorf("%s and %v: %v, %t, want %s", tc.created, tc.elapsed, finished, ok, tc.want)
		}
	}
	for _, text := range []any{"2026-10-14T12:00:00.0000001Z", "2026-10-14T12:00:00.5Z", "2026-10-14T12:00:00+00:00", "noon", nil} {
		if at, stated := createdIn(map[string]any{"created_at": text}); stated {
			t.Errorf("%v is %v as Python writes it", text, at)
		}
	}
}

// settleRecord is a small version 1 record of a settle of 10, whose
// reservation is the authorization's id after "r-".
func settleRecord(authID string) string {
	reservation := "r-" + authID
	const at = "2026-10-14T12:00:01Z"
	genID := generationIDForAuthorization(authID)
	return string(encoded(map[string]any{
		"v": 1, "boot": "Ym9vdA==", "kind": "settle", "authorization_id": authID, "workspace_id": "ws-1", "key_hash": "k-1",
		"reservation_id": reservation, "charge": 10, "estimate": 100, "usage_type": "Credits", "finished_at": at,
		"authorization": map[string]any{"authorization_id": authID, "finalization_outcome": "settled",
			"finalized_cost_microdollars": 10, "gateway_request_id": nil,
			"payload": string(encoded(map[string]any{"id": authID, "created_at": at, "fastpath_envelope": "ENVELOPE",
				"fastpath_end_of_life": "2026-10-14T14:00:00Z", "stage_d_boot_kid": "boot",
				"idempotency_key": "idem-" + authID, "idempotency_fingerprint": strings.Repeat("0", 64),
				"workspace_id": "ws-1", "key_hash": "k-1", "credit_reservation_id": reservation, "settled": true,
				"finalization_outcome": "settled", "finalized_cost_microdollars": 10, "estimated_microdollars": 100,
				"finalized_usage_type": "Credits", "finalized_generation_id": genID, "model_id": "m", "provider": "p",
				"endpoint_id": "m@p/prepaid", "candidate_endpoint_ids": []string{"m@p/prepaid"}, "candidate_model_ids": []string{"m"},
				"usage_type": "Credits", "finalized_model_id": "m", "finalized_provider": "p", "finalized_input_tokens": 1,
				"finalized_output_tokens": 2, "finalized_reasoning_tokens": 0, "finalized_cached_input_tokens": 0}))},
		"generation": map[string]any{"generation_id": genID, "workspace_id": "ws-1", "key_hash": "k-1", "created_at": at,
			"payload": string(encoded(map[string]any{"id": genID, "created_at": at, "workspace_id": "ws-1", "key_hash": "k-1",
				"usage_type": "Credits", "total_cost_microdollars": 10, "model": "m", "requested_model": "", "app_id": "",
				"tags": map[string]any{}, "tokens_prompt": 1, "tokens_completion": 2,
				"reasoning_tokens": 0, "cached_input_tokens": 0, "request_id": "req-1", "provider_name": "P", "provider": "p",
				"app": "", "speed_tokens_per_second": 0, "finish_reason": "stop", "status": "success", "streamed": false, "synthetic": false}))},
		"activity":  map[string]any{"shard": 1, "event_id": genID, "event_kind": "activity", "payload": "{}"},
		"benchmark": map[string]any{"shard": 1, "event_id": "bench-" + uuidOf(genID), "payload": "{}"},
		"key_usage": map[string]any{"key_hash": "k-1", "amount": 10, "book_to_byok": false},
	}))
}

func TestCompareCountsKindsMissingAndShort(t *testing.T) {
	f := newCompareFixture(compareNow)
	seed := func(id string, ver int64) {
		seedSettle(t, f.store, id, settleRecord(id), ver, compareDone, compareBegan)
	}
	for i, id := range []string{"a-eq", "a-no-auth", "a-open-auth", "a-no-res", "a-open-res", "a-no-gen", "a-no-rows-left"} {
		seed(id, int64(i+1))
	}
	delete(f.store.auths, "a-no-auth")
	openAuth := f.store.auths["a-open-auth"]
	openAuth.Settled = false
	f.store.auths["a-open-auth"] = openAuth
	delete(f.store.res, "r-a-no-res")
	openRes := f.store.res["r-a-open-res"]
	openRes.Settled = false
	f.store.res["r-a-open-res"] = openRes
	delete(f.store.gens, generationIDForAuthorization("a-no-gen"))
	// Another path refunded it: no generation, and its money differs too.
	refunded := f.store.auths["a-no-rows-left"]
	refunded.FinalizationOutcome, refunded.FinalizedCostMicrodollars.Int64 = text("refunded"), 0
	f.store.auths["a-no-rows-left"] = refunded
	delete(f.store.res, "r-a-no-rows-left")
	delete(f.store.gens, generationIDForAuthorization("a-no-rows-left"))

	winners := []store.Winner{
		{AuthorizationID: "rp-1", Kind: "reap"}, {AuthorizationID: "rp-2", Kind: "reap", Charge: 1},
		{AuthorizationID: "rf-1", Kind: "refund"}, {AuthorizationID: "rf-2", Kind: "refund"},
		{AuthorizationID: "rf-3", Kind: "refund"}, {AuthorizationID: "rl-1", Kind: "release"},
		{AuthorizationID: "a-no-rec", Kind: "settle", Charge: 5, Work: wonWork(nil, compareBegan, "")},
		{AuthorizationID: "a-neither", Kind: "settle", Charge: 5, Work: json.RawMessage(`{"v":1}`)},
		{AuthorizationID: "a-no-work", Kind: "settle", Charge: 10, Work: json.RawMessage(`{"v":1}`)},
		{AuthorizationID: "a-short", Kind: "settle", Charge: 5}, {AuthorizationID: "a-load", Kind: "settle", Charge: 5},
		{AuthorizationID: "a-not-short", Kind: "settle", Charge: 5},
	}
	f.store.packs = append(f.store.packs, store.DonePack{Ref: store.LeaseRef{Workspace: "ws-1", LeaseID: "l-1"},
		CommitVersion: 8, WorkDoneAt: compareDone, Winners: winners})
	f.store.records["a-no-work"] = store.LeaseRecord{Body: []byte(settleRecord("a-no-work"))}
	short := shortRecord("a-short", "ws-1", 5)
	f.store.write("a-short", short)
	f.store.write("a-load", `{"boot":"AAAA","charge":5,"request":"r-1"}`)
	f.store.write("a-not-short", strings.Replace(short, `"model":"m",`, "", 1))

	f.comparer(t, "node-a").round(context.Background())
	f.want(t, counted{settles: 13, compared: 3, equal: 1, differing: 2, recordMissing: 2, rowMissing: 6, short: 2,
		fields: "authorization.finalization_outcome=1,authorization.finalized_cost_microdollars=1,record.v=1,winner.work=2",
		reaps:  2, refunds: 3, releases: 1, timed: 11, untimed: 2, p99: 5000, maxLag: 5000, shortTimed: 2, shortLoad: 1}.line(),
		compareAlert{"a-no-auth row_missing=authorization", AlertRecordCompareDiff},
		compareAlert{"a-open-auth row_missing=authorization_unsettled", AlertRecordCompareDiff},
		compareAlert{"a-no-res row_missing=reservation", AlertRecordCompareDiff},
		compareAlert{"a-open-res row_missing=reservation_unsettled", AlertRecordCompareDiff},
		compareAlert{"a-no-gen row_missing=generation", AlertRecordCompareDiff},
		compareAlert{"a-no-rows-left row_missing=reservation,generation diff=authorization.finalization_outcome," +
			"authorization.finalized_cost_microdollars", AlertRecordCompareDiff},
		compareAlert{"a-no-rec record_missing", AlertRecordCompareDiff},
		compareAlert{"a-neither record_missing diff=winner.work", AlertRecordCompareDiff},
		compareAlert{"a-no-work diff=winner.work", AlertRecordCompareDiff},
		compareAlert{"a-not-short diff=record.v", AlertRecordCompareDiff},
	)
	if got := strings.Join(f.store.callOrder, ","); got != "packs,records,auths,res,gens" {
		t.Errorf("call order = %q, want packs,records,auths,res,gens", got)
	}
	// Only a version 1 record's authorization and generation are read, and the
	// reservation of each authorization there is, settled or not.
	if got := f.store.readAuthIDs; len(got) != 1 || len(got[0]) != 7 {
		t.Errorf("readAuthIDs = %v, want 7 ids", got)
	}
	if got := f.store.readResIDs; len(got) != 1 || len(got[0]) != 6 {
		t.Errorf("readResIDs = %v, want 6 ids", got)
	}
	if got := f.store.readGenIDs; len(got) != 1 || len(got[0]) != 7 {
		t.Errorf("readGenIDs = %v, want 7 ids", got)
	}
}

// Every leased request is admitted with a reservation, which a retry of it is
// answered from.
func TestCompareHoldsTheReservationToTheRequest(t *testing.T) {
	byName := map[string]string{}
	for _, vc := range loadFullRecordVectors(t) {
		byName[vc.Name] = vc.Record
	}
	older := byName["older_wire_basic"]
	reservation := func(change func(*store.CompareReservationRow)) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			row := f.store.res[*rec.ReservationID]
			change(&row)
			f.store.res[*rec.ReservationID] = row
		}
	}
	// What the record and the authorization's row say of the reservation.
	named := func(id any, column spanner.NullString) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			in := func(p map[string]any) { p["credit_reservation_id"] = id }
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
				r["reservation_id"] = id
				inPayload(t, r, "authorization", in)
			}))
			row := f.store.auths[rec.AuthorizationID]
			row.ReservationID, row.Payload.StringVal = column, edited(t, row.Payload.StringVal, in)
			f.store.auths[rec.AuthorizationID] = row
		}
	}
	const row = "gwa-vec-older lease_auth=lease-1"
	// Nobody names it, so nobody settles it.
	onlySettle(t, older, named(nil, spanner.NullString{})).wantDiffs(t, row, "record.reservation_id")
	// Only the column does, and that is the one compared.
	onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
		named(nil, text(*rec.ReservationID))(f, rec)
		reservation(func(r *store.CompareReservationRow) { r.CreditReservedMicro.Int64 = 1 })(f, rec)
	}).wantDiffs(t, row, "record.reservation_id", "authorization.reservation_id", "reservation.credit_reserved_micro")
	// Only the payload does, which is what Python settles by.
	column := func(id spanner.NullString) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			row := f.store.auths[rec.AuthorizationID]
			row.ReservationID = id
			f.store.auths[rec.AuthorizationID] = row
		}
	}
	onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
		column(spanner.NullString{})(f, rec)
		reservation(func(r *store.CompareReservationRow) { r.CreditReservedMicro.Int64 = 1 })(f, rec)
	}).wantDiffs(t, row, "authorization.reservation_id", "reservation.credit_reserved_micro")
	onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
		column(spanner.NullString{})(f, rec)
		delete(f.store.res, *rec.ReservationID)
	}).want(t, one(counted{rowMissing: 1, fields: "authorization.reservation_id=1"}),
		compareAlert{row + " row_missing=reservation diff=authorization.reservation_id", AlertRecordCompareDiff})
	// They name two: the one Python settles is wrong and the other is another's,
	// or neither is there, which is told once.
	onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
		column(text("res-other"))(f, rec)
		other := f.store.res[*rec.ReservationID]
		other.AuthorizationID = text(secret)
		f.store.res["res-other"] = other
		reservation(func(r *store.CompareReservationRow) { r.CreditReservedMicro.Int64 = 1 })(f, rec)
	}).wantDiffs(t, row, "authorization.reservation_id", "reservation.authorization_id", "reservation.credit_reserved_micro")
	onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
		column(text("res-other"))(f, rec)
		delete(f.store.res, *rec.ReservationID)
	}).want(t, one(counted{rowMissing: 1, fields: "authorization.reservation_id=1"}),
		compareAlert{row + " row_missing=reservation diff=authorization.reservation_id", AlertRecordCompareDiff})

	// A retry finds the reservation by the scope of the request's idempotency key,
	// and is refused if its fingerprint is another.
	for name, tc := range map[string]struct {
		field  string
		change func(*store.CompareReservationRow)
	}{
		"another_scope":       {"idempotency_scope", func(r *store.CompareReservationRow) { r.IdempotencyScope = text(secret) }},
		"no_scope":            {"idempotency_scope", func(r *store.CompareReservationRow) { r.IdempotencyScope = spanner.NullString{} }},
		"another_fingerprint": {"idempotency_fingerprint", func(r *store.CompareReservationRow) { r.IdempotencyFingerprint = text(secret) }},
		"no_fingerprint":      {"idempotency_fingerprint", func(r *store.CompareReservationRow) { r.IdempotencyFingerprint = spanner.NullString{} }},
	} {
		t.Run(name, func(t *testing.T) {
			onlySettle(t, older, reservation(tc.change)).wantDiffs(t, row, "reservation."+tc.field)
		})
	}

	// The authorize makes every copy of the key and of the fingerprint, so one it
	// left out, or something else in its place, is in them all, and a retry is
	// admitted again or refused.
	admitted := admission(t, parseVector(t, older).Authorization.Payload)
	digest := *admitted.Fingerprint
	everywhere := func(member string, value any) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			change := func(p map[string]any) { p[member] = value }
			f.store.write("lease-1", edited(t, f.store.body("lease-1"),
				func(r map[string]any) { inPayload(t, r, "authorization", change) }))
			row := f.store.auths[rec.AuthorizationID]
			row.Payload.StringVal = edited(t, row.Payload.StringVal, change)
			stated, made := value.(string)
			column := spanner.NullString{StringVal: stated, Valid: made}
			scope := column
			if made {
				scope = text(gwauth.ScopeOf(rec.WorkspaceID, rec.KeyHash, stated))
			}
			if member == "idempotency_fingerprint" {
				row.IdempotencyFingerprint = column
			}
			f.store.auths[rec.AuthorizationID] = row
			reservation(func(r *store.CompareReservationRow) {
				if member == "idempotency_fingerprint" {
					r.IdempotencyFingerprint = column
				} else {
					r.IdempotencyScope = scope
				}
			})(f, rec)
		}
	}
	for name, none := range map[string]any{"null": nil, "empty": "", "the_key": *admitted.IdempotencyKey, "cut_short": digest[1:],
		"in_capitals": strings.ToUpper(digest), "with_a_line_end": digest + "\n"} {
		t.Run("no_fingerprint_anywhere/"+name, func(t *testing.T) {
			onlySettle(t, older, everywhere("idempotency_fingerprint", none)).
				wantDiffs(t, row, "record.authorization.payload.idempotency_fingerprint")
		})
	}
	// Both that admit a request strip its key and refuse a long one, and a retry
	// is looked for by the key they make of it.
	for name, none := range map[string]any{"null": nil, "empty": "", "space_alone": " ", "space_before": " a", "a_line_end_after": "a\n",
		"a_space_that_does_not_break": "\u00a0a\u00a0", "a_file_separator_after": "a\x1c", "a_unit_separator_before": "\x1fa",
		"too_long": strings.Repeat("é", 257)} {
		t.Run("no_key_anywhere/"+name, func(t *testing.T) {
			onlySettle(t, older, everywhere("idempotency_key", none)).
				wantDiffs(t, row, "record.authorization.payload.idempotency_key")
		})
	}
	// Any other key that they all have is the request's own.
	for _, key := range []string{"another", "a b", "\x1ba\x00", strings.Repeat("é", 256)} {
		onlySettle(t, older, everywhere("idempotency_key", key)).want(t, one(counted{compared: 1, equal: 1}))
	}
}

// A settle by its model alone can come to be of the customer's own provider key,
// and is then charged nothing. One that is charged is not of it, nor is a stream
// that its frozen prices bill, whatever every row says with the record.
func TestCompareHoldsASettleOfTheCustomersOwnKeyToNoCharge(t *testing.T) {
	vectors := loadFullRecordVectors(t)
	const payload = "record.authorization.payload."
	for _, tc := range []struct {
		vector string
		charge int64
		fee    int64
		fields []string
	}{
		{"older_wire_basic", 0, 0, nil},
		{"older_wire_basic", 200, 0, []string{"record.usage_type", "record.key_usage.book_to_byok"}},
		{"stream_with_heartbeats", 0, 0, []string{"record.usage_type"}},
		{"stream_with_heartbeats", 0, receiptFee, nil},
	} {
		t.Run(fmt.Sprintf("%s/%d/%d", tc.vector, tc.charge, tc.fee), func(t *testing.T) {
			raw := vectors[slices.IndexFunc(vectors, func(v vectorCase) bool { return v.Name == tc.vector })].Record
			f := onlySettle(t, raw, func(f *compareFixture, rec vectorRecord) {
				if a := admission(t, rec.Authorization.Payload); rec.Charge == 0 || a.UsageType != "Credits" {
					t.Fatalf("charge %d, admitted for %s", rec.Charge, a.UsageType)
				}
				authorization := func(p map[string]any) {
					p["finalized_usage_type"], p["finalized_cost_microdollars"] = "BYOK", tc.charge
					p["receipt_fee_basis_points"] = tc.fee
				}
				generation := func(p map[string]any) { p["usage_type"], p["total_cost_microdollars"] = "BYOK", tc.charge }
				f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
					r["usage_type"], r["charge"] = "BYOK", tc.charge
					part(r, "authorization")["finalized_cost_microdollars"] = tc.charge
					inPayload(t, r, "authorization", authorization)
					inPayload(t, r, "generation", generation)
					if part(r, "key_usage")["book_to_byok"] = true; tc.charge == 0 {
						r["key_usage"] = nil
					}
				}))
				f.store.packs[0].Winners[0].Charge = tc.charge
				kept := f.store.records["lease-1"]
				kept.Cost.Int64 = tc.charge
				f.store.records["lease-1"] = kept
				row, gen := f.store.auths[rec.AuthorizationID], f.store.gens[rec.Generation.GenerationID]
				row.FinalizedCostMicrodollars.Int64 = tc.charge
				row.Payload.StringVal = edited(t, row.Payload.StringVal, authorization)
				gen.Payload = edited(t, gen.Payload, generation)
				f.store.auths[rec.AuthorizationID], f.store.gens[rec.Generation.GenerationID] = row, gen
				res := f.store.res[*rec.ReservationID]
				res.SettledUsageType = text("BYOK")
				f.store.res[*rec.ReservationID] = res
			})
			if tc.fields == nil {
				f.want(t, one(counted{compared: 1, equal: 1}))
				return
			}
			f.wantDiffs(t, parseVector(t, raw).AuthorizationID+" lease_auth=lease-1", tc.fields...)
		})
	}

	// Each copy of it is held to the record's.
	own := vectors[slices.IndexFunc(vectors, func(v vectorCase) bool { return v.Name == "a_fallback_to_the_customers_key" })].Record
	subject := parseVector(t, own).AuthorizationID + " lease_auth=lease-1"
	for name, tc := range map[string]struct {
		change func(*compareFixture, vectorRecord)
		fields []string
	}{
		"the_records": {func(f *compareFixture, _ vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { r["usage_type"] = credits }))
		}, []string{"record.generation.payload.usage_type", payload + "finalized_usage_type", "reservation.settled_usage_type"}},
		"the_records_in_another_form": {func(f *compareFixture, _ vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { r["usage_type"] = "byok" }))
		}, []string{"record.usage_type", "record.generation.payload.usage_type", payload + "finalized_usage_type",
			"reservation.settled_usage_type"}},
		"the_generations": {func(f *compareFixture, rec vectorRecord) {
			as := func(p map[string]any) { p["usage_type"] = credits }
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { inPayload(t, r, "generation", as) }))
			gen := f.store.gens[rec.Generation.GenerationID]
			gen.Payload = edited(t, gen.Payload, as)
			f.store.gens[rec.Generation.GenerationID] = gen
		}, []string{"record.generation.payload.usage_type"}},
		"the_authorizations": {func(f *compareFixture, rec vectorRecord) {
			as := func(p map[string]any) { p["finalized_usage_type"] = credits }
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { inPayload(t, r, "authorization", as) }))
			row := f.store.auths[rec.AuthorizationID]
			row.Payload.StringVal = edited(t, row.Payload.StringVal, as)
			f.store.auths[rec.AuthorizationID] = row
		}, []string{payload + "finalized_usage_type"}},
		"the_reservations": {func(f *compareFixture, rec vectorRecord) {
			res := f.store.res[*rec.ReservationID]
			res.SettledUsageType = text(credits)
			f.store.res[*rec.ReservationID] = res
		}, []string{"reservation.settled_usage_type"}},
	} {
		t.Run("another_copy/"+name, func(t *testing.T) {
			onlySettle(t, own, tc.change).wantDiffs(t, subject, tc.fields...)
		})
	}
}

// A lease admits a request for credits, and its estimate is nought or more. Each
// row's copy of the two is made with the record's, so they would all agree.
func TestCompareHoldsAnAdmissionToWhatALeaseAdmits(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	const subject = "gwa-vec-older lease_auth=lease-1"
	everywhere := func(record, payload func(map[string]any), row func(*store.CompareAuthRow),
		res func(*store.CompareReservationRow)) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
				record(r)
				inPayload(t, r, "authorization", payload)
			}))
			a, h := f.store.auths[rec.AuthorizationID], f.store.res[*rec.ReservationID]
			a.Payload.StringVal = edited(t, a.Payload.StringVal, payload)
			row(&a)
			res(&h)
			f.store.auths[rec.AuthorizationID], f.store.res[*rec.ReservationID] = a, h
		}
	}
	t.Run("for_the_customers_own_key", func(t *testing.T) {
		onlySettle(t, older, everywhere(func(map[string]any) {}, func(p map[string]any) { p["usage_type"] = "BYOK" },
			func(a *store.CompareAuthRow) { a.UsageType = "BYOK" },
			func(r *store.CompareReservationRow) { r.HoldUsageType = text("BYOK") })).
			wantDiffs(t, subject, "record.authorization.payload.usage_type")
	})
	// The lease held no more than the request's own estimate.
	const estimated = "record.authorization.payload.estimated_microdollars"
	for estimate, fields := range map[int64][]string{-1: {"record.estimate", estimated}, 0: {estimated}, heldTest - 1: {estimated},
		heldTest: nil, heldTest + 1: nil} {
		t.Run(fmt.Sprintf("an_estimate_of_%d", estimate), func(t *testing.T) {
			f := onlySettle(t, older, everywhere(func(r map[string]any) { r["estimate"] = estimate },
				func(p map[string]any) { p["estimated_microdollars"] = estimate },
				func(a *store.CompareAuthRow) { a.EstimatedMicrodollars = estimate }, func(*store.CompareReservationRow) {}))
			if fields == nil {
				f.want(t, one(counted{compared: 1, equal: 1}))
				return
			}
			f.wantDiffs(t, subject, fields...)
		})
	}
	// A signed receipt is the one fee there is.
	for fee, fields := range map[any][]string{nil: {"receipt_fee_basis_points"}, 0: nil, 1200: nil, 650: {"receipt_fee_basis_points"}, 1201: {"receipt_fee_basis_points"},
		-1: {"receipt_fee_basis_points"}, "1200": {"receipt_fee_basis_points"}} {
		t.Run(fmt.Sprintf("a_receipt_fee_of_%v", fee), func(t *testing.T) {
			f := onlySettle(t, older, everywhere(func(map[string]any) {}, func(p map[string]any) { p["receipt_fee_basis_points"] = fee },
				func(*store.CompareAuthRow) {}, func(*store.CompareReservationRow) {}))
			if fields == nil {
				f.want(t, one(counted{compared: 1, equal: 1}))
				return
			}
			f.wantDiffs(t, subject, "record.authorization.payload.receipt_fee_basis_points")
		})
	}
}

// A stream is on a lease as Stage D lets it in, and no other request is one of
// those: what the envelope was sealed for says which. It has the tokens that its
// heartbeats are held to, and its prices frozen for each of its candidates, as a
// settle can use them. What else a request can have its prices by is Python's own.
func TestCompareHoldsAStreamToStageD(t *testing.T) {
	vectors := loadFullRecordVectors(t)
	older := vectors[0].Record
	streamed := admission(t, parseVector(t, vectors[slices.IndexFunc(vectors, func(v vectorCase) bool {
		return v.Name == "stream_with_heartbeats"
	})].Record).Authorization.Payload)
	prices := *streamed.Pricing
	const first, second = "fixture-lab/model-v1@fixture-provider/prepaid", "fixture-lab/model-v1@other/prepaid"
	const atModel = "fixture-lab/model-v1@x@other/prepaid"
	candidate := strings.TrimSuffix(strings.TrimPrefix(prices, `{"candidates":[`), `],"kind":"endpoint","v":1}`)
	if !strings.Contains(candidate, first) {
		t.Fatalf("the vector's prices are %s", prices)
	}
	two := func(a, b string) string {
		return `{"candidates":[` + a + "," + b + `],"kind":"endpoint","v":1}`
	}
	other := strings.Replace(candidate, first, second, 1)
	type members map[string]any
	ok := func(prices any) members {
		return members{"stage_d_reason": "ok", "pricing_snapshot": prices, "stage_d_prompt_tokens": 30, "stage_d_max_output_tokens": 30}
	}
	with := func(m members, member string, v any) members {
		m[member] = v
		return m
	}
	twoCandidates := func(prices string) members {
		return with(with(ok(prices), "candidate_endpoint_ids", []any{first, second}), "candidate_model_ids",
			[]any{"fixture-lab/model-v1", "fixture-lab/model-v1"})
	}
	for _, tc := range []struct {
		name   string
		stream bool
		members
		fields []string
	}{
		{"a_stream", true, ok(prices), nil},
		{"a_stream_of_two", true, twoCandidates(two(candidate, other)), nil},
		{"a_stream_with_no_reason", true, with(with(ok(nil), "stage_d_reason", nil), "pricing_snapshot", nil), []string{"stage_d_reason"}},
		{"a_stream_kept_out", true, with(ok(nil), "stage_d_reason", "stage_d_disabled"), []string{"stage_d_reason"}},
		{"a_stream_kept_out_with_prices", true, with(ok(prices), "stage_d_reason", "stage_d_disabled"), []string{"stage_d_reason"}},
		{"a_stream_with_no_prices", true, ok(nil), []string{"pricing_snapshot"}},
		{"a_stream_with_empty_prices", true, ok(""), []string{"pricing_snapshot"}},
		{"a_stream_with_a_document_of_none", true, ok(`{"v":1}`), []string{"pricing_snapshot"}},
		{"a_stream_with_anothers_prices", true, ok(strings.Replace(prices, first, second, 1)), []string{"pricing_snapshot"}},
		{"a_stream_with_one_price_more", true, ok(two(candidate, other)), []string{"pricing_snapshot"}},
		{"a_stream_with_one_price_less", true, twoCandidates(prices), []string{"pricing_snapshot"}},
		{"a_stream_with_one_price_twice", true, twoCandidates(two(candidate, candidate)), []string{"pricing_snapshot"}},
		{"a_stream_with_prices_in_another_order", true, twoCandidates(two(other, candidate)), []string{"pricing_snapshot"}},
		{"a_stream_with_no_prompt", true, with(ok(prices), "stage_d_prompt_tokens", nil), []string{"stage_d_prompt_tokens"}},
		{"a_stream_with_no_output", true, with(ok(prices), "stage_d_max_output_tokens", nil), []string{"stage_d_max_output_tokens"}},
		{"a_stream_with_less_than_none", true, with(ok(prices), "stage_d_max_output_tokens", -1), []string{"stage_d_max_output_tokens"}},
		{"a_stream_with_text_for_tokens", true, with(ok(prices), "stage_d_prompt_tokens", "30"), []string{"stage_d_prompt_tokens"}},
		{"a_stream_with_an_empty_prompt", true, with(ok(prices), "stage_d_prompt_tokens", 0), nil},
		{"a_stream_that_may_say_nothing", true, with(ok(prices), "stage_d_max_output_tokens", 0), []string{"stage_d_max_output_tokens"}},
		{"a_stream_with_a_videos_prices_too", true, with(ok(prices), "video_pricing_snapshot", `{"v":1}`), []string{"video_pricing_snapshot"}},
		{"a_stream_with_empty_prices_of_a_video", true, with(ok(prices), "video_pricing_snapshot", ""), []string{"video_pricing_snapshot"}},
		{"a_stream_served_by_its_second", true, with(twoCandidates(two(candidate, other)), "finalized_provider", "other"), nil},
		{"a_stream_served_elsewhere", true, with(ok(prices), "finalized_provider", "other"), []string{"candidate_endpoint_ids"}},
		// The endpoint is the second's and the model the first's, and no candidate is
		// of both.
		{"a_stream_served_by_one_of_another_model", true, with(with(with(ok(two(candidate, strings.Replace(candidate, first, atModel, 1))),
			"candidate_endpoint_ids", []any{first, atModel}), "candidate_model_ids", []any{"fixture-lab/model-v1", "fixture-lab/model-v1@x"}),
			"finalized_provider", "x@other"), []string{"candidate_endpoint_ids"}},
		{"a_stream_with_a_receipt_served_elsewhere", true,
			with(with(ok(prices), "finalized_provider", "other"), "receipt_fee_basis_points", receiptFee), nil},
		{"no_stream", false, members{"stage_d_reason": "not_streaming"}, nil},
		{"no_stream_served_elsewhere", false, members{"stage_d_reason": "not_streaming", "finalized_provider": "other"}, nil},
		{"a_video", false, members{"stage_d_reason": "not_streaming", "video_pricing_snapshot": `{"v":1}`}, nil},
		{"no_stream_with_prices", false, members{"stage_d_reason": "abliterate_estimated_usage", "pricing_snapshot": prices}, nil},
		{"no_stream_with_prices_of_its_own", false, members{"stage_d_reason": "featherless_quote", "pricing_snapshot": `{"v":1}`}, nil},
		{"no_stream_let_in_as_one", false, ok(prices), []string{"stage_d_reason"}},
		{"leased_not_streaming", false, with(ok(prices), "stage_d_reason", gwauth.StageDLeasedNotStreaming), nil},
		{"leased_not_streaming_as_stream", true, with(ok(prices), "stage_d_reason", gwauth.StageDLeasedNotStreaming), []string{"stage_d_reason"}},
		{"leased_not_streaming_with_no_prices", false, with(ok(nil), "stage_d_reason", gwauth.StageDLeasedNotStreaming), []string{"pricing_snapshot"}},
		{"leased_not_streaming_with_anothers_prices", false, with(ok(strings.Replace(prices, first, second, 1)), "stage_d_reason", gwauth.StageDLeasedNotStreaming), []string{"pricing_snapshot"}},
		{"leased_not_streaming_with_a_videos_prices_too", false, with(with(ok(prices), "stage_d_reason", gwauth.StageDLeasedNotStreaming), "video_pricing_snapshot", `{"v":1}`), []string{"video_pricing_snapshot"}},
		{"leased_not_streaming_served_by_its_second", false, with(with(twoCandidates(two(candidate, other)), "stage_d_reason", gwauth.StageDLeasedNotStreaming), "finalized_provider", "other"), nil},
		{"leased_not_streaming_served_elsewhere", false, with(with(ok(prices), "stage_d_reason", gwauth.StageDLeasedNotStreaming), "finalized_provider", "other"), []string{"candidate_endpoint_ids"}},
		{"leased_not_streaming_with_a_receipt_served_elsewhere", false, with(with(with(ok(prices), "stage_d_reason", gwauth.StageDLeasedNotStreaming), "finalized_provider", "other"), "receipt_fee_basis_points", receiptFee), nil},
		{"leased_messages", false, with(ok(prices), "stage_d_reason", gwauth.StageDLeasedMessages), nil},
		{"leased_messages_as_stream", true, with(ok(prices), "stage_d_reason", gwauth.StageDLeasedMessages), []string{"stage_d_reason"}},
		{"leased_messages_with_no_prices", false, with(ok(nil), "stage_d_reason", gwauth.StageDLeasedMessages), []string{"pricing_snapshot"}},
		{"leased_messages_with_anothers_prices", false, with(ok(strings.Replace(prices, first, second, 1)), "stage_d_reason", gwauth.StageDLeasedMessages), []string{"pricing_snapshot"}},
		{"leased_messages_with_a_videos_prices_too", false, with(with(ok(prices), "stage_d_reason", gwauth.StageDLeasedMessages), "video_pricing_snapshot", `{"v":1}`), []string{"video_pricing_snapshot"}},
		{"leased_messages_served_by_its_second", false, with(with(twoCandidates(two(candidate, other)), "stage_d_reason", gwauth.StageDLeasedMessages), "finalized_provider", "other"), nil},
		{"leased_messages_served_elsewhere", false, with(with(ok(prices), "stage_d_reason", gwauth.StageDLeasedMessages), "finalized_provider", "other"), []string{"candidate_endpoint_ids"}},
		{"leased_messages_with_a_receipt_served_elsewhere", false, with(with(with(ok(prices), "stage_d_reason", gwauth.StageDLeasedMessages), "finalized_provider", "other"), "receipt_fee_basis_points", receiptFee), nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				row := f.store.auths[rec.AuthorizationID]
				put := func(p map[string]any) {
					maps.Copy(p, tc.members)
					if tc.stream {
						p["fastpath_envelope"] = p["fastpath_envelope"].(string) + streamsToo
					}
				}
				f.store.write("lease-1", edited(t, f.store.body("lease-1"),
					func(r map[string]any) { inPayload(t, r, "authorization", put) }))
				row.Payload.StringVal = edited(t, row.Payload.StringVal, put)
				if prices, ok := tc.members["pricing_snapshot"].(string); ok {
					row.PricingSnapshot = text(prices)
				}
				f.store.auths[rec.AuthorizationID] = row
				if provider, ok := tc.members["finalized_provider"]; ok {
					by := func(p map[string]any) { p["provider"] = provider }
					f.store.write("lease-1", edited(t, f.store.body("lease-1"),
						func(r map[string]any) { inPayload(t, r, "generation", by) }))
					made := f.store.gens[rec.Generation.GenerationID]
					made.Payload = edited(t, made.Payload, by)
					f.store.gens[rec.Generation.GenerationID] = made
				}
			})
			if tc.fields == nil {
				f.want(t, one(counted{compared: 1, equal: 1}))
				return
			}
			named := slices.Clone(tc.fields)
			for i := range named {
				named[i] = "record.authorization.payload." + named[i]
			}
			f.wantDiffs(t, "gwa-vec-older lease_auth=lease-1", named...)
		})
	}
}

// An id that is too long to be any row's is not looked up, and is told of beside
// what the others find.
func TestCompareLooksUpNoIDTooLongForARow(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	for _, length := range []int{maxKeyLength, maxKeyLength + 1} {
		long := strings.Repeat("é", length)
		f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { r["authorization_id"] = long }))
			row := f.store.auths[rec.AuthorizationID]
			row.Payload.StringVal = edited(t, row.Payload.StringVal, func(p map[string]any) { p["credit_reservation_id"] = long })
			f.store.auths[rec.AuthorizationID] = row
		})
		f.want(t, one(counted{rowMissing: 1, fields: "authorization.payload.credit_reservation_id=1,record.authorization_id=1"}),
			compareAlert{"gwa-vec-older lease_auth=lease-1 row_missing=reservation " +
				"diff=record.authorization_id,authorization.payload.credit_reservation_id", AlertRecordCompareDiff})
		for _, read := range [][][]string{f.store.readAuthIDs, f.store.readResIDs} {
			if got := slices.Contains(slices.Concat(read...), long); got != (length == maxKeyLength) {
				t.Errorf("an id of %d characters was looked up: %t", length, got)
			}
		}
	}
}

// Nor is a winner's own, which a pack states and no more of it is told than a row
// could have.
func TestCompareLooksUpNoWinnerTooLongForARow(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	whole := strings.Repeat("é", maxKeyLength)
	for _, long := range []string{whole, whole + "é", whole + strings.Repeat("x", 1<<17)} {
		f := onlySettle(t, older, func(f *compareFixture, _ vectorRecord) { f.store.packs[0].Winners[0].AuthorizationID = long })
		subject, looked := whole, long == whole
		if !looked {
			subject += "..."
		}
		f.want(t, one(counted{recordMissing: 1}), compareAlert{subject + " record_missing", AlertRecordCompareDiff})
		if got := slices.Concat(f.store.readRecIDs...); slices.Contains(got, long) != looked || !looked && len(got) != 0 {
			t.Errorf("a winner's id of %d bytes: %d looked up", len(long), len(got))
		}
	}
}

// An endpoint names its provider, whatever else says that there is none.
func TestCompareHoldsAnEndpointToItsForm(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	const first, second = "fixture-lab/model-v1@fixture-provider/prepaid", "fixture-lab/model-v1"
	for _, endpoint := range []string{second + "@/prepaid", second + "@a/b/prepaid", second + "@other/byok", second + "@other/prepaid/x"} {
		t.Run(endpoint, func(t *testing.T) {
			onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				put := func(p map[string]any) {
					p["candidate_endpoint_ids"], p["candidate_model_ids"] = []any{first, endpoint}, []any{second, second}
				}
				f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { inPayload(t, r, "authorization", put) }))
				row := f.store.auths[rec.AuthorizationID]
				row.Payload.StringVal = edited(t, row.Payload.StringVal, put)
				f.store.auths[rec.AuthorizationID] = row
			}).wantDiffs(t, "gwa-vec-older lease_auth=lease-1", "record.authorization.payload.candidate_endpoint_ids")
		})
	}
}

// A member can be of any kind, the same in each copy of it: what it is compared
// with, it may not be comparable with.
func TestCompareGetsThroughAMemberOfAnyKind(t *testing.T) {
	for _, vc := range loadFullRecordVectors(t) {
		if vc.Name != "older_wire_basic" && vc.Name != "stream_with_heartbeats" && vc.Name != "a_fetch" {
			continue
		}
		kinds := []any{map[string]any{"id": "x"}, []any{"x"}, true, 1.5, "x", nil}
		through := func(f *compareFixture, what ...any) {
			if len(f.lines) != 1 || !strings.HasSuffix(f.lines[0], "complete=true") || strings.Contains(f.lines[0], "comparison=") {
				t.Errorf("%s: %v: %q, told %+v", vc.Name, what, f.lines, f.alerts)
			}
		}
		// The record's own members, and those of each object in it.
		edited(t, vc.Record, func(r map[string]any) {
			for _, of := range []string{"", "authorization", "generation", "activity", "benchmark", "key_usage"} {
				members := r
				if of != "" {
					members = part(r, of)
				}
				for member := range members {
					for _, kind := range kinds {
						through(onlySettle(t, vc.Record, func(f *compareFixture, _ vectorRecord) {
							f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
								if of != "" {
									r = part(r, of)
								}
								r[member] = kind
							}))
						}), of, member, kind)
					}
				}
			}
		})
		for _, of := range []string{"authorization", "generation"} {
			var payload map[string]any
			edited(t, vc.Record, func(r map[string]any) { inPayload(t, r, of, func(p map[string]any) { payload = maps.Clone(p) }) })
			members := [][]string{{"model_id", "candidate_model_ids"}, {"endpoint_id", "candidate_endpoint_ids"},
				slices.Collect(maps.Keys(payload))}
			for member := range payload {
				members = append(members, []string{member})
			}
			for _, named := range members {
				for _, kind := range kinds {
					put := func(p map[string]any) {
						for _, member := range named {
							if p[member] = kind; len(named) == 2 && strings.HasPrefix(member, "candidate_") {
								p[member] = []any{kind}
							}
						}
					}
					through(onlySettle(t, vc.Record, func(f *compareFixture, rec vectorRecord) {
						f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { inPayload(t, r, of, put) }))
						if row := f.store.auths[rec.AuthorizationID]; of == "authorization" {
							row.Payload.StringVal = edited(t, row.Payload.StringVal, put)
							f.store.auths[rec.AuthorizationID] = row
						} else {
							gen := f.store.gens[rec.Generation.GenerationID]
							gen.Payload = edited(t, gen.Payload, put)
							f.store.gens[rec.Generation.GenerationID] = gen
						}
					}), of, named, kind)
				}
			}
		}
	}
}

// What no comparison gets through is a difference, and the rest of the window is
// compared, this being in the process that has the leases: whether it is the
// comparison itself, or which of a record's two authorizations it is of.
func TestCompareOutlivesAComparison(t *testing.T) {
	for _, tc := range []struct {
		name        string
		states      func(map[string]any)
		fields, all string
	}{
		{"a_comparison", func(map[string]any) {}, "comparison", "comparison=1"},
		{"whose_record_it_is", func(r map[string]any) { part(r, "authorization")["authorization_id"] = "a-3" },
			"comparison,record.authorization.authorization_id", "comparison=1,record.authorization.authorization_id=1"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newCompareFixture(compareNow)
			seedSettle(t, f.store, "a-1", edited(t, settleRecord("a-1"), tc.states), 1, compareDone, compareBegan)
			seedSettle(t, f.store, "a-2", settleRecord("a-2"), 2, compareDone, compareBegan)
			opened := 0
			f.comparer(t, "node-a", func(cfg *CompareConfig) {
				open := cfg.Open
				cfg.Open = func(sealed string) (SealedHold, bool) {
					if opened++; opened == 1 {
						panic(secret)
					}
					return open(sealed)
				}
			}).round(context.Background())
			if len(f.lines) != 1 || !strings.Contains(f.lines[0], " compared=2 equal=1 differing=1 diff_fields="+tc.all+" ") ||
				!strings.HasSuffix(f.lines[0], "complete=true") || strings.Contains(fmt.Sprint(f.lines, f.alerts), secret) ||
				!slices.Equal(f.alerts, []compareAlert{{"a-1 diff=" + tc.fields, AlertRecordCompareDiff}}) {
				t.Errorf("%q, told %+v", f.lines, f.alerts)
			}
		})
	}
}

// A short record of Python's is named, with the id that its sender's log has,
// and no more than some of a window's.
func TestCompareNamesPythonsShortRecords(t *testing.T) {
	f := newCompareFixture(compareNow)
	for i := range maxShorts + 2 {
		id := fmt.Sprintf("a-%02d", i)
		seedSettle(t, f.store, id, settleRecord(id), int64(i), compareDone, compareBegan)
		if i == 0 {
			f.store.write(id, `{"boot":"AAAA","charge":10,"request":"r-1"}`)
			continue
		}
		row := "gwa-row-" + id
		if i == 2 {
			row = secret
		}
		f.store.write(id, shortRecord(row, "ws-1", 10))
	}
	f.comparer(t, "node-a").round(context.Background())
	const line = "fastpath record compare short: window_start=2026-10-14T12:00:00Z lease_auth=a-0"
	if len(f.shorts) != maxShorts || f.shorts[0] != line+"1 authorization_id=gwa-row-a-01" || f.shorts[1] != line+"2 authorization_id=" {
		t.Errorf("%d lines, first %q", len(f.shorts), f.shorts[:2])
	}
	f.want(t, counted{settles: maxShorts + 2, short: maxShorts + 2, timed: maxShorts + 2, p99: 5000, maxLag: 5000,
		shortTimed: maxShorts + 2, shortLoad: 1}.line())
}

// What the winner says the lease held is what its envelope was sealed for, and
// not the request's own estimate, which can be more.
func TestCompareHoldsWhatTheLeaseHeldToTheEnvelope(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	if estimate := admission(t, parseVector(t, older).Authorization.Payload).Estimate; estimate == heldTest {
		t.Fatal("the request's estimate is what the lease held")
	}
	for _, held := range []int64{0, heldTest - 1, heldTest + 1, 640} {
		onlySettle(t, older, func(f *compareFixture, _ vectorRecord) {
			work := &f.store.packs[0].Winners[0].Work
			*work = bytes.Replace(*work, []byte(fmt.Sprintf(`"est":%d`, heldTest)), []byte(fmt.Sprintf(`"est":%d`, held)), 1)
		}).wantDiffs(t, "gwa-vec-older lease_auth=lease-1", "winner.est")
	}
}

// A generation whose app is the monitor's is the monitor's request, and only
// that one is, though the record and the row agree on another.
func TestCompareHoldsTheMonitorsFlagToItsApp(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	for app, synthetic := range map[string]bool{"TrustedRouter Synthetic": false, "another": true} {
		t.Run(app, func(t *testing.T) {
			states := func(p map[string]any) { p["app"], p["synthetic"] = app, synthetic }
			onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
					inPayload(t, r, "generation", states)
					if !synthetic {
						r["benchmark"] = nil
					}
				}))
				gen := f.store.gens[rec.Generation.GenerationID]
				gen.Payload = edited(t, gen.Payload, states)
				f.store.gens[rec.Generation.GenerationID] = gen
			}).wantDiffs(t, "gwa-vec-older lease_auth=lease-1", "record.generation.payload.synthetic")
		})
	}
}

// Python finalizes a count below nought as nought, and its generation keeps it.
// Only a cached count can be, by one of its older names.
func TestCompareTakesACountBelowNoughtAsPythonDoes(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	for finalized, member := range map[string]string{"finalized_input_tokens": "tokens_prompt",
		"finalized_output_tokens": "tokens_completion", "finalized_reasoning_tokens": "reasoning_tokens",
		"finalized_cached_input_tokens": "cached_input_tokens"} {
		for _, tc := range []struct {
			count, as any
			agree     bool
		}{{-2, 0, true}, {-2, -2, false}, {-2, 2, false}, {7, 7, true}, {7, 0, false},
			// Python writes a count as a whole number, though two fractions agree.
			{nil, nil, true}, {json.Number("7.0"), json.Number("7.0"), true}, {json.Number("7.5"), json.Number("7.5"), true},
			{"7", "7", true}} {
			t.Run(fmt.Sprintf("%s/%v_as_%v", member, tc.count, tc.as), func(t *testing.T) {
				counts := func(p map[string]any) { p[member] = tc.count }
				finalizes := func(p map[string]any) { p[finalized] = tc.as }
				f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
					f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
						inPayload(t, r, "authorization", finalizes)
						inPayload(t, r, "generation", counts)
					}))
					row, gen := f.store.auths[rec.AuthorizationID], f.store.gens[rec.Generation.GenerationID]
					row.Payload.StringVal, gen.Payload = edited(t, row.Payload.StringVal, finalizes), edited(t, gen.Payload, counts)
					f.store.auths[rec.AuthorizationID], f.store.gens[rec.Generation.GenerationID] = row, gen
				})
				const subject = "gwa-vec-older lease_auth=lease-1"
				var fields []string
				if _, whole := tc.count.(int); !whole || tc.count == -2 && member != "cached_input_tokens" {
					fields = append(fields, "record.generation.payload."+member)
				}
				if !tc.agree {
					fields = append(fields, "record.authorization.payload."+finalized)
				}
				if fields != nil {
					f.wantDiffs(t, subject, fields...)
					return
				}
				f.want(t, one(counted{compared: 1, equal: 1}))
			})
		}
	}
}

// A number that is whole in the record is written as one in the row too, and the
// other way round, though a fraction of nought is equal to it.
func TestCompareHoldsWholeNumbersToBeWrittenSoInBoth(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	t.Run("the_records", func(t *testing.T) {
		const latency = "first_token_milliseconds"
		states := func(number string) func(map[string]any) {
			return func(p map[string]any) { p[latency] = json.Number(number) }
		}
		for row, fields := range map[string][]string{"127": {"generation.payload." + latency}, "127.0": nil} {
			f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				f.store.write("lease-1", edited(t, f.store.body("lease-1"),
					func(r map[string]any) { inPayload(t, r, "generation", states("127.0")) }))
				gen := f.store.gens[rec.Generation.GenerationID]
				gen.Payload = edited(t, gen.Payload, states(row))
				f.store.gens[rec.Generation.GenerationID] = gen
			})
			if fields == nil {
				f.want(t, one(counted{compared: 1, equal: 1}))
				continue
			}
			f.wantDiffs(t, "gwa-vec-older lease_auth=lease-1", fields...)
		}
	})
	for of, count := range map[string]string{"authorization": "finalized_input_tokens", "generation": "tokens_prompt"} {
		t.Run(of, func(t *testing.T) {
			var want []string
			fractions := func(p map[string]any) {
				for k, v := range p {
					if isWhole(v) {
						p[k] = v.(json.Number) + ".0"
						want = append(want, of+".payload."+k)
					}
				}
			}
			f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				if of == "generation" {
					gen := f.store.gens[rec.Generation.GenerationID]
					gen.Payload = edited(t, gen.Payload, fractions)
					f.store.gens[rec.Generation.GenerationID] = gen
					return
				}
				row := f.store.auths[rec.AuthorizationID]
				row.Payload.StringVal = edited(t, row.Payload.StringVal, fractions)
				f.store.auths[rec.AuthorizationID] = row
			})
			if !slices.Contains(want, of+".payload."+count) {
				t.Fatalf("%s is not among %v", count, want)
			}
			slices.Sort(want)
			f.wantDiffs(t, "gwa-vec-older lease_auth=lease-1", want...)
		})
	}
}

// A row that is missing or not settled hides nothing that can be told
// without it.
func TestCompareTellsWhatItCanOfRowsThatAreNotSettled(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	const subject = "gwa-vec-older lease_auth=lease-1"
	open := func(f *compareFixture, rec vectorRecord) {
		row := f.store.auths[rec.AuthorizationID]
		row.Settled, row.FinalizationOutcome, row.FinalizedCostMicrodollars = false, spanner.NullString{}, spanner.NullInt64{}
		row.GatewayRequestID = spanner.NullString{}
		row.Payload.StringVal = edited(t, row.Payload.StringVal, func(p map[string]any) {
			for k := range p {
				if strings.HasPrefix(k, "finali") || k == "gateway_request_id" {
					delete(p, k)
				}
			}
			p["settled"] = false
		})
		f.store.auths[rec.AuthorizationID] = row
	}
	openReservation := func(change func(*store.CompareReservationRow)) func(*compareFixture, vectorRecord) {
		return func(f *compareFixture, rec vectorRecord) {
			res := f.store.res[*rec.ReservationID]
			res.Settled, res.ActualMicro, res.SettledUsageType = false, spanner.NullInt64{}, spanner.NullString{}
			change(&res)
			f.store.res[*rec.ReservationID] = res
		}
	}
	for _, tc := range []struct {
		name, missing string
		fields        []string
		change        func(f *compareFixture, rec vectorRecord)
	}{
		{"only_open", "authorization_unsettled", nil, open},
		{"open_and_wrong", "authorization_unsettled", []string{"authorization.workspace_id",
			"authorization.payload.fastpath_envelope", "authorization.payload.stage_d_boot_kid", "reservation.actual_micro"},
			func(f *compareFixture, rec vectorRecord) {
				open(f, rec)
				row := f.store.auths[rec.AuthorizationID]
				row.WorkspaceID = secret
				row.Payload.StringVal = edited(t, row.Payload.StringVal, func(p map[string]any) {
					p["fastpath_envelope"], p["stage_d_boot_kid"] = secret, secret
				})
				f.store.auths[rec.AuthorizationID] = row
				res := f.store.res[*rec.ReservationID]
				res.ActualMicro.Int64 = 200
				f.store.res[*rec.ReservationID] = res
			}},
		{"an_open_reservation", "reservation_unsettled", nil,
			openReservation(func(r *store.CompareReservationRow) {})},
		{"an_open_reservation_with_its_settle", "reservation_unsettled", nil,
			openReservation(func(r *store.CompareReservationRow) {
				r.ActualMicro, r.SettledUsageType = spanner.NullInt64{Valid: true}, text("Credits")
			})},
		{"an_open_reservation_with_anothers_settle", "reservation_unsettled",
			[]string{"reservation.actual_micro", "reservation.settled_usage_type"},
			openReservation(func(r *store.CompareReservationRow) {
				r.ActualMicro, r.SettledUsageType = spanner.NullInt64{Int64: 200, Valid: true}, text("BYOK")
			})},
		{"an_open_reservation_of_another", "reservation_unsettled", []string{"reservation.authorization_id", "reservation.key_hash"},
			openReservation(func(r *store.CompareReservationRow) { r.AuthorizationID, r.KeyHash = text(secret), text(secret) })},
		{"no_authorization_and_a_wrong_generation", "authorization", []string{"generation.key_hash"},
			func(f *compareFixture, rec vectorRecord) {
				delete(f.store.auths, rec.AuthorizationID)
				g := f.store.gens[rec.Generation.GenerationID]
				g.KeyHash = secret
				f.store.gens[rec.Generation.GenerationID] = g
			}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := onlySettle(t, older, tc.change)
			who, counts := subject, slices.Clone(tc.fields)
			if tc.missing == "authorization" {
				who = "lease-1"
			}
			want := who + " row_missing=" + tc.missing
			if len(tc.fields) > 0 {
				want += " diff=" + strings.Join(tc.fields, ",")
			}
			slices.Sort(counts)
			for i := range counts {
				counts[i] += "=1"
			}
			f.want(t, one(counted{rowMissing: 1, fields: strings.Join(counts, ",")}), compareAlert{want, AlertRecordCompareDiff})
			if said := fmt.Sprint(f.lines, f.alerts); strings.Contains(said, secret) {
				t.Errorf("a value was written: %s", said)
			}
		})
	}
}

// A record with no version is passed over only if it is exactly what one of
// its two writers writes for this settle.
func TestCompareTakesNoOtherRecordForAShortOne(t *testing.T) {
	gen := generationIDForAuthorization("a-1")
	python := `{"boot":"Ym9vdA==","kind":"settle","authorization_id":"a-1","workspace_id":"ws-1","generation_id":"` + gen +
		`","model":"m","charge":5,"estimate":90}`
	const load = `{"boot":"Ym9vdA==","charge":5,"request":"r-1"}`
	run := func(body string) *compareFixture {
		f := newCompareFixture(compareNow)
		f.store.packs = []store.DonePack{{Ref: store.LeaseRef{Workspace: "ws-1", LeaseID: "l-1"}, CommitVersion: 1,
			WorkDoneAt: compareDone, Winners: []store.Winner{{AuthorizationID: "lease-1", Kind: "settle", Charge: 5}}}}
		f.store.write("lease-1", body)
		f.comparer(t, "node-a").round(context.Background())
		return f
	}
	run(python).want(t, one(counted{short: 1, shortTimed: 1}))
	run(load).want(t, one(counted{short: 1, shortTimed: 1, shortLoad: 1}))
	run(strings.Replace(python, `"estimate":90`, `"estimate":91`, 1)).want(t, one(counted{short: 1, shortTimed: 1}))
	for _, tc := range []struct{ body, old, new, field string }{
		// Each settle has a generation, and each request its boot.
		{python, `"` + gen + `"`, "null", "record.generation_id"},
		{python, "Ym9vdA==", "", "record.boot"},
		{load, "Ym9vdA==", "", "record.boot"},
		{python, `"Ym9vdA=="`, "null", "record.boot"},
		// None of these is how either writes a boot, and the node reads none
		// from all but the last.
		{python, "Ym9vdA==", "Ym9vdA", "record.boot"},
		{python, "Ym9vdA==", "Ym9vdA=", "record.boot"},
		{python, "Ym9vdA==", "_-__", "record.boot"},
		{python, "Ym9vdA==", `Ym9v\ndA==`, "record.boot"},
		{load, "Ym9vdA==", "Ym9vdA", "record.boot"},
		{python, `"settle"`, `"refund"`, "record.kind"},
		{python, `"a-1"`, `""`, "record.authorization_id,record.generation_id"},
		{python, `"ws-1"`, `"` + secret + `"`, "record.workspace_id"},
		{python, gen, secret, "record.generation_id"},
		{python, `"m"`, "1", "record.model"},
		{python, `"charge":5`, `"charge":null`, "record.charge"},
		{python, `"charge":5`, `"charge":6`, "record.charge"},
		{python, `"estimate":90`, `"estimate":-1`, "record.estimate"},
		// The lease held heldTest.
		{python, `"estimate":90`, `"estimate":89`, "record.estimate"},
		{python, `"estimate":90`, `"estimate":90,"more":1`, "record.v"},
		{load, `"Ym9vdA=="`, "null", "record.boot"},
		{load, `"charge":5`, `"charge":null`, "record.charge"},
		{load, `"charge":5`, `"charge":6`, "record.charge"},
		{load, `"r-1"`, "{}", "record.request"},
	} {
		if strings.Count(tc.body, tc.old) != 1 {
			t.Fatalf("%s is in %s %d times", tc.old, tc.body, strings.Count(tc.body, tc.old))
		}
		run(strings.Replace(tc.body, tc.old, tc.new, 1)).wantDiffs(t, "lease-1", strings.Split(tc.field, ",")...)
	}
}

// A winner's work is read strictly: a member twice could hide a late settle. Its
// digest says which record won whatever else is wrong, so only work that has
// none, or more than one, keeps Python's rows from being compared.
func TestCompareOfWorkItCannotReadWhole(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	for name, tc := range map[string]struct {
		old, new string
		known    bool
	}{
		"digest_twice":    {`"digest":`, `"digest":"AAAA","digest":`, false},
		"digest_in_cases": {`"digest":`, `"Digest":"AAAA","digest":`, false},
		"no_digest":       {`"digest":`, `"digests":`, false},
		"version_2":       {`"v":1`, `"v":2`, false},
		"no_version":      {`"v":1,`, ``, false},
		"began_twice":     {`"began":`, `"began":"2026-10-14T11:00:00Z","began":`, true},
		"acked_null":      {`"acked":"2026-10-14T12:00:05.001Z"`, `"acked":null`, true},
		"no_acked":        {`,"acked":"2026-10-14T12:00:05.001Z"`, ``, true},
		"acked_before":    {`"acked":"2026-10-14T12:00:05.001Z"`, `"acked":"2026-10-14T12:00:04Z"`, true},
		"another_origin":  {`"origin":"older"`, `"origin":"Older"`, true},
		"another_case":    {`"digest":`, `"Digest":`, true},
	} {
		t.Run(name, func(t *testing.T) {
			f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				w := &f.store.packs[0].Winners[0]
				if strings.Count(string(w.Work), tc.old) != 1 {
					t.Fatalf("%s is not once in %s", tc.old, w.Work)
				}
				w.Work = json.RawMessage(strings.Replace(string(w.Work), tc.old, tc.new, 1))
				gen := f.store.gens[rec.Generation.GenerationID]
				gen.KeyHash = secret
				f.store.gens[rec.Generation.GenerationID] = gen
				delete(f.store.res, *rec.ReservationID)
			})
			if !tc.known {
				f.want(t, counted{settles: 1, compared: 1, differing: 1, fields: "winner.work=1", untimed: 1}.line(),
					compareAlert{"lease-1 diff=winner.work", AlertRecordCompareDiff})
				return
			}
			f.want(t, counted{settles: 1, rowMissing: 1, fields: "generation.key_hash=1,winner.work=1", untimed: 1}.line(),
				compareAlert{"gwa-vec-older lease_auth=lease-1 row_missing=reservation diff=winner.work,generation.key_hash",
					AlertRecordCompareDiff})
		})
	}
}

// A full record is sent with its settle's origin, and the control plane's short
// one without. The load generator sends its own with one.
func TestCompareHoldsTheOriginToTheRecord(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	short := shortRecord("gwa-vec-older", "ws-vec-1", 200)
	const load = `{"boot":"AAAA","charge":200,"request":"r-1"}`
	run := func(body, origin string, began time.Time) *compareFixture {
		return onlySettle(t, older, func(f *compareFixture, _ vectorRecord) {
			if body != older {
				f.store.write("lease-1", body)
			}
			digest := sha256.Sum256([]byte(f.store.body("lease-1")))
			f.store.packs[0].Winners[0].Work = encoded(Work{V: 1, Estimate: heldTest, Digest: digest[:], Origin: origin, PublishBegan: began, PublishAcked: began})
		})
	}
	run(older, "older", compareBegan).want(t, one(counted{compared: 1, equal: 1}))
	run(older, "", compareBegan).wantDiffs(t, "gwa-vec-older lease_auth=lease-1", "winner.origin")
	// An owner that keeps no origin keeps no time.
	run(older, "", time.Time{}).want(t, counted{settles: 1, compared: 1, equal: 1, untimed: 1}.line())
	run(short, "", compareBegan).want(t, one(counted{short: 1, shortTimed: 1}))
	run(short, "older", compareBegan).wantDiffs(t, "lease-1", "winner.origin")
	// The load generator settles as the synchronous route does.
	for _, origin := range []string{"", "sync"} {
		run(load, origin, compareBegan).want(t, one(counted{short: 1, shortTimed: 1, shortLoad: 1}))
	}
	for _, origin := range []string{"async_v1", "older", "drain"} {
		run(load, origin, compareBegan).wantDiffs(t, "lease-1", "winner.origin")
	}
}

// What a row was admitted with is in its envelope where settles are marked, and the
// row is held to it, though every copy agrees. A marked row's always says it.
func TestCompareHoldsWhatARowWasAdmittedWithToTheEnvelope(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	rec := parseVector(t, older)
	admitted := admission(t, rec.Authorization.Payload)
	scope := gwauth.ScopeOf(rec.WorkspaceID, rec.KeyHash, *admitted.IdempotencyKey)
	of := func(id, reservation, scope, fingerprint string, estimate int64) string {
		return "|" + marks.Admission(id, reservation, scope, fingerprint, estimate)
	}
	id, reservation, fingerprint, estimate := rec.AuthorizationID, *rec.ReservationID, *admitted.Fingerprint, admitted.Estimate
	for name, tc := range map[string]struct {
		sealed string
		marked bool
		ok     bool
	}{
		"its own":             {of(id, reservation, scope, fingerprint, estimate), false, true},
		"its own, marked":     {of(id, reservation, scope, fingerprint, estimate), true, true},
		"none":                {"", false, true},
		"none, marked":        {"", true, false},
		"another id":          {of("gwa-x", reservation, scope, fingerprint, estimate), false, false},
		"another reservation": {of(id, "x", scope, fingerprint, estimate), false, false},
		"another key":         {of(id, reservation, gwauth.ScopeOf(rec.WorkspaceID, rec.KeyHash, "x"), fingerprint, estimate), false, false},
		"another fingerprint": {of(id, reservation, scope, "x", estimate), false, false},
		"another estimate":    {of(id, reservation, scope, fingerprint, estimate-1), false, false},
	} {
		t.Run(name, func(t *testing.T) {
			sealed := sealFor("lease-1", store.LeaseRef{Workspace: rec.WorkspaceID, LeaseID: "l-1"}) + tc.sealed
			raw := strings.ReplaceAll(older, "ENVELOPE", sealed)
			if tc.marked {
				raw = marked(raw)
			}
			f := onlySettle(t, raw, func(f *compareFixture, _ vectorRecord) {
				row := f.store.auths[id]
				if tc.marked {
					row.LeaseMark = text("settle")
				}
				f.store.auths[id] = row
			})
			if tc.ok {
				f.want(t, one(counted{compared: 1, equal: 1}))
			} else {
				f.wantDiffs(t, id+" lease_auth=lease-1", "record.authorization.payload.fastpath_envelope")
			}
		})
	}
}

// When a hold should have ended is told by what the row says of it, so that is
// held to the envelope, though every copy agrees.
func TestCompareHoldsTheEndOfLifeToTheEnvelope(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	for name, tc := range map[string]struct {
		end any
		ok  bool
	}{
		"null": {nil, false}, "another": {"2026-10-14T12:00:05Z", false}, "in_another_form": {"2026-10-14T14:00:00+00:00", false},
		"too_fine": {"2026-10-14T14:00:00.000000999Z", false}, "no_text": {1, false},
		// The node states it in its own time zone, and Python writes what the
		// node stated.
		"utc": {"2026-10-14T14:00:00Z", true}, "a_zone_behind": {"2026-10-14T10:00:00-04:00", true},
		"a_zone_ahead": {"2026-10-14T19:30:00+05:30", true}, "another_in_a_zone": {"2026-10-14T14:00:00-04:00", false},
		"a_zone_too_fine": {"2026-10-14T10:00:00.000000999-04:00", false},
	} {
		t.Run(name, func(t *testing.T) {
			f := onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
				end := tc.end
				change := func(p map[string]any) { p["fastpath_end_of_life"] = end }
				f.store.write("lease-1", edited(t, f.store.body("lease-1"),
					func(r map[string]any) { inPayload(t, r, "authorization", change) }))
				row := f.store.auths[rec.AuthorizationID]
				row.Payload.StringVal = edited(t, row.Payload.StringVal, change)
				f.store.auths[rec.AuthorizationID] = row
			})
			if tc.ok {
				f.want(t, one(counted{compared: 1, equal: 1}))
			} else {
				f.wantDiffs(t, "gwa-vec-older lease_auth=lease-1", "record.authorization.payload.fastpath_end_of_life")
			}
		})
	}
}

// A payload of the record that cannot be read hides nothing: the row's own is
// held to the same facts in its place, and the rest of both to it.
func TestCompareHoldsARowsPayloadWhereTheRecordsCannotBeRead(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	const row = "gwa-vec-older lease_auth=lease-1"
	// unread leaves the record a payload that says nothing, and changes the row's.
	unread := func(t *testing.T, which string, change func(map[string]any), also func(*compareFixture, vectorRecord)) *compareFixture {
		return onlySettle(t, older, func(f *compareFixture, rec vectorRecord) {
			f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) { part(r, which)["payload"] = "{" }))
			if auth := f.store.auths[rec.AuthorizationID]; which == "authorization" {
				auth.Payload.StringVal = edited(t, auth.Payload.StringVal, change)
				f.store.auths[rec.AuthorizationID] = auth
			} else {
				gen := f.store.gens[rec.Generation.GenerationID]
				gen.Payload = edited(t, gen.Payload, change)
				f.store.gens[rec.Generation.GenerationID] = gen
			}
			if also != nil {
				also(f, rec)
			}
		})
	}
	nothing := func(map[string]any) {}
	// By what is changed, what is named: nil is the member itself.
	for which, facts := range map[string]map[string][]string{
		"authorization": {
			"id": nil, "workspace_id": nil, "key_hash": nil, "estimated_microdollars": nil, "settled": nil, "created_at": nil,
			"fastpath_envelope": nil, "fastpath_end_of_life": nil, "finalization_outcome": nil, "finalized_cost_microdollars": nil,
			"finalized_usage_type": nil, "finalized_generation_id": nil, "finalized_model_id": nil, "finalized_provider": nil,
			"finalized_region": nil, "finalized_input_tokens": nil, "finalized_output_tokens": nil, "finalized_reasoning_tokens": nil,
			"finalized_cached_input_tokens": nil, "gateway_request_id": nil, "credit_reservation_id": nil,
			"stage_d_boot_kid": {"record.boot", "authorization.stage_d_boot_kid"}, "idempotency_key": {"reservation.idempotency_scope"},
			"idempotency_fingerprint": {"authorization.idempotency_fingerprint", "authorization.payload.idempotency_fingerprint",
				"reservation.idempotency_fingerprint"},
			"model_id": {"authorization.model_id", "authorization.payload.candidate_model_ids", "authorization.payload.endpoint_id"}, "usage_type": {"authorization.usage_type", "authorization.payload.usage_type", "reservation.hold_usage_type"},
			"region": {"record.generation.payload.region"}, "app_id": {"record.generation.payload.app_id"},
			"settlement": nil, "app_markup_basis_points": nil,
		},
		"generation": {
			"id": nil, "workspace_id": nil, "key_hash": nil, "total_cost_microdollars": nil, "usage_type": nil, "requested_model": nil,
			"app_id": nil, "tags": nil, "custom_model_id": nil, "created_at": nil,
			"region": {"generation.payload.region", "record.authorization.payload.finalized_region"},
			"model": {"record.authorization.payload.finalized_model_id",
				"record.authorization.payload.candidate_model_ids"},
			"app_markup_microdollars": nil, "gateway_request_id": nil,
			"tokens_prompt":     {"generation.payload.tokens_prompt", "record.authorization.payload.finalized_input_tokens"},
			"tokens_completion": {"generation.payload.tokens_completion", "record.authorization.payload.finalized_output_tokens"},
			"app":               {"record.benchmark", "generation.payload.synthetic"}, "synthetic": nil,
		},
	} {
		wrong := "record." + which + ".payload"
		t.Run(which+"/nothing_else", func(t *testing.T) { unread(t, which, nothing, nil).wantDiffs(t, row, wrong) })
		for member, beside := range facts {
			t.Run(which+"/"+member, func(t *testing.T) {
				f := unread(t, which, func(p map[string]any) {
					if _, has := p[member]; !has {
						t.Fatalf("the %s's payload has no %s", which, member)
					}
					if p[member] = secret; member == "app" {
						p[member] = "TrustedRouter Synthetic"
					}
				}, func(f *compareFixture, _ vectorRecord) {
					if member == "credit_reservation_id" {
						f.store.res[secret] = f.store.res["res-gwa-vec-older"]
					}
				})
				if len(f.alerts) != 1 {
					t.Fatalf("alerts = %+v", f.alerts)
				}
				if beside == nil {
					beside = []string{which + ".payload." + member}
				}
				_, diff, _ := strings.Cut(f.alerts[0].subject, " diff=")
				named, want := strings.Split(diff, ","), append([]string{wrong}, beside...)
				slices.Sort(named)
				slices.Sort(want)
				if !slices.Equal(named, want) {
					t.Errorf("named %v, want %v", named, want)
				}
				if said := fmt.Sprint(f.lines, f.alerts); strings.Contains(said, secret) {
					t.Errorf("a value was written: %s", said)
				}
			})
		}
	}

	// What a right row of Python's has that a record has not is no difference here
	// either: its heartbeats, and its authorization's time for the generation's.
	unread(t, "authorization", func(p map[string]any) {
		for _, member := range heartbeatFields {
			p[member] = secret
		}
	}, nil).wantDiffs(t, row, "record.authorization.payload")
	unread(t, "generation", func(p map[string]any) { p["created_at"] = "2026-10-14T12:00:00Z" }, func(f *compareFixture, rec vectorRecord) {
		gen := f.store.gens[rec.Generation.GenerationID]
		gen.CreatedAt = f.store.auths[rec.AuthorizationID].CreatedAt
		f.store.gens[rec.Generation.GenerationID] = gen
	}).wantDiffs(t, row, "record.generation.payload")

	// A row that is not settled has only what it was admitted with.
	unsettled := func(p map[string]any) {
		for _, member := range settledFields {
			p[member] = nil
		}
		p["settled"] = false
	}
	opened := func(f *compareFixture, rec vectorRecord) {
		auth := f.store.auths[rec.AuthorizationID]
		auth.Settled, auth.FinalizationOutcome, auth.FinalizedCostMicrodollars, auth.GatewayRequestID =
			false, spanner.NullString{}, spanner.NullInt64{}, spanner.NullString{}
		f.store.auths[rec.AuthorizationID] = auth
	}
	unread(t, "authorization", unsettled, opened).want(t, one(counted{rowMissing: 1, fields: "record.authorization.payload=1"}),
		compareAlert{row + " row_missing=authorization_unsettled diff=record.authorization.payload", AlertRecordCompareDiff})
	unread(t, "authorization", func(p map[string]any) { unsettled(p); p["key_hash"] = secret }, opened).
		want(t, one(counted{rowMissing: 1, fields: "authorization.payload.key_hash=1,record.authorization.payload=1"}),
			compareAlert{row + " row_missing=authorization_unsettled diff=record.authorization.payload,authorization.payload.key_hash",
				AlertRecordCompareDiff})

	// With no row either, nothing says when it was authorized, and so when it
	// ended: its generation's time is no difference of its own.
	unread(t, "authorization", nothing, func(f *compareFixture, rec vectorRecord) { delete(f.store.auths, rec.AuthorizationID) }).
		want(t, one(counted{rowMissing: 1, fields: "record.authorization.payload=1"}),
			compareAlert{"lease-1 row_missing=authorization diff=record.authorization.payload", AlertRecordCompareDiff})

	// Neither can be read: what does not need them is compared all the same.
	unread(t, "authorization", nothing, func(f *compareFixture, rec vectorRecord) {
		auth, gen := f.store.auths[rec.AuthorizationID], f.store.gens[rec.Generation.GenerationID]
		auth.Payload.StringVal, auth.FinalizedCostMicrodollars.Int64 = "{", 1
		gen.Payload, gen.KeyHash = "{", secret
		f.store.auths[rec.AuthorizationID], f.store.gens[rec.Generation.GenerationID] = auth, gen
		res := f.store.res[*rec.ReservationID]
		res.ActualMicro.Int64 = 1
		f.store.res[*rec.ReservationID] = res
		f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
			part(r, "generation")["payload"], part(r, "activity")["event_id"], part(r, "key_usage")["amount"] = "{", secret, 1
		}))
	}).wantDiffs(t, row, "record.authorization.payload", "record.generation.payload", "record.activity.event_id", "record.key_usage.amount",
		"authorization.finalized_cost_microdollars", "authorization.payload", "reservation.actual_micro", "generation.key_hash",
		"generation.payload")
}

// The fast path admits a request with its boot's id, which every copy would
// otherwise agree on leaving out.
func TestCompareWantsTheBootOfARequest(t *testing.T) {
	onlySettle(t, loadFullRecordVectors(t)[0].Record, func(f *compareFixture, rec vectorRecord) {
		none := func(p map[string]any) { p["stage_d_boot_kid"] = nil }
		f.store.write("lease-1", edited(t, f.store.body("lease-1"), func(r map[string]any) {
			r["boot"] = ""
			inPayload(t, r, "authorization", none)
		}))
		row := f.store.auths[rec.AuthorizationID]
		row.Payload.StringVal, row.StageDBootKid = edited(t, row.Payload.StringVal, none), spanner.NullString{}
		f.store.auths[rec.AuthorizationID] = row
	}).wantDiffs(t, "gwa-vec-older lease_auth=lease-1", "record.boot", "record.authorization.payload.stage_d_boot_kid")
}

// A fault that every settle has gives an alert of each, and journald drops what
// a unit writes past its limit, other alerts among it: so many are given in a
// span, and the summary says how many were not.
func TestCompareBoundsItsAlerts(t *testing.T) {
	f := newCompareFixture(compareNow)
	for i := range maxAlerts + 1 {
		id, began := fmt.Sprintf("a-%03d", i), compareBegan
		if i == 0 {
			began = compareDone.Add(-3 * time.Minute) // Late too, which is an alert of its own.
		}
		seedSettle(t, f.store, id, settleRecord(id), int64(i), compareDone, began)
	}
	clear(f.store.records)
	next := compareDone.Add(10 * time.Minute)
	c := f.comparer(t, "node-a", func(cfg *CompareConfig) { cfg.PageSize, cfg.Rate = 1000, 1_000_000 })
	c.round(context.Background())
	figures := counted{settles: maxAlerts + 1, recordMissing: maxAlerts + 1, timed: maxAlerts + 1,
		over30s: 1, over2m: 1, p99: 5000, maxLag: 180_000, untold: 2}
	if len(f.alerts) != maxAlerts || !slices.Equal(f.lines, []string{figures.line()}) {
		t.Fatalf("%d alerts, lines = %q, want %q", len(f.alerts), f.lines, figures.line())
	}
	// The next window is another span: its own are given.
	seedSettle(t, f.store, "a-next", settleRecord("a-next"), maxAlerts+2, next, next.Add(-5*time.Second))
	clear(f.store.records)
	f.alerts, f.lines = nil, nil
	f.clock.advance(10 * time.Minute)
	c.round(context.Background())
	f.want(t, counted{start: next.Truncate(10 * time.Minute), settles: 1, recordMissing: 1, timed: 1, p99: 5000, maxLag: 5000}.line(),
		compareAlert{"a-next record_missing", AlertRecordCompareDiff})

	// A span is from its first alert, to the moment.
	// And the first of a thing is told, however many there were of another: the
	// one settle that was late is not lost among those that differ.
	w := compareWindow{c: c}
	c.told, c.toldOf, c.spanStart = maxAlerts, map[string]bool{AlertRecordCompareDiff: true}, f.clock.now()
	f.alerts = nil
	f.clock.advance(alertSpan - 1)
	w.alert("held", AlertRecordCompareDiff)
	w.alert("late", AlertRecordCompareLate)
	w.alert("held too", AlertRecordCompareLate)
	f.clock.advance(1)
	w.alert("told", AlertRecordCompareDiff)
	want := []compareAlert{{"late", AlertRecordCompareLate}, {"told", AlertRecordCompareDiff}}
	if !slices.Equal(f.alerts, want) || w.untold != 2 || c.told != 1 {
		t.Fatalf("alerts = %+v, untold %d, told %d", f.alerts, w.untold, c.told)
	}
	// Of this span, not of the one before.
	c.told = maxAlerts
	w.alert("late again", AlertRecordCompareLate)
	if want = append(want, compareAlert{"late again", AlertRecordCompareLate}); !slices.Equal(f.alerts, want) {
		t.Fatalf("alerts = %+v", f.alerts)
	}
}

// An alert names at most 16 fields, and says how many more there are.
func TestCompareBoundsAnAlertsFields(t *testing.T) {
	f := onlySettle(t, loadFullRecordVectors(t)[0].Record, func(f *compareFixture, rec vectorRecord) {
		row := f.store.auths[rec.AuthorizationID]
		row.Payload.StringVal = edited(t, row.Payload.StringVal, func(p map[string]any) {
			i := 0
			for _, k := range slices.Sorted(maps.Keys(p)) {
				// The time is held to its column, before the rest.
				if k == "created_at" {
					continue
				}
				if i++; i <= 20 {
					p[k] = secret
				}
			}
			for i := range 80 {
				p[fmt.Sprintf("%s-%02d", secret, i)] = 1
			}
		})
		f.store.auths[rec.AuthorizationID] = row
	})
	if len(f.alerts) != 1 || !strings.HasSuffix(f.alerts[0].subject, ",+5") ||
		strings.Count(f.alerts[0].subject, "authorization.payload.") != 16 {
		t.Fatalf("alerts = %+v", f.alerts)
	}
	if strings.Count(f.lines[0], "authorization.payload.") != 21 ||
		!strings.Contains(f.lines[0], "authorization.payload.unlisted=1") || strings.Contains(fmt.Sprint(f.lines, f.alerts), secret) {
		t.Fatalf("lines = %q", f.lines)
	}
}

func TestCompareTimingAndLateAlert(t *testing.T) {
	f := newCompareFixture(compareNow)
	done := time.Date(2026, 10, 14, 12, 5, 0, 0, time.UTC)
	var ver int64
	seed := func(id string, began time.Time) {
		ver++
		seedSettle(t, f.store, id, settleRecord(id), ver, done, began)
	}
	for s := 1; s <= 100; s++ {
		seed(fmt.Sprintf("a-%03d", s), done.Add(-time.Duration(s)*time.Second))
	}
	seed("a-exact2m", done.Add(-2*time.Minute))
	seed("a-over2m", done.Add(-2*time.Minute-time.Microsecond))
	seed("a-zero", done)
	// Neither says how long it took: one states no time, one a time after.
	seed("a-unstated", time.Time{})
	seed("a-after", done.Add(time.Millisecond))

	f.comparer(t, "node-a", func(c *CompareConfig) { c.PageSize, c.BatchSize, c.Rate = 200, 200, 1000 }).round(context.Background())
	// 30 seconds exactly is not under 30: 71 of the hundred, and two more.
	f.want(t, counted{settles: 105, compared: 105, equal: 105, timed: 103, untimed: 2, over30s: 73, over2m: 1,
		p99: 120000, maxLag: 120001}.line(), compareAlert{"a-over2m lag_ms=120001", AlertRecordCompareLate})

	// A short record is timed as any is, and counted apart too: 30 seconds
	// exactly is late, and one that states no time is not timed.
	shorts := newCompareFixture(compareNow)
	for i, began := range []time.Time{done.Add(-time.Second), done.Add(-30*time.Second + time.Nanosecond), done.Add(-30 * time.Second),
		done.Add(-time.Minute), {}} {
		id := fmt.Sprintf("a-%d", i)
		seedSettle(t, shorts.store, id, settleRecord(id), int64(i), done, began)
		if i > 0 {
			shorts.store.won(id, shortRecord(id, "ws-1", 10), began)
		}
	}
	shorts.comparer(t, "node-a").round(context.Background())
	shorts.want(t, counted{settles: 5, compared: 1, equal: 1, short: 4, timed: 4, untimed: 1, over30s: 2, p99: 60000, maxLag: 60000,
		shortTimed: 3, shortLate: 2}.line())

	// A settle is timed whatever became of its record and its rows.
	late := onlySettle(t, settleRecord("a-gone"), func(f *compareFixture, _ vectorRecord) {
		clear(f.store.records)
		f.store.packs[0].Winners[0].Work = wonWork(nil, compareDone.Add(-3*time.Minute), "")
	})
	late.want(t, counted{settles: 1, recordMissing: 1, timed: 1, over30s: 1, over2m: 1, p99: 180000, maxLag: 180000}.line(),
		compareAlert{"lease-1 lag_ms=180000", AlertRecordCompareLate}, compareAlert{"lease-1 record_missing", AlertRecordCompareDiff})

	// A page is timed before the rest is read, so a batch that cannot be read
	// hides no late settle after it.
	failing := newCompareFixture(compareNow)
	for i, began := range []time.Time{compareBegan, compareBegan, compareDone.Add(-3 * time.Minute)} {
		id := fmt.Sprintf("a-%d", i)
		seedSettle(t, failing.store, id, settleRecord(id), int64(i), compareDone, began)
	}
	failing.store.recErr = errors.New("boom")
	failing.comparer(t, "node-a", func(c *CompareConfig) { c.BatchSize = 2 }).round(context.Background())
	if want := []compareAlert{{"a-2 lag_ms=180000", AlertRecordCompareLate}}; !slices.Equal(failing.alerts, want) {
		t.Fatalf("alerts = %+v, want %+v", failing.alerts, want)
	}

	// Nor does a page that fails hide one it gave first.
	broken := newCompareFixture(compareNow)
	for i, began := range []time.Time{compareDone.Add(-3 * time.Minute), compareDone.Add(-4 * time.Minute)} {
		id := fmt.Sprintf("a-%d", i)
		seedSettle(t, broken.store, id, settleRecord(id), int64(i), compareDone, began)
	}
	broken.store.packsErr, broken.store.packsBefore = errors.New("boom"), 1
	broken.comparer(t, "node-a").round(context.Background())
	if want := []compareAlert{{"a-0 lag_ms=180000", AlertRecordCompareLate}}; !slices.Equal(broken.alerts, want) {
		t.Fatalf("alerts = %+v, want %+v", broken.alerts, want)
	}

	// Boundaries finer than a millisecond, and the bucket past an hour.
	var h timingHist
	h.add(30*time.Second - time.Nanosecond)
	if h.over30s != 0 {
		t.Fatal("under 30 seconds counted as 30")
	}
	h.add(2*time.Minute + 500*time.Microsecond)
	// What is past a bound is not written as if it were on it.
	if h.over30s != 1 || h.over2m != 1 || h.maxMs() != 120001 || h.p99Ms() != 120001 {
		t.Fatalf("sub-ms hist = count:%d over30:%d over2m:%d p99:%d max:%d", h.count, h.over30s, h.over2m, h.p99Ms(), h.maxMs())
	}
	var big timingHist
	big.add(2 * time.Hour)
	if big.p99Ms() != 7200000 || big.maxMs() != 7200000 {
		t.Fatalf("big hist = p99:%d max:%d", big.p99Ms(), big.maxMs())
	}
}

func TestCompareWindowDelayPagesAndBatches(t *testing.T) {
	start := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	f := newCompareFixture(time.Date(2026, 10, 14, 12, 19, 59, 0, time.UTC))
	seed := func(id string, ver int64, done time.Time) {
		seedSettle(t, f.store, id, settleRecord(id), ver, done, done.Add(-time.Second))
	}
	seed("a-before", 1, start.Add(-time.Microsecond))
	seed("a-at-end", 2, start.Add(10*time.Minute))
	for p := range 5 {
		seed(fmt.Sprintf("a-%d", p), int64(10+p), start.Add(time.Duration(p)*time.Minute))
	}
	c := f.comparer(t, "node-a", func(cfg *CompareConfig) { cfg.PageSize, cfg.BatchSize, cfg.Rate = 2, 3, 100 })
	figures := func(start time.Time, n int) string {
		return counted{start: start, settles: n, compared: n, equal: n, timed: n, p99: 1000, maxLag: 1000}.line()
	}
	// A second before 12:20 the newest ready window is the one before noon.
	c.round(context.Background())
	f.want(t, figures(start.Add(-10*time.Minute), 1))
	// At 12:20 the next is read in three pages, its settles in two batches,
	// which a page's end does not cut short.
	f.lines, f.store.packCalls, f.store.readRecIDs = nil, 0, nil
	f.clock.advance(time.Second)
	c.round(context.Background())
	f.want(t, figures(start, 5))
	if f.store.packCalls != 3 {
		t.Errorf("packCalls = %d, want 3", f.store.packCalls)
	}
	if got := f.store.readRecIDs; len(got) != 2 || len(got[0]) != 3 || len(got[1]) != 2 {
		t.Errorf("batches = %v, want 3 and 2", got)
	}
	// The same clock has nothing more to read.
	c.round(context.Background())
	if f.store.packCalls != 3 {
		t.Errorf("a window was read again")
	}

	// Rows that each name two reservations are read in as many batches as it
	// takes.
	twofold := newCompareFixture(start.Add(20 * time.Minute))
	var alerts []compareAlert
	for p := range 3 {
		id := fmt.Sprintf("a-%d", p)
		seedSettle(t, twofold.store, id, settleRecord(id), int64(p), start, start.Add(-time.Second))
		row := twofold.store.auths[id]
		row.ReservationID = text("r-other-" + id)
		twofold.store.auths[id], twofold.store.res["r-other-"+id] = row, twofold.store.res["r-"+id]
		alerts = append(alerts, compareAlert{id + " diff=authorization.reservation_id", AlertRecordCompareDiff})
	}
	twofold.comparer(t, "node-a", func(cfg *CompareConfig) { cfg.BatchSize = 3 }).round(context.Background())
	twofold.want(t, counted{start: start, settles: 3, compared: 3, differing: 3, fields: "authorization.reservation_id=3",
		timed: 3, p99: 1000, maxLag: 1000}.line(), alerts...)
	if got := twofold.store.readResIDs; len(got) != 2 || len(got[0]) != 3 || len(got[1]) != 3 {
		t.Errorf("reservations read = %v, want two batches of 3", got)
	}

	// And so are the authorizations of records that each state two.
	doubtful := newCompareFixture(start.Add(20 * time.Minute))
	alerts = nil
	for p := range 3 {
		id := fmt.Sprintf("a-%d", p)
		seedSettle(t, doubtful.store, id, settleRecord(id), int64(p), start, start.Add(-time.Second))
		doubtful.store.won(id, edited(t, doubtful.store.body(id), func(r map[string]any) { r["authorization_id"] = "other-" + id }),
			start.Add(-time.Second))
		alerts = append(alerts, compareAlert{id + " diff=record.authorization_id", AlertRecordCompareDiff})
	}
	doubtful.comparer(t, "node-a", func(cfg *CompareConfig) { cfg.BatchSize = 3 }).round(context.Background())
	doubtful.want(t, counted{start: start, settles: 3, compared: 3, differing: 3, fields: "record.authorization_id=3",
		timed: 3, p99: 1000, maxLag: 1000}.line(), alerts...)
	if got := doubtful.store.readAuthIDs; len(got) != 2 || len(got[0]) != 3 || len(got[1]) != 3 {
		t.Errorf("authorizations read = %v, want two batches of 3", got)
	}

	// A page its bytes ended before its limit is not the window's last.
	heavy := newCompareFixture(start.Add(20 * time.Minute))
	for p := range 5 {
		done := start.Add(time.Duration(p) * time.Minute)
		seedSettle(t, heavy.store, fmt.Sprintf("a-%d", p), settleRecord(fmt.Sprintf("a-%d", p)), int64(p), done, done.Add(-time.Second))
	}
	heavy.store.pageHolds = 2
	heavy.comparer(t, "node-a").round(context.Background())
	heavy.want(t, figures(start, 5))
}

// tenSeconds is a comparer of ten-second windows read ten seconds late: noon's
// is due at 12:00:20 and has until 12:00:30.
func tenSeconds(changes func(*CompareConfig)) func(*CompareConfig) {
	return func(cfg *CompareConfig) {
		cfg.Window, cfg.Delay, cfg.Rate = 10*time.Second, 10*time.Second, 1000
		if changes != nil {
			changes(cfg)
		}
	}
}

func TestCompareKeepsToItsRateAndItsWindow(t *testing.T) {
	noon := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	due := noon.Add(20 * time.Second)
	t.Run("settles", func(t *testing.T) {
		// One a second, two at a time, after the page's own second: batches
		// at :21, :23, :25, :27 and :29, and the window's end stops the sixth.
		f := newCompareFixture(due)
		for i := range 12 {
			id := fmt.Sprintf("a-%02d", i)
			seedSettle(t, f.store, id, settleRecord(id), 1, noon.Add(2*time.Second), noon.Add(time.Second))
		}
		for _, p := range f.store.packs[1:] {
			f.store.packs[0].Winners = append(f.store.packs[0].Winners, p.Winners...)
		}
		f.store.packs = f.store.packs[:1]
		var at []time.Time
		f.store.onReadRecords = func(int, []string) { at = append(at, f.clock.now()) }
		c := f.comparer(t, "node-a", tenSeconds(func(cfg *CompareConfig) { cfg.BatchSize, cfg.Rate = 2, 1 }))
		c.round(context.Background())
		f.clock.advance(time.Second) // the next window is due
		c.round(context.Background())
		if len(f.lines) != 2 || !strings.Contains(f.lines[0], "window_start=2026-10-14T12:00:00Z ") ||
			!strings.Contains(f.lines[0], " settles=12 compared=10 equal=10 ") || !strings.HasSuffix(f.lines[0], " complete=false") ||
			!strings.Contains(f.lines[1], "window_start=2026-10-14T12:00:10Z ") || !strings.HasSuffix(f.lines[1], " complete=true") {
			t.Fatalf("lines = %q", f.lines)
		}
		for i, got := range at {
			if want := due.Add(time.Duration(1+2*i) * time.Second); !got.Equal(want) {
				t.Errorf("batch %d at %v, want %v", i, got, want)
			}
		}
		if len(at) != 5 {
			t.Errorf("%d batches, want 5", len(at))
		}
	})
	t.Run("packs_with_no_settle", func(t *testing.T) {
		f := newCompareFixture(due)
		for i := range 9 {
			f.store.packs = append(f.store.packs, store.DonePack{Ref: store.LeaseRef{Workspace: "ws-1", LeaseID: "l-1"},
				CommitVersion: int64(i), WorkDoneAt: noon, Winners: []store.Winner{{AuthorizationID: "rf", Kind: "refund"}}})
		}
		f.comparer(t, "node-a", tenSeconds(func(cfg *CompareConfig) { cfg.PageSize, cfg.Rate = 3, 2 })).round(context.Background())
		if want := []time.Duration{1500 * time.Millisecond, 1500 * time.Millisecond, 1500 * time.Millisecond}; !slices.Equal(f.sleeps, want) {
			t.Errorf("slept %v, want %v", f.sleeps, want)
		}
	})
	t.Run("from_one_window_to_the_next", func(t *testing.T) {
		f := newCompareFixture(due)
		f.comparer(t, "node-a", tenSeconds(func(cfg *CompareConfig) { cfg.Lookback, cfg.Rate = 20*time.Second, 2 })).round(context.Background())
		if want := []time.Duration{500 * time.Millisecond, 500 * time.Millisecond}; len(f.lines) != 3 || !slices.Equal(f.sleeps, want) {
			t.Errorf("slept %v over %d windows, want %v over 3", f.sleeps, len(f.lines), want)
		}
	})
	t.Run("no_read_begins_past_its_end", func(t *testing.T) {
		f := newCompareFixture(due)
		seedSettle(t, f.store, "a-1", settleRecord("a-1"), 1, noon, noon)
		// The records answer as the next window comes due.
		f.store.onReadRecords = func(int, []string) { f.clock.advance(10 * time.Second) }
		f.comparer(t, "node-a", tenSeconds(nil)).round(context.Background())
		if got := strings.Join(f.store.callOrder, ","); got != "packs,records,packs" {
			t.Errorf("calls = %s, want packs,records and the next window's packs", got)
		}
		if len(f.lines) != 2 || !strings.Contains(f.lines[0], " settles=1 compared=0 ") || !strings.HasSuffix(f.lines[0], " complete=false") ||
			!strings.HasSuffix(f.lines[1], " complete=true") || len(f.alerts) != 0 {
			t.Errorf("lines = %q, alerts = %+v", f.lines, f.alerts)
		}
	})
}

// limitedStore records how long each read of packs was given.
type limitedStore struct {
	*fakeCompareStore
	limits []time.Duration
}

func (s *limitedStore) DonePacks(ctx context.Context, start, end time.Time, after *store.DonePackCursor, limit int) ([]store.DonePack, bool, error) {
	at, ok := ctx.Deadline()
	if !ok {
		return nil, false, errors.New("a read with no deadline")
	}
	s.limits = append(s.limits, time.Until(at))
	return s.fakeCompareStore.DonePacks(ctx, start, end, after, limit)
}

// A read has its own limit, or what is left of its window, which is counted
// from the window's first try. A bubble's clock stands still over a read, so
// each is exactly what was given.
func TestCompareGivesAReadWhatIsLeftOfTheWindow(t *testing.T) {
	for _, tc := range []struct {
		name  string
		limit time.Duration
		fails int
		step  time.Duration
		want  []time.Duration
	}{
		{"its_own_limit", time.Minute, 0, 0, []time.Duration{time.Minute}},
		// Noon's window is read at 12:28, two minutes before it is past, and
		// has the ten minutes a window always has.
		{"the_windows", time.Hour, 0, 0, []time.Duration{10 * time.Minute}},
		{"the_windows_over_its_tries", time.Hour, 2, 4 * time.Minute,
			[]time.Duration{10 * time.Minute, 6 * time.Minute, 2 * time.Minute}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				f := newCompareFixture(time.Date(2026, 10, 14, 12, 28, 0, 0, time.UTC))
				s := &limitedStore{fakeCompareStore: f.store}
				c := f.comparer(t, "node-a", func(cfg *CompareConfig) { cfg.Store, cfg.Deadline = s, tc.limit })
				for i := range tc.fails + 1 {
					f.store.packsErr = nil
					if i < tc.fails {
						f.store.packsErr = errors.New("boom")
					}
					if i > 0 {
						f.clock.advance(tc.step)
					}
					c.round(context.Background())
				}
				if !slices.Equal(s.limits[:min(len(s.limits), len(tc.want))], tc.want) {
					t.Fatalf("reads given %v, want %v", s.limits, tc.want)
				}
			})
		})
	}
}

// With a lookback a window has until it would no longer be read at all, not
// only until the next is due: a burst that takes longer delays those after it
// and loses none.
func TestCompareFinishesALongWindowWithinItsLookback(t *testing.T) {
	noon := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	f := newCompareFixture(noon.Add(20 * time.Second))
	winners := []store.Winner{}
	for i := range 12 {
		id := fmt.Sprintf("a-%02d", i)
		seedSettle(t, f.store, id, settleRecord(id), 1, noon.Add(2*time.Second), noon.Add(time.Second))
		winners = append(winners, f.store.packs[i].Winners...)
	}
	f.store.packs = f.store.packs[:1]
	f.store.packs[0].Winners = winners
	c := f.comparer(t, "node-a", tenSeconds(func(cfg *CompareConfig) {
		cfg.BatchSize, cfg.Rate, cfg.Lookback = 2, 1, 20*time.Second
	}))
	c.round(context.Background())
	var got []string
	for _, line := range f.lines {
		fields := strings.Fields(line)
		got = append(got, strings.Join([]string{fields[3], fields[5], fields[6], fields[len(fields)-1]}, " "))
	}
	if want := []string{
		"window_start=2026-10-14T11:59:40Z settles=0 compared=0 complete=true",
		"window_start=2026-10-14T11:59:50Z settles=0 compared=0 complete=true",
		"window_start=2026-10-14T12:00:00Z settles=12 compared=12 complete=true",
		"window_start=2026-10-14T12:00:10Z settles=0 compared=0 complete=true",
	}; !slices.Equal(got, want) {
		t.Fatalf("read %q, want %q, by %v", got, want, f.clock.now())
	}
	if now := f.clock.now(); !now.After(noon.Add(30 * time.Second)) {
		t.Fatalf("the burst took until %v, which is before the next window was due", now)
	}
}

// A node whose view of the members is old may no longer have the key, so it
// reads nothing until it has seen them again.
func TestCompareGoesByNoOldViewOfTheMembers(t *testing.T) {
	f := newCompareFixture(compareNow)
	read := compareNow.Add(-maxCompareView - time.Nanosecond)
	f.members.read = func() time.Time { return read }
	c := f.comparer(t, "node-a")
	c.round(context.Background())
	if f.store.packCalls != 0 || len(f.lines) != 0 {
		t.Fatalf("an old view was gone by: %d reads, lines %q", f.store.packCalls, f.lines)
	}
	read = read.Add(time.Nanosecond)
	c.round(context.Background())
	f.want(t, counted{}.line())
}

// The key is asked after before each read and once the last has answered: a
// node that lost it, or no longer knows, reads no more and calls nothing whole.
func TestCompareStopsAtTheReadThatLosesTheKey(t *testing.T) {
	reads := []string{"packs", "records", "auths", "res", "gens"}
	for how, lose := range map[string]func(*compareFixture){
		"moved":       func(f *compareFixture) { f.members.serving([]string{"node-b"}) },
		"not_seen_to": func(f *compareFixture) { f.clock.advance(maxCompareView + time.Nanosecond) },
	} {
		for i, last := range reads {
			t.Run(how+"/"+last, func(t *testing.T) {
				f := newCompareFixture(compareNow)
				f.members.read = func() time.Time { return compareNow }
				seedSettle(t, f.store, "a-1", settleRecord("a-1"), 1, compareDone, compareBegan)
				f.store.onRead = func(read string) {
					if read == last {
						lose(f)
					}
				}
				f.comparer(t, "node-a").round(context.Background())
				want := one(counted{incomplete: true})
				if last == "gens" {
					want = one(counted{compared: 1, equal: 1, incomplete: true})
				}
				f.want(t, want)
				if !slices.Equal(f.store.callOrder, reads[:i+1]) {
					t.Errorf("read %q, want %q", f.store.callOrder, reads[:i+1])
				}
			})
		}
		t.Run(how+"/nothing_there", func(t *testing.T) {
			f := newCompareFixture(compareNow)
			f.members.read = func() time.Time { return compareNow }
			f.store.onRead = func(string) { lose(f) }
			f.comparer(t, "node-a").round(context.Background())
			f.want(t, counted{incomplete: true}.line())
		})
	}
}

// A read that fails as the key moves leaves nothing of the window: the key can be
// back by the next round, which begins again as one that takes it does.
func TestCompareForgetsAWindowThatFailsAsTheKeyMoves(t *testing.T) {
	f := newCompareFixture(compareNow)
	seedSettle(t, f.store, "a-1", settleRecord("a-1"), 1, compareDone, compareBegan)
	f.store.genErr = errors.New("the read fails")
	f.store.onRead = func(read string) {
		if read == "gens" {
			f.members.serving([]string{"node-b"})
		}
	}
	c := f.comparer(t, "node-a")
	c.round(context.Background())
	f.want(t, one(counted{incomplete: true}))
	if c.tries != 0 || !c.nextStart.IsZero() {
		t.Errorf("%d tries, next %v", c.tries, c.nextStart)
	}
}

// A window whose read fails is read again at the next check, three times in
// all, and then passed; one line says so each time. Nothing is compared, so
// nothing is told of a difference, in a batch that was not read whole. How long
// a settle's work took is known from its pack alone, and told each time that is
// read.
func TestCompareReadsAFailedWindowAgain(t *testing.T) {
	noon := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	start := func(f *compareFixture) []string {
		var got []string
		for _, line := range f.lines {
			if strings.HasPrefix(line, "fastpath record compare:") {
				got = append(got, strings.TrimPrefix(strings.Fields(line)[3], "window_start=")+" "+line[strings.LastIndex(line, " ")+1:])
			}
		}
		return got
	}
	for name, fail := range map[string]func(*fakeCompareStore, error){
		"packs":          func(s *fakeCompareStore, err error) { s.packsErr = err },
		"records":        func(s *fakeCompareStore, err error) { s.recErr = err },
		"authorizations": func(s *fakeCompareStore, err error) { s.authErr = err },
		"reservations":   func(s *fakeCompareStore, err error) { s.resErr = err },
		"generations":    func(s *fakeCompareStore, err error) { s.genErr = err },
	} {
		t.Run(name, func(t *testing.T) {
			f := newCompareFixture(noon.Add(20 * time.Minute))
			seedSettle(t, f.store, "a-1", settleRecord("a-1"), 1, noon, noon)
			c := f.comparer(t, "node-a")
			fail(f.store, errors.New("boom"))
			c.round(context.Background())
			if got := start(f); !slices.Equal(got, []string{"2026-10-14T12:00:00Z complete=false"}) || len(f.alerts) != 0 ||
				!strings.Contains(strings.Join(f.lines, "\n"), " compared=0 ") {
				t.Fatalf("after a failure: %q, alerts %+v", f.lines, f.alerts)
			}
			fail(f.store, nil)
			f.clock.advance(time.Minute)
			c.round(context.Background())
			if got := start(f); len(got) != 2 || got[1] != "2026-10-14T12:00:00Z complete=true" ||
				!strings.Contains(f.lines[len(f.lines)-1], " settles=1 compared=1 equal=1 ") {
				t.Fatalf("after it answered: %q", f.lines)
			}
			// The next window fails for good.
			fail(f.store, errors.New("boom"))
			seedSettle(t, f.store, "a-2", settleRecord("a-2"), 2, noon.Add(10*time.Minute), noon)
			f.lines = nil
			f.clock.advance(9 * time.Minute)
			for range 5 {
				c.round(context.Background())
				f.clock.advance(time.Minute)
			}
			if got, want := start(f), slices.Repeat([]string{"2026-10-14T12:10:00Z complete=false"}, 3); !slices.Equal(got, want) {
				t.Fatalf("a window that fails for good: %q, want %q", got, want)
			}
			late := slices.Repeat([]compareAlert{{"a-2 lag_ms=600000", AlertRecordCompareLate}}, 3)
			if name == "packs" {
				late = nil
			}
			if !slices.Equal(f.alerts, late) {
				t.Fatalf("told of a window that fails for good: %+v, want %+v", f.alerts, late)
			}
		})
	}
}

func TestCompareOwnershipHandoffAndLookback(t *testing.T) {
	f := newCompareFixture(time.Date(2026, 10, 14, 12, 25, 0, 0, time.UTC))
	f.members.serving([]string{"node-a", "node-b"})
	view, _ := f.members.View()
	owner, ok := view.Owner(CompareKey)
	if !ok {
		t.Fatal("no owner for CompareKey")
	}
	other := "node-b"
	if owner.Address == "node-b" {
		other = "node-a"
	}
	starts := func(from string, n int) []string {
		at, err := time.Parse("15:04", from)
		if err != nil {
			t.Fatal(err)
		}
		var want []string
		for i := range n {
			want = append(want, "window_start=2026-10-14T"+at.Add(time.Duration(i)*10*time.Minute).Format("15:04")+":00Z")
		}
		return want
	}
	read := func(c *Comparer, want []string) {
		t.Helper()
		f.lines = nil
		c.round(context.Background())
		var got []string
		for _, line := range f.lines {
			got = append(got, strings.Fields(line)[3])
		}
		if !slices.Equal(got, want) {
			t.Fatalf("read %q, want %q", got, want)
		}
	}
	// Under an hour is as many whole windows.
	back := func(cfg *CompareConfig) { cfg.Lookback = 35 * time.Minute }
	cOwner, cOther := f.comparer(t, owner.Address, back), f.comparer(t, other, back)
	read(cOther, nil)
	if f.store.packCalls != 0 {
		t.Fatalf("a node without the key read %d times", f.store.packCalls)
	}
	// One that takes the key reads what another may have left unread.
	read(cOwner, starts("11:30", 4))
	read(cOwner, nil)
	f.clock.advance(10 * time.Minute)
	read(cOwner, starts("12:10", 1))
	// After a stall of hours it goes back no further than that.
	f.clock.advance(3 * time.Hour)
	read(cOwner, starts("14:40", 4))

	// The key moves as a window's first page is read: it stops, and the node
	// that takes the key reads that window, and what came before it.
	f.clock.advance(10 * time.Minute)
	in := time.Date(2026, 10, 14, 15, 20, 0, 0, time.UTC)
	seedSettle(t, f.store, "a-1", settleRecord("a-1"), 1, in, in)
	seedSettle(t, f.store, "a-2", settleRecord("a-2"), 2, in.Add(time.Minute), in)
	f.store.onDonePacks = func(int) { f.members.serving([]string{other}) }
	cOwner.cfg.PageSize, cOwner.cfg.BatchSize = 1, 1
	read(cOwner, starts("15:20", 1))
	if !strings.HasSuffix(f.lines[0], " complete=false") || !strings.Contains(f.lines[0], " compared=0 ") {
		t.Fatalf("the key moved mid-window: %q", f.lines)
	}
	f.store.onDonePacks = nil
	read(cOwner, nil)
	if !cOwner.nextStart.IsZero() {
		t.Fatalf("a node without the key keeps its place, %v", cOwner.nextStart)
	}
	read(cOther, starts("14:50", 4))
	if last := f.lines[3]; !strings.Contains(last, " settles=2 compared=2 equal=2 ") || !strings.HasSuffix(last, " complete=true") {
		t.Fatalf("the window the key moved in: %q", last)
	}

	// So does a node that has the key back before its next round, after windows
	// that another can have begun.
	f.members.serving([]string{"node-a", "node-b"})
	read(cOwner, starts("14:50", 4))
	f.clock.advance(10 * time.Minute)
	f.store.onDonePacks = func(int) { f.members.serving([]string{other}) }
	read(cOwner, starts("15:30", 1))
	f.store.onDonePacks = nil
	f.members.serving([]string{"node-a", "node-b"})
	read(cOwner, starts("15:00", 4))

	// And one that loses it on the second try of a window.
	f.clock.advance(10 * time.Minute)
	f.store.packsErr = errors.New("unavailable")
	cOwner.round(context.Background())
	if cOwner.tries != 1 {
		t.Fatalf("%d tries of a window that cannot be read", cOwner.tries)
	}
	f.store.packsErr = nil
	f.store.onDonePacks = func(int) { f.members.serving([]string{other}) }
	read(cOwner, starts("15:40", 1))
	f.store.onDonePacks = nil
	f.members.serving([]string{"node-a", "node-b"})
	read(cOwner, starts("15:10", 4))
}

func TestCompareConfigValidation(t *testing.T) {
	base := func() CompareConfig {
		return CompareConfig{
			Store: newFakeCompareStore(), Members: &fakeMembers{}, Self: "n1", Open: openTest,
			Alert: func(string, string) {}, Window: time.Minute, Delay: time.Minute,
			Check: time.Second, Lookback: time.Hour, PageSize: 10, BatchSize: 10,
			Rate: 10, Deadline: time.Second,
		}
	}
	if _, err := NewComparer(base()); err != nil {
		t.Fatal(err)
	}
	for i, change := range []func(*CompareConfig){
		func(c *CompareConfig) { c.Store = nil },
		func(c *CompareConfig) { c.Members = nil },
		func(c *CompareConfig) { c.Self = "" },
		func(c *CompareConfig) { c.Open = nil },
		func(c *CompareConfig) { c.Alert = nil },
		func(c *CompareConfig) { c.Window = 0 },
		func(c *CompareConfig) { c.Delay = -time.Second },
		func(c *CompareConfig) { c.Check = 0 },
		func(c *CompareConfig) { c.Lookback = -time.Second },
		func(c *CompareConfig) { c.PageSize = 0 },
		func(c *CompareConfig) { c.BatchSize = 0 },
		func(c *CompareConfig) { c.BatchSize = store.MaxCompareBatch + 1 },
		func(c *CompareConfig) { c.Rate = 0 },
		func(c *CompareConfig) { c.Rate = maxCompareRate + 1 },
		func(c *CompareConfig) { c.Deadline = 0 },
	} {
		cfg := base()
		change(&cfg)
		if _, err := NewComparer(cfg); err == nil {
			t.Errorf("case %d: expected error", i)
		}
	}
}

// pythonRows is how Python writes one golden record's rows: the statements that
// its authorize and then its settle hand Spanner, as
// scripts/fastpath/leased_row_vectors.py takes them from the store itself.
type pythonRows struct {
	Name      string            `json:"name"`
	Authorize []pythonStatement `json:"authorize"`
	Settle    []pythonStatement `json:"settle"`
	Rest      []pythonStatement `json:"rest"`
}

type pythonStatement struct {
	SQL    string `json:"sql"`
	Params map[string]struct {
		Type  string `json:"type"`
		Value any    `json:"value"`
	} `json:"params"`
}

func loadPythonRows(t *testing.T) map[string]pythonRows {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("..", "..", "testdata", "leased_rows_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	var all []pythonRows
	if err := dec.Decode(&all); err != nil {
		t.Fatal(err)
	}
	out := make(map[string]pythonRows, len(all))
	for _, rows := range all {
		out[rows.Name] = rows
	}
	if len(out) != 26 {
		t.Fatalf("loaded the rows of %d cases, want 26", len(out))
	}
	return out
}

// statement is Python's, with the lease the case is settled by, in its column
// and in the envelope sealed for it.
func (p pythonStatement) statement(t *testing.T, sealed, lease string) spanner.Statement {
	t.Helper()
	of := strings.NewReplacer("ENVELOPE", sealed, "LEASE-ID", lease)
	params := make(map[string]any, len(p.Params))
	for name, param := range p.Params {
		switch param.Type {
		case "STRING":
			v := spanner.NullString{}
			if param.Value != nil {
				v = text(of.Replace(param.Value.(string)))
			}
			params[name] = v
		case "INT64":
			v := spanner.NullInt64{}
			if param.Value != nil {
				n, err := param.Value.(json.Number).Int64()
				if err != nil {
					t.Fatal(err)
				}
				v = spanner.NullInt64{Int64: n, Valid: true}
			}
			params[name] = v
		case "TIMESTAMP":
			v := spanner.NullTime{}
			if param.Value != nil {
				at, err := time.Parse(time.RFC3339Nano, param.Value.(string))
				if err != nil {
					t.Fatal(err)
				}
				v = spanner.NullTime{Time: at, Valid: true}
			}
			params[name] = v
		default:
			t.Fatalf("parameter %s has the type %s", name, param.Type)
		}
	}
	return spanner.Statement{SQL: p.SQL, Params: params}
}

// vectorDB is a database of its own with the golden settles admitted by
// Python's own statements under one lease, whose pack says each has won.
type vectorDB struct {
	s       *store.Store
	db      *spanner.Client
	ref     store.LeaseRef
	winners []store.Winner
	// bodies are the winners' full records, and settle what Python commits for
	// each with them, both in the winners' order.
	bodies [][]byte
	settle [][]spanner.Statement
}

// vectorDone is when the pack's work is done, where a test says so.
var vectorDone = time.Date(2026, 10, 14, 12, 2, 0, 0, time.UTC)

// newVectorDB has the vectors' rows as Python admits them, each marked in its
// payload and its record if mark says so of its place among the winners.
func newVectorDB(t *testing.T, mark func(i int) bool) *vectorDB {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("cmpe2e")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(db.Close)
	s, err := store.New(db, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
		RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	lease := store.NewLeaseID()
	v := &vectorDB{s: s, db: db, ref: store.LeaseRef{Workspace: "ws-vec-1", LeaseID: lease}}
	python := loadPythonRows(t)
	var admit []spanner.Statement
	written := map[string]vectorCase{}
	for i, vc := range loadFullRecordVectors(t) {
		if vc.Name == ownKeyVector {
			continue
		}
		rec := parseVector(t, vc.Record)
		rows := python[vc.Name]
		// A wire and the drain of its intent settle one authorization, with
		// one record and the same statements.
		if before, has := written[rec.AuthorizationID]; has {
			was := python[before.Name]
			if before.Record != vc.Record || len(rows.Authorize) == 0 || len(rows.Settle) == 0 || !reflect.DeepEqual(rows.Authorize, was.Authorize) ||
				!reflect.DeepEqual(rows.Settle, was.Settle) {
				t.Fatalf("%s has another record or other statements than %s", vc.Name, before.Name)
			}
			continue
		}
		written[rec.AuthorizationID] = vc
		leaseAuth, err := store.NewAuthorizationID(lease)
		if err != nil {
			t.Fatal(err)
		}
		sealed := sealFor(leaseAuth, v.ref) + "|" + rec.admission()
		markedToo := func(text string) string { return text }
		if mark(len(v.winners)) {
			markedToo = marked
		}
		body := []byte(markedToo(strings.ReplaceAll(vc.Record, "ENVELOPE", sealed)))
		v.bodies = append(v.bodies, body)
		v.winners = append(v.winners, store.Winner{
			AuthorizationID: leaseAuth, Kind: "settle", Charge: rec.Charge,
			RecordID: fmt.Sprintf("o%d", i+1), Work: wonWork(body, vectorDone.Add(-5*time.Second), vc.Origin),
		})
		for _, stmt := range rows.Authorize {
			of := stmt.statement(t, sealed, lease)
			if payload, has := of.Params["payload"].(spanner.NullString); has {
				of.Params["payload"] = text(markedToo(payload.StringVal))
			}
			admit = append(admit, of)
		}
		var settle []spanner.Statement
		for _, stmt := range rows.Settle {
			settle = append(settle, stmt.statement(t, sealed, lease))
		}
		v.settle = append(v.settle, settle)
	}
	packBody, err := json.Marshal(struct {
		V       int            `json:"v"`
		Winners []store.Winner `json:"winners"`
	}{1, v.winners})
	if err != nil {
		t.Fatal(err)
	}
	v.apply(t, spanner.InsertMap("tr_lease", map[string]any{
		"workspace_id": v.ref.Workspace, "lease_id": lease, "region": "us-central1", "workspace_shard": int64(0),
		"owner_node": "node-a", "owner_epoch": int64(1), "state": "open", "granted": int64(10000),
		"allocation": int64(10000), "expiry": vectorDone.Add(time.Hour), "key_status_version": int64(0),
	}), spanner.InsertMap("tr_lease_winners", map[string]any{"workspace_id": v.ref.Workspace, "lease_id": lease,
		"commit_version": int64(1), "pack": packBody, "winner_count": int64(len(v.winners))}))
	v.run(t, admit)
	return v
}

func (v *vectorDB) apply(t *testing.T, mutations ...*spanner.Mutation) {
	t.Helper()
	if _, err := v.db.Apply(context.Background(), mutations); err != nil {
		t.Fatal(err)
	}
}

// run runs statements in one transaction, each of which writes one row.
func (v *vectorDB) run(t *testing.T, statements []spanner.Statement) {
	t.Helper()
	if _, err := v.db.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		counts, err := txn.BatchUpdate(ctx, statements)
		if err != nil {
			return err
		}
		for i, n := range counts {
			if n != 1 {
				return fmt.Errorf("%d rows written by %s", n, statements[i].SQL)
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

// compare has the pack's work done at vectorDone, runs the comparer over it,
// and returns its lines and alerts.
func (v *vectorDB) compare(t *testing.T) (lines []string, alerts []compareAlert) {
	t.Helper()
	v.apply(t, spanner.UpdateMap("tr_lease_winners", map[string]any{"workspace_id": v.ref.Workspace, "lease_id": v.ref.LeaseID,
		"commit_version": int64(1), "work_done_at": vectorDone}))
	clock := &fakeClock{t: time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)}
	members := &fakeMembers{read: clock.now}
	members.serving([]string{"node-a"})
	c, err := NewComparer(CompareConfig{
		Store: v.s, Members: members, Self: "node-a", Open: openTest,
		Window: 10 * time.Minute, Delay: 10 * time.Minute, Check: time.Minute,
		Lookback: 0, PageSize: 2, BatchSize: 5, Rate: 1000, Deadline: time.Minute,
		Clock: clock.now,
		since: func(read time.Time) time.Duration { return clock.now().Sub(read) },
		Alert: func(subject, what string) { alerts = append(alerts, compareAlert{subject, what}) },
		sleep: func(ctx context.Context, d time.Duration) error { clock.advance(d); return ctx.Err() },
		logf:  func(format string, args ...any) { lines = append(lines, fmt.Sprintf(format, args...)) },
	})
	if err != nil {
		t.Fatal(err)
	}
	c.round(context.Background())
	return lines, alerts
}

// vectorsAlike is the comparer's line for the golden settles written as Python
// writes them: three have no elapsed time, and the others differ in the
// generation's time alone, for the named reason.
func vectorsAlike() string {
	return counted{settles: 21, compared: 21, equal: 3, harmless: 18, timed: 21, p99: 5000, maxLag: 5000}.line()
}

// Python's own statements write the rows here, so a rule of the comparer's
// that Python does not keep shows as a difference.
func TestCompareFindsPythonsOwnRowsEqualOnEmulator(t *testing.T) {
	v := newVectorDB(t, func(int) bool { return false })
	var records []store.LeaseRecord
	for i, w := range v.winners {
		digest := sha256.Sum256(v.bodies[i])
		records = append(records, store.LeaseRecord{AuthorizationID: w.AuthorizationID, Kind: "generation", Ref: v.ref, Outcome: "settled",
			Cost: spanner.NullInt64{Int64: w.Charge, Valid: true}, WinnerDigest: digest[:], BootBinding: bootOf(v.bodies[i]), Body: v.bodies[i]})
	}
	if err := v.s.WriteRecords(context.Background(), records); err != nil {
		t.Fatal(err)
	}
	v.run(t, slices.Concat(v.settle...))
	if lines, alerts := v.compare(t); len(lines) != 1 || lines[0] != vectorsAlike() || len(alerts) != 0 {
		t.Fatalf("lines=%q alerts=%+v\nwant=%q", lines, alerts, vectorsAlike())
	}
}
