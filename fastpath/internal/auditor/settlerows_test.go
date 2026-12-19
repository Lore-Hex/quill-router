package auditor

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"golang.org/x/crypto/blake2b"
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
	// kept are the winners in quarantine, by the lease's id, and asked whom the
	// writer asked that of.
	kept    map[string]string
	keptErr error
	asked   [][]string
	sent    [][]store.WonSettle
	fail    func([]store.WonSettle) error
	answer  func(store.WonSettle) store.SettleResult
	missed  []store.MissedUsage
	// settled are the settles whose rows were written, each time they were.
	settled []string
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

func (s *fakeSettles) ReadQuarantined(_ context.Context, ids []string) (map[string]string, error) {
	s.asked = append(s.asked, slices.Clone(ids))
	out := map[string]string{}
	for _, id := range ids {
		if why, has := s.kept[id]; has {
			out[id] = why
		}
	}
	return out, s.keptErr
}

// WriteSettles does with rows that are as the writer read them, or that another
// writer has settled since, what the store does, unless the test says otherwise, and
// keeps in quarantine whom the store does.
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
		if row := s.auths[w.Row]; row.Settled && row.FinalizationOutcome == text("settled") &&
			row.FinalizedCostMicrodollars.Int64 == w.Winner.Charge && w.Unwritable != store.QuarantineNotItsRow {
			result = store.SettleResult{Done: store.SettleAlready}
		} else if w.Rows == nil {
			result = store.SettleResult{Done: store.SettleQuarantined, Reason: w.Unwritable}
		}
		if s.answer != nil {
			result = s.answer(w)
		}
		if result.Done == store.SettleWritten {
			s.settle(w)
		}
		if s.kept[w.Winner.AuthorizationID] == store.QuarantineUnbooked {
			result.Reason = store.QuarantineUnbooked
		}
		if delete(s.kept, w.Winner.AuthorizationID); result.Reason != "" {
			if s.kept == nil {
				s.kept = map[string]string{}
			}
			s.kept[w.Winner.AuthorizationID] = result.Reason
		}
		out.Winners = append(out.Winners, result)
	}
	return out, nil
}

// settle has a settle's rows as they are once written.
func (s *fakeSettles) settle(w store.WonSettle) {
	s.settled = append(s.settled, w.Winner.AuthorizationID)
	row := s.auths[w.Row]
	row.Settled, row.FinalizationOutcome, row.GatewayRequestID = true, text("settled"), w.Rows.GatewayRequestID
	row.FinalizedCostMicrodollars = spanner.NullInt64{Int64: w.Winner.Charge, Valid: true}
	row.Payload.StringVal = w.Rows.Payload
	s.auths[w.Row] = row
	res := s.res[row.ReservationID.StringVal]
	res.Settled, res.ActualMicro, res.SettledUsageType = true, spanner.NullInt64{Valid: true}, text(w.Rows.UsageType)
	s.res[row.ReservationID.StringVal] = res
	g := w.Rows.Generation
	s.gens[g.ID] = store.CompareGenerationRow{GenerationID: g.ID, WorkspaceID: g.WorkspaceID, KeyHash: g.KeyHash,
		CreatedAt: g.CreatedAt, Payload: g.Payload}
}

// settleBench runs the writer over the settles seeded in its store.
type settleBench struct {
	store  *fakeSettles
	writer *settleWriter
	alerts []string
	lines  []string
	work   *packWork
	now    time.Time
}

func newSettleBench(t *testing.T) *settleBench {
	t.Helper()
	b := &settleBench{store: &fakeSettles{fakeCompareStore: newFakeCompareStore()}, work: newPackWork(), now: compareNow}
	w, err := newSettleWriter(SettleRowsConfig{Store: b.store, Open: openTest},
		bound{d: time.Minute, j: newJournal(func(string, ...any) {}), calls: newInFlight()},
		func(subject, what string) { b.alerts = append(b.alerts, what+": "+subject) },
		func(format string, args ...any) { b.lines = append(b.lines, fmt.Sprintf(format, args...)) }, func() time.Time { return b.now })
	if err != nil {
		t.Fatal(err)
	}
	b.writer = w
	return b
}

// marked is a record, or a payload by itself, of an authorization that is marked,
// as the authorize writes one.
func marked(text string) string {
	for _, quote := range []string{`\"`, `"`} {
		model := quote + "model_id" + quote + ":"
		if strings.Contains(text, quote+"lease_mark"+quote) {
			return text
		}
		if strings.Contains(text, model) {
			return strings.Replace(text, model, quote+"lease_mark"+quote+":"+quote+"settle"+quote+","+model, 1)
		}
	}
	return text
}

// seed has the lease say that a settle won, with its rows as the authorize left
// them, marked.
func (b *settleBench) seed(t *testing.T, leaseAuth, raw string) vectorRecord {
	t.Helper()
	raw = marked(raw)
	raw = strings.ReplaceAll(raw, "ENVELOPE", sealedRow(leaseAuth, parseVector(t, raw)))
	rec := seedSettle(t, b.store.fakeCompareStore, leaseAuth, raw, int64(len(b.store.packs)+1), compareDone, compareBegan)
	row := b.store.auths[rec.AuthorizationID]
	row.Settled, row.FinalizationOutcome, row.FinalizedCostMicrodollars = false, spanner.NullString{}, spanner.NullInt64{}
	row.GatewayRequestID, row.LeaseMark = spanner.NullString{}, text("settle")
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

// unmark has the row of an authorization that was admitted with no mark.
func (b *settleBench) unmark(t *testing.T, id string) {
	t.Helper()
	b.row(id, func(r *store.CompareAuthRow) {
		r.LeaseMark = spanner.NullString{}
		r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { delete(p, "lease_mark") })
	})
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
	return b.writer.write(context.Background(), b.store.packs[0].Ref, winners, b.work, maxRefused)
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
		if !b.work.rows[w.AuthorizationID] {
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
	rows := &store.SettleRows{KeyHash: str(p.Authorize[1], "key_hash"), Payload: marked(str(settled, "payload")),
		UsageType: str(reservation, "sut"), Generation: &store.SettledGeneration{ID: str(generation, "generation_id"),
			WorkspaceID: str(generation, "workspace_id"), KeyHash: str(generation, "key_hash"), CreatedAt: created,
			Payload: str(generation, "payload")}}
	if settled.Params["gateway_request_id"].Value != nil {
		rows.GatewayRequestID = text(str(settled, "gateway_request_id"))
	}
	// What Python's own settle gives the milestone it asks for.
	served, _ := decodePayload(rows.Generation.Payload)
	rows.Model, _ = served["model"].(string)
	rows.Provider, _ = served["provider"].(string)
	if rows.Model == "" || rows.Provider == "" {
		t.Fatalf("%s was served by %q of %q", rows.Generation.ID, rows.Model, rows.Provider)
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
			if vc.Name == ownKeyVector {
				// No lease lets one in, so nothing is written for it.
				if got.Rows != nil || got.Unwritable != store.QuarantineNotItsRow || got.Row != rec.AuthorizationID {
					t.Errorf("given %+v", got)
				}
				return
			}
			want := python[vc.Name].python(t, sealedRow("lease-1", rec))
			want.Origins = []string{"older"}
			if !reflect.DeepEqual(got.Rows, want) {
				t.Errorf("rows\n%s\nwant\n%s", encoded(got.Rows), encoded(want))
			}
			body := b.store.records["lease-1"].Body
			if got.Ref != b.store.packs[0].Ref || got.Row != rec.AuthorizationID || got.Unwritable != "" ||
				!reflect.DeepEqual(got.Winner, b.store.packs[0].Winners[0]) || string(got.Record) != string(body) {
				t.Errorf("given %+v", got)
			}
			if tally := b.writer.take(); len(b.alerts) != 0 || !b.work.rows["lease-1"] || tally != (settleTally{written: 1}) {
				t.Errorf("told %v, finished %v, %+v", b.alerts, b.work.rows, tally)
			}
		})
	}
}

// The winner's origin comes first, and then each other that staged the record.
func TestSettleRowsKeepEveryOrigin(t *testing.T) {
	for _, c := range []struct {
		untimed      bool
		staged, want []string
	}{
		{false, nil, []string{"older"}},
		{false, []string{"drain", "older", "edge"}, []string{"older", "drain", "edge"}},
		// One whose winner kept neither its publish's time nor its origin.
		{true, []string{"drain"}, []string{"drain"}},
		{true, nil, nil},
	} {
		b := newSettleBench(t)
		b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
		if c.untimed {
			b.store.packs[0].Winners[0].Work = wonWork([]byte(b.store.body("lease-1")), time.Time{}, "")
		}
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

// asWon settles the row of a settle as its lease has it.
func (b *settleBench) asWon(t *testing.T, rec vectorRecord) {
	b.ended(t, rec, text("settled"), spanner.NullInt64{Int64: rec.Charge, Valid: true})
}

// ended has a row that ended so, as its columns and its payload both say.
func (b *settleBench) ended(t *testing.T, rec vectorRecord, outcome spanner.NullString, cost spanner.NullInt64) {
	t.Helper()
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
		r.Settled, r.FinalizationOutcome, r.FinalizedCostMicrodollars = true, outcome, cost
		r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) {
			p["settled"], p["finalization_outcome"], p["finalized_cost_microdollars"] = true, columnValue(outcome), nil
			if cost.Valid {
				p["finalized_cost_microdollars"] = cost.Int64
			}
		})
	})
}

