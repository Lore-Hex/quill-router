package auditor

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// fakeSettles is the settle writer's store: the comparer's, whose rows a test
// changes, and the batches it was given. fail says why a batch fails.
type fakeSettles struct {
	*fakeCompareStore
	shards map[string]int64
	keyErr error
	sent   [][]store.WonSettle
	fail   func([]store.WonSettle) error
	answer func(store.WonSettle) store.SettleResult
	missed []store.MissedUsage
}

func (s *fakeSettles) ReadSettleAuthorizations(ctx context.Context, ids []string) (map[string]store.CompareAuthRow, error) {
	return s.ReadCompareAuthorizations(ctx, ids)
}

func (s *fakeSettles) ReadSettleReservations(ctx context.Context, ids []string) (map[string]store.CompareReservationRow, error) {
	return s.ReadCompareReservations(ctx, ids)
}

func (s *fakeSettles) ReadSettleGenerations(ctx context.Context, ids []string) (map[string]store.CompareGenerationRow, error) {
	return s.ReadCompareGenerations(ctx, ids)
}

func (s *fakeSettles) ReadKeyUsageShards(_ context.Context, hashes []string) (map[string]int64, error) {
	out := map[string]int64{}
	for _, h := range hashes {
		if out[h] = 1; s.shards[h] > 0 {
			out[h] = s.shards[h]
		}
	}
	return out, s.keyErr
}

// WriteSettles answers as the store does of rows that are as the writer read
// them, unless the test says otherwise.
func (s *fakeSettles) WriteSettles(_ context.Context, won []store.WonSettle) (store.SettleWrites, error) {
	s.sent = append(s.sent, slices.Clone(won))
	if s.fail != nil {
		if err := s.fail(won); err != nil {
			return store.SettleWrites{}, err
		}
	}
	out := store.SettleWrites{Missed: s.missed}
	for _, w := range won {
		result := store.SettleResult{Done: store.SettleWritten}
		if w.Rows == nil {
			result = store.SettleResult{Done: store.SettleQuarantined, Reason: w.Unwritable}
		}
		if s.answer != nil {
			result = s.answer(w)
		}
		out.Winners = append(out.Winners, result)
	}
	return out, nil
}

// settleBench runs the writer over the settles seeded in its store.
type settleBench struct {
	store  *fakeSettles
	writer *settleWriter
	alerts []string
	done   map[string]bool
}

func newSettleBench(t *testing.T) *settleBench {
	t.Helper()
	b := &settleBench{store: &fakeSettles{fakeCompareStore: newFakeCompareStore()}, done: map[string]bool{}}
	w, err := newSettleWriter(SettleRowsConfig{Store: b.store, Open: openTest},
		bound{d: time.Minute, j: newJournal(func(string, ...any) {}), calls: newInFlight()},
		func(subject, what string) { b.alerts = append(b.alerts, what+": "+subject) })
	if err != nil {
		t.Fatal(err)
	}
	b.writer = w
	return b
}

// seed has the lease say that a settle won, with its rows as the authorize left
// them, marked.
func (b *settleBench) seed(t *testing.T, leaseAuth, raw string) vectorRecord {
	t.Helper()
	rec := seedSettle(t, b.store.fakeCompareStore, leaseAuth, raw, int64(len(b.store.packs)+1), compareDone, compareBegan)
	row := b.store.auths[rec.AuthorizationID]
	row.Settled, row.FinalizationOutcome, row.FinalizedCostMicrodollars = false, spanner.NullString{}, spanner.NullInt64{}
	row.GatewayRequestID, row.Marked = spanner.NullString{}, true
	row.Payload.StringVal = edited(t, row.Payload.StringVal, func(p map[string]any) {
		p["settled"] = false
		for _, f := range settledFields {
			p[f] = nil
		}
	})
	b.store.auths[rec.AuthorizationID] = row
	res := b.store.res[*rec.ReservationID]
	res.Settled, res.ActualMicro, res.SettledUsageType = false, spanner.NullInt64{}, spanner.NullString{}
	b.store.res[*rec.ReservationID] = res
	delete(b.store.gens, generationIDForAuthorization(rec.AuthorizationID))
	return rec
}

// row changes the row of an authorization.
func (b *settleBench) row(id string, change func(*store.CompareAuthRow)) {
	row := b.store.auths[id]
	change(&row)
	b.store.auths[id] = row
}

