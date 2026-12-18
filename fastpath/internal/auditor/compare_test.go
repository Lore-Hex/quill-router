package auditor

import (
	"bytes"
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

type compareAlert struct {
	subject string
	what    string
}

type fakeCompareStore struct {
	mu      sync.Mutex
	packs   []store.DonePack
	records map[string][]byte
	auths   map[string]store.CompareAuthRow
	res     map[string]store.CompareReservationRow
	gens    map[string]store.CompareGenerationRow

	packsErr error
	recErr   error
	authErr  error
	resErr   error
	genErr   error

	onDonePacks   func(call int)
	onReadRecords func(call int, ids []string)
	packCalls     int
	recCalls      int
	callOrder     []string
	readRecIDs    [][]string
	readAuthIDs   [][]string
	readResIDs    [][]string
	readGenIDs    [][]string
}

func newFakeCompareStore() *fakeCompareStore {
	return &fakeCompareStore{
		records: map[string][]byte{},
		auths:   map[string]store.CompareAuthRow{},
		res:     map[string]store.CompareReservationRow{},
		gens:    map[string]store.CompareGenerationRow{},
	}
}

func (s *fakeCompareStore) DonePacks(_ context.Context, start, end time.Time, after *store.DonePackCursor, limit int) ([]store.DonePack, error) {
	s.mu.Lock()
	s.packCalls++
	call := s.packCalls
	s.callOrder = append(s.callOrder, "packs")
	hook := s.onDonePacks
	err := s.packsErr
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
	if err != nil {
		return nil, err
	}
	slices.SortFunc(matching, func(a, b store.DonePack) int {
		return cmp.Or(
			a.WorkDoneAt.UTC().Compare(b.WorkDoneAt.UTC()),
			strings.Compare(a.Ref.Workspace, b.Ref.Workspace),
			strings.Compare(a.Ref.LeaseID, b.Ref.LeaseID),
			cmp.Compare(a.CommitVersion, b.CommitVersion),
		)
	})
	if len(matching) > limit {
		matching = matching[:limit]
	}
	return matching, nil
}

func (s *fakeCompareStore) ReadLeaseRecords(_ context.Context, authIDs []string) (map[string][]byte, error) {
	s.mu.Lock()
	s.recCalls++
	call := s.recCalls
	s.callOrder = append(s.callOrder, "records")
	s.readRecIDs = append(s.readRecIDs, slices.Clone(authIDs))
	hook := s.onReadRecords
	err := s.recErr
	out := map[string][]byte{}
	for _, id := range authIDs {
		if b, ok := s.records[id]; ok {
			out[id] = slices.Clone(b)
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
	sleeps  []time.Duration
}

func newCompareFixture(now time.Time) *compareFixture {
	f := &compareFixture{
		clock:   &fakeClock{t: now},
		store:   newFakeCompareStore(),
		members: &fakeMembers{},
	}
	f.members.serving([]string{"node-a"})
	return f
}

func (f *compareFixture) comparer(t *testing.T, self string, changes ...func(*CompareConfig)) *Comparer {
	t.Helper()
	cfg := CompareConfig{
		Store:     f.store,
		Members:   f.members,
		Self:      self,
		Window:    10 * time.Minute,
		Delay:     10 * time.Minute,
		Check:     time.Minute,
		Lookback:  time.Hour,
		PageSize:  100,
		BatchSize: 100,
		Rate:      200,
		Deadline:  time.Minute,
		Clock:     f.clock.now,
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
			f.lines = append(f.lines, fmt.Sprintf(format, args...))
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
	if len(out) != 13 {
		t.Fatalf("loaded %d full record vectors, want 13", len(out))
	}
	return out
}

func parseVector(t *testing.T, raw string) fullRecordV1 {
	t.Helper()
	var rec fullRecordV1
	if err := json.Unmarshal([]byte(raw), &rec); err != nil {
		t.Fatal(err)
	}
	return rec
}

func toNullString(p *string) spanner.NullString {
	if p == nil {
		return spanner.NullString{}
	}
	return spanner.NullString{StringVal: *p, Valid: true}
}

func toNullInt64(p *int64) spanner.NullInt64 {
	if p == nil {
		return spanner.NullInt64{}
	}
	return spanner.NullInt64{Int64: *p, Valid: true}
}

func seedMatchingVector(t *testing.T, s *fakeCompareStore, leaseAuth, raw string, ver int64, doneAt, termAt time.Time) fullRecordV1 {
	t.Helper()
	rec := parseVector(t, raw)
	s.packs = append(s.packs, store.DonePack{
		Ref:           store.LeaseRef{Workspace: "ws-1", LeaseID: "l-1"},
		CommitVersion: ver,
		WorkDoneAt:    doneAt,
		Winners:       []store.Winner{{AuthorizationID: leaseAuth, Kind: "settle", Charge: *rec.Charge, RecordID: "o1"}},
	})
	s.records[leaseAuth] = []byte(raw)
	s.auths[rec.AuthorizationID] = store.CompareAuthRow{
		AuthorizationID:           rec.Authorization.AuthorizationID,
		Settled:                   true,
		FinalizationOutcome:       toNullString(rec.Authorization.FinalizationOutcome),
		FinalizedCostMicrodollars: toNullInt64(rec.Authorization.FinalizedCostMicrodollars),
		GatewayRequestID:          toNullString(rec.Authorization.GatewayRequestID),
		TerminalAt:                spanner.NullTime{Time: termAt, Valid: true},
		Payload:                   toNullString(rec.Authorization.Payload),
	}
	if rec.ReservationID != nil && *rec.ReservationID != "" {
		s.res[*rec.ReservationID] = store.CompareReservationRow{
			ReservationID:    *rec.ReservationID,
			Settled:          true,
			ActualMicro:      spanner.NullInt64{Int64: 0, Valid: true},
			SettledUsageType: toNullString(rec.UsageType),
		}
	}
	if rec.Generation != nil {
		created, err := time.Parse(time.RFC3339Nano, *rec.Generation.CreatedAt)
		if err != nil {
			t.Fatal(err)
		}
		s.gens[rec.Generation.GenerationID] = store.CompareGenerationRow{
			GenerationID: rec.Generation.GenerationID,
			WorkspaceID:  *rec.Generation.WorkspaceID,
			KeyHash:      *rec.Generation.KeyHash,
			CreatedAt:    created,
			Payload:      *rec.Generation.Payload,
		}
	}
	return rec
}

func mutateJSONField(t *testing.T, raw, key string, value any) string {
	t.Helper()
	obj, ok := decodeJSONObject(raw)
	if !ok {
		t.Fatalf("invalid json object: %s", raw)
	}
	if value == deleteKeySentinel {
		delete(obj, key)
	} else {
		obj[key] = value
	}
	b, err := json.Marshal(obj)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

type sentinelType int

const deleteKeySentinel sentinelType = 1

func TestCompareFullRecordsV1AllCasesEqualAndSingleFieldDiffs(t *testing.T) {
	vectors := loadFullRecordVectors(t)
	doneAt := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
	termAt := time.Date(2026, 10, 14, 12, 0, 5, 0, time.UTC)
	now := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
	const wantEqualLine = "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z " +
		"settles=1 compared=1 equal=1 differing=0 diff_fields=none harmless=0 harmless_names=none " +
		"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=1 over_30s=0 over_2m=0 " +
		"p99_ms=5000 max_ms=5000 complete=true"

	byName := map[string]vectorCase{}
	for _, vc := range vectors {
		byName[vc.Name] = vc
		t.Run("equal/"+vc.Name, func(t *testing.T) {
			f := newCompareFixture(now)
			leaseAuth := "lease-auth-" + vc.Name
			rec := seedMatchingVector(t, f.store, leaseAuth, vc.Record, 1, doneAt, termAt)
			if rec.Generation != nil {
				if got := generationIDForAuthorization(rec.AuthorizationID); got != rec.Generation.GenerationID {
					t.Fatalf("generationIDForAuthorization(%q) = %q, want %q", rec.AuthorizationID, got, rec.Generation.GenerationID)
				}
			}
			f.comparer(t, "node-a").round(context.Background())
			if len(f.lines) != 1 || f.lines[0] != wantEqualLine {
				t.Fatalf("lines = %q, want [%q]", f.lines, wantEqualLine)
			}
			if len(f.alerts) != 0 {
				t.Fatalf("alerts = %+v, want none", f.alerts)
			}
		})
	}

	// Spanner PARSE_JSON emits raw UTF-8 rather than ASCII \u escapes, plus key
	// order and whitespace may differ.
	t.Run("unicode_and_whitespace_equal", func(t *testing.T) {
		vc := byName["non_ascii_header_and_tag"]
		f := newCompareFixture(now)
		rec := seedMatchingVector(t, f.store, "lease-uni", vc.Record, 1, doneAt, termAt)
		var obj map[string]any
		if err := json.Unmarshal([]byte(*rec.Authorization.Payload), &obj); err != nil {
			t.Fatal(err)
		}
		pretty, err := json.MarshalIndent(obj, "", "  ")
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(pretty), `\u00fc`) {
			t.Fatalf("expected raw UTF-8 in marshaled payload, got %s", pretty)
		}
		ar := f.store.auths[rec.AuthorizationID]
		ar.Payload = spanner.NullString{StringVal: string(pretty), Valid: true}
		f.store.auths[rec.AuthorizationID] = ar
		f.comparer(t, "node-a").round(context.Background())
		if len(f.lines) != 1 || f.lines[0] != wantEqualLine {
			t.Fatalf("lines = %q, want equal line", f.lines)
		}
	})

	// Numeric edge cases: 0 vs 0.0 equal; 2^53 vs 2^53+1 distinct; 0 vs "0" distinct.
	t.Run("json_number_semantics", func(t *testing.T) {
		if !jsonEqual(json.Number("0"), json.Number("0.0")) {
			t.Fatal("0 and 0.0 should compare equal")
		}
		if jsonEqual(json.Number("9007199254740992"), json.Number("9007199254740993")) {
			t.Fatal("2^53 and 2^53+1 must differ")
		}
		if jsonEqual(json.Number("0"), "0") {
			t.Fatal("0 and string \"0\" must differ")
		}
	})

	// Mutate every compared field one at a time on older_wire_basic.
	const secret = "SECRET-SENTINEL-VALUE-999"
	older := byName["older_wire_basic"]
	checkSingleDiff := func(t *testing.T, vc vectorCase, wantField string, mutate func(f *compareFixture, rec fullRecordV1)) {
		t.Helper()
		f := newCompareFixture(now)
		rec := seedMatchingVector(t, f.store, "lease-"+vc.Name, vc.Record, 1, doneAt, termAt)
		mutate(f, rec)
		f.comparer(t, "node-a").round(context.Background())
		wantLine := fmt.Sprintf(
			"fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z "+
				"settles=1 compared=1 equal=0 differing=1 diff_fields=%s=1 harmless=0 harmless_names=none "+
				"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=1 over_30s=0 over_2m=0 "+
				"p99_ms=5000 max_ms=5000 complete=true", wantField)
		if len(f.lines) != 1 || f.lines[0] != wantLine {
			t.Fatalf("field %s:\n got: %q\nwant: %q", wantField, f.lines, wantLine)
		}
		if strings.Contains(f.lines[0], secret) {
			t.Fatalf("summary line leaked field value: %s", f.lines[0])
		}
		if len(f.alerts) != 1 || f.alerts[0].what != AlertRecordCompareDiff {
			t.Fatalf("field %s: alerts = %+v, want 1 diff alert", wantField, f.alerts)
		}
		wantSubj := fmt.Sprintf("%s lease_auth=lease-%s diff=%s", rec.AuthorizationID, vc.Name, wantField)
		if f.alerts[0].subject != wantSubj {
			t.Fatalf("field %s: alert subject = %q, want %q", wantField, f.alerts[0].subject, wantSubj)
		}
		if strings.Contains(f.alerts[0].subject, secret) {
			t.Fatalf("alert subject leaked field value: %s", f.alerts[0].subject)
		}
	}

	colMutations := []struct {
		name  string
		field string
		vc    vectorCase
		fn    func(f *compareFixture, rec fullRecordV1)
	}{
		{"auth_outcome", "authorization.finalization_outcome", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.FinalizationOutcome = spanner.NullString{StringVal: secret, Valid: true}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"auth_outcome_null", "authorization.finalization_outcome", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.FinalizationOutcome = spanner.NullString{}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"auth_cost", "authorization.finalized_cost_microdollars", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.FinalizedCostMicrodollars = spanner.NullInt64{Int64: 999, Valid: true}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"auth_cost_null", "authorization.finalized_cost_microdollars", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.FinalizedCostMicrodollars = spanner.NullInt64{}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"auth_gwrid", "authorization.gateway_request_id", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.GatewayRequestID = spanner.NullString{StringVal: secret, Valid: true}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"auth_gwrid_null", "authorization.gateway_request_id", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.GatewayRequestID = spanner.NullString{}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"auth_gwrid_empty_vs_null", "authorization.gateway_request_id", byName["sync_wire"], func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.GatewayRequestID = spanner.NullString{StringVal: "", Valid: true}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"auth_payload_null", "authorization.payload", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.Payload = spanner.NullString{}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"auth_payload_bad_json", "authorization.payload", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.Payload = spanner.NullString{StringVal: "{broken", Valid: true}
			f.store.auths[rec.AuthorizationID] = r
		}},
		{"res_actual_micro", "reservation.actual_micro", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.res[*rec.ReservationID]
			r.ActualMicro = spanner.NullInt64{Int64: *rec.Charge, Valid: true}
			f.store.res[*rec.ReservationID] = r
		}},
		{"res_actual_micro_null", "reservation.actual_micro", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.res[*rec.ReservationID]
			r.ActualMicro = spanner.NullInt64{}
			f.store.res[*rec.ReservationID] = r
		}},
		{"res_usage_type", "reservation.settled_usage_type", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.res[*rec.ReservationID]
			r.SettledUsageType = spanner.NullString{StringVal: "BYOK", Valid: true}
			f.store.res[*rec.ReservationID] = r
		}},
		{"gen_id", "generation.generation_id", older, func(f *compareFixture, rec fullRecordV1) {
			g := f.store.gens[rec.Generation.GenerationID]
			g.GenerationID = "gen-wrong"
			f.store.gens[rec.Generation.GenerationID] = g
		}},
		{"gen_workspace_id", "generation.workspace_id", older, func(f *compareFixture, rec fullRecordV1) {
			g := f.store.gens[rec.Generation.GenerationID]
			g.WorkspaceID = secret
			f.store.gens[rec.Generation.GenerationID] = g
		}},
		{"gen_key_hash", "generation.key_hash", older, func(f *compareFixture, rec fullRecordV1) {
			g := f.store.gens[rec.Generation.GenerationID]
			g.KeyHash = secret
			f.store.gens[rec.Generation.GenerationID] = g
		}},
		// Changing only the column (leaving payload.created_at matching) must NOT be hidden as harmless.
		{"gen_created_at_col_only", "generation.created_at", older, func(f *compareFixture, rec fullRecordV1) {
			g := f.store.gens[rec.Generation.GenerationID]
			g.CreatedAt = time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
			f.store.gens[rec.Generation.GenerationID] = g
		}},
		{"gen_payload_bad_json", "generation.payload", older, func(f *compareFixture, rec fullRecordV1) {
			g := f.store.gens[rec.Generation.GenerationID]
			g.Payload = "not-json"
			f.store.gens[rec.Generation.GenerationID] = g
		}},
		{"auth_payload_extra_null", "authorization.payload.not_in_the_record", older, func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.Payload.StringVal = mutateJSONField(t, r.Payload.StringVal, "not_in_the_record", nil)
			f.store.auths[rec.AuthorizationID] = r
		}},
	}
	for _, m := range colMutations {
		t.Run("diff/"+m.name, func(t *testing.T) {
			checkSingleDiff(t, m.vc, m.field, m.fn)
		})
	}

	// Mutate every top-level key of authorization.payload and generation.payload one at a time.
	olderRec := parseVector(t, older.Record)
	apObj, _ := decodeJSONObject(*olderRec.Authorization.Payload)
	for k := range apObj {
		t.Run("diff/auth_payload/"+k, func(t *testing.T) {
			checkSingleDiff(t, older, "authorization.payload."+k, func(f *compareFixture, rec fullRecordV1) {
				r := f.store.auths[rec.AuthorizationID]
				r.Payload.StringVal = mutateJSONField(t, r.Payload.StringVal, k, secret)
				f.store.auths[rec.AuthorizationID] = r
			})
		})
	}
	gpObj, _ := decodeJSONObject(*olderRec.Generation.Payload)
	for k := range gpObj {
		t.Run("diff/gen_payload/"+k, func(t *testing.T) {
			checkSingleDiff(t, older, "generation.payload."+k, func(f *compareFixture, rec fullRecordV1) {
				g := f.store.gens[rec.Generation.GenerationID]
				g.Payload = mutateJSONField(t, g.Payload, k, secret)
				f.store.gens[rec.Generation.GenerationID] = g
			})
		})
	}

	// Deleting a key from authorization.payload reports that key.
	t.Run("diff/auth_payload_missing_key", func(t *testing.T) {
		checkSingleDiff(t, older, "authorization.payload.app_id", func(f *compareFixture, rec fullRecordV1) {
			r := f.store.auths[rec.AuthorizationID]
			r.Payload.StringVal = mutateJSONField(t, r.Payload.StringVal, "app_id", deleteKeySentinel)
			f.store.auths[rec.AuthorizationID] = r
		})
	})

	// Null generation in record: absent row is equal; unexpected row at deterministic id is differing.
	nullGenRec := `{"v":1,"boot":"","kind":"settle","authorization_id":"gwa-null-gen","workspace_id":"ws-1",` +
		`"key_hash":"k-1","reservation_id":null,"charge":0,"estimate":0,"usage_type":"Credits",` +
		`"finished_at":"2026-10-14T12:00:00Z","authorization":{"authorization_id":"gwa-null-gen",` +
		`"payload":"{\"id\":\"gwa-null-gen\",\"settled\":true}","finalization_outcome":"settled",` +
		`"finalized_cost_microdollars":0,"gateway_request_id":null},"generation":null}`
	t.Run("null_generation_absent_equal", func(t *testing.T) {
		f := newCompareFixture(now)
		seedMatchingVector(t, f.store, "gwa-null-gen", nullGenRec, 1, doneAt, termAt)
		f.comparer(t, "node-a").round(context.Background())
		if len(f.lines) != 1 || f.lines[0] != wantEqualLine || len(f.alerts) != 0 {
			t.Fatalf("lines=%q alerts=%+v", f.lines, f.alerts)
		}
	})
	t.Run("null_generation_unexpected_row", func(t *testing.T) {
		f := newCompareFixture(now)
		seedMatchingVector(t, f.store, "gwa-null-gen", nullGenRec, 1, doneAt, termAt)
		gid := generationIDForAuthorization("gwa-null-gen")
		f.store.gens[gid] = store.CompareGenerationRow{
			GenerationID: gid, WorkspaceID: "ws-1", KeyHash: "k-1", CreatedAt: termAt, Payload: `{}`,
		}
		f.comparer(t, "node-a").round(context.Background())
		wantLine := "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z " +
			"settles=1 compared=1 equal=0 differing=1 diff_fields=generation=1 harmless=0 harmless_names=none " +
			"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=1 over_30s=0 over_2m=0 " +
			"p99_ms=5000 max_ms=5000 complete=true"
		if len(f.lines) != 1 || f.lines[0] != wantLine {
			t.Fatalf("lines=%q, want %q", f.lines, wantLine)
		}
		if len(f.alerts) != 1 || f.alerts[0] != (compareAlert{subject: "gwa-null-gen diff=generation", what: AlertRecordCompareDiff}) {
			t.Fatalf("alerts=%+v", f.alerts)
		}
	})
}