// What is Python's to write, is written already, or has no rows, is left alone.
func TestSettleWriterLeavesAloneWhatIsNotItsToWrite(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	b := newSettleBench(t)
	rec := b.seed(t, "lease-1", older)
	b.unmark(t, rec.AuthorizationID)
	b.none(t, settleTally{unmarked: 1})
	if !reflect.DeepEqual(b.store.asked, [][]string{{"lease-1"}}) {
		t.Errorf("asked of %v whether it is in quarantine", b.store.asked)
	}

	// Python has settled most of them by the time its record is staged.
	b = newSettleBench(t)
	rec = b.seed(t, "lease-1", older)
	b.asWon(t, rec)
	b.unmark(t, rec.AuthorizationID)
	b.none(t, settleTally{unmarked: 1})

	// With the short record, too, which Python writes while it sends no full one.
	b = newSettleBench(t)
	rec = b.seed(t, "lease-1", older)
	b.unmark(t, rec.AuthorizationID)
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
		if err := b.write(winners); err != nil || len(b.store.sent) != 0 || len(b.alerts) != 0 || len(b.work.rows) != 0 ||
			b.writer.take() != (settleTally{}) {
			t.Errorf("a %s: %v, sent %+v, told %v, finished with %v", kind, err, b.store.sent, b.alerts, b.work.rows)
		}
	}
}

// A row that a node wrote, which then died, is the store's to find written: what a
// marked one is held to is there alone.
func TestSettleWriterAsksTheStoreWhetherItsOwnAreWritten(t *testing.T) {
	b := newSettleBench(t)
	rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.asWon(t, rec)
	if got := b.only(t); got.Rows != nil || got.Unwritable != store.QuarantineSettledOtherwise || got.Row != rec.AuthorizationID {
		t.Errorf("given %+v", got)
	}
	if tally := b.writer.take(); tally != (settleTally{already: 1}) || len(b.alerts) != 0 || len(b.store.kept) != 0 || !b.work.rows["lease-1"] {
		t.Errorf("%+v, told %v, kept %v", tally, b.alerts, b.store.kept)
	}
}

// A row that is not as its lease has it is the store's to judge, marked or not,
// and so is one that is, whose winner is in quarantine from before: the store
// takes it out.
func TestSettleWriterAsksTheStoreOfARowThatNeedsAWord(t *testing.T) {
	short := func(b *settleBench, rec vectorRecord) {
		b.store.won("lease-1", shortRecord(rec.AuthorizationID, rec.WorkspaceID, rec.Charge), time.Time{})
	}
	// elsewhere has the row in another workspace, and its payload say so.
	elsewhere := func(r *store.CompareAuthRow) {
		r.WorkspaceID = secret
		r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { p["workspace_id"] = secret })
	}
	row := func(change func(*store.CompareAuthRow)) func(*settleBench, vectorRecord) {
		return func(b *settleBench, rec vectorRecord) {
			b.asWon(t, rec)
			b.row(rec.AuthorizationID, change)
		}
	}
	ended := func(outcome spanner.NullString, cost spanner.NullInt64) func(*settleBench, vectorRecord) {
		return func(b *settleBench, rec vectorRecord) { b.ended(t, rec, outcome, cost) }
	}
	cost := func(n int64) spanner.NullInt64 { return spanner.NullInt64{Int64: n, Valid: true} }
	// An envelope of the release before seals no admission.
	older := func(r *store.CompareAuthRow) {
		r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) {
			p["fastpath_envelope"] = sealFor("lease-1", store.LeaseRef{Workspace: "ws-vec-1", LeaseID: "l-1"})
		})
	}
	for name, c := range map[string]struct {
		change func(*settleBench, vectorRecord)
		reason string
		diff   string
	}{
		"refunded":            {ended(text("refunded"), cost(200)), store.QuarantineSettledOtherwise, ""},
		"of no outcome":       {ended(spanner.NullString{}, cost(200)), store.QuarantineSettledOtherwise, ""},
		"for another cost":    {ended(text("settled"), cost(201)), store.QuarantineSettledOtherwise, ""},
		"for no cost":         {ended(text("settled"), spanner.NullInt64{}), store.QuarantineSettledOtherwise, ""},
		"in another place":    {row(elsewhere), store.QuarantineSettledOtherwise, ""},
		"under another lease": {row(func(r *store.CompareAuthRow) { r.LeaseID = text(secret) }), store.QuarantineSettledOtherwise, ""},
		"open in another place": {func(b *settleBench, rec vectorRecord) {
			b.row(rec.AuthorizationID, elsewhere)
			b.row(rec.AuthorizationID, older)
			short(b, rec)
		}, store.QuarantineUnreadable, " diff=record.v"},
		"open under another lease": {func(b *settleBench, rec vectorRecord) {
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.LeaseID = text(secret) })
			short(b, rec)
		}, store.QuarantineUnreadable, " diff=record.v"},
		"in quarantine": {func(b *settleBench, rec vectorRecord) {
			b.asWon(t, rec)
			b.store.kept = map[string]string{"lease-1": store.QuarantineReservation}
		}, store.QuarantineSettledOtherwise, ""},
	} {
		for _, marked := range []bool{true, false} {
			for _, a := range []struct {
				answer store.SettleResult
				want   settleTally
			}{
				{store.SettleResult{Done: store.SettleAlready}, settleTally{already: 1}},
				{store.SettleResult{Done: store.SettleUnmarked}, settleTally{unmarked: 1}},
				{store.SettleResult{Done: store.SettleQuarantined, Reason: c.reason}, settleTally{quarantined: 1}},
			} {
				b := newSettleBench(t)
				rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
				c.change(b, rec)
				if !marked {
					b.unmark(t, rec.AuthorizationID)
				}
				b.store.answer = func(store.WonSettle) store.SettleResult { return a.answer }
				if got := b.only(t); got.Rows != nil || got.Unwritable != c.reason || got.Row != rec.AuthorizationID {
					t.Errorf("%s, marked %v: given %+v", name, marked, got)
				}
				var told []string
				if a.answer.Reason != "" {
					told = []string{AlertSettleQuarantined + ": gwa-vec-older lease_auth=lease-1 reason=" + c.reason + c.diff}
				}
				if tally := b.writer.take(); tally != a.want || !slices.Equal(b.alerts, told) || !b.work.rows["lease-1"] {
					t.Errorf("%s, marked %v, %+v: %+v, told %v", name, marked, a.answer, tally, b.alerts)
				}
			}
		}
	}
}

// A row that has its mark in one place of the three and not in another lost it, or
// was never to have it. Python settles no such row, so it is not left to Python: a
// person has it.
func TestSettleWriterLeavesNoRowThatLostItsMarkToPython(t *testing.T) {
	lose := func(p map[string]any) { delete(p, "lease_mark") }
	const inRecord, inRow = "record.authorization.payload.lease_mark", "authorization.payload.lease_mark"
	for name, c := range map[string]struct {
		column  spanner.NullString
		payload func(map[string]any)
		record  func(map[string]any)
		diffs   []string
	}{
		"its column":               {spanner.NullString{}, nil, nil, []string{inRow}},
		"its payload":              {text("settle"), lose, nil, []string{inRow}},
		"its record":               {text("settle"), nil, lose, []string{inRecord, inRow}},
		"its column and record":    {spanner.NullString{}, nil, lose, []string{inRow}},
		"its payload and record":   {text("settle"), lose, lose, []string{inRow}},
		"its column, for another":  {text("x"), nil, nil, []string{inRow}},
		"its payload, for another": {text("settle"), func(p map[string]any) { p["lease_mark"] = "x" }, nil, []string{inRow}},
		"its payload, for no text": {spanner.NullString{}, func(p map[string]any) { p["lease_mark"] = 0 }, lose, []string{inRow}},
	} {
		t.Run(name, func(t *testing.T) {
			b := newSettleBench(t)
			rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
				r.LeaseMark = c.column
				if c.payload != nil {
					r.Payload.StringVal = edited(t, r.Payload.StringVal, c.payload)
				}
			})
			if c.record != nil {
				b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) { inPayload(t, r, "authorization", c.record) }))
			}
			got := b.only(t)
			if got.Rows != nil || got.Unwritable != store.QuarantineNotItsRow || got.Row != rec.AuthorizationID {
				t.Errorf("given %+v", got)
			}
			want := AlertSettleQuarantined + ": gwa-vec-older lease_auth=lease-1 reason=record_not_its_rows diff=" + strings.Join(c.diffs, ",")
			if !slices.Equal(b.alerts, []string{want}) {
				t.Errorf("told %q, want %q", b.alerts, want)
			}
		})
	}
}

// A row whose payload names another request, customer, key or reservation than its
// columns do is read by no settle of Python's, so it is neither left to it nor
// taken for written, marked or not: a person has it.
func TestSettleWriterLeavesNoRowThatPythonCannotReadToIt(t *testing.T) {
	for _, member := range []string{"id", "workspace_id", "key_hash", "credit_reservation_id"} {
		for _, settled := range []bool{true, false} {
			for _, marked := range []bool{true, false} {
				b := newSettleBench(t)
				rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
				if settled {
					b.asWon(t, rec)
				}
				if !marked {
					b.unmark(t, rec.AuthorizationID)
				}
				b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
					r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { p[member] = secret })
				})
				got := b.only(t)
				want := AlertSettleQuarantined + ": gwa-vec-older lease_auth=lease-1 reason=record_not_its_rows diff=authorization.payload." + member
				if got.Rows != nil || got.Unwritable != store.QuarantineNotItsRow || got.Row != rec.AuthorizationID ||
					got.Envelope != sealedRow("lease-1", rec) || !slices.Equal(b.alerts, []string{want}) {
					t.Errorf("%s, settled %v, marked %v: given %+v, told %q", member, settled, marked, got, b.alerts)
				}
			}
		}
	}
}