// winners are the settles seeded, as Pending has them: each with its record,
// which was staged with origins.
func (b *settleBench) winners(origins ...string) []winnerWork {
	var out []winnerWork
	for _, p := range b.store.packs {
		for _, w := range p.Winners {
			digest, _, _, _ := store.SettleWork(w.Work)
			body := b.store.records[w.AuthorizationID].Body
			out = append(out, winnerWork{Winner: w, work: pendingWork{V: 1, Digest: digest}, outcome: "settled",
				body: body, found: true, origins: origins, boot: bootOf(body)})
		}
	}
	return out
}

func (b *settleBench) write(winners []winnerWork) error {
	return b.writer.write(context.Background(), b.store.packs[0].Ref, winners, b.done)
}

// only writes the settles, and returns the one that was given to the store.
func (b *settleBench) only(t *testing.T) store.WonSettle {
	t.Helper()
	if err := b.write(b.winners()); err != nil {
		t.Fatal(err)
	}
	if len(b.store.sent) != 1 || len(b.store.sent[0]) != 1 {
		t.Fatalf("sent %+v, want one settle", b.store.sent)
	}
	return b.store.sent[0][0]
}

// none writes the settles, and checks that nothing was given to the store.
func (b *settleBench) none(t *testing.T, want settleTally) {
	t.Helper()
	if err := b.write(b.winners()); err != nil {
		t.Fatal(err)
	}
	if got := b.writer.take(); len(b.store.sent) != 0 || len(b.alerts) != 0 || got != want {
		t.Fatalf("sent %+v, told %v, %+v, want %+v", b.store.sent, b.alerts, got, want)
	}
	for _, w := range b.winners() {
		if !b.done[w.AuthorizationID] {
			t.Errorf("%s is not finished with", w.AuthorizationID)
		}
	}
}

// python is what Python's own statements write for a golden settle, as the
// writer is to give it.
func (p pythonRows) python(t *testing.T, sealed string) *store.SettleRows {
	t.Helper()
	of := strings.NewReplacer("ENVELOPE", sealed)
	str := func(s pythonStatement, name string) string {
		v, _ := s.Params[name].Value.(string)
		return of.Replace(v)
	}
	num := func(s pythonStatement, name string) int64 {
		n, err := s.Params[name].Value.(json.Number).Int64()
		if err != nil {
			t.Fatal(err)
		}
		return n
	}
	settled, reservation, generation := p.Settle[0], p.Settle[1], p.Settle[2]
	created, err := time.Parse(time.RFC3339Nano, str(generation, "created_at"))
	if err != nil {
		t.Fatal(err)
	}
	rows := &store.SettleRows{KeyHash: str(p.Authorize[1], "key_hash"), Payload: str(settled, "payload"),
		UsageType: str(reservation, "sut"), Generation: &store.SettledGeneration{ID: str(generation, "generation_id"),
			WorkspaceID: str(generation, "workspace_id"), KeyHash: str(generation, "key_hash"), CreatedAt: created,
			Payload: str(generation, "payload")}}
	if settled.Params["gateway_request_id"].Value != nil {
		rows.GatewayRequestID = text(str(settled, "gateway_request_id"))
	}
	for _, s := range p.Rest {
		switch {
		case strings.Contains(s.SQL, " tr_operational_analytics_outbox "):
			rows.Activity = &store.SettleEvent{Shard: num(s, "shard"), Kind: str(s, "event_kind"), ID: str(s, "event_id"),
				Payload: str(s, "payload")}
		case strings.Contains(s.SQL, " tr_analytics_outbox "):
			rows.Benchmark = &store.SettleEvent{Shard: num(s, "shard"), ID: str(s, "event_id"), Payload: str(s, "payload")}
		case strings.Contains(s.SQL, " tr_key_limit "):
			rows.Shard = num(s, "shard")
		}
	}
	return rows
}

// The rows that the writer makes of each golden record are, byte for byte, those
// that Python writes for the same settle.
func TestSettleRowsAreWhatPythonWrites(t *testing.T) {
	python := loadPythonRows(t)
	for _, vc := range loadFullRecordVectors(t) {
		t.Run(vc.Name, func(t *testing.T) {
			b := newSettleBench(t)
			rec := b.seed(t, "lease-1", vc.Record)
			got := b.only(t)
			want := python[vc.Name].python(t, sealFor("lease-1", b.store.packs[0].Ref))
			want.Origins = []string{"older"}
			if !reflect.DeepEqual(got.Rows, want) {
				t.Errorf("rows\n%s\nwant\n%s", encoded(got.Rows), encoded(want))
			}
			body := b.store.records["lease-1"].Body
			if got.Ref != b.store.packs[0].Ref || got.Row != rec.AuthorizationID || got.Unwritable != "" ||
				!reflect.DeepEqual(got.Winner, b.store.packs[0].Winners[0]) || string(got.Record) != string(body) {
				t.Errorf("given %+v", got)
			}
			if tally := b.writer.take(); len(b.alerts) != 0 || !b.done["lease-1"] || tally != (settleTally{written: 1}) {
				t.Errorf("told %v, finished %v, %+v", b.alerts, b.done, tally)
			}
		})
	}
}