// The books' charge is a third side: the record and the row agreeing on another
// is still a difference.
func TestCompareHoldsTheChargeToTheLeasesBooks(t *testing.T) {
	doneAt := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
	termAt := time.Date(2026, 10, 14, 12, 0, 5, 0, time.UTC)
	now := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
	older := loadFullRecordVectors(t)[0]
	for _, tc := range []struct {
		name   string
		change func(f *compareFixture, rec fullRecordV1)
		want   string
	}{
		{"books_have_another_charge", func(f *compareFixture, _ fullRecordV1) {
			f.store.packs[0].Winners[0].Charge = 201
		}, "gwa-vec-older lease_auth=lease-1 diff=record.charge,authorization.finalized_cost_microdollars"},
		{"record_alone_has_another_charge", func(f *compareFixture, _ fullRecordV1) {
			f.store.records["lease-1"] = []byte(mutateJSONField(t, older.Record, "charge", json.Number("201")))
		}, "gwa-vec-older lease_auth=lease-1 diff=record.charge"},
		{"record_has_no_charge", func(f *compareFixture, _ fullRecordV1) {
			f.store.records["lease-1"] = []byte(mutateJSONField(t, older.Record, "charge", deleteKeySentinel))
		}, "gwa-vec-older lease_auth=lease-1 diff=record.charge"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newCompareFixture(now)
			rec := seedMatchingVector(t, f.store, "lease-1", older.Record, 1, doneAt, termAt)
			tc.change(f, rec)
			f.comparer(t, "node-a").round(context.Background())
			if want := []compareAlert{{tc.want, AlertRecordCompareDiff}}; !slices.Equal(f.alerts, want) {
				t.Fatalf("alerts = %+v, want %+v", f.alerts, want)
			}
			if len(f.lines) != 1 || !strings.Contains(f.lines[0], " equal=0 differing=1 ") {
				t.Fatalf("lines = %q", f.lines)
			}
		})
	}
}