// Nor is an open row with no mark left to Python if it says that it was admitted
// with something else than its envelope was sealed with, whichever it is: the front
// door opens that for no such row. One that Python has settled already is done with,
// and an envelope of the release before seals none of it.
func TestSettleWriterLeavesNoRowToPythonThatWasNotAdmittedSo(t *testing.T) {
	payload := func(member string, v any) func(*store.CompareAuthRow) {
		return func(r *store.CompareAuthRow) {
			r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { p[member] = v })
		}
	}
	for name, c := range map[string]struct {
		change  func(*store.CompareAuthRow)
		settled bool
		wrong   bool
	}{
		"as it was":                         {func(*store.CompareAuthRow) {}, false, false},
		"its estimate":                      {payload("estimated_microdollars", 999), false, true},
		"its estimate, settled":             {payload("estimated_microdollars", 999), true, false},
		"its idempotency key":               {payload("idempotency_key", secret), false, true},
		"its fingerprint's column":          {func(r *store.CompareAuthRow) { r.IdempotencyFingerprint = text(secret) }, false, true},
		"its fingerprint with no column":    {func(r *store.CompareAuthRow) { r.IdempotencyFingerprint = spanner.NullString{} }, false, false},
		"its fingerprint, under its column": {payload("idempotency_fingerprint", secret), false, false},
		"its estimate, of the one before": {func(r *store.CompareAuthRow) {
			payload("estimated_microdollars", 999)(r)
			payload("fastpath_envelope", sealFor("lease-1", store.LeaseRef{Workspace: "ws-vec-1", LeaseID: "l-1"}))(r)
		}, false, false},
	} {
		t.Run(name, func(t *testing.T) {
			b := newSettleBench(t)
			rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
			if b.unmark(t, rec.AuthorizationID); c.settled {
				b.asWon(t, rec)
			}
			if b.row(rec.AuthorizationID, c.change); !c.wrong {
				b.none(t, settleTally{unmarked: 1})
				return
			}
			got := b.only(t)
			want := AlertSettleQuarantined + ": gwa-vec-older lease_auth=lease-1 reason=record_not_its_rows diff=authorization.payload.fastpath_envelope"
			if got.Rows != nil || got.Unwritable != store.QuarantineNotItsRow || !slices.Equal(b.alerts, []string{want}) {
				t.Errorf("given %+v, told %q", got, b.alerts)
			}
		})
	}
}

// A marked row's end is written all at once, in its columns and in its payload: one
// that has some of it, or not the same in both, was written by something else, and is
// neither settled nor taken for settled.
func TestSettleWriterTakesNoMarkedRowThatHalfEnded(t *testing.T) {
	older := loadFullRecordVectors(t)[0].Record
	check := func(name string, settled bool, change func(*settleBench, vectorRecord), diff string) {
		t.Helper()
		b := newSettleBench(t)
		rec := b.seed(t, "lease-1", older)
		if settled {
			b.asWon(t, rec)
		}
		change(b, rec)
		got := b.only(t)
		if got.Rows != nil || got.Unwritable != store.QuarantineNotItsRow || len(b.alerts) != 1 ||
			!slices.Contains(strings.FieldsFunc(b.alerts[0], func(r rune) bool { return r == '=' || r == ',' || r == ' ' }), diff) {
			t.Errorf("%s, settled %v: given %s, told %q, want %s", name, settled, got.Unwritable, b.alerts, diff)
		}
	}
	// Its payload alone.
	for member, values := range map[string][2]any{
		"settled": {true, false}, "finalization_outcome": {"settled", nil}, "finalized_cost_microdollars": {200, 201},
	} {
		for i, settled := range []bool{false, true} {
			check(member, settled, func(b *settleBench, rec vectorRecord) {
				b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
					r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { p[member] = values[i] })
				})
			}, "authorization.payload."+member)
		}
	}
	// Its columns too, or what has none, with what its settle is to write.
	var won map[string]any
	edited(t, marked(older), func(r map[string]any) {
		inPayload(t, r, "authorization", func(p map[string]any) { won = maps.Clone(p) })
	})
	for _, member := range settledFields {
		if member == "gateway_request_id" {
			continue
		}
		if won[member] == nil {
			t.Fatalf("the golden settle writes no %s", member)
		}
		check(member+" in all", false, func(b *settleBench, rec vectorRecord) {
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
				switch member {
				case "finalization_outcome":
					r.FinalizationOutcome = text("settled")
				case "finalized_cost_microdollars":
					r.FinalizedCostMicrodollars = spanner.NullInt64{Int64: rec.Charge, Valid: true}
				}
				r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { p[member] = won[member] })
			})
		}, "authorization.payload."+member)
	}
}

// Another request of the same lease, settled for the same cost, is not this
// winner's, though every column of its row says so: the envelope alone tells the
// two apart.
func TestSettleWriterTakesNoOtherRequestsRowForItsOwn(t *testing.T) {
	for _, settled := range []bool{true, false} {
		b := newSettleBench(t)
		rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
		if settled {
			b.asWon(t, rec)
		}
		b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
			r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) {
				p["fastpath_envelope"] = sealFor("lease-2", b.store.packs[0].Ref)
			})
		})
		if got := b.only(t); got.Row != "" || got.Envelope != "" || got.Rows != nil || got.Unwritable != store.QuarantineNotItsRow {
			t.Errorf("settled %v: given %+v", settled, got)
		}
		want := AlertSettleQuarantined + ": lease-1 reason=record_not_its_rows diff=authorization.payload.fastpath_envelope"
		if !slices.Equal(b.alerts, []string{want}) {
			t.Errorf("settled %v: told %q", settled, b.alerts)
		}
	}
}

// An id longer than any row's is asked of no table.
func TestSettleWriterAsksForNoIDPastEveryRows(t *testing.T) {
	for _, n := range []int{maxKeyLength, maxKeyLength + 1} {
		b := newSettleBench(t)
		rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
		long := strings.Repeat("a", n)
		b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) { r["authorization_id"] = long }))
		if got := b.only(t); got.Row != rec.AuthorizationID {
			t.Errorf("given %+v", got)
		}
		if asked := slices.Contains(slices.Concat(b.store.readAuthIDs...), long); asked != (n <= maxKeyLength) {
			t.Errorf("asked of an id of %d letters: %v", n, asked)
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
			"lease-1 reason=row_missing", store.QuarantineRowMissing},
		"another's row": {func(_ *testing.T, b *settleBench, rec vectorRecord) {
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.KeyHash = secret })
		}, row + " reason=record_not_its_rows diff=authorization.payload.key_hash", store.QuarantineNotItsRow},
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
		"a key of more shards than there are": {func(_ *testing.T, b *settleBench, rec vectorRecord) {
			b.store.shards = map[string]int64{rec.KeyHash: 65}
		}, row + " reason=record_unreadable diff=record.rows", store.QuarantineUnreadable},
		"another request's id": {func(t *testing.T, b *settleBench, _ vectorRecord) {
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) {
				id := "rlog_" + strings.Repeat("a", 32)
				part(r, "authorization")["gateway_request_id"] = id
				inPayload(t, r, "authorization", func(p map[string]any) { p["gateway_request_id"] = id })
			}))
		}, row + " reason=record_not_its_rows diff=record.authorization.gateway_request_id", store.QuarantineNotItsRow},
		"a count of the row's that no row holds": {func(t *testing.T, b *settleBench, rec vectorRecord) {
			count := func(p map[string]any) { p["stage_d_prompt_tokens"] = json.Number("9223372036854775808") }
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.Payload.StringVal = edited(t, r.Payload.StringVal, count) })
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) { inPayload(t, r, "authorization", count) }))
		}, row + " reason=record_not_its_rows diff=record.numbers", store.QuarantineNotItsRow},
		"a count that no row holds": {func(t *testing.T, b *settleBench, _ vectorRecord) {
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) {
				for _, of := range []string{"generation", "activity", "benchmark"} {
					inPayload(t, r, of, func(p map[string]any) { p["first_token_milliseconds"] = json.Number("9223372036854775808") })
				}
			}))
		}, row + " reason=record_not_its_rows diff=record.numbers", store.QuarantineNotItsRow},
		"request ids that cannot be compared": {func(t *testing.T, b *settleBench, rec vectorRecord) {
			lists := func(p map[string]any) { p["gateway_request_id"] = []any{secret} }
			b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) { r.Payload.StringVal = edited(t, r.Payload.StringVal, lists) })
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) {
				r["authorization"] = nil
				inPayload(t, r, "generation", lists)
			}))
		}, row + " reason=record_not_its_rows diff=record.authorization,record.authorization.gateway_request_id," +
			"record.generation.payload.gateway_request_id,comparison", store.QuarantineNotItsRow},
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
			if tally := b.writer.take(); tally != (settleTally{quarantined: 1}) || !b.work.rows["lease-1"] {
				t.Errorf("%+v, finished %v", tally, b.work.rows)
			}
		})
	}
}

// A row admitted with a request id of its own keeps it, whatever its generation's is.
func TestWholeNumbersFitWhatARowHolds(t *testing.T) {
	for text, want := range map[string]bool{
		"9223372036854775807": true, "-9223372036854775808": true, "0": true, "-0": true, "1e300": true, "9223372036854775808.5": true,
		"9223372036854775808": false, "-9223372036854775809": false, "18446744073709551617": false,
	} {
		for _, in := range []string{`{"a":%s}`, `{"a":[0,%s]}`, `{"a":{"b":[{"c":%s,"e":0}],"f":0},"d":1}`} {
			tree, ok := decodePayload(fmt.Sprintf(in, text))
			if got := wholeNumbersFit(tree); !ok || got != want {
				t.Errorf("%s in %s: %v", text, in, got)
			}
		}
	}
}

func TestSettleWriterKeepsTheRowsOwnRequestID(t *testing.T) {
	b := newSettleBench(t)
	rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	id := "rlog_" + strings.Repeat("a", 32)
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
		r.GatewayRequestID = spanner.NullString{StringVal: id, Valid: true}
		r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { p["gateway_request_id"] = id })
	})
	b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) {
		part(r, "authorization")["gateway_request_id"] = id
		inPayload(t, r, "authorization", func(p map[string]any) { p["gateway_request_id"] = id })
	}))
	if got := b.only(t); got.Rows == nil || got.Rows.GatewayRequestID.StringVal != id || len(b.alerts) != 0 {
		t.Errorf("given %+v, told %q", got, b.alerts)
	}
}