// The winner's origin comes first, and then each other that staged the record.
func TestSettleRowsKeepEveryOrigin(t *testing.T) {
	for _, c := range []struct{ staged, want []string }{
		{nil, []string{"older"}},
		{[]string{"drain", "older", "edge"}, []string{"older", "drain", "edge"}},
	} {
		b := newSettleBench(t)
		b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
		if err := b.write(b.winners(c.staged...)); err != nil {
			t.Fatal(err)
		}
		if got := b.store.sent[0][0].Rows.Origins; !slices.Equal(got, c.want) {
			t.Errorf("staged by %v: origins %v, want %v", c.staged, got, c.want)
		}
	}
}

// A key's usage goes to the shard that its authorization's id picks of those the
// key has.
func TestSettleRowsPickTheKeysShard(t *testing.T) {
	b := newSettleBench(t)
	rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.store.shards = map[string]int64{rec.KeyHash: 16}
	want, err := store.KeyUsageShard(rec.AuthorizationID, 16)
	if err != nil || want == 0 {
		t.Fatalf("shard %d, %v: the test needs another than 0", want, err)
	}
	if got := b.only(t).Rows; got.Shard != want {
		t.Errorf("shard %d, want %d", got.Shard, want)
	}
}

// What is Python's to write, or has no rows, is left alone.
func TestSettleWriterLeavesAloneWhatIsNotMarked(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	b := newSettleBench(t)
	rec := b.seed(t, "lease-1", older)
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.Marked = false })
	b.none(t, settleTally{unmarked: 1})

	// Python has settled most of them by the time its record is staged.
	b = newSettleBench(t)
	rec = b.seed(t, "lease-1", older)
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.Marked, r.Settled = false, true })
	b.none(t, settleTally{unmarked: 1})

	// With the short record, too, which Python writes while it sends no full one.
	b = newSettleBench(t)
	rec = b.seed(t, "lease-1", older)
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.Marked = false })
	b.store.won("lease-1", shortRecord(rec.AuthorizationID, rec.WorkspaceID, rec.Charge), time.Time{})
	b.none(t, settleTally{unmarked: 1})

	b = newSettleBench(t)
	b.seed(t, "lease-1", older)
	b.store.auths = map[string]store.CompareAuthRow{}
	b.store.won("lease-1", fmt.Sprintf(`{"boot":"AAAA","charge":%d,"request":"r-1"}`, rec.Charge), time.Time{})
	b.none(t, settleTally{})
	if line := (settleTally{unmarked: 3}).line(); line != "" {
		t.Errorf("a line for nothing done: %q", line)
	}

	// Nor is a winner of another kind a settle, though its row is marked and
	// its record is staged: a reap's row and charge are the reap's.
	for _, kind := range []string{"reap", "refund", "release"} {
		b = newSettleBench(t)
		b.seed(t, "lease-1", older)
		winners := b.winners()
		winners[0].Kind = kind
		if err := b.write(winners); err != nil || len(b.store.sent) != 0 || len(b.alerts) != 0 || len(b.done) != 0 ||
			b.writer.take() != (settleTally{}) {
			t.Errorf("a %s: %v, sent %+v, told %v, finished with %v", kind, err, b.store.sent, b.alerts, b.done)
		}
	}
}