// Python's settled UPDATE copies the row's live heartbeat columns into its
// payload, which no record carries: each is passed over in the row, and is a
// difference in a record.
func TestComparePassesOverTheRowsHeartbeats(t *testing.T) {
	doneAt := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
	termAt := time.Date(2026, 10, 14, 12, 0, 5, 0, time.UTC)
	now := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
	older := loadFullRecordVectors(t)[0]
	for _, field := range []string{
		"heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at", "selected_endpoint_id", "delivered_usage",
	} {
		t.Run(field, func(t *testing.T) {
			f := newCompareFixture(now)
			rec := seedMatchingVector(t, f.store, "lease-1", older.Record, 1, doneAt, termAt)
			r := f.store.auths[rec.AuthorizationID]
			r.Payload.StringVal = mutateJSONField(t, r.Payload.StringVal, field, "live")
			f.store.auths[rec.AuthorizationID] = r
			f.comparer(t, "node-a").round(context.Background())
			if len(f.alerts) != 0 || len(f.lines) != 1 || !strings.Contains(f.lines[0], " equal=1 differing=0 ") {
				t.Fatalf("in the row alone: lines = %q, alerts = %+v", f.lines, f.alerts)
			}

			f = newCompareFixture(now)
			rec = seedMatchingVector(t, f.store, "lease-1", older.Record, 1, doneAt, termAt)
			auth := *rec.Authorization.Payload
			var raw map[string]any
			if err := json.Unmarshal([]byte(older.Record), &raw); err != nil {
				t.Fatal(err)
			}
			raw["authorization"].(map[string]any)["payload"] = mutateJSONField(t, auth, field, "live")
			body, err := json.Marshal(raw)
			if err != nil {
				t.Fatal(err)
			}
			f.store.records["lease-1"] = body
			f.comparer(t, "node-a").round(context.Background())
			want := []compareAlert{{"gwa-vec-older lease_auth=lease-1 diff=authorization.payload." + field, AlertRecordCompareDiff}}
			if !slices.Equal(f.alerts, want) {
				t.Fatalf("in the record: alerts = %+v, want %+v", f.alerts, want)
			}
		})
	}
}