// What was refused together is sent in halves at the next sweep too, and not each by
// itself, which a sweep's batches would not be enough for.
func TestARefusedBatchIsSentAgainInHalves(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, 8)
	b.store.fail = func([]store.WonSettle) error { return status.Error(codes.InvalidArgument, "") }
	// The half that had no turn has the next one.
	for _, want := range []int{8, 4, 4, 2, 2, 2, 2, 1} {
		b.store.sent = nil
		if err := b.writer.write(context.Background(), b.store.packs[0].Ref, b.winners(), b.work, 1); err != nil ||
			!slices.Equal(b.sizes(), []int{want}) {
			t.Fatalf("%v, sent %v, want one of %d", err, b.sizes(), want)
		}
		// Each is left for the next sweep, those that had no turn too.
		if tally := b.writer.take(); tally != (settleTally{refused: 8}) {
			t.Fatalf("%+v", tally)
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

// timedRecord is settleRecord with events that say what its generation does, as
// the writer needs them.
func timedRecord(t *testing.T, authID string) string {
	t.Helper()
	return edited(t, settleRecord(authID), func(r map[string]any) {
		for event, says := range map[string]map[string]any{
			"activity": {"generation_id": part(r, "generation")["generation_id"], "provider": "p", "app_id": nil,
				"tenant_id": hexSum("trustedrouter:workspace:ws-1"), "key_id": hexSum("trustedrouter:api-key:k-1")},
			"benchmark": {"id": part(r, "benchmark")["event_id"], "source": "organic", "provider": "p", "input_tokens": 1, "output_tokens": 2,
				"speed_tokens_per_second": nil},
		} {
			e := part(r, event)
			e["shard"] = outboxShard(e["event_id"].(string), 16)
			if event == "activity" {
				e["shard"] = outboxShard("activity:"+e["event_id"].(string), 32)
			}
			inPayload(t, r, event, func(p map[string]any) {
				inPayload(t, r, "generation", func(g map[string]any) { maps.Copy(p, g) })
				maps.Copy(p, says)
			})
		}
	})
}

func hexSum(s string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(s))) }

// outboxShard is blake2b's of eight bytes, as Python picks an event's shard.
func outboxShard(id string, of uint64) int64 {
	h, _ := blake2b.New(8, nil)
	h.Write([]byte(id))
	return int64(binary.BigEndian.Uint64(h.Sum(nil)) % of)
}

// No row keeps an event once it is drained, so the writer alone holds each to what
// it is made from: the shard, and every member that Python gives it, whatever else
// that has instead, or nothing.
func TestSettleWriterHoldsEachEventToItsGeneration(t *testing.T) {
	vectors := loadFullRecordVectors(t)
	older := vectors[0].Record
	// The members Python gives each: every one of an activity, and of a sample those
	// that are not null.
	members := map[string]map[string]bool{"activity": {}, "benchmark": {}}
	for _, v := range vectors {
		edited(t, v.Record, func(r map[string]any) {
			for event, names := range members {
				if r[event] != nil {
					inPayload(t, r, event, func(p map[string]any) {
						for m := range p {
							names[m] = true
						}
					})
				}
			}
		})
	}
	if len(members["activity"]) < 50 || len(members["benchmark"]) < 20 {
		t.Fatalf("the golden events have %d and %d members", len(members["activity"]), len(members["benchmark"]))
	}
	try := func(name, diff string, change func(map[string]any)) {
		t.Helper()
		b := newSettleBench(t)
		b.seed(t, "lease-1", older)
		was := b.store.body("lease-1")
		b.store.write("lease-1", edited(t, was, change))
		if b.store.body("lease-1") == edited(t, was, func(map[string]any) {}) {
			return
		}
		got := b.only(t)
		if diff == "" {
			if got.Rows == nil || len(b.alerts) != 0 {
				t.Errorf("%s: given %+v, told %q", name, got.Unwritable, b.alerts)
			}
			return
		}
		want := AlertSettleQuarantined + ": gwa-vec-older lease_auth=lease-1 reason=record_not_its_rows diff=" + diff
		if got.Rows != nil || got.Unwritable != store.QuarantineNotItsRow || !slices.Equal(b.alerts, []string{want}) {
			t.Errorf("%s: given %s, told %q, want %q", name, got.Unwritable, b.alerts, want)
		}
	}
	for event, names := range members {
		diff := "record." + event
		for shard := range int64(33) {
			try(fmt.Sprintf("%s of shard %d", event, shard), diff+".shard", func(r map[string]any) { part(r, event)["shard"] = shard })
		}
		try(event+" of no object", diff+".payload", func(r map[string]any) { part(r, event)["payload"] = "[]" })
		try(event+" of another time", diff+".payload", func(r map[string]any) {
			inPayload(t, r, event, func(p map[string]any) { p["created_at"] = "2026-10-14T12:00:09Z" })
		})
		try(event+" with one more", "", func(r map[string]any) {
			inPayload(t, r, event, func(p map[string]any) { p["new"] = "x" })
		})
		for m := range names {
			try(event+" with another "+m, diff+".payload", func(r map[string]any) {
				inPayload(t, r, event, func(p map[string]any) { p[m] = "another" })
			})
			try(event+" without "+m, diff+".payload", func(r map[string]any) {
				inPayload(t, r, event, func(p map[string]any) {
					if p[m] != nil {
						delete(p, m)
					}
				})
			})
		}
	}
}

func leaseIDs(won []store.WonSettle) []string {
	ids := make([]string, len(won))
	for i, w := range won {
		ids[i] = w.Winner.AuthorizationID
	}
	return ids
}

// refuse has the store refuse each batch that has rows of one of the winners.
func (b *settleBench) refuse(err error, ids ...string) {
	b.store.fail = func(won []store.WonSettle) error {
		for _, w := range won {
			if w.Rows != nil && slices.Contains(ids, w.Winner.AuthorizationID) {
				return err
			}
		}
		return nil
	}
}

func (b *settleBench) sizes() []int {
	var out []int
	for _, won := range b.store.sent {
		out = append(out, len(won))
	}
	return out
}

// A batch that Spanner refuses is sent in halves, until the one settle that is
// refused is alone: the others are written, and that one waits, is tried again, and
// holds up nothing. No one is told of it but by a line, once an hour: its pack is.
func TestSettleWriterFindsTheSettleThatIsRefused(t *testing.T) {
	for _, bad := range []error{
		status.Error(codes.InvalidArgument, secret), status.Error(codes.FailedPrecondition, secret), status.Error(codes.OutOfRange, secret),
		status.Error(codes.AlreadyExists, secret), store.LocalError{Err: errors.New(secret)},
	} {
		b := newSettleBench(t)
		b.seedMany(t, 8)
		b.refuse(bad, "lease-005")
		if err := b.write(b.winners()); err != nil {
			t.Fatalf("%v: %v", bad, err)
		}
		if sizes := b.sizes(); !slices.Equal(sizes, []int{8, 4, 4, 2, 2, 1, 1}) || len(b.work.rows) != 7 || b.work.rows["lease-005"] {
			t.Fatalf("%v: sent %v, finished with %v", bad, sizes, b.work.rows)
		}
		if tally := b.writer.take(); tally != (settleTally{written: 7, refused: 1}) {
			t.Errorf("%v: %+v", bad, tally)
		}
		line := "auditor: settle rows refused: gwa-005 lease_auth=lease-005 error=" + errorClass(bad)
		for _, c := range []struct {
			after time.Duration
			lines int
		}{{overdueAgain - 1, 1}, {1, 2}, {1, 2}} {
			b.store.sent = nil
			b.now = b.now.Add(c.after)
			if err := b.write(b.winners()); err != nil || !slices.Equal(b.sizes(), []int{1}) || b.store.sent[0][0].Rows == nil ||
				b.work.rows["lease-005"] {
				t.Fatalf("%v: %v, sent %v", bad, err, b.sizes())
			}
			if tally := b.writer.take(); tally != (settleTally{refused: 1}) || len(b.alerts) != 0 ||
				!slices.Equal(b.lines, slices.Repeat([]string{line}, c.lines)) {
				t.Errorf("%v: %+v, told %q, said %q", bad, tally, b.alerts, b.lines)
			}
		}
		// Once Spanner takes its rows it is as any other.
		b.store.fail = nil
		if err := b.write(b.winners()); err != nil || !b.work.rows["lease-005"] || b.writer.take() != (settleTally{written: 1}) {
			t.Errorf("%v: %v, finished with %v", bad, err, b.work.rows)
		}
	}
}

// Of many that are refused a write names one, and each has its turn.
func TestSettleWriterNamesEachSettleThatIsRefused(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, 4)
	b.store.fail = func([]store.WonSettle) error { return status.Error(codes.InvalidArgument, "") }
	for want := range 6 {
		if err := b.write(b.winners()); err != nil || len(b.lines) != min(want+1, 4) {
			t.Fatalf("%v, said %q after %d", err, b.lines, want+1)
		}
	}
	slices.Sort(b.lines)
	if len(slices.Compact(b.lines)) != 4 {
		t.Errorf("said %q", b.lines)
	}
}

// One that is quarantined for a reason of its own keeps that reason while the
// store refuses it too, and waits.
func TestSettleWriterKeepsTheReasonOfOneThatIsRefused(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, 2)
	delete(b.store.auths, "gwa-000")
	b.store.fail = func(won []store.WonSettle) error {
		for _, w := range won {
			if w.Unwritable != "" {
				return status.Error(codes.FailedPrecondition, "")
			}
		}
		return nil
	}
	for range 3 {
		if err := b.write(b.winners()); err != nil || b.work.rows["lease-000"] || !b.work.rows["lease-001"] {
			t.Fatalf("%v, finished with %v", err, b.work.rows)
		}
	}
	for _, won := range b.store.sent {
		if w := won[0]; w.Unwritable != "" && w.Unwritable != store.QuarantineRowMissing {
			t.Errorf("sent with the reason %s", w.Unwritable)
		}
	}
	if tally := b.writer.take(); tally != (settleTally{written: 1, refused: 3}) || len(b.alerts) != 0 {
		t.Errorf("%+v, told %q", tally, b.alerts)
	}
}