// A settle that breaks a rule is given to the store with no rows and why, and a
// person is told which rule, by name.
func TestSettleWriterQuarantinesWhatItCannotWrite(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	const row = "gwa-vec-older lease_auth=lease-1"
	for name, c := range map[string]struct {
		change  func(*testing.T, *settleBench, vectorRecord)
		subject string
		reason  string
	}{
		"no row": {func(_ *testing.T, b *settleBench, rec vectorRecord) { delete(b.store.auths, rec.AuthorizationID) },
			row + " reason=row_missing", store.QuarantineRowMissing},
		"another's row": {func(_ *testing.T, b *settleBench, rec vectorRecord) {
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.KeyHash = secret })
		}, row + " reason=record_not_its_rows diff=authorization.key_hash", store.QuarantineNotItsRow},
		"a row of another lease's request": {func(t *testing.T, b *settleBench, rec vectorRecord) {
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
				r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) {
					p["fastpath_envelope"] = sealFor("lease-2", store.LeaseRef{Workspace: rec.WorkspaceID, LeaseID: "l-1"})
				})
			})
		}, row + " reason=record_not_its_rows diff=authorization.payload.fastpath_envelope", store.QuarantineNotItsRow},
		"another charge": {func(t *testing.T, b *settleBench, _ vectorRecord) {
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) { r["charge"] = 7 }))
		}, row + " reason=record_not_its_rows diff=record.charge", store.QuarantineNotItsRow},
		// Its row is the one the lease sealed, and not the first it names, which
		// has a row too.
		"a record that names another request first": {func(t *testing.T, b *settleBench, rec vectorRecord) {
			b.store.auths["gwa-other"] = store.CompareAuthRow{AuthorizationID: "gwa-other"}
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) { r["authorization_id"] = "gwa-other" }))
		}, row + " reason=record_not_its_rows diff=record.authorization_id", store.QuarantineNotItsRow},
		"a generation there already": {func(_ *testing.T, b *settleBench, rec vectorRecord) {
			g := rec.Generation
			b.store.gens[g.GenerationID] = store.CompareGenerationRow{GenerationID: g.GenerationID, WorkspaceID: g.WorkspaceID,
				KeyHash: g.KeyHash, CreatedAt: g.CreatedAt, Payload: g.Payload}
		}, row + " reason=record_not_its_rows diff=generation", store.QuarantineNotItsRow},
		"no reservation": {func(_ *testing.T, b *settleBench, rec vectorRecord) { delete(b.store.res, *rec.ReservationID) },
			row + " reason=reservation_not_open", store.QuarantineReservation},
		"a settled reservation": {func(_ *testing.T, b *settleBench, rec vectorRecord) {
			res := b.store.res[*rec.ReservationID]
			res.Settled, res.SettledUsageType = true, text(rec.UsageType)
			res.ActualMicro = spanner.NullInt64{Valid: true}
			b.store.res[*rec.ReservationID] = res
		}, row + " reason=reservation_not_open", store.QuarantineReservation},
		"a record without a version": {func(_ *testing.T, b *settleBench, rec vectorRecord) {
			b.store.won("lease-1", shortRecord(rec.AuthorizationID, rec.WorkspaceID, rec.Charge), time.Time{})
		}, row + " reason=record_unreadable diff=record.v", store.QuarantineUnreadable},
		"a record of no authorization": {func(_ *testing.T, b *settleBench, _ vectorRecord) { b.store.write("lease-1", "{}") },
			"lease-1 reason=record_unreadable diff=record.v", store.QuarantineUnreadable},
		"a record that is not its digest's": {func(_ *testing.T, b *settleBench, _ vectorRecord) {
			r := b.store.records["lease-1"]
			r.Body = append(slices.Clone(r.Body), ' ')
			b.store.records["lease-1"] = r
		}, "lease-1 reason=record_unreadable diff=record.digest", store.QuarantineUnreadable},
		"a winner whose work cannot be read": {func(_ *testing.T, b *settleBench, _ vectorRecord) {
			won := &b.store.packs[0].Winners[0]
			won.Work = bytes.Replace(won.Work, []byte(`{`), []byte(`{"began":"yesterday",`), 1)
		}, row + " reason=record_not_its_rows diff=winner.work", store.QuarantineNotItsRow},
		"an event of another time": {func(t *testing.T, b *settleBench, _ vectorRecord) {
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) {
				inPayload(t, r, "activity", func(p map[string]any) { p["created_at"] = "2026-10-14T12:00:09Z" })
			}))
		}, row + " reason=record_unreadable diff=record.rows", store.QuarantineUnreadable},
		"an event with no time": {func(t *testing.T, b *settleBench, _ vectorRecord) {
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) {
				inPayload(t, r, "benchmark", func(p map[string]any) { delete(p, "created_at") })
			}))
		}, row + " reason=record_unreadable diff=record.rows", store.QuarantineUnreadable},
	} {
		t.Run(name, func(t *testing.T) {
			b := newSettleBench(t)
			c.change(t, b, b.seed(t, "lease-1", older))
			got := b.only(t)
			wantRow := "gwa-vec-older"
			if !strings.Contains(c.subject, wantRow) {
				wantRow = ""
			}
			if got.Rows != nil || got.Unwritable != c.reason || got.Row != wantRow ||
				string(got.Record) != b.store.body("lease-1") || got.Winner.AuthorizationID != "lease-1" {
				t.Errorf("given %+v, want the reason %s and the row %q", got, c.reason, wantRow)
			}
			if want := AlertSettleQuarantined + ": " + c.subject; !slices.Equal(b.alerts, []string{want}) {
				t.Errorf("told %q, want %q", b.alerts, want)
			}
			if tally := b.writer.take(); tally != (settleTally{quarantined: 1}) || !b.done["lease-1"] {
				t.Errorf("%+v, finished %v", tally, b.done)
			}
		})
	}
}