// The generation's time is excused only when the row has exactly its
// authorization's and the record exactly its own finish.
func TestCompareReportsAGenerationTimeItCannotExplain(t *testing.T) {
	doneAt := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
	termAt := time.Date(2026, 10, 14, 12, 0, 5, 0, time.UTC)
	now := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
	older := loadFullRecordVectors(t)[0]
	const both = "generation.created_at,generation.payload.created_at"
	for _, tc := range []struct {
		name   string
		column time.Time
		inBody string
		record func(raw map[string]any)
		want   string
	}{
		{name: "another_time_in_both", column: time.Date(2026, 10, 14, 12, 0, 7, 0, time.UTC),
			inBody: "2026-10-14T12:00:07Z", want: both},
		{name: "another_time_in_the_column", column: time.Date(2026, 10, 14, 12, 0, 7, 0, time.UTC),
			inBody: "2026-10-14T12:00:00Z", want: both},
		{name: "another_time_in_the_payload", column: time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC),
			inBody: "2026-10-14T12:00:07Z", want: both},
		{name: "the_record_is_not_at_its_own_finish", column: time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC),
			inBody: "2026-10-14T12:00:00Z", want: both,
			record: func(raw map[string]any) { raw["finished_at"] = "2026-10-14T12:00:09Z" }},
		{name: "the_records_column_has_another_time", column: time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC),
			inBody: "2026-10-14T12:00:00Z", want: both,
			record: func(raw map[string]any) {
				raw["generation"].(map[string]any)["created_at"] = "2026-10-14T12:00:09Z"
			}},
		{name: "the_records_payload_has_another_time", column: time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC),
			inBody: "2026-10-14T12:00:00Z", want: both,
			record: func(raw map[string]any) {
				gen := raw["generation"].(map[string]any)
				gen["payload"] = strings.Replace(gen["payload"].(string),
					"2026-10-14T12:00:01.500000Z", "2026-10-14T12:00:09Z", 1)
			}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newCompareFixture(now)
			rec := seedMatchingVector(t, f.store, "lease-1", older.Record, 1, doneAt, termAt)
			g := f.store.gens[rec.Generation.GenerationID]
			g.CreatedAt = tc.column
			g.Payload = mutateJSONField(t, g.Payload, "created_at", tc.inBody)
			f.store.gens[rec.Generation.GenerationID] = g
			if tc.record != nil {
				var raw map[string]any
				if err := json.Unmarshal([]byte(older.Record), &raw); err != nil {
					t.Fatal(err)
				}
				tc.record(raw)
				body, err := json.Marshal(raw)
				if err != nil {
					t.Fatal(err)
				}
				f.store.records["lease-1"] = body
			}
			f.comparer(t, "node-a").round(context.Background())
			want := []compareAlert{{"gwa-vec-older lease_auth=lease-1 diff=" + tc.want, AlertRecordCompareDiff}}
			if !slices.Equal(f.alerts, want) {
				t.Fatalf("alerts = %+v, want %+v", f.alerts, want)
			}
		})
	}
}

func TestCompareHarmlessGenerationCreatedAt(t *testing.T) {
	older := loadFullRecordVectors(t)[0]
	doneAt := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
	termAt := time.Date(2026, 10, 14, 12, 0, 5, 0, time.UTC)
	now := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)

	f := newCompareFixture(now)
	rec := seedMatchingVector(t, f.store, "gwa-vec-older", older.Record, 1, doneAt, termAt)
	g := f.store.gens[rec.Generation.GenerationID]
	g.CreatedAt = time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	g.Payload = mutateJSONField(t, g.Payload, "created_at", "2026-10-14T12:00:00Z")
	f.store.gens[rec.Generation.GenerationID] = g
	f.comparer(t, "node-a").round(context.Background())
	want := "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z " +
		"settles=1 compared=1 equal=0 differing=0 diff_fields=none harmless=1 harmless_names=generation_created_at=1 " +
		"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=1 over_30s=0 over_2m=0 " +
		"p99_ms=5000 max_ms=5000 complete=true"
	if len(f.lines) != 1 || f.lines[0] != want || len(f.alerts) != 0 {
		t.Fatalf("lines=%q alerts=%+v", f.lines, f.alerts)
	}

	// Harmless diff alongside a real diff still counts as differing and alerts only the real diff.
	f2 := newCompareFixture(now)
	rec2 := seedMatchingVector(t, f2.store, "gwa-vec-older", older.Record, 1, doneAt, termAt)
	g2 := f2.store.gens[rec2.Generation.GenerationID]
	g2.CreatedAt = time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	g2.Payload = mutateJSONField(t, g2.Payload, "created_at", "2026-10-14T12:00:00Z")
	g2.WorkspaceID = "ws-other"
	f2.store.gens[rec2.Generation.GenerationID] = g2
	f2.comparer(t, "node-a").round(context.Background())
	want2 := "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z " +
		"settles=1 compared=1 equal=0 differing=1 diff_fields=generation.workspace_id=1 harmless=0 harmless_names=none " +
		"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=1 over_30s=0 over_2m=0 " +
		"p99_ms=5000 max_ms=5000 complete=true"
	if len(f2.lines) != 1 || f2.lines[0] != want2 {
		t.Fatalf("lines=%q, want %q", f2.lines, want2)
	}
	if len(f2.alerts) != 1 || f2.alerts[0] != (compareAlert{subject: "gwa-vec-older diff=generation.workspace_id", what: AlertRecordCompareDiff}) {
		t.Fatalf("alerts=%+v", f2.alerts)
	}
}

func makeV1Record(authID, resID, genID string) string {
	resJSON := "null"
	if resID != "" {
		resJSON = fmt.Sprintf("%q", resID)
	}
	authPayload := fmt.Sprintf(`{"id":%q,"settled":true}`, authID)
	genPayload := fmt.Sprintf(`{"id":%q}`, genID)
	return fmt.Sprintf(`{"v":1,"boot":"","kind":"settle","authorization_id":%q,"workspace_id":"ws-1",`+
		`"key_hash":"k-1","reservation_id":%s,"charge":10,"estimate":100,"usage_type":"Credits",`+
		`"finished_at":"2026-10-14T12:00:01Z","authorization":{"authorization_id":%q,`+
		`"payload":%q,"finalization_outcome":"settled",`+
		`"finalized_cost_microdollars":10,"gateway_request_id":null},"generation":{"generation_id":%q,`+
		`"workspace_id":"ws-1","key_hash":"k-1","created_at":"2026-10-14T12:00:01Z",`+
		`"payload":%q}}`, authID, resJSON, authID, authPayload, genID, genPayload)
}