// What has every settle refused has no more than a few batches sent each time, and
// the rest waits.
func TestSettleWriterSplitsOnlySoMuch(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, store.MaxSettleWinners)
	b.store.fail = func([]store.WonSettle) error { return status.Error(codes.InvalidArgument, "") }
	if err := b.write(b.winners()); err != nil || len(b.store.sent) != maxRefused || len(b.work.rows) != 0 {
		t.Errorf("%v, sent %d batches, finished with %v", err, len(b.store.sent), b.work.rows)
	}
	if tally := b.writer.take(); tally != (settleTally{refused: store.MaxSettleWinners}) {
		t.Errorf("%+v", tally)
	}
}

// The groups of a pack share what a sweep may have refused, and what one leaves is
// the next's: one whose every settle is refused does not keep the others from theirs.
func TestThePacksGroupsShareWhatMayBeRefused(t *testing.T) {
	b := newPackBench(t, 3*store.MaxSettleWinners)
	refuseAll := func(won []store.WonSettle) error { return status.Error(codes.InvalidArgument, "") }
	refused := func(of func(id string) bool) (groups [3]int) {
		b.store.sent = nil
		b.do(t, false)
		for _, won := range b.store.sent {
			if id := won[0].Winner.AuthorizationID; of(id) {
				groups[slices.IndexFunc(b.pack.Winners, func(w store.Winner) bool { return w.AuthorizationID == id })/store.MaxSettleWinners]++
			}
		}
		return groups
	}
	every := func(string) bool { return true }
	b.store.fail = refuseAll
	if got := refused(every); got != [3]int{maxRefused / 3, maxRefused / 3, maxRefused / 3} {
		t.Fatalf("refused %v", got)
	}
	// The first group's are taken, so that the two left have its share too.
	taken := func(id string) bool { return id < fmt.Sprintf("lease-%03d", store.MaxSettleWinners) }
	b.store.fail = func(won []store.WonSettle) error {
		if taken(won[0].Winner.AuthorizationID) {
			return nil
		}
		return refuseAll(won)
	}
	if got := refused(func(id string) bool { return !taken(id) }); got != [3]int{0, maxRefused / 2, maxRefused / 2} {
		t.Fatalf("refused %v", got)
	}
}

// A pack of more groups than may be refused in a sweep has no more refused, and each
// group has its turn: those that one sweep did not come to are the next one's first.
func TestNoMoreIsRefusedInASweepThanMayBe(t *testing.T) {
	defer func(was int) { recordBatch.bytes = was }(recordBatch.bytes)
	const groups = maxRefused + maxRefused/2
	b := newPackBench(t, groups)
	recordBatch.bytes = 1 // A record each.
	b.store.fail = func(won []store.WonSettle) error {
		if won[0].Winner.AuthorizationID == fmt.Sprintf("lease-%03d", groups-1) {
			return nil
		}
		return status.Error(codes.InvalidArgument, "")
	}
	asked := map[string]int{}
	for sweep := range 3 {
		b.store.sent = nil
		b.do(t, false)
		taken := 0
		for _, won := range b.store.sent {
			if asked[won[0].Winner.AuthorizationID]++; b.under().rows[won[0].Winner.AuthorizationID] {
				taken++
			}
		}
		if len(b.store.sent)-taken != maxRefused {
			t.Errorf("sweep %d: %d refused, %d taken", sweep, len(b.store.sent)-taken, taken)
		}
	}
	for i := range groups - 1 {
		if n := asked[fmt.Sprintf("lease-%03d", i)]; n < 2 || n > 3 {
			t.Errorf("settle %d was sent %d times in three sweeps", i, n)
		}
	}
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{fmt.Sprintf("lease-%03d", groups-1): 2}) {
		t.Errorf("wrote %v", got)
	}
}

// A sweep comes to every settle that none has tried before it tries one again that
// was refused, also where a read ends before it has all that it was asked for.
func TestASweepTriesAgainOnlyOnceItHasTriedAll(t *testing.T) {
	defer func(was int) { recordBatch.bytes = was }(recordBatch.bytes)
	const n = store.MaxSettleWinners + 8
	b := newPackBench(t, n)
	recordBatch.bytes = 1 // A record each.
	bad := func(id string) bool { return id < fmt.Sprintf("lease-%03d", maxRefused) }
	b.store.fail = func(won []store.WonSettle) error {
		if bad(won[0].Winner.AuthorizationID) {
			return status.Error(codes.InvalidArgument, "")
		}
		return nil
	}
	b.do(t, false)
	if len(b.store.sent) != maxRefused {
		t.Fatalf("the first sweep sent %d", len(b.store.sent))
	}
	b.store.sent = nil
	b.do(t, false)
	if len(b.store.sent) != n {
		t.Fatalf("the second sweep sent %d", len(b.store.sent))
	}
	for i, won := range b.store.sent {
		if id := won[0].Winner.AuthorizationID; bad(id) != (i >= n-maxRefused) {
			t.Errorf("%s was sent as number %d", id, i)
		}
	}
}

// However many of a batch are refused, and whichever, each of the others is written
// after a few sweeps, and none that is refused is taken for done.
func TestSettleWriterComesToEverySettleThatCanBeWritten(t *testing.T) {
	for name, bad := range map[string]func(i int) bool{
		"the first fifteen": func(i int) bool { return i < 15 },
		"every other":       func(i int) bool { return i%2 == 0 },
		"all but the last":  func(i int) bool { return i < store.MaxSettleWinners-1 },
	} {
		b := newSettleBench(t)
		b.seedMany(t, store.MaxSettleWinners)
		var refused []string
		for i := range store.MaxSettleWinners {
			if bad(i) {
				refused = append(refused, fmt.Sprintf("lease-%03d", i))
			}
		}
		b.refuse(status.Error(codes.OutOfRange, ""), refused...)
		written, all := 0, 0
		for sweep := 1; sweep <= 24 && all == 0; sweep++ {
			b.store.sent = nil
			if err := b.write(b.winners()); err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			tally := b.writer.take()
			if written += int(tally.written); written > store.MaxSettleWinners-len(refused) ||
				written+int(tally.refused) != store.MaxSettleWinners || len(b.work.rows) != written {
				t.Fatalf("%s: %d written, %d finished with, %+v", name, written, len(b.work.rows), tally)
			}
			if written == store.MaxSettleWinners-len(refused) {
				all = sweep
			}
		}
		if all == 0 || len(b.alerts) != 0 {
			t.Errorf("%s: %d written, told %q", name, written, b.alerts)
		}
	}
}

// A failure that says nothing of any settle ends the write: a store that cannot be
// reached is not asked again for each half.
func TestSettleWriterDoesNotSplitWhatIsNotRefused(t *testing.T) {
	for _, err := range []error{
		status.Error(codes.Unavailable, ""), status.Error(codes.DeadlineExceeded, ""), status.Error(codes.Canceled, ""),
		status.Error(codes.Aborted, ""), status.Error(codes.ResourceExhausted, ""), status.Error(codes.Internal, ""),
		status.Error(codes.NotFound, ""), status.Error(codes.PermissionDenied, ""), errors.New("anything else"),
		fmt.Errorf("a call: %w", context.DeadlineExceeded), context.Canceled,
	} {
		b := newSettleBench(t)
		b.seedMany(t, 4)
		b.store.fail = func([]store.WonSettle) error { return err }
		if got := b.write(b.winners()); !errors.Is(got, err) || len(b.store.sent) != 1 || len(b.work.rows) != 0 {
			t.Errorf("%v: %v, sent %d batches, finished with %v", err, got, len(b.store.sent), b.work.rows)
		}
	}
	// One that comes after a refusal ends it too, and those refused before it wait.
	{
		b := newSettleBench(t)
		b.seedMany(t, 4)
		b.store.fail = func(won []store.WonSettle) error {
			if len(won) == 4 {
				return status.Error(codes.InvalidArgument, "")
			}
			return errStopped
		}
		if got := b.write(b.winners()); !errors.Is(got, errStopped) || len(b.store.sent) != 2 {
			t.Errorf("%v, sent %d batches", got, len(b.store.sent))
		}
		if tally := b.writer.take(); tally != (settleTally{refused: 4}) {
			t.Errorf("%+v", tally)
		}
	}
	// Nor is one that came as the process stops.
	b := newSettleBench(t)
	b.seedMany(t, 4)
	ctx, stop := context.WithCancel(context.Background())
	bad := status.Error(codes.InvalidArgument, "")
	b.store.fail = func([]store.WonSettle) error { stop(); return bad }
	if got := b.writer.write(ctx, b.store.packs[0].Ref, b.winners(), b.work, maxRefused); !errors.Is(got, bad) || len(b.store.sent) != 1 {
		t.Errorf("%v, sent %d batches", got, len(b.store.sent))
	}
}

// Each settle is told of by itself, up to a bound in each span of time, and the
// line has how many were not.
func TestSettleWriterTellsOfNoMoreThanABoundAtOnce(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, 2)
	winners := b.winners()
	b.store.auths = map[string]store.CompareAuthRow{}
	b.writer.told, b.writer.spanStart = maxAlerts-1, b.now
	b.now = b.now.Add(alertSpan - 1)
	if err := b.write(winners); err != nil {
		t.Fatal(err)
	}
	if tally := b.writer.take(); len(b.alerts) != 1 || tally != (settleTally{quarantined: 2, untold: 1}) ||
		!strings.Contains(tally.line(), " quarantined=2 untold=1 ") {
		t.Errorf("told %q, %+v", b.alerts, tally)
	}
	b.now = b.now.Add(1)
	b.work = newPackWork()
	if err := b.write(winners); err != nil || len(b.alerts) != 3 || b.writer.told != 2 {
		t.Errorf("%v, told %q", err, b.alerts)
	}
}