// A settled row is the store's to judge: written already, or another's.
func TestSettleWriterAsksTheStoreOfASettledRow(t *testing.T) {
	for _, c := range []struct {
		answer store.SettleResult
		want   settleTally
		told   []string
	}{
		{store.SettleResult{Done: store.SettleAlready}, settleTally{already: 1}, nil},
		{store.SettleResult{Done: store.SettleUnmarked}, settleTally{unmarked: 1}, nil},
		{store.SettleResult{Done: store.SettleQuarantined, Reason: store.QuarantineSettledOtherwise}, settleTally{quarantined: 1},
			[]string{AlertSettleQuarantined + ": gwa-vec-older lease_auth=lease-1 reason=row_settled_otherwise"}},
	} {
		b := newSettleBench(t)
		rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
		b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.Settled = true })
		b.store.answer = func(store.WonSettle) store.SettleResult { return c.answer }
		got := b.only(t)
		if got.Rows != nil || got.Unwritable != store.QuarantineSettledOtherwise {
			t.Errorf("given %+v", got)
		}
		if tally := b.writer.take(); tally != c.want || !slices.Equal(b.alerts, c.told) || !b.done["lease-1"] {
			t.Errorf("%+v: %+v, told %v", c.answer, tally, b.alerts)
		}
	}
}

// The store can find, as it commits, what the writer did not: its reason is the
// one told, without the names of another.
func TestSettleWriterTellsTheStoresReason(t *testing.T) {
	b := newSettleBench(t)
	rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.KeyHash = secret })
	b.store.answer = func(store.WonSettle) store.SettleResult {
		return store.SettleResult{Done: store.SettleQuarantined, Reason: store.QuarantineRowMissing}
	}
	b.only(t)
	want := AlertSettleQuarantined + ": gwa-vec-older lease_auth=lease-1 reason=row_missing"
	if !slices.Equal(b.alerts, []string{want}) {
		t.Errorf("told %q, want %q", b.alerts, want)
	}
}

// seedMany seeds n settles, each of an authorization of its own.
func (b *settleBench) seedMany(t *testing.T, n int) {
	t.Helper()
	for i := range n {
		b.seed(t, fmt.Sprintf("lease-%03d", i), timedRecord(t, fmt.Sprintf("gwa-%03d", i)))
	}
}

// timedRecord is settleRecord with events of the settle's time, as the writer
// needs them.
func timedRecord(t *testing.T, authID string) string {
	t.Helper()
	return edited(t, settleRecord(authID), func(r map[string]any) {
		for _, event := range []string{"activity", "benchmark"} {
			inPayload(t, r, event, func(p map[string]any) { p["created_at"] = r["finished_at"] })
		}
	})
}

func leaseIDs(won []store.WonSettle) []string {
	ids := make([]string, len(won))
	for i, w := range won {
		ids[i] = w.Winner.AuthorizationID
	}
	return ids
}

// A batch that fails is sent in halves, until the one settle that fails it is
// alone: the others are written, the pack waits, and the next time that one
// alone is tried.
func TestSettleWriterSendsAFailedBatchInParts(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, 8)
	bad := errors.New("a row that is there already")
	b.store.fail = func(won []store.WonSettle) error {
		if slices.Contains(leaseIDs(won), "lease-005") {
			return bad
		}
		return nil
	}
	if err := b.write(b.winners()); !errors.Is(err, bad) {
		t.Fatalf("%v, want %v", err, bad)
	}
	var sizes []int
	for _, won := range b.store.sent {
		sizes = append(sizes, len(won))
	}
	if !slices.Equal(sizes, []int{8, 4, 4, 2, 1, 1, 2}) || len(b.done) != 7 || b.done["lease-005"] {
		t.Fatalf("sent %v, finished with %v", sizes, b.done)
	}
	if tally := b.writer.take(); tally != (settleTally{written: 7}) {
		t.Errorf("%+v", tally)
	}
	b.store.sent, b.store.fail = nil, nil
	if err := b.write(b.winners()); err != nil || len(b.store.sent) != 1 || !slices.Equal(leaseIDs(b.store.sent[0]), []string{"lease-005"}) {
		t.Fatalf("%v, sent %+v", err, b.store.sent)
	}
}