func TestCompareCountsKindsMissingAndShort(t *testing.T) {
	doneAt := time.Date(2026, 10, 14, 12, 1, 0, 0, time.UTC)
	termAt := time.Date(2026, 10, 14, 12, 0, 58, 0, time.UTC)
	now := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
	f := newCompareFixture(now)

	seedMatchingVector(t, f.store, "a-eq", makeV1Record("a-eq", "r-eq", "g-eq"), 1, doneAt, termAt)
	seedMatchingVector(t, f.store, "a-no-auth", makeV1Record("a-no-auth", "r-no-auth", "g-no-auth"), 2, doneAt, termAt)
	delete(f.store.auths, "a-no-auth")
	seedMatchingVector(t, f.store, "a-open-auth", makeV1Record("a-open-auth", "r-open-auth", "g-open-auth"), 3, doneAt, termAt)
	openA := f.store.auths["a-open-auth"]
	openA.Settled = false
	f.store.auths["a-open-auth"] = openA
	seedMatchingVector(t, f.store, "a-no-res", makeV1Record("a-no-res", "r-no-res", "g-no-res"), 4, doneAt, termAt)
	delete(f.store.res, "r-no-res")
	seedMatchingVector(t, f.store, "a-open-res", makeV1Record("a-open-res", "r-open-res", "g-open-res"), 5, doneAt, termAt)
	openR := f.store.res["r-open-res"]
	openR.Settled = false
	f.store.res["r-open-res"] = openR
	seedMatchingVector(t, f.store, "a-no-gen", makeV1Record("a-no-gen", "r-no-gen", "g-no-gen"), 6, doneAt, termAt)
	delete(f.store.gens, "g-no-gen")

	extra := []store.Winner{
		{AuthorizationID: "a-no-rec", Kind: "settle", Charge: 5, RecordID: "o1"},
		{AuthorizationID: "a-short", Kind: "settle", Charge: 5, RecordID: "o2"},
		{AuthorizationID: "a-v2", Kind: "settle", Charge: 5, RecordID: "o3"},
		{AuthorizationID: "a-bad-json", Kind: "settle", Charge: 5, RecordID: "o4"},
		{AuthorizationID: "a-v-null", Kind: "settle", Charge: 5, RecordID: "o5"},
		{AuthorizationID: "a-bad-kind", Kind: "settle", Charge: 5, RecordID: "o6"},
		{AuthorizationID: "rp-1", Kind: "reap", Charge: 0, RecordID: "o7"},
		{AuthorizationID: "rp-2", Kind: "reap", Charge: 1, RecordID: "o8"},
		{AuthorizationID: "rf-1", Kind: "refund", Charge: 0, RecordID: "o9"},
		{AuthorizationID: "rf-2", Kind: "refund", Charge: 0, RecordID: "o10"},
		{AuthorizationID: "rf-3", Kind: "refund", Charge: 0, RecordID: "o11"},
		{AuthorizationID: "rl-1", Kind: "release", Charge: 0, RecordID: "o12"},
	}
	f.store.packs = append(f.store.packs, store.DonePack{
		Ref: store.LeaseRef{Workspace: "ws-1", LeaseID: "l-1"}, CommitVersion: 7, WorkDoneAt: doneAt, Winners: extra,
	})
	f.store.records["a-short"] = []byte(`{"boot":"","kind":"settle","authorization_id":"a-short","workspace_id":"ws-1","charge":5,"estimate":10}`)
	f.store.records["a-v2"] = []byte(`{"v":2,"authorization_id":"a-v2"}`)
	f.store.records["a-bad-json"] = []byte(`{nope`)
	f.store.records["a-v-null"] = []byte(`{"v":null}`)
	f.store.records["a-bad-kind"] = []byte(`{"v":1,"kind":"refund","authorization_id":"a-bad-kind"}`)

	f.comparer(t, "node-a").round(context.Background())
	want := "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z " +
		"settles=12 compared=4 equal=1 differing=3 diff_fields=record.body=1,record.kind=1,record.v=1 " +
		"harmless=0 harmless_names=none record_missing=1 row_missing=5 short=2 reaps=2 refunds=3 releases=1 " +
		"timed=1 over_30s=0 over_2m=0 p99_ms=2000 max_ms=2000 complete=true"
	if len(f.lines) != 1 || f.lines[0] != want {
		t.Fatalf("got:\n%q\nwant:\n%q", f.lines, want)
	}
	wantAlerts := []compareAlert{
		{"a-no-auth row_missing=authorization", AlertRecordCompareDiff},
		{"a-open-auth row_missing=authorization_unsettled", AlertRecordCompareDiff},
		{"a-no-res row_missing=reservation", AlertRecordCompareDiff},
		{"a-open-res row_missing=reservation_unsettled", AlertRecordCompareDiff},
		{"a-no-gen row_missing=generation", AlertRecordCompareDiff},
		{"a-no-rec record_missing", AlertRecordCompareDiff},
		{"a-bad-json diff=record.body", AlertRecordCompareDiff},
		{"a-v-null diff=record.v", AlertRecordCompareDiff},
		{"a-bad-kind diff=record.kind", AlertRecordCompareDiff},
	}
	if !slices.Equal(f.alerts, wantAlerts) {
		t.Fatalf("alerts =\n%+v\nwant:\n%+v", f.alerts, wantAlerts)
	}
	if got := strings.Join(f.store.callOrder, ","); got != "packs,records,auths,res,gens" {
		t.Fatalf("call order = %q, want packs,records,auths,res,gens", got)
	}
	// Short/missing/malformed were not looked up in authorizations; missing/unsettled auths skipped res/gen.
	if len(f.store.readAuthIDs) != 1 || len(f.store.readAuthIDs[0]) != 6 {
		t.Fatalf("readAuthIDs = %v, want 6 ids", f.store.readAuthIDs)
	}
	if len(f.store.readResIDs) != 1 || len(f.store.readResIDs[0]) != 4 {
		t.Fatalf("readResIDs = %v, want 4 ids", f.store.readResIDs)
	}
	if len(f.store.readGenIDs) != 1 || len(f.store.readGenIDs[0]) != 4 {
		t.Fatalf("readGenIDs = %v, want 4 ids", f.store.readGenIDs)
	}
}