// One that is written but for its usage is told of too.
func TestSettleWriterTellsOfUsageThatIsNotBooked(t *testing.T) {
	b := newSettleBench(t)
	b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.store.answer = func(store.WonSettle) store.SettleResult {
		return store.SettleResult{Done: store.SettleWritten, Reason: store.QuarantineUnbooked}
	}
	b.only(t)
	want := AlertSettleQuarantined + ": gwa-vec-older lease_auth=lease-1 reason=usage_unbooked"
	if tally := b.writer.take(); !slices.Equal(b.alerts, []string{want}) || tally != (settleTally{written: 1}) {
		t.Errorf("told %q, %+v", b.alerts, tally)
	}
}

// A batch has no more settles, and no more bytes of records, than the store
// takes, but for one record alone.
func TestSettleWriterKeepsToTheStoresBounds(t *testing.T) {
	b := newSettleBench(t)
	b.seedMany(t, store.MaxCompareBatch+1)
	if err := b.write(b.winners()); err != nil {
		t.Fatal(err)
	}
	const full, rest = store.MaxCompareBatch / store.MaxSettleWinners, store.MaxCompareBatch%store.MaxSettleWinners + 1
	if sizes := b.sizes(); len(sizes) != full+1 || slices.Max(sizes) != store.MaxSettleWinners || sizes[full] != rest {
		t.Fatalf("sent batches of %v", sizes)
	}
	for of, reads := range map[string][][]string{"authorizations": b.store.readAuthIDs, "reservations": b.store.readResIDs,
		"generations": b.store.readGenIDs} {
		if len(reads) != 2 || len(reads[0]) != store.MaxCompareBatch || len(reads[1]) != 1 {
			t.Errorf("%d reads of %s", len(reads), of)
		}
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
		for _, part := range settleParts(sized(c.sizes...), newPackWork()) {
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
		func(s *fakeSettles) { s.keptErr = bad },
	} {
		b := newSettleBench(t)
		b.seedMany(t, 2)
		if i == 4 {
			b.unmark(t, "gwa-000")
		}
		fail(b.store)
		if err := b.write(b.winners()); !errors.Is(err, bad) || len(b.store.sent) != 0 || len(b.work.rows) != 0 {
			t.Errorf("read %d: %v, sent %+v, finished with %v", i, err, b.store.sent, b.work.rows)
		}
	}
}

func TestSettleWriterCountsTheUsageThatMissedItsShard(t *testing.T) {
	b := newSettleBench(t)
	b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.store.missed = []store.MissedUsage{{Micro: 30, Booked: true}, {Micro: 12}}
	b.only(t)
	tally := b.writer.take()
	const want = "auditor: settle rows: written=1 already=0 unmarked=0 quarantined=0 untold=0 refused=0 usage_off_its_shard=42 usage_unbooked=12"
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

// stagedSome is the pending work's store, with some records staged. read has the
// winners that each read asked of.
type stagedSome struct {
	fakePending
	staged map[string]store.StagedRecord
	read   [][]string
	marked []int64
	wrote  []store.LeaseRecord
	// failWrite is what the writes of records after the first few fail with.
	failWrite error
	writes    int
	dropped   []string
}

func (s *stagedSome) ReadStagedUpTo(_ context.Context, size int, keys ...store.StagedKey) ([]store.StagedRecord, bool, error) {
	var out []store.StagedRecord
	var asked []string
	for _, k := range keys {
		asked = append(asked, k.AuthorizationID)
	}
	s.read = append(s.read, asked)
	for i, k := range keys {
		if r, has := s.staged[k.AuthorizationID]; has && string(r.Digest) == string(k.Digest) {
			out = append(out, r)
			if size -= len(r.Body); size <= 0 {
				return out, i+1 < len(keys), nil
			}
		}
	}
	return out, false, nil
}

func (s *stagedSome) WriteRecords(_ context.Context, records []store.LeaseRecord) error {
	if s.writes--; s.failWrite != nil && s.writes < 0 {
		return s.failWrite
	}
	s.wrote = append(s.wrote, records...)
	return nil
}

func (s *stagedSome) MarkPackDone(_ context.Context, _ store.LeaseRef, version int64) (bool, error) {
	s.marked = append(s.marked, version)
	return true, nil
}

func (s *stagedSome) DropStaged(_ context.Context, keys ...store.StagedKey) error {
	for _, k := range keys {
		s.dropped = append(s.dropped, k.AuthorizationID)
		delete(s.staged, k.AuthorizationID)
	}
	return nil
}

// wroteOf are the winners whose records were written, each by how many.
func (s *stagedSome) wroteOf() map[string]int {
	out := map[string]int{}
	for _, r := range s.wrote {
		out[r.AuthorizationID]++
	}
	return out
}

// packBench is the pending work over one pack of the settles seeded in a
// settleBench, each record staged.
type packBench struct {
	*settleBench
	pending *stagedSome
	topic   *fakeTopic
	p       *Pending
	pack    store.Pack
	ref     store.LeaseRef
}

func newPackBench(t *testing.T, n int) *packBench {
	t.Helper()
	b := &packBench{settleBench: newSettleBench(t), pending: &stagedSome{staged: map[string]store.StagedRecord{}}, topic: &fakeTopic{},
		pack: store.Pack{CommitVersion: 9}}
	b.seedMany(t, n)
	b.ref = b.store.packs[0].Ref
	for _, p := range b.store.packs {
		w := p.Winners[0]
		b.pack.Winners = append(b.pack.Winners, w)
		body := b.store.records[w.AuthorizationID].Body
		digest := sha256.Sum256(body)
		b.pending.staged[w.AuthorizationID] = store.StagedRecord{AuthorizationID: w.AuthorizationID, Digest: digest[:], Ref: b.ref,
			Body: body, Origins: []string{"older", "drain"}}
	}
	p, err := NewPending(PendingConfig{Store: b.pending, Records: b.topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert:   func(subject, what string) { b.alerts = append(b.alerts, what+": "+subject) },
		Clock:   func() time.Time { return b.now },
		logf:    func(format string, args ...any) { b.lines = append(b.lines, fmt.Sprintf(format, args...)) },
		Settles: &SettleRowsConfig{Store: b.store, Open: openTest}})
	if err != nil {
		t.Fatal(err)
	}
	b.p = p
	return b
}

// digest is the i-th winner's record's.
func (b *packBench) digest(i int) []byte {
	return b.pending.staged[b.pack.Winners[i].AuthorizationID].Digest
}

// under is what is done of its pack, while it is not done.
func (b *packBench) under() *packWork {
	work, _ := b.p.under.Load(packKey(b.ref, b.pack.CommitVersion))
	return work.(*packWork)
}

func (b *packBench) do(t *testing.T, want bool) {
	t.Helper()
	if done, err := b.p.Do(context.Background(), b.ref, b.pack); done != want || err != nil {
		t.Fatalf("done %v, %v, want %v", done, err, want)
	}
}

// A pack whose settles are written here has each one's work done once its own
// record is staged, its rows before its records, and never twice; the pack is done
// once every one's is.
func TestAPackWaitsForEachSettlesRows(t *testing.T) {
	b := newPackBench(t, 3)
	late := b.pending.staged["lease-001"]
	delete(b.pending.staged, "lease-001")
	b.do(t, false)
	b.do(t, false)
	if len(b.store.sent) != 1 || !slices.Equal(leaseIDs(b.store.sent[0]), []string{"lease-000", "lease-002"}) ||
		!slices.Equal(b.store.sent[0][0].Rows.Origins, []string{"older", "drain"}) {
		t.Fatalf("sent %+v, want the two that are staged, once", b.store.sent)
	}
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-002": 2}) || len(b.topic.sent) != 2 {
		t.Fatalf("published %v, wrote %v, want the two that are staged, once", b.topic.sent, got)
	}
	// Those done are not read again.
	if want := [][]string{{"lease-000", "lease-001", "lease-002"}, {"lease-001"}}; !reflect.DeepEqual(b.pending.read, want) {
		t.Fatalf("read %v, want %v", b.pending.read, want)
	}
	if len(b.pending.marked) != 0 || len(b.pending.dropped) != 0 {
		t.Fatalf("marked %v, dropped %v while a record was not staged", b.pending.marked, b.pending.dropped)
	}
	b.pending.staged["lease-001"] = late
	b.store.fail = func([]store.WonSettle) error { return errors.New("not now") }
	if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || err == nil || len(b.pending.marked) != 0 || len(b.topic.sent) != 2 {
		t.Fatalf("done %v, %v, marked %v, with its rows not written", done, err, b.pending.marked)
	}
	// Refused, it waits as well.
	b.store.fail = func([]store.WonSettle) error { return status.Error(codes.InvalidArgument, "") }
	b.do(t, false)
	if len(b.pending.marked) != 0 || len(b.topic.sent) != 2 || len(b.pending.wrote) != 4 {
		t.Fatalf("marked %v, published %v, wrote %d, with its rows refused", b.pending.marked, b.topic.sent, len(b.pending.wrote))
	}
	// Its rows are not written again for its records' sake.
	b.store.fail, b.pending.failWrite = nil, errors.New("not now")
	if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || err == nil || len(b.pending.marked) != 0 {
		t.Fatalf("done %v, %v, marked %v, with its records not written", done, err, b.pending.marked)
	}
	sent := len(b.store.sent)
	b.pending.failWrite = nil
	// What it finished with is kept until the pack is done.
	key := packKey(b.ref, 9)
	if _, kept := b.p.under.Load(key); !kept {
		t.Fatal("what is done of the pack is not kept")
	}
	b.do(t, true)
	if _, kept := b.p.under.Load(key); kept {
		t.Error("what was done of a pack that is done is kept")
	}
	if last := b.store.sent[len(b.store.sent)-1]; len(b.store.sent) != sent || !slices.Equal(leaseIDs(last), []string{"lease-001"}) {
		t.Fatalf("sent %v last, %d batches of %d after", leaseIDs(last), len(b.store.sent), sent)
	}
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-001": 2, "lease-002": 2}) ||
		!slices.Equal(b.pending.marked, []int64{9}) || len(b.alerts) != 0 ||
		!slices.Equal(b.pending.dropped, []string{"lease-000", "lease-001", "lease-002"}) {
		t.Fatalf("wrote %v, marked %v, told %v, dropped %v", got, b.pending.marked, b.alerts, b.pending.dropped)
	}
	if got := b.p.settles.take(); got != (settleTally{written: 3, refused: 1}) {
		t.Errorf("%+v", got)
	}
	// And only while it is found: another member can have done it.
	b.p.under.Store(key, newPackWork())
	b.p.sweepPacks(context.Background())
	if _, kept := b.p.under.Load(key); kept {
		t.Error("what was done of a pack that is gone is kept")
	}
}

// Winners whose work cannot be read keep their pack from being done, and no other
// winner from its work. They are told of together, and again each hour.
func TestAWinnerThatCannotBeReadHoldsUpNoOther(t *testing.T) {
	b := newPackBench(t, 4)
	b.pack.Winners[1].Work, b.pack.Winners[3].Work = json.RawMessage(`{"v":1}`), json.RawMessage(`{"v":1}`)
	told := []string{AlertUnreadableWork + ": lease-001 pack=" + packKey(b.ref, 9) + " winners=2"}
	for _, later := range []time.Duration{0, overdueAgain - 1, 1} {
		if b.now = b.now.Add(later); later == 1 {
			told = append(told, told[0])
		}
		if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || err == nil {
			t.Fatalf("done %v, %v", done, err)
		}
		if !slices.Equal(b.alerts, told) {
			t.Errorf("%v later: told %q, want %q", later, b.alerts, told)
		}
	}
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-002": 2}) ||
		len(b.store.sent) != 1 || len(b.pending.marked) != 0 {
		t.Errorf("wrote %v, sent %v, marked %v", got, b.sizes(), b.pending.marked)
	}
}

// A winner whose work names no one staged record, or whose id is no row's, is asked of
// no store, where it would fail the read or the write of every other in its group.
func TestAWinnerWhoseWorkNamesNoOneRecordHoldsUpNoOther(t *testing.T) {
	digest := func(n int) string { return base64.StdEncoding.EncodeToString(make([]byte, n)) }
	for name, change := range map[string]func(*store.Winner){
		"a short digest": func(w *store.Winner) { w.Work = json.RawMessage(`{"v":1,"digest":"` + digest(31) + `"}`) },
		"a long digest":  func(w *store.Winner) { w.Work = json.RawMessage(`{"v":1,"digest":"` + digest(33) + `"}`) },
		"two digests": func(w *store.Winner) {
			w.Work = json.RawMessage(`{"v":1,"digest":"` + digest(32) + `","digest":"` + digest(32) + `"}`)
		},
		"a long id": func(w *store.Winner) { w.AuthorizationID = strings.Repeat("a", maxKeyLength+1) },
		// As a line has one that is too long.
		"a clipped id":   func(w *store.Winner) { w.AuthorizationID = clipped(strings.Repeat("a", maxKeyLength+1)) },
		"a long wide id": func(w *store.Winner) { w.AuthorizationID = strings.Repeat("\u00e9", maxKeyLength+1) },
	} {
		for _, kind := range []string{"settle", "reap", "refund", "release"} {
			if unstaged := kind == "refund" || kind == "release"; unstaged && !strings.HasSuffix(name, " id") {
				continue
			}
			b := newPackBench(t, 3)
			b.pack.Winners[1].Kind = kind
			change(&b.pack.Winners[1])
			bad := b.pack.Winners[1].AuthorizationID
			if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || err == nil {
				t.Errorf("%s of a %s: done %v, %v", name, kind, done, err)
			}
			if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-002": 2}) ||
				!slices.Equal(b.alerts, []string{AlertUnreadableWork + ": " + clipped(bad) + " pack=" + packKey(b.ref, 9) + " winners=1"}) ||
				slices.Contains(slices.Concat(b.pending.read...), bad) {
				t.Errorf("%s of a %s: wrote %v, told %q, read %v", name, kind, got, b.alerts, b.pending.read)
			}
		}
	}
}

// An id is as long as a row's key can be by its characters, and not its bytes.
func TestAnIdOfWideCharactersIsAsLongAsARowsKeyCanBe(t *testing.T) {
	if id := strings.Repeat("\u00e9", maxKeyLength); !named(winnerWork{Winner: store.Winner{AuthorizationID: id, Kind: "refund"}}) {
		t.Fatalf("%d characters of %d bytes are too long", maxKeyLength, len(id))
	}
}

// stopped is a member that stops for good at one of its calls, the at-th: before it
// is done, or after it, with its answer lost.
type stopped struct {
	calls, at int
	after     bool
}

var errStopped = errors.New("the member stopped")

func (m *stopped) is() bool { return m.calls >= m.at }

func (m *stopped) call(do func() error) error {
	if m.calls++; m.calls > m.at || m.calls == m.at && !m.after {
		return errStopped
	}
	if err := do(); err != nil {
		return err
	}
	if m.calls == m.at {
		return errStopped
	}
	return nil
}

// stoppedMember is a stopped member's view of the stores and of the topic.
type stoppedMember struct {
	*stagedSome
	m *stopped
}

func (s stoppedMember) WriteRecords(ctx context.Context, records []store.LeaseRecord) error {
	return s.m.call(func() error { return s.stagedSome.WriteRecords(ctx, records) })
}

func (s stoppedMember) MarkPackDone(ctx context.Context, ref store.LeaseRef, version int64) (done bool, err error) {
	err = s.m.call(func() error { done, err = s.stagedSome.MarkPackDone(ctx, ref, version); return err })
	return done && err == nil, err
}

func (s stoppedMember) DropStaged(ctx context.Context, keys ...store.StagedKey) error {
	return s.m.call(func() error { return s.stagedSome.DropStaged(ctx, keys...) })
}

type stoppedSettles struct {
	*fakeSettles
	m *stopped
}

func (s stoppedSettles) WriteSettles(ctx context.Context, won []store.WonSettle) (out store.SettleWrites, err error) {
	if err = s.m.call(func() error { out, err = s.fakeSettles.WriteSettles(ctx, won); return err }); err != nil {
		return store.SettleWrites{}, err
	}
	return out, nil
}

type stoppedTopic struct {
	*fakeTopic
	m *stopped
}

func (s stoppedTopic) Publish(authorization, kind string, data []byte) Waiter {
	if err := s.m.call(func() error { s.fakeTopic.Publish(authorization, kind, data); return nil }); err != nil {
		return published{err}
	}
	return published{}
}

// mixedPack is a pack of each thing that a winner can come to: rows written, rows
// left to Python, a settle that is quarantined, and a refund with no boot binding.
func mixedPack(t *testing.T) *packBench {
	b := newPackBench(t, 4)
	b.unmark(t, "gwa-001")
	delete(b.store.auths, "gwa-002")
	b.pack.Winners = append(b.pack.Winners, store.Winner{AuthorizationID: "lease-refund", Kind: "refund", Work: json.RawMessage(`{"v":1}`)})
	return b
}

// ended checks that a mixedPack's work is done, whoever did which of it.
func (b *packBench) ended(t *testing.T) {
	t.Helper()
	if slices.Sort(b.store.settled); !slices.Equal(b.store.settled, []string{"lease-000", "lease-003"}) {
		t.Errorf("rows written of %v", b.store.settled)
	}
	if !maps.Equal(b.store.kept, map[string]string{"lease-002": store.QuarantineRowMissing}) {
		t.Errorf("in quarantine: %v", b.store.kept)
	}
	wrote := map[string]bool{}
	for _, r := range b.pending.wrote {
		wrote[r.AuthorizationID+"/"+r.Kind] = true
	}
	for _, w := range b.pack.Winners {
		kinds := []string{"generation", "activity"}
		if w.Kind == "refund" {
			kinds = []string{"disposition"}
		}
		for _, kind := range kinds {
			if !wrote[w.AuthorizationID+"/"+kind] {
				t.Errorf("no %s record of %s: wrote %v", kind, w.AuthorizationID, wrote)
			}
		}
		if !slices.Contains(b.topic.sent, w.AuthorizationID+"/outcome") {
			t.Errorf("no outcome of %s: published %v", w.AuthorizationID, b.topic.sent)
		}
	}
	for _, told := range []string{AlertNoBootBinding + ": lease-refund", AlertSettleQuarantined + ": lease-002 reason=row_missing"} {
		if !slices.Contains(b.alerts, told) {
			t.Errorf("told %q, and not %q", b.alerts, told)
		}
	}
	if len(b.pending.marked) == 0 {
		t.Error("the pack is not done")
	}
}

// Wherever a member stops, before a commit or after one whose answer it never had,
// the next one ends the pack: every row is written once, every record and outcome is
// there, whoever is to be told is, and no staged record goes before the pack is done.
func TestAPackIsEndedByTheNextMemberWhereverOneStops(t *testing.T) {
	stops := 0
	for at, whole := 1, false; !whole; at++ {
		for _, after := range []bool{false, true} {
			b, m := mixedPack(t), &stopped{at: at, after: after}
			first, err := NewPending(PendingConfig{Store: stoppedMember{b.pending, m}, Records: stoppedTopic{b.topic, m},
				Every: time.Hour, Limit: 1, Wait: time.Second, Settles: &SettleRowsConfig{Store: stoppedSettles{b.store, m}, Open: openTest},
				Alert: func(subject, what string) {
					if !m.is() {
						b.alerts = append(b.alerts, what+": "+subject)
					}
				}})
			if err != nil {
				t.Fatal(err)
			}
			done, err := first.Do(context.Background(), b.ref, b.pack)
			if len(b.pending.marked) == 0 {
				if done || !errors.Is(err, errStopped) || len(b.pending.dropped) != 0 {
					t.Fatalf("stopped at call %d, after it %v: done %v, %v, dropped %v", at, after, done, err, b.pending.dropped)
				}
				b.do(t, true)
			}
			if b.ended(t); t.Failed() {
				t.Fatalf("stopped at call %d, after it %v", at, after)
			}
			stops++
			whole = !m.is()
		}
	}
	// A write of rows, one of records, each outcome, the mark and the drop.
	if want := 2 * (len(mixedPack(t).pack.Winners) + 4 + 1); stops != want {
		t.Errorf("%d stops, want %d", stops, want)
	}
}

// Two members at one pack at once do each thing as one does: the one that comes
// second to the rows finds them written.
func TestTwoMembersAtAPackWriteItsRowsOnce(t *testing.T) {
	b := mixedPack(t)
	second, err := NewPending(PendingConfig{Store: b.pending, Records: b.topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(subject, what string) { b.alerts = append(b.alerts, what+": "+subject) }, Settles: &SettleRowsConfig{Store: b.store, Open: openTest}})
	if err != nil {
		t.Fatal(err)
	}
	b.store.fail = func([]store.WonSettle) error {
		b.store.fail = nil
		if done, err := second.Do(context.Background(), b.ref, b.pack); !done || err != nil {
			t.Errorf("done %v, %v", done, err)
		}
		return nil
	}
	b.do(t, true)
	b.ended(t)
	if got := b.p.settles.take(); got != (settleTally{already: 2, unmarked: 1, quarantined: 1}) {
		t.Errorf("%+v", got)
	}
}

// The sweep says what the writer did since the last one, if that was anything.
func TestPendingSaysWhatTheSettleWriterDid(t *testing.T) {
	b := newPackBench(t, 2)
	var lines []string
	b.p.logf = func(format string, args ...any) { lines = append(lines, fmt.Sprintf(format, args...)) }
	b.pending.events = new([]string)
	b.p.sweep(context.Background())
	b.do(t, true)
	b.p.sweep(context.Background())
	b.p.sweep(context.Background())
	if want := (settleTally{written: 2}).line(); !slices.Equal(lines, []string{want}) {
		t.Errorf("said %q, want %q", lines, want)
	}
}

// A pack of long records is worked in groups, none of which is more than a write's
// bytes and a record; each winner is in one, and a late one holds up no other.
func TestAPackOfLongRecordsIsWorkedInGroups(t *testing.T) {
	defer func(was int) { recordBatch.bytes = was }(recordBatch.bytes)
	b := newPackBench(t, 7)
	recordBatch.bytes = 2*len(b.pending.staged["lease-000"].Body) - 1
	delete(b.pending.staged, "lease-003")
	b.do(t, false)
	if sizes := b.sizes(); !slices.Equal(sizes, []int{2, 2, 2}) || len(b.pending.wroteOf()) != 6 {
		t.Errorf("sent batches of %v, wrote %v", sizes, b.pending.wroteOf())
	}
	if last := b.pending.read[len(b.pending.read)-1]; !slices.Contains(last, "lease-003") {
		t.Errorf("read %v", b.pending.read)
	}
	if b.do(t, false); len(b.store.sent) != 3 || !slices.Equal(b.pending.read[len(b.pending.read)-1], []string{"lease-003"}) {
		t.Errorf("sent %v, read %v", b.sizes(), b.pending.read)
	}
}

// A pack with more winners than a batch takes is read that many at a time.
func TestAPackOfManyWinnersIsReadABatchAtATime(t *testing.T) {
	b := newPackBench(t, store.MaxSettleWinners+1)
	b.do(t, true)
	if sizes := b.sizes(); !slices.Equal(sizes, []int{store.MaxSettleWinners, 1}) || len(b.pending.read) != 2 ||
		len(b.pending.wroteOf()) != store.MaxSettleWinners+1 {
		t.Errorf("sent batches of %v after %d reads", sizes, len(b.pending.read))
	}
}

// Each winner is done once its own records are written, whatever becomes of a later
// batch of the group's: none is written or told of again.
func TestAWinnerIsDoneOnceItsOwnRecordsAre(t *testing.T) {
	defer func(was int) { recordBatch.rows = was }(recordBatch.rows)
	recordBatch.rows = 3
	b := newPackBench(t, 4)
	for i := range b.pack.Winners {
		b.pack.Winners[i].Kind, b.pack.Winners[i].Work = "reap", encoded(Work{V: 1, Digest: b.digest(i)})
		staged := b.pending.staged[b.pack.Winners[i].AuthorizationID]
		staged.Body = []byte("{}")
		b.pending.staged[b.pack.Winners[i].AuthorizationID] = staged
	}
	told := func(ids ...int) (out []string) {
		for _, i := range ids {
			out = append(out, fmt.Sprintf("%s: lease-%03d", AlertNoBootBinding, i))
		}
		return out
	}
	// Of 8 records the first 3 are a winner's two and one of the next's.
	for _, c := range []struct {
		fail error
		read int
		told []string
	}{{errStopped, 4, told(0)}, {nil, 3, told(0, 1, 2, 3)}} {
		b.pending.read, b.pending.failWrite, b.pending.writes = nil, c.fail, 1
		done, err := b.p.Do(context.Background(), b.ref, b.pack)
		if done != (c.fail == nil) || !errors.Is(err, c.fail) || len(b.pending.read[0]) != c.read || !slices.Equal(b.alerts, c.told) {
			t.Errorf("done %v, %v, read %v, told %q", done, err, b.pending.read, b.alerts)
		}
	}
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-001": 3, "lease-002": 2, "lease-003": 2}) {
		t.Errorf("wrote %v", got)
	}
}