// A store that cannot be reached is not asked again for each half.
func TestSettleWriterDoesNotSplitWhatCouldNotBeSent(t *testing.T) {
	for _, err := range []error{
		status.Error(codes.Unavailable, ""), status.Error(codes.DeadlineExceeded, ""), status.Error(codes.Canceled, ""),
		status.Error(codes.Aborted, ""), status.Error(codes.ResourceExhausted, ""),
		fmt.Errorf("a call: %w", context.DeadlineExceeded), context.Canceled,
	} {
		b := newSettleBench(t)
		b.seedMany(t, 4)
		b.store.fail = func([]store.WonSettle) error { return err }
		if got := b.write(b.winners()); !errors.Is(got, err) || len(b.store.sent) != 1 || len(b.done) != 0 {
			t.Errorf("%v: %v, sent %d batches, finished with %v", err, got, len(b.store.sent), b.done)
		}
	}
}

// A batch has no more settles, and no more bytes of records, than the store
// takes, but for one record alone.
func TestSettleWriterKeepsToTheStoresBounds(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, store.MaxSettleWinners+1)
	if err := b.write(b.winners()); err != nil {
		t.Fatal(err)
	}
	if len(b.store.sent) != 2 || len(b.store.sent[0]) != store.MaxSettleWinners || len(b.store.sent[1]) != 1 {
		t.Fatalf("sent %d batches", len(b.store.sent))
	}
	half := make([]byte, store.MaxSettleBytes/2)
	sized := func(sizes ...int) (out []*wonSettle) {
		for _, n := range sizes {
			out = append(out, &wonSettle{winnerWork: &winnerWork{body: slices.Grow([]byte{}, n)[:n]}})
		}
		return out
	}
	for _, c := range []struct{ sizes, want []int }{
		{[]int{len(half), len(half)}, []int{2}},
		{[]int{len(half), len(half) + 1}, []int{1, 1}},
		{[]int{store.MaxSettleBytes + 1, 1, 1}, []int{1, 2}},
		{[]int{1, store.MaxSettleBytes + 1, 1}, []int{1, 1, 1}},
	} {
		var got []int
		for part := range settleParts(sized(c.sizes...)) {
			got = append(got, len(part))
		}
		if !slices.Equal(got, c.want) {
			t.Errorf("records of %v bytes in batches of %v, want %v", c.sizes, got, c.want)
		}
	}
}

// A read that fails writes nothing and finishes with nothing.
func TestSettleWriterWritesNothingOnAFailedRead(t *testing.T) {
	bad := errors.New("a read that failed")
	for i, fail := range []func(*fakeSettles){
		func(s *fakeSettles) { s.authErr = bad }, func(s *fakeSettles) { s.resErr = bad },
		func(s *fakeSettles) { s.genErr = bad }, func(s *fakeSettles) { s.keyErr = bad },
	} {
		b := newSettleBench(t)
		b.seedMany(t, 2)
		fail(b.store)
		if err := b.write(b.winners()); !errors.Is(err, bad) || len(b.store.sent) != 0 || len(b.done) != 0 {
			t.Errorf("read %d: %v, sent %+v, finished with %v", i, err, b.store.sent, b.done)
		}
	}
}

func TestSettleWriterCountsTheUsageThatMissedItsShard(t *testing.T) {
	b := newSettleBench(t)
	b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.store.missed = []store.MissedUsage{{Micro: 30, Booked: true}, {Micro: 12}}
	b.only(t)
	tally := b.writer.take()
	const want = "auditor: settle rows: written=1 already=0 unmarked=0 quarantined=0 usage_off_its_shard=42 usage_unbooked=12"
	if tally.line() != want || b.writer.take() != (settleTally{}) {
		t.Errorf("line %q, want %q", tally.line(), want)
	}
}

func TestSettleWriterNeedsItsStoreAndKeys(t *testing.T) {
	base := PendingConfig{Store: &fakePending{}, Records: &fakeTopic{}, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(string, string) {}}
	for i, c := range []SettleRowsConfig{{Open: openTest}, {Store: &fakeSettles{}}} {
		cfg := base
		cfg.Settles = &c
		if _, err := NewPending(cfg); err == nil {
			t.Errorf("case %d: no error", i)
		}
	}
}