func TestCompareTimingAndLateAlert(t *testing.T) {
	doneAt := time.Date(2026, 10, 14, 12, 5, 0, 0, time.UTC)
	now := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
	f := newCompareFixture(now)
	var ver int64
	addLag := func(name string, lag *time.Duration) {
		ver++
		aid := "a-" + name
		seedMatchingVector(t, f.store, aid, makeV1Record(aid, "", "g-"+name), ver, doneAt, doneAt)
		ar := f.store.auths[aid]
		if lag == nil {
			ar.TerminalAt = spanner.NullTime{}
		} else {
			ar.TerminalAt = spanner.NullTime{Time: doneAt.Add(-*lag), Valid: true}
		}
		f.store.auths[aid] = ar
	}
	for s := 1; s <= 100; s++ {
		d := time.Duration(s) * time.Second
		addLag(fmt.Sprintf("%03d", s), &d)
	}
	exact2m := 2 * time.Minute
	over2m := 2*time.Minute + time.Millisecond
	zero := time.Duration(0)
	neg := -2 * time.Second
	addLag("exact2m", &exact2m)
	addLag("over2m", &over2m)
	addLag("zero", &zero)
	addLag("neg", &neg)
	addLag("noterm", nil)

	f.comparer(t, "node-a", func(c *CompareConfig) {
		c.PageSize = 200
		c.BatchSize = 200
		c.Rate = 1000
	}).round(context.Background())
	want := "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z " +
		"settles=105 compared=105 equal=105 differing=0 diff_fields=none harmless=0 harmless_names=none " +
		"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=104 over_30s=72 over_2m=1 " +
		"p99_ms=120000 max_ms=120001 complete=true"
	if len(f.lines) != 1 || f.lines[0] != want {
		t.Fatalf("got:\n%q\nwant:\n%q", f.lines, want)
	}
	wantAlerts := []compareAlert{{"a-over2m lag_ms=120001", AlertRecordCompareLate}}
	if !slices.Equal(f.alerts, wantAlerts) {
		t.Fatalf("alerts = %+v, want %+v", f.alerts, wantAlerts)
	}

	// Sub-millisecond boundaries, all-negative lags, and > 1h overflow bucket.
	var h timingHist
	h.add(30*time.Second + 500*time.Microsecond)
	h.add(2*time.Minute + 500*time.Microsecond)
	if h.over30s != 2 || h.over2m != 1 || h.maxMs() != 120000 || h.p99Ms() != 120000 {
		t.Fatalf("sub-ms hist = count:%d over30:%d over2m:%d p99:%d max:%d", h.count, h.over30s, h.over2m, h.p99Ms(), h.maxMs())
	}
	var hNeg timingHist
	hNeg.add(-500 * time.Millisecond)
	if hNeg.p99Ms() != -500 || hNeg.maxMs() != -500 || hNeg.over30s != 0 {
		t.Fatalf("neg hist = p99:%d max:%d", hNeg.p99Ms(), hNeg.maxMs())
	}
	var hBig timingHist
	hBig.add(2 * time.Hour)
	if hBig.p99Ms() != 7200000 || hBig.maxMs() != 7200000 {
		t.Fatalf("big hist = p99:%d max:%d", hBig.p99Ms(), hBig.maxMs())
	}
}

func TestCompareWindowDelayPagesAndBatches(t *testing.T) {
	start := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	end := time.Date(2026, 10, 14, 12, 10, 0, 0, time.UTC)
	f := newCompareFixture(time.Date(2026, 10, 14, 12, 19, 59, 0, time.UTC))

	// Outside [12:00, 12:10).
	seedMatchingVector(t, f.store, "a-before", makeV1Record("a-before", "", "g-before"), 1, start.Add(-time.Microsecond), start.Add(-time.Second))
	seedMatchingVector(t, f.store, "a-at-end", makeV1Record("a-at-end", "", "g-at-end"), 2, end, end.Add(-time.Second))
	// 5 packs inside [12:00, 12:10), 2 settles each = 10 settles.
	for p := range 5 {
		doneAt := start.Add(time.Duration(p) * time.Minute)
		var winners []store.Winner
		for j := range 2 {
			aid := fmt.Sprintf("a-%d-%d", p, j)
			gid := fmt.Sprintf("g-%d-%d", p, j)
			raw := makeV1Record(aid, "", gid)
			rec := parseVector(t, raw)
			winners = append(winners, store.Winner{AuthorizationID: aid, Kind: "settle", Charge: 10, RecordID: "o1"})
			f.store.records[aid] = []byte(raw)
			f.store.auths[aid] = store.CompareAuthRow{
				AuthorizationID: aid, Settled: true,
				FinalizationOutcome:       spanner.NullString{StringVal: "settled", Valid: true},
				FinalizedCostMicrodollars: spanner.NullInt64{Int64: 10, Valid: true},
				TerminalAt:                spanner.NullTime{Time: doneAt.Add(-time.Second), Valid: true},
				Payload:                   toNullString(rec.Authorization.Payload),
			}
			created, _ := time.Parse(time.RFC3339Nano, *rec.Generation.CreatedAt)
			f.store.gens[gid] = store.CompareGenerationRow{
				GenerationID: gid, WorkspaceID: "ws-1", KeyHash: "k-1", CreatedAt: created, Payload: *rec.Generation.Payload,
			}
		}
		f.store.packs = append(f.store.packs, store.DonePack{
			Ref: store.LeaseRef{Workspace: "ws-1", LeaseID: "l-1"}, CommitVersion: int64(10 + p), WorkDoneAt: doneAt, Winners: winners,
		})
	}

	c := f.comparer(t, "node-a", func(cfg *CompareConfig) {
		cfg.PageSize = 2
		cfg.BatchSize = 2
		cfg.Rate = 100
	})
	// At 12:19:59, newest ready is [11:50, 12:00) (contains a-before), not [12:00, 12:10).
	c.round(context.Background())
	if len(f.lines) != 1 || !strings.Contains(f.lines[0], "window_start=2026-10-14T11:50:00Z") ||
		!strings.Contains(f.lines[0], "settles=1 compared=1 equal=1") {
		t.Fatalf("at 12:19:59: lines = %q", f.lines)
	}
	// Advance to 12:20:00: [12:00, 12:10) runs across 3 pages (2 + 2 + 1).
	f.store.packCalls = 0
	f.store.readRecIDs = nil
	f.clock.advance(time.Second)
	c.round(context.Background())
	if len(f.lines) != 2 {
		t.Fatalf("at 12:20:00: lines = %q", f.lines)
	}
	want := "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z " +
		"settles=10 compared=10 equal=10 differing=0 diff_fields=none harmless=0 harmless_names=none " +
		"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=10 over_30s=0 over_2m=0 " +
		"p99_ms=1000 max_ms=1000 complete=true"
	if f.lines[1] != want {
		t.Fatalf("got:\n%s\nwant:\n%s", f.lines[1], want)
	}
	if f.store.packCalls != 3 {
		t.Fatalf("packCalls = %d, want 3", f.store.packCalls)
	}
	if len(f.store.readRecIDs) != 5 {
		t.Fatalf("record batch calls = %d, want 5", len(f.store.readRecIDs))
	}
	for i, batch := range f.store.readRecIDs {
		if len(batch) != 2 {
			t.Fatalf("batch %d size = %d, want 2", i, len(batch))
		}
	}
}