// With no settle writer too a winner with no boot binding is told of once, though
// the records of the whole pack are written again.
func TestAWinnerIsToldOfOnceWithNoSettleWriter(t *testing.T) {
	defer func(was int) { recordBatch.rows = was }(recordBatch.rows)
	b := newPackBench(t, 2)
	b.p.settles = nil
	for i := range b.pack.Winners {
		b.pack.Winners[i].Kind, b.pack.Winners[i].Work = "refund", json.RawMessage(`{"v":1}`)
	}
	recordBatch.rows = 1
	b.pending.failWrite, b.pending.writes = errStopped, 1
	for range 2 {
		if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(err, errStopped) ||
			!slices.Equal(b.alerts, []string{AlertNoBootBinding + ": lease-000"}) {
			t.Fatalf("done %v, %v, told %q", done, err, b.alerts)
		}
		b.pending.writes = 1
	}
	b.pending.failWrite = nil
	b.do(t, true)
	if want := []string{AlertNoBootBinding + ": lease-000", AlertNoBootBinding + ": lease-001"}; !slices.Equal(b.alerts, want) {
		t.Fatalf("told %q", b.alerts)
	}
}

// A pack that waits for the record topic says why: no settle's rows are refused,
// and no call of the store's failed.
func TestAnOutcomeThatIsNotPublishedIsSaid(t *testing.T) {
	b := newPackBench(t, 2)
	b.topic.failAuth = map[string]bool{"lease-001": true}
	for range 2 {
		if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || err == nil {
			t.Fatalf("done %v, %v", done, err)
		}
	}
	if want := []string{"auditor: publishing a pack's outcomes failed: other"}; !slices.Equal(b.lines, want) {
		t.Fatalf("said %q", b.lines)
	}
}