// stagedSome is the pending work's store, with some records staged.
type stagedSome struct {
	fakePending
	staged map[string]store.StagedRecord
	marked []int64
	wrote  []store.LeaseRecord
}

func (s *stagedSome) ReadStagedBatch(_ context.Context, keys ...store.StagedKey) ([]store.StagedRecord, error) {
	var out []store.StagedRecord
	for _, k := range keys {
		if r, has := s.staged[k.AuthorizationID]; has && string(r.Digest) == string(k.Digest) {
			out = append(out, r)
		}
	}
	return out, nil
}

func (s *stagedSome) WriteRecords(_ context.Context, records []store.LeaseRecord) error {
	s.wrote = append(s.wrote, records...)
	return nil
}

func (s *stagedSome) MarkPackDone(_ context.Context, _ store.LeaseRef, version int64) (bool, error) {
	s.marked = append(s.marked, version)
	return true, nil
}

func (s *stagedSome) DropStaged(context.Context, ...store.StagedKey) error { return nil }

// A pack whose settles are written here has each one's rows written once its
// own record is staged, and never twice, and is done once every one is, its
// other work after them.
func TestAPackWaitsForEachSettlesRows(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, 3)
	pack, ref := store.Pack{CommitVersion: 9}, b.store.packs[0].Ref
	pending := &stagedSome{staged: map[string]store.StagedRecord{}}
	for _, p := range b.store.packs {
		w := p.Winners[0]
		pack.Winners = append(pack.Winners, w)
		body := b.store.records[w.AuthorizationID].Body
		digest := sha256.Sum256(body)
		pending.staged[w.AuthorizationID] = store.StagedRecord{AuthorizationID: w.AuthorizationID, Digest: digest[:], Ref: ref,
			Body: body, Origins: []string{"older", "drain"}}
	}
	late := pending.staged["lease-001"]
	delete(pending.staged, "lease-001")
	topic := &fakeTopic{}
	p, err := NewPending(PendingConfig{Store: pending, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert:   func(subject, what string) { b.alerts = append(b.alerts, what+": "+subject) },
		Settles: &SettleRowsConfig{Store: b.store, Open: openTest}})
	if err != nil {
		t.Fatal(err)
	}
	do := func(want bool) {
		t.Helper()
		if done, err := p.Do(context.Background(), ref, pack); done != want || err != nil {
			t.Fatalf("done %v, %v, want %v", done, err, want)
		}
	}
	do(false)
	do(false)
	if len(b.store.sent) != 1 || !slices.Equal(leaseIDs(b.store.sent[0]), []string{"lease-000", "lease-002"}) ||
		!slices.Equal(b.store.sent[0][0].Rows.Origins, []string{"older", "drain"}) {
		t.Fatalf("sent %+v, want the two that are staged, once", b.store.sent)
	}
	if len(topic.sent) != 0 || len(pending.wrote) != 0 || len(pending.marked) != 0 {
		t.Fatalf("published %v, wrote %d, marked %v while a record was not staged", topic.sent, len(pending.wrote), pending.marked)
	}
	pending.staged["lease-001"] = late
	b.store.fail = func([]store.WonSettle) error { return errors.New("not now") }
	if done, err := p.Do(context.Background(), ref, pack); done || err == nil || len(pending.marked) != 0 || len(topic.sent) != 0 {
		t.Fatalf("done %v, %v, marked %v, with its rows not written", done, err, pending.marked)
	}
	b.store.fail = nil
	do(true)
	if last := b.store.sent[len(b.store.sent)-1]; !slices.Equal(leaseIDs(last), []string{"lease-001"}) {
		t.Fatalf("sent %v last", leaseIDs(last))
	}
	if len(topic.sent) != 3 || len(pending.wrote) != 6 || !slices.Equal(pending.marked, []int64{9}) || len(b.alerts) != 0 {
		t.Fatalf("published %v, wrote %d, marked %v, told %v", topic.sent, len(pending.wrote), pending.marked, b.alerts)
	}
	if got := p.settles.take(); got != (settleTally{written: 3}) {
		t.Errorf("%+v", got)
	}
	// What it finished with is kept only while the pack is found.
	key := packKey(ref, 9)
	if _, kept := p.finished.Load(key); !kept {
		t.Fatal("the settles finished with are not kept")
	}
	p.sweepPacks(context.Background())
	if _, kept := p.finished.Load(key); kept {
		t.Error("the settles of a pack that is done are kept")
	}
}