func TestCompareRateLimitIncompleteAndError(t *testing.T) {
	base := time.Date(2026, 10, 14, 12, 0, 0, 0, time.UTC)
	// Window=10s, Delay=10s, BatchSize=2, Rate=1 => 2s per batch; [12:00:00, 12:00:10) runs at 12:00:20 with deadline 12:00:30.
	// 12 settles in one pack => 5 batches fit (at :20,:22,:24,:26,:28 = 10 settles); 6th would wait to :30 == deadline.
	f := newCompareFixture(base.Add(20 * time.Second))
	var winners []store.Winner
	for i := range 12 {
		aid := fmt.Sprintf("a-%02d", i)
		gid := fmt.Sprintf("g-%02d", i)
		raw := makeV1Record(aid, "", gid)
		rec := parseVector(t, raw)
		winners = append(winners, store.Winner{AuthorizationID: aid, Kind: "settle", Charge: 10, RecordID: "o1"})
		f.store.records[aid] = []byte(raw)
		f.store.auths[aid] = store.CompareAuthRow{
			AuthorizationID: aid, Settled: true,
			FinalizationOutcome:       spanner.NullString{StringVal: "settled", Valid: true},
			FinalizedCostMicrodollars: spanner.NullInt64{Int64: 10, Valid: true},
			TerminalAt:                spanner.NullTime{Time: base.Add(time.Second), Valid: true},
			Payload:                   toNullString(rec.Authorization.Payload),
		}
		created, _ := time.Parse(time.RFC3339Nano, *rec.Generation.CreatedAt)
		f.store.gens[gid] = store.CompareGenerationRow{
			GenerationID: gid, WorkspaceID: "ws-1", KeyHash: "k-1", CreatedAt: created, Payload: *rec.Generation.Payload,
		}
	}
	f.store.packs = append(f.store.packs, store.DonePack{
		Ref: store.LeaseRef{Workspace: "ws-1", LeaseID: "l-1"}, CommitVersion: 1, WorkDoneAt: base.Add(2 * time.Second), Winners: winners,
	})
	var batchTimes []time.Time
	f.store.onReadRecords = func(int, []string) {
		batchTimes = append(batchTimes, f.clock.now())
	}

	c := f.comparer(t, "node-a", func(cfg *CompareConfig) {
		cfg.Window = 10 * time.Second
		cfg.Delay = 10 * time.Second
		cfg.BatchSize = 2
		cfg.Rate = 1
	})
	c.round(context.Background())
	if len(f.lines) != 1 {
		t.Fatalf("lines = %q, want 1", f.lines)
	}
	want := "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:00:10Z " +
		"settles=12 compared=10 equal=10 differing=0 diff_fields=none harmless=0 harmless_names=none " +
		"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=10 over_30s=0 over_2m=0 " +
		"p99_ms=1000 max_ms=1000 complete=false"
	if f.lines[0] != want {
		t.Fatalf("got:\n%s\nwant:\n%s", f.lines[0], want)
	}
	if len(batchTimes) != 5 {
		t.Fatalf("batchTimes = %v, want 5", batchTimes)
	}
	for i, bt := range batchTimes {
		if wantT := base.Add(time.Duration(20+2*i) * time.Second); !bt.Equal(wantT) {
			t.Fatalf("batch %d at %v, want %v", i, bt, wantT)
		}
	}
	// Advancing to 12:00:30 moves on to [12:00:10, 12:00:20).
	f.clock.advance(2 * time.Second)
	c.round(context.Background())
	if len(f.lines) != 2 || !strings.Contains(f.lines[1], "window_start=2026-10-14T12:00:10Z") ||
		!strings.HasSuffix(f.lines[1], " complete=true") {
		t.Fatalf("second window lines = %q", f.lines)
	}

	// Store error on ReadCompareAuthorizations does not count or alert a failed batch, marks complete=false.
	fErr := newCompareFixture(base.Add(20 * time.Second))
	seedMatchingVector(t, fErr.store, "a-err", makeV1Record("a-err", "", "g-err"), 1, base.Add(time.Second), base)
	fErr.store.authErr = errors.New("boom")
	fErr.comparer(t, "node-a", func(cfg *CompareConfig) {
		cfg.Window = 10 * time.Second
		cfg.Delay = 10 * time.Second
	}).round(context.Background())
	if len(fErr.lines) != 2 || !strings.Contains(fErr.lines[1], "settles=1 compared=0 equal=0") ||
		!strings.HasSuffix(fErr.lines[1], " complete=false") || len(fErr.alerts) != 0 {
		t.Fatalf("error case: lines=%q alerts=%+v", fErr.lines, fErr.alerts)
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

	cOwner := f.comparer(t, owner.Address)
	cOther := f.comparer(t, other)
	cOther.round(context.Background())
	if len(f.lines) != 0 || f.store.packCalls != 0 {
		t.Fatalf("non-owner ran: lines=%q calls=%d", f.lines, f.store.packCalls)
	}
	// Owner starts at newest ready [12:00, 12:10).
	cOwner.round(context.Background())
	if len(f.lines) != 1 || !strings.Contains(f.lines[0], "window_start=2026-10-14T12:00:00Z") {
		t.Fatalf("owner first window: %q", f.lines)
	}
	// Advance to 15:20:00 without calling round: Lookback=1h clamps nextStart (12:10) to 14:00 (newest 15:00 - 1h).
	f.lines = nil
	f.clock.advance(2*time.Hour + 55*time.Minute)
	cOwner.round(context.Background())
	wantStarts := []string{
		"2026-10-14T14:00:00Z", "2026-10-14T14:10:00Z", "2026-10-14T14:20:00Z",
		"2026-10-14T14:30:00Z", "2026-10-14T14:40:00Z", "2026-10-14T14:50:00Z",
		"2026-10-14T15:00:00Z",
	}
	if len(f.lines) != len(wantStarts) {
		t.Fatalf("after stall got %d lines: %q", len(f.lines), f.lines)
	}
	for i, ws := range wantStarts {
		if !strings.Contains(f.lines[i], "window_start="+ws) {
			t.Fatalf("line %d = %q, want window_start=%s", i, f.lines[i], ws)
		}
	}

	// Mid-window ownership loss stops with complete=false and clears cursor.
	f.lines = nil
	f.clock.advance(10 * time.Minute) // 15:30 -> newest 15:10
	winStart := time.Date(2026, 10, 14, 15, 10, 0, 0, time.UTC)
	seedMatchingVector(t, f.store, "a-p1", makeV1Record("a-p1", "", "g-p1"), 1, winStart, winStart)
	seedMatchingVector(t, f.store, "a-p2", makeV1Record("a-p2", "", "g-p2"), 2, winStart.Add(time.Minute), winStart)
	f.store.onDonePacks = func(int) {
		f.members.serving([]string{other})
	}
	cOwner.cfg.PageSize = 1
	cOwner.round(context.Background())
	if len(f.lines) != 1 || !strings.HasSuffix(f.lines[0], " complete=false") || !strings.Contains(f.lines[0], "compared=0") {
		t.Fatalf("lost ownership mid-window: %q", f.lines)
	}
	if !cOwner.nextStart.IsZero() {
		t.Fatalf("nextStart = %v after losing ownership, want zero", cOwner.nextStart)
	}
	// New owner takes over at 15:30 -> starts at newest ready [15:10, 15:20).
	f.lines = nil
	f.store.onDonePacks = nil
	cOther.round(context.Background())
	if len(f.lines) != 1 || !strings.Contains(f.lines[0], "window_start=2026-10-14T15:10:00Z") ||
		!strings.Contains(f.lines[0], "settles=2 compared=2 equal=2") || !strings.HasSuffix(f.lines[0], " complete=true") {
		t.Fatalf("new owner lines = %q", f.lines)
	}
}

func TestCompareDiffFieldsBoundedAndSanitized(t *testing.T) {
	doneAt := time.Date(2026, 10, 14, 12, 0, 10, 0, time.UTC)
	now := time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)
	f := newCompareFixture(now)
	seedMatchingVector(t, f.store, "a-many", makeV1Record("a-many", "", "g-many"), 1, doneAt, doneAt)
	obj, _ := decodeJSONObject(f.store.auths["a-many"].Payload.StringVal)
	for i := range 80 {
		obj[fmt.Sprintf("k%02d", i)] = "val"
	}
	obj["bad, key=1"] = "val"
	b, err := json.Marshal(obj)
	if err != nil {
		t.Fatal(err)
	}
	ar := f.store.auths["a-many"]
	ar.Payload.StringVal = string(b)
	f.store.auths["a-many"] = ar

	f.comparer(t, "node-a").round(context.Background())
	if len(f.lines) != 1 {
		t.Fatalf("lines = %q", f.lines)
	}
	if !strings.Contains(f.lines[0], "authorization.payload.bad??key?1=1") || !strings.Contains(f.lines[0], ",other=17 ") {
		t.Fatalf("line = %s", f.lines[0])
	}
	if len(f.alerts) != 1 || !strings.HasSuffix(f.alerts[0].subject, ",+65") {
		t.Fatalf("alerts = %+v", f.alerts)
	}
	if strings.Count(f.alerts[0].subject, "authorization.payload.") != 16 {
		t.Fatalf("alert listed unexpected field count: %s", f.alerts[0].subject)
	}
}