// The winners that are no settles have their work done beside the settles, and one
// with no boot binding is told of once, as its records are written.
func TestAPacksOtherWinnersAreWorkedBesideItsSettles(t *testing.T) {
	b, reaped := newPackBench(t, 1), sha256.Sum256([]byte("reap's"))
	b.pack.Winners = append(b.pack.Winners,
		store.Winner{AuthorizationID: "lease-refund", Kind: "refund", Work: json.RawMessage(`{"v":1}`)},
		store.Winner{AuthorizationID: "lease-reap", Kind: "reap", Charge: 4, Work: encoded(Work{V: 1, Digest: reaped[:]})})
	b.do(t, false)
	told := []string{AlertNoBootBinding + ": lease-refund"}
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-refund": 1}) || !slices.Equal(b.alerts, told) {
		t.Fatalf("wrote %v, told %v", got, b.alerts)
	}
	b.pending.staged["lease-reap"] = store.StagedRecord{AuthorizationID: "lease-reap", Digest: reaped[:], Body: []byte(`{"boot":"Ym9vdA=="}`)}
	b.do(t, true)
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-refund": 1, "lease-reap": 2}) ||
		!slices.Equal(b.alerts, told) || len(b.store.sent) != 1 {
		t.Fatalf("wrote %v, told %v, sent %v", got, b.alerts, b.store.sent)
	}
}

// The whole work of a pack on Spanner: the settles whose rows are marked are
// written from their staged records, the one that is not is left to Python, and
// the record comparer, which then reads every row, finds them as it finds
// Python's own.
func TestPendingWritesTheRowsOfAPackOnEmulator(t *testing.T) {
	v := newVectorDB(t, func(i int) bool { return i != 2 })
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
	// All but Python's own. Of those the monitor's has no benchmark, and one came
	// over async-v1, not the older wire.
	written := len(v.winners) - 1
	if got := p.settles.take(); got != (settleTally{written: written, unmarked: 1}) {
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
		"SELECT COUNT(*) FROM tr_operational_analytics_outbox":                                                     int64(written),
		"SELECT COUNT(*) FROM tr_analytics_outbox":                                                                 int64(written - 1),
		"SELECT COUNT(*) FROM tr_lease_quarantine":                                                                 0,
		"SELECT COUNT(*) FROM tr_lease_staged":                                                                     0,
		"SELECT COUNT(*) FROM tr_lease_record WHERE outcome='settled'":                                             int64(2 * len(v.winners)),
		`SELECT COUNT(*) FROM tr_gateway_authorization WHERE ARRAY_TO_STRING(settle_origins, ',') = 'older,drain'`: int64(written - 1),
	} {
		if got := one(sql); got != want {
			t.Errorf("%s: %d, want %d", sql, got, want)
		}
	}
}