// The whole work of a pack on Spanner: the settles whose rows are marked are
// written from their staged records, the one that is not is left to Python, and
// the record comparer, which then reads every row, finds them as it finds
// Python's own.
func TestPendingWritesTheRowsOfAPackOnEmulator(t *testing.T) {
	v := newVectorDB(t)
	ctx := context.Background()
	python := parseVector(t, string(v.bodies[2]))
	for shard := range int64(4) {
		v.apply(t, spanner.InsertMap("tr_key_limit", map[string]any{"key_hash": python.KeyHash, "shard": shard, "usage": int64(0),
			"byok_usage": int64(0), "reserved": int64(0), "include_byok": true}))
	}
	v.apply(t, spanner.InsertMap("tr_entities", map[string]any{"kind": "api_key", "id": python.KeyHash,
		"body": `{"usage_shard_count":4}`, "updated_at": spanner.CommitTimestamp}))
	var staged []store.StagedRecord
	var usage int64
	for i, w := range v.winners {
		id := parseVector(t, string(v.bodies[i])).AuthorizationID
		digest := sha256.Sum256(v.bodies[i])
		staged = append(staged, store.StagedRecord{AuthorizationID: w.AuthorizationID, Digest: digest[:], Ref: v.ref,
			Body: v.bodies[i], MessageID: fmt.Sprintf("m%d", i), Origin: "drain"})
		if id == python.AuthorizationID {
			continue
		}
		usage += w.Charge
		v.apply(t, spanner.UpdateMap("tr_gateway_authorization", map[string]any{"authorization_id": id, "lease_mark": "settle"}))
	}
	if errs, err := v.s.StageRecords(ctx, staged); err != nil || slices.ContainsFunc(errs, func(err error) bool { return err != nil }) {
		t.Fatal(errs, err)
	}
	var alerts []string
	topic := &fakeTopic{}
	p, err := NewPending(PendingConfig{Store: v.s, Records: topic, Every: time.Hour, Limit: 1, Wait: time.Minute,
		Alert:   func(subject, what string) { alerts = append(alerts, what+": "+subject) },
		Settles: &SettleRowsConfig{Store: v.s, Open: openTest}})
	if err != nil {
		t.Fatal(err)
	}
	packs, _, err := v.s.LoadWinners(ctx, v.ref)
	if err != nil || len(packs) != 1 {
		t.Fatal(packs, err)
	}
	if done, err := p.Do(ctx, v.ref, packs[0]); !done || err != nil || len(alerts) != 0 {
		t.Fatalf("done %v, %v, told %v", done, err, alerts)
	}
	if got := p.settles.take(); got != (settleTally{written: 11, unmarked: 1}) {
		t.Errorf("%+v", got)
	}
	// Python writes its own, which nobody else did.
	v.run(t, v.settle[2])
	if lines, alerts := v.compare(t); len(lines) != 1 || lines[0] != vectorsAlike() || len(alerts) != 0 {
		t.Errorf("lines=%q alerts=%+v\nwant=%q", lines, alerts, vectorsAlike())
	}
	one := func(sql string) (n int64) {
		t.Helper()
		if err := v.db.Single().Query(ctx, spanner.Statement{SQL: sql}).Do(func(r *spanner.Row) error { return r.Columns(&n) }); err != nil {
			t.Fatal(err)
		}
		return n
	}
	for sql, want := range map[string]int64{
		"SELECT SUM(usage) FROM tr_key_limit":                                                                      usage,
		"SELECT COUNT(*) FROM tr_key_limit WHERE usage > 0":                                                        4,
		"SELECT COUNT(*) FROM tr_operational_analytics_outbox":                                                     11,
		"SELECT COUNT(*) FROM tr_analytics_outbox":                                                                 10,
		"SELECT COUNT(*) FROM tr_lease_quarantine":                                                                 0,
		"SELECT COUNT(*) FROM tr_lease_staged":                                                                     0,
		"SELECT COUNT(*) FROM tr_lease_record WHERE outcome='settled'":                                             24,
		`SELECT COUNT(*) FROM tr_gateway_authorization WHERE ARRAY_TO_STRING(settle_origins, ',') = 'older,drain'`: 11,
	} {
		if got := one(sql); got != want {
			t.Errorf("%s: %d, want %d", sql, got, want)
		}
	}
}