func TestCompareConfigValidation(t *testing.T) {
	base := func() CompareConfig {
		return CompareConfig{
			Store: newFakeCompareStore(), Members: &fakeMembers{}, Self: "n1",
			Alert: func(string, string) {}, Window: time.Minute, Delay: time.Minute,
			Check: time.Second, Lookback: time.Hour, PageSize: 10, BatchSize: 10,
			Rate: 10, Deadline: time.Second,
		}
	}
	bad := []func(*CompareConfig){
		func(c *CompareConfig) { c.Store = nil },
		func(c *CompareConfig) { c.Members = nil },
		func(c *CompareConfig) { c.Self = "" },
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
	}
	for i, mutate := range bad {
		cfg := base()
		mutate(&cfg)
		if _, err := NewComparer(cfg); err == nil {
			t.Errorf("case %d: expected error", i)
		}
	}
}

// pythonRows is how Python writes one golden record's rows: the statement that
// admits the authorization, and those its settle hands Spanner, as
// scripts/fastpath/leased_row_vectors.py takes them from the store itself.
type pythonRows struct {
	Name      string            `json:"name"`
	Authorize pythonStatement   `json:"authorize"`
	Settle    []pythonStatement `json:"settle"`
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
	if len(out) != 13 {
		t.Fatalf("loaded the rows of %d cases, want 13", len(out))
	}
	return out
}

func (p pythonStatement) statement(t *testing.T) spanner.Statement {
	t.Helper()
	params := make(map[string]any, len(p.Params))
	for name, param := range p.Params {
		switch param.Type {
		case "STRING":
			v := spanner.NullString{}
			if param.Value != nil {
				v = spanner.NullString{StringVal: param.Value.(string), Valid: true}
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

// Python's own statements write the rows here, so a rule of the comparer's
// that Python does not keep shows as a difference.
func TestCompareFindsPythonsOwnRowsEqualOnEmulator(t *testing.T) {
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
	doneAt := time.Date(2026, 10, 14, 12, 2, 0, 0, time.UTC)
	termAt := time.Date(2026, 10, 14, 12, 1, 55, 0, time.UTC)
	muts := []*spanner.Mutation{
		spanner.InsertMap("tr_lease", map[string]any{
			"workspace_id": "ws-vec-1", "lease_id": lease, "region": "us-central1", "workspace_shard": int64(0),
			"owner_node": "node-a", "owner_epoch": int64(1), "state": "open", "granted": int64(10000),
			"allocation": int64(10000), "expiry": doneAt.Add(time.Hour), "key_status_version": int64(0),
		}),
	}
	python := loadPythonRows(t)
	var winners []store.Winner
	var admit, settle []spanner.Statement
	var retained []*spanner.Mutation
	written := map[string]bool{}
	for i, vc := range loadFullRecordVectors(t) {
		rec := parseVector(t, vc.Record)
		leaseAuth, err := store.NewAuthorizationID(lease)
		if err != nil {
			t.Fatal(err)
		}
		winners = append(winners, store.Winner{
			AuthorizationID: leaseAuth, Kind: "settle", Charge: *rec.Charge,
			RecordID: fmt.Sprintf("o%d", i+1), Work: json.RawMessage(`{"v":1}`),
		})
		muts = append(muts, spanner.InsertMap("tr_lease_record", map[string]any{
			"authorization_id": leaseAuth, "kind": "generation", "workspace_id": "ws-vec-1",
			"lease_id": lease, "outcome": "settled", "cost": *rec.Charge, "body": []byte(vc.Record),
		}))
		// A wire and the drain of its intent settle one authorization, so
		// the second of the two writes nothing.
		if written[rec.AuthorizationID] {
			continue
		}
		written[rec.AuthorizationID] = true
		rows := python[vc.Name]
		admit = append(admit, rows.Authorize.statement(t))
		if rec.ReservationID != nil {
			muts = append(muts, spanner.InsertMap("tr_reservation", map[string]any{
				"reservation_id": *rec.ReservationID, "settled": false,
			}))
		}
		for _, stmt := range rows.Settle {
			settle = append(settle, stmt.statement(t))
		}
		retained = append(retained, spanner.UpdateMap("tr_gateway_authorization", map[string]any{
			"authorization_id": rec.AuthorizationID, "terminal_at": termAt,
		}))
	}
	packBody, err := json.Marshal(struct {
		V       int            `json:"v"`
		Winners []store.Winner `json:"winners"`
	}{1, winners})
	if err != nil {
		t.Fatal(err)
	}
	muts = append(muts, spanner.InsertMap("tr_lease_winners", map[string]any{
		"workspace_id": "ws-vec-1", "lease_id": lease, "commit_version": int64(1),
		"pack": packBody, "winner_count": int64(len(winners)), "work_done_at": doneAt,
	}))
	if _, err := db.Apply(ctx, muts); err != nil {
		t.Fatal(err)
	}
	for _, batch := range [][]spanner.Statement{admit, settle} {
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			counts, err := txn.BatchUpdate(ctx, batch)
			if err != nil {
				return err
			}
			for i, n := range counts {
				if n != 1 {
					return fmt.Errorf("%d rows written by %s", n, batch[i].SQL)
				}
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := db.Apply(ctx, retained); err != nil {
		t.Fatal(err)
	}

	clock := &fakeClock{t: time.Date(2026, 10, 14, 12, 20, 0, 0, time.UTC)}
	members := &fakeMembers{}
	members.serving([]string{"node-a"})
	var lines []string
	var alerts []compareAlert
	c, err := NewComparer(CompareConfig{
		Store: s, Members: members, Self: "node-a",
		Window: 10 * time.Minute, Delay: 10 * time.Minute, Check: time.Minute,
		Lookback: time.Hour, PageSize: 2, BatchSize: 5, Rate: 1000, Deadline: time.Minute,
		Clock: clock.now,
		Alert: func(subject, what string) { alerts = append(alerts, compareAlert{subject, what}) },
		sleep: func(ctx context.Context, d time.Duration) error { clock.advance(d); return ctx.Err() },
		logf:  func(format string, args ...any) { lines = append(lines, fmt.Sprintf(format, args...)) },
	})
	if err != nil {
		t.Fatal(err)
	}
	c.round(ctx)
	// Four cases have no elapsed time; the other nine differ in the
	// generation's time alone, for the named reason.
	want := "fastpath record compare: window_start=2026-10-14T12:00:00Z window_end=2026-10-14T12:10:00Z " +
		"settles=13 compared=13 equal=4 differing=0 diff_fields=none harmless=9 harmless_names=generation_created_at=9 " +
		"record_missing=0 row_missing=0 short=0 reaps=0 refunds=0 releases=0 timed=13 over_30s=0 over_2m=0 " +
		"p99_ms=5000 max_ms=5000 complete=true"
	if len(lines) != 1 || lines[0] != want || len(alerts) != 0 {
		t.Fatalf("lines=%q alerts=%+v\nwant=%q", lines, alerts, want)
	}
}
