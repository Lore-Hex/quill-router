package auditor

import (
	"bytes"
	"cmp"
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

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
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
	// reading, if a test sets it, is called before the reservations are read, and
	// unread says why a read of some authorizations fails.
	reading func()
	unread  func(ids []string) error
	// settled are the settles whose rows were written, each time they were.
	settled []string
}

func (s *fakeSettles) ReadSettleAuthorizations(ctx context.Context, ids []string) (map[string]store.CompareAuthRow, error) {
	if s.unread != nil {
		if err := s.unread(ids); err != nil {
			return nil, err
		}
	}
	return s.ReadCompareAuthorizations(ctx, ids)
}

func (s *fakeSettles) ReadSettleReservations(ctx context.Context, ids []string) (map[string]store.CompareReservationRow, error) {
	if s.reading != nil {
		s.reading()
	}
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
		// The row's says of a stream that had no heartbeat that it had 0.
		unbeaten := func(payload string) string { return strings.Replace(payload, `"heartbeat_seq":0,`, "", 1) }
		if row := s.auths[w.Row]; row.Settled && row.FinalizationOutcome == text("settled") &&
			row.FinalizedCostMicrodollars.Int64 == w.Winner.Charge &&
			(row.LeaseMark.Valid && unbeaten(row.Payload.StringVal) == w.Payload || !row.LeaseMark.Valid && w.Unwritable != store.QuarantineNotItsRow) {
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
	row.Payload.StringVal = w.Payload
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
	ref := b.store.packs[0].Ref
	batch, err := b.writer.read(context.Background(), ref, winners, b.work)
	if err != nil {
		return err
	}
	return b.writer.send(context.Background(), ref, batch, b.work)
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
func (p pythonRows) python(t *testing.T, sealed string) (payload string, _ *store.SettleRows) {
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
	rows := &store.SettleRows{KeyHash: str(p.Authorize[1], "key_hash"),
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
	return marked(str(settled, "payload")), rows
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
			payload, want := python[vc.Name].python(t, sealedRow("lease-1", rec))
			want.Origins = []string{"older"}
			if got.Payload != payload || !reflect.DeepEqual(got.Rows, want) {
				t.Errorf("rows\n%s\n%s\nwant\n%s\n%s", got.Payload, encoded(got.Rows), payload, encoded(want))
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

// asWon settles the row of a settle as its lease and its record have it.
func (b *settleBench) asWon(t *testing.T, rec vectorRecord) {
	b.ended(t, rec, text("settled"), spanner.NullInt64{Int64: rec.Charge, Valid: true})
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
		r.GatewayRequestID, r.Payload.StringVal = nullable(rec.Authorization.GatewayRequestID), rec.Authorization.Payload
	})
	res := b.store.res[*rec.ReservationID]
	res.SettledUsageType = text(rec.UsageType)
	b.store.res[*rec.ReservationID] = res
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
	res := b.store.res[*rec.ReservationID]
	res.Settled, res.ActualMicro = true, spanner.NullInt64{Valid: true}
	b.store.res[*rec.ReservationID] = res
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
// marked one is held to is there alone, and the store is given the record's payload,
// to which it adds what the row says of its heartbeats, as here that it had none.
func TestSettleWriterAsksTheStoreWhetherItsOwnAreWritten(t *testing.T) {
	b := newSettleBench(t)
	rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.asWon(t, rec)
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
		r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) { p["heartbeat_seq"] = 0 })
	})
	if got := b.only(t); got.Rows != nil || got.Unwritable != store.QuarantineSettledOtherwise || got.Row != rec.AuthorizationID ||
		got.Payload != rec.Authorization.Payload {
		t.Errorf("given %+v", got)
	}
	if tally := b.writer.take(); tally != (settleTally{already: 1}) || len(b.alerts) != 0 || len(b.store.kept) != 0 || !b.work.rows["lease-1"] {
		t.Errorf("%+v, told %v, kept %v", tally, b.alerts, b.store.kept)
	}
}

// A row that ended as its lease has it, with a record that cannot say what its settle
// writes, is not found written: the store is told why.
func TestSettleWriterFindsNoRowWrittenByARecordThatDoesNotSay(t *testing.T) {
	for name, c := range map[string]struct {
		change func(map[string]any)
		diff   string
	}{
		"no version":      {func(r map[string]any) { delete(r, "v") }, "record.v"},
		"no payload":      {func(r map[string]any) { part(r, "authorization")["payload"] = "[]" }, "record.rows"},
		"a heartbeat's":   {func(r map[string]any) { part(r, "authorization")["payload"] = `{"heartbeat_seq":1}` }, "record.rows"},
		"no object":       {func(r map[string]any) { part(r, "authorization")["payload"] = "[]" }, "record.rows"},
		"nothing of it":   {func(r map[string]any) { r["authorization"] = nil }, "record.rows"},
		"a later version": {func(r map[string]any) { r["v"] = 2 }, "record.v"},
	} {
		b := newSettleBench(t)
		rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
		b.asWon(t, rec)
		b.store.write("lease-1", edited(t, b.store.body("lease-1"), c.change))
		got := b.only(t)
		if got.Rows != nil || got.Payload != "" || got.Unwritable != store.QuarantineUnreadable || len(b.alerts) != 1 ||
			!strings.HasSuffix(b.alerts[0], " diff="+c.diff) {
			t.Errorf("%s: given %+v, told %q", name, got, b.alerts)
		}
	}
}

// Nor are rows made of a record whose payload the store would not take: it would be
// refused with the whole batch each time.
func TestSettleWriterQuarantinesAPayloadThatNoRowIsWrittenWith(t *testing.T) {
	b := newSettleBench(t)
	b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) {
		part(r, "authorization")["payload"] = part(r, "authorization")["payload"].(string) + " "
	}))
	if got := b.only(t); got.Rows != nil || got.Payload != "" || got.Unwritable != store.QuarantineUnreadable {
		t.Errorf("given %+v", got)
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
		"its estimate, as another number":   {payload("estimated_microdollars", json.Number("0.0")), false, true},
		"its estimate, as another text":     {payload("estimated_microdollars", "0"), false, true},
		"no estimate":                       {payload("estimated_microdollars", nil), false, true},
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
			if c.settled {
				b.asWon(t, rec)
			}
			b.unmark(t, rec.AuthorizationID)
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

// An unmarked row whose envelope was sealed for another authorization is not
// left to Python: the ownership check quarantines it before python() runs.
func TestSettleWriterQuarantinesOtherRequestsUnmarkedRow(t *testing.T) {
	b := newSettleBench(t)
	rec := b.seed(t, "lease-1", loadFullRecordVectors(t)[0].Record)
	b.unmark(t, rec.AuthorizationID)
	b.row(rec.AuthorizationID, func(r *store.CompareAuthRow) {
		r.Payload.StringVal = edited(t, r.Payload.StringVal, func(p map[string]any) {
			p["fastpath_envelope"] = sealFor("lease-2", b.store.packs[0].Ref)
		})
	})
	if err := b.write(b.winners()); err != nil {
		t.Fatal(err)
	}
	if len(b.store.sent) != 1 || len(b.store.sent[0]) != 1 {
		t.Fatalf("another request's unmarked row was not quarantined: sent=%d tally=%+v", len(b.store.sent), b.writer.take())
	}
	got := b.store.sent[0][0]
	if got.Row != "" || got.Envelope != "" || got.Rows != nil || got.Unwritable != store.QuarantineNotItsRow {
		t.Fatalf("another request's unmarked row: given %+v", got)
	}
	want := AlertSettleQuarantined + ": lease-1 reason=record_not_its_rows diff=authorization.payload.fastpath_envelope"
	if !slices.Equal(b.alerts, []string{want}) {
		t.Fatalf("told %q, want %q", b.alerts, want)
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
		"a payload that is no row's": {func(t *testing.T, b *settleBench, _ vectorRecord) {
			b.store.write("lease-1", edited(t, b.store.body("lease-1"), func(r map[string]any) { part(r, "authorization")["payload"] = "[]" }))
		}, row + " reason=record_unreadable diff=record.rows", store.QuarantineUnreadable},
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
				inPayload(t, r, "authorization", lists)
				inPayload(t, r, "generation", lists)
			}))
		}, row + " reason=record_not_its_rows diff=record.generation.payload.gateway_request_id," +
			"record.authorization.payload.gateway_request_id,record.authorization.gateway_request_id,record.activity.payload", store.QuarantineNotItsRow},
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

// refuseAll is what a store that takes no settle's rows answers.
func refuseAll([]store.WonSettle) error { return status.Error(codes.InvalidArgument, "") }

// Of a write that Spanner refuses each settle is written by itself, in the same sweep:
// the one that is refused is then alone. It waits, is tried again, and holds up
// nothing. No one is told of it but by a line, once an hour: its pack is.
func TestASettleThatIsRefusedHoldsUpNoOther(t *testing.T) {
	for _, bad := range []error{
		status.Error(codes.InvalidArgument, secret), status.Error(codes.FailedPrecondition, secret), status.Error(codes.OutOfRange, secret),
		status.Error(codes.AlreadyExists, secret), store.LocalError{Err: errors.New(secret)},
	} {
		b := newPackBench(t, 8)
		b.refuse(bad, "lease-005")
		b.do(t, false)
		if rows := b.under().rows; !slices.Equal(b.sizes(), []int{8, 1, 1, 1, 1, 1, 1, 1, 1}) || len(rows) != 7 || rows["lease-005"] ||
			len(b.pending.wroteOf()) != 7 {
			t.Fatalf("%v: sent %v, finished with %v, wrote %v", bad, b.sizes(), rows, b.pending.wroteOf())
		}
		if tally := b.p.settles.take(); tally != (settleTally{written: 7, refused: 1}) {
			t.Errorf("%v: %+v", bad, tally)
		}
		line := "auditor: settle rows refused: gwa-005 lease_auth=lease-005 error=" + errorClass(bad)
		for _, c := range []struct {
			after time.Duration
			lines int
		}{{overdueAgain - 1, 1}, {1, 2}, {1, 2}} {
			b.store.sent = nil
			b.now = b.now.Add(c.after)
			if b.do(t, false); !slices.Equal(b.sizes(), []int{1}) || b.store.sent[0][0].Rows == nil || b.under().rows["lease-005"] {
				t.Fatalf("%v: sent %v", bad, b.sizes())
			}
			if tally := b.p.settles.take(); tally != (settleTally{refused: 1}) || len(b.alerts) != 0 ||
				!slices.Equal(b.refusals(), slices.Repeat([]string{line}, c.lines)) {
				t.Errorf("%v: %+v, told %q, said %q", bad, tally, b.alerts, b.lines)
			}
		}
		// Once Spanner takes its rows it is as any other.
		b.store.fail = nil
		if b.do(t, true); b.p.settles.take() != (settleTally{written: 1}) {
			t.Errorf("%v: sent %v", bad, b.sizes())
		}
	}
}

// One that is quarantined for a reason of its own keeps that reason while the
// store refuses it too, and waits.
func TestASettleThatIsRefusedKeepsItsReason(t *testing.T) {
	b := newPackBench(t, 2)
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
		if b.do(t, false); b.under().rows["lease-000"] || !b.under().rows["lease-001"] {
			t.Fatalf("finished with %v", b.under().rows)
		}
	}
	for _, won := range b.store.sent {
		if w := won[0]; w.Unwritable != "" && w.Unwritable != store.QuarantineRowMissing {
			t.Errorf("sent with the reason %s", w.Unwritable)
		}
	}
	if tally := b.p.settles.take(); tally != (settleTally{written: 1, refused: 3}) || len(b.alerts) != 0 {
		t.Errorf("%+v, told %q", tally, b.alerts)
	}
}

// A pack whose every settle is refused has no more than so many refused in a sweep,
// and each has its turn before any has another: none waits for what waits with it.
func TestNoMoreIsRefusedInASweepThanMayBe(t *testing.T) {
	const n = 2*maxRefused + 3
	b := newPackBench(t, n)
	b.store.fail = refuseAll
	alone := map[string]int{}
	for sweep, want := range []int{maxRefused - 1, maxRefused, maxRefused, maxRefused} {
		b.store.sent = nil
		b.do(t, false)
		if len(b.store.sent) != maxRefused || b.p.settles.take() != (settleTally{refused: n}) {
			t.Fatalf("sweep %d sent %v", sweep, b.sizes())
		}
		for _, won := range b.store.sent {
			if len(won) == 1 {
				alone[won[0].Winner.AuthorizationID]++
				want--
			}
		}
		if want != 0 {
			t.Errorf("sweep %d sent %v", sweep, b.sizes())
		}
		fewest, most := n, 0
		for _, w := range b.pack.Winners {
			fewest, most = min(fewest, alone[w.AuthorizationID]), max(most, alone[w.AuthorizationID])
		}
		if most > fewest+1 {
			t.Errorf("after sweep %d one was tried %d times and another %d", sweep, most, fewest)
		}
	}
	if said := b.refusals(); len(said) != n || len(slices.Compact(slices.Sorted(slices.Values(said)))) != n {
		t.Errorf("said %q", b.lines)
	}
}

// However many of a pack are refused, and whichever, and however long their records
// are, each of the others is written after a few sweeps, and none that is refused is
// taken for done.
func TestEverySettleThatCanBeWrittenIs(t *testing.T) {
	defer func(was int) { groupBytes = was }(groupBytes)
	const n = store.MaxSettleWinners + 10
	for name, bad := range map[string]func(i int) bool{
		"the first fifty":  func(i int) bool { return i < 50 },
		"every other":      func(i int) bool { return i%2 == 0 },
		"all but the last": func(i int) bool { return i < n-1 },
	} {
		for _, groupBytes = range []int{store.MaxSettleBytes, 1} {
			b := newPackBench(t, n)
			var refused []string
			for i := range n {
				if bad(i) {
					refused = append(refused, fmt.Sprintf("lease-%03d", i))
				}
			}
			b.refuse(status.Error(codes.OutOfRange, ""), refused...)
			written, sweeps := 0, 0
			for ; written < n-len(refused); sweeps++ {
				if sweeps > len(refused)/(maxRefused-1)+1 {
					t.Fatalf("%s: %d written after %d sweeps", name, written, sweeps)
				}
				b.do(t, false)
				tally := b.p.settles.take()
				if written += int(tally.written); written+int(tally.refused) > n || len(b.under().rows) != written {
					t.Fatalf("%s: %d written, %d finished with, %+v", name, written, len(b.under().rows), tally)
				}
			}
			if written != n-len(refused) || len(b.alerts) != 0 || len(b.pending.wroteOf()) != written {
				t.Errorf("%s: %d written, told %q", name, written, b.alerts)
			}
		}
	}
}

// refusals are the lines that name a settle whose rows were refused.
func (b *settleBench) refusals() (out []string) {
	for _, line := range b.lines {
		if strings.HasPrefix(line, "auditor: settle rows refused: ") {
			out = append(out, line)
		}
	}
	return out
}

// evenly has all the staged records as long as the longest, and says how long.
func (b *packBench) evenly() (size int) {
	for _, r := range b.pending.staged {
		size = max(size, len(r.Body))
	}
	for id := range b.pending.staged {
		b.longer(id, size)
	}
	return size
}

// longer has a winner's record, which it won with, of size bytes.
func (b *packBench) longer(id string, size int) {
	r := b.pending.staged[id]
	r.Body = append(slices.Clone(r.Body), bytes.Repeat([]byte(" "), size-len(r.Body))...)
	digest := sha256.Sum256(r.Body)
	r.Digest = digest[:]
	b.pending.staged[id] = r
	for i, w := range b.pack.Winners {
		if w.AuthorizationID == id {
			b.pack.Winners[i].Work = wonWork(r.Body, compareBegan, "older")
		}
	}
}

// A failure that says nothing of any settle ends the sweep: a store that cannot be
// reached is not asked again. Each settle that was in the write is written by itself
// from then on, after the others, since the failure can be one settle's all the same.
func TestAWriteThatFailsEndsTheSweep(t *testing.T) {
	defer func(was int) { groupBytes = was }(groupBytes)
	for _, err := range []error{
		status.Error(codes.Unavailable, ""), status.Error(codes.DeadlineExceeded, ""), status.Error(codes.Canceled, ""),
		status.Error(codes.Aborted, ""), status.Error(codes.ResourceExhausted, ""), status.Error(codes.Internal, ""),
		status.Error(codes.NotFound, ""), status.Error(codes.PermissionDenied, ""), errors.New("anything else"),
		fmt.Errorf("a call: %w", context.DeadlineExceeded), context.Canceled,
	} {
		b := newPackBench(t, 6)
		groupBytes = 3 * b.evenly()
		b.refuse(err, "lease-001")
		if done, got := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(got, err) ||
			!slices.Equal(b.sizes(), []int{3}) || len(b.refusals()) != 0 {
			t.Fatalf("%v: done %v, %v, sent %v, said %q", err, done, got, b.sizes(), b.lines)
		}
		if tally := b.p.settles.take(); tally != (settleTally{refused: 3}) {
			t.Errorf("%v: %+v", err, tally)
		}
		for _, want := range [][]int{{3, 1, 1}, {1, 1}} {
			b.store.sent = nil
			if done, got := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(got, err) || !slices.Equal(b.sizes(), want) {
				t.Fatalf("%v: done %v, %v, sent %v, want %v", err, done, got, b.sizes(), want)
			}
			if want[0] == 1 && b.store.sent[1][0].Winner.AuthorizationID != "lease-001" {
				t.Errorf("%v: the one that failed was not the last", err)
			}
		}
		if rows := b.under().rows; len(rows) != 5 || rows["lease-001"] || len(b.refusals()) != 0 {
			t.Errorf("%v: finished with %v, said %q", err, rows, b.lines)
		}
	}
	// One that came as the process stops says nothing of its settles, and is no refusal.
	b := newPackBench(t, 4)
	ctx, stop := context.WithCancel(context.Background())
	bad := status.Error(codes.InvalidArgument, "")
	b.store.fail = func([]store.WonSettle) error { stop(); return bad }
	if done, got := b.p.Do(ctx, b.ref, b.pack); done || !errors.Is(got, bad) || len(b.store.sent) != 1 || len(b.under().failed) != 0 {
		t.Errorf("done %v, %v, sent %v, waits %v", done, got, b.sizes(), b.under().failed)
	}
}

// A read that fails says nothing of a settle's rows: nothing was refused, and once reads
// succeed again the settles are soon written in as large groups as before.
func TestReadsThatFailLeaveNoSettleByItself(t *testing.T) {
	bad := status.Error(codes.Unavailable, "")
	for name, unread := range map[string]func(*packBench, func([]string) error){
		"the records": func(b *packBench, f func([]string) error) { b.pending.unread = f },
		"the rows":    func(b *packBench, f func([]string) error) { b.store.unread = f },
	} {
		b := newPackBench(t, 20)
		unread(b, func([]string) error { return bad })
		for range 2 {
			if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(err, bad) || len(b.store.sent) != 0 ||
				b.p.settles.take() != (settleTally{}) || len(b.refusals()) != 0 {
				t.Fatalf("%s: done %v, %v, sent %v, said %q", name, done, err, b.sizes(), b.lines)
			}
		}
		// They are as soon if their outcomes cannot be published yet.
		unread(b, nil)
		b.topic.failAuth = map[string]bool{"lease-000": true}
		if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || err == nil ||
			!slices.Equal(b.sizes(), []int{5, 10, 5}) || len(b.store.settled) != 20 {
			t.Errorf("%s: done %v, %v, sent %v", name, done, err, b.sizes())
		}
	}
	// And so are those that have no rows read.
	b := newPackBench(t, 20)
	for i := range b.pack.Winners {
		b.pack.Winners[i].Kind, b.pack.Winners[i].Work = "reap", encoded(Work{V: 1, Digest: b.digest(i)})
	}
	b.pending.unread = func([]string) error { return bad }
	for range 2 {
		if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(err, bad) {
			t.Fatalf("done %v, %v", done, err)
		}
	}
	b.pending.read, b.pending.unread = nil, nil
	b.do(t, true)
	var sizes []int
	for _, ids := range b.pending.read {
		sizes = append(sizes, len(ids))
	}
	if !slices.Equal(sizes, []int{5, 10, 5}) {
		t.Errorf("read %v", sizes)
	}
}

// One whose read always fails among others is found, and holds them up no longer.
func TestASettleWhoseReadAlwaysFailsIsFoundInItsGroup(t *testing.T) {
	bad := status.Error(codes.DeadlineExceeded, "")
	for name, unread := range map[string]func(*packBench, func([]string) error){
		"its record": func(b *packBench, f func([]string) error) { b.pending.unread = f },
		"its row":    func(b *packBench, f func([]string) error) { b.store.unread = f },
	} {
		b := newPackBench(t, 9)
		unread(b, func(ids []string) error {
			if slices.ContainsFunc(ids, func(id string) bool { return strings.HasSuffix(id, "-001") }) {
				return bad
			}
			return nil
		})
		// Nine, four and two with it, the first by itself, it by itself, and the rest.
		for sweep, want := range [][]int{nil, nil, nil, {1}, nil, {7}} {
			b.store.sent = nil
			if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(err, bad) || !slices.Equal(b.sizes(), want) {
				t.Errorf("%s, sweep %d: done %v, %v, sent %v, want %v", name, sweep, done, err, b.sizes(), want)
			}
		}
		if rows := b.under().rows; len(rows) != 8 || rows["lease-001"] {
			t.Errorf("%s: finished with %v", name, rows)
		}
	}
}

// Nor do others that are read before it each time and whose records are late, or whose
// outcomes are not published, keep it from being found.
func TestWhatWaitsBeforeItKeepsNoSettleFromBeingFound(t *testing.T) {
	bad := status.Error(codes.DeadlineExceeded, "")
	for name, c := range map[string]struct {
		waits  func(*packBench)
		unread func(*packBench, func([]string) error)
		rows   int
	}{
		"late, its record": {func(b *packBench) { delete(b.pending.staged, "lease-000") },
			func(b *packBench, f func([]string) error) { b.pending.unread = f }, 1},
		"late, its row": {func(b *packBench) { delete(b.pending.staged, "lease-000") },
			func(b *packBench, f func([]string) error) { b.store.unread = f }, 1},
		"not written, its record": {func(b *packBench) { b.pending.failWrite, b.pending.writes = errStopped, 0 },
			func(b *packBench, f func([]string) error) { b.pending.unread = f }, 2},
		"not published, its record": {func(b *packBench) { b.topic.failAuth = map[string]bool{"lease-000": true} },
			func(b *packBench, f func([]string) error) { b.pending.unread = f }, 2},
	} {
		// What is read together with it fails, and what is read without it does not.
		for with, always := range map[string]bool{"by itself": true, "with another": false} {
			b := newPackBench(t, 4)
			// One is finished before any read fails.
			staged := maps.Clone(b.pending.staged)
			maps.DeleteFunc(b.pending.staged, func(id string, _ store.StagedRecord) bool { return id != "lease-003" })
			if b.do(t, false); !b.under().done["lease-003"] {
				t.Fatalf("%s, %s: nothing is finished", name, with)
			}
			b.pending.staged = staged
			c.waits(b)
			c.unread(b, func(ids []string) error {
				if (always || len(ids) > 1) && slices.ContainsFunc(ids, func(id string) bool { return strings.HasSuffix(id, "-001") }) {
					return bad
				}
				return nil
			})
			want := c.rows + 1
			if !always {
				want++
			}
			for range 8 {
				if done, _ := b.p.Do(context.Background(), b.ref, b.pack); done {
					t.Fatalf("%s, %s: done", name, with)
				}
			}
			if rows := b.under().rows; len(rows) != want || !rows["lease-002"] || rows["lease-001"] == always {
				t.Errorf("%s, %s: finished with %v", name, with, rows)
			}
		}
	}
}

// Nor are those that only wait for their records read one by one for longer than a
// sweep after a read that failed: not though nothing is finished of any, nor though
// the write of one that does not wait fails each time.
func TestWinnersThatWaitAreReadTogetherAgain(t *testing.T) {
	bad := status.Error(codes.Unavailable, "")
	for name, c := range map[string]struct {
		staged bool
		fails  []error
		read   []int
	}{
		"none is staged":       {false, []error{bad, bad, nil, nil}, []int{4, 2, 1, 1, 1, 1, 4}},
		"the last is not sent": {true, []error{bad, bad, bad, bad}, []int{4, 2, 1, 1, 1, 1, 3, 1}},
	} {
		b := newPackBench(t, 4)
		maps.DeleteFunc(b.pending.staged, func(id string, _ store.StagedRecord) bool { return id != "lease-003" || !c.staged })
		b.store.fail = func([]store.WonSettle) error { return bad }
		for sweep, want := range c.fails {
			b.pending.unread = func(ids []string) error {
				if sweep < 2 && len(ids) > 1 {
					return bad
				}
				return nil
			}
			if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(err, want) {
				t.Fatalf("%s: done %v, %v, want %v", name, done, err, want)
			}
		}
		var sizes []int
		for _, ids := range b.pending.read {
			sizes = append(sizes, len(ids))
		}
		if !slices.Equal(sizes, c.read) {
			t.Errorf("%s: read %v, want %v", name, sizes, c.read)
		}
	}
}

// A reap's record that Spanner does not give is told of as that, and as no settle.
func TestAReapWhoseRecordIsRefusedIsNoSettle(t *testing.T) {
	b := newPackBench(t, 2)
	b.pack.Winners[0].Kind, b.pack.Winners[0].Work = "reap", encoded(Work{V: 1, Digest: b.digest(0)})
	b.pending.unread = func(ids []string) error {
		if slices.Contains(ids, "lease-000") {
			return status.Error(codes.InvalidArgument, "")
		}
		return nil
	}
	if b.do(t, false); b.p.settles.take() != (settleTally{written: 1}) || len(b.refusals()) != 0 ||
		!slices.Contains(b.lines, "auditor: a staged record refused: lease-000 error=InvalidArgument") {
		t.Errorf("said %q", b.lines)
	}
}

// What is refused of a group is that of the settles in it whose rows are to be written:
// a refund has its records written once, and a settle whose record is not staged only
// waits for that.
func TestWhatIsRefusedOfAGroupIsNotItsOthers(t *testing.T) {
	bad := status.Error(codes.InvalidArgument, "")
	for name, refuse := range map[string]func(*packBench){
		"the write": func(b *packBench) { b.refuse(bad, "lease-001") },
		"the read": func(b *packBench) {
			b.store.unread = func(ids []string) error {
				if slices.Contains(ids, "gwa-001") {
					return bad
				}
				return nil
			}
		},
	} {
		b, alone := newPackBench(t, 4), 1
		if refuse(b); name == "the read" {
			alone = 2 // the one that only waits was in it too
		}
		delete(b.pending.staged, "lease-003")
		b.pack.Winners = append(b.pack.Winners, store.Winner{AuthorizationID: "lease-refund", Kind: "refund", Work: json.RawMessage(`{"v":1}`)})
		for range 2 {
			b.do(t, false)
			if tally := b.p.settles.take(); tally.refused != alone {
				t.Errorf("%s: %+v", name, tally)
			}
		}
		if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 1, "lease-002": 1, "lease-refund": 1}) {
			t.Errorf("%s: wrote %v", name, got)
		}
	}
}

// One whose record or row can never be read, alone or with others, has no more turns
// than any other that waits.
func TestASettleThatCannotBeReadHoldsUpNoOther(t *testing.T) {
	for name, unread := range map[string]func(*packBench, func([]string) error){
		"its record": func(b *packBench, f func([]string) error) { b.pending.unread = f },
		"its row":    func(b *packBench, f func([]string) error) { b.store.unread = f },
	} {
		for _, bad := range []error{status.Error(codes.InvalidArgument, secret), status.Error(codes.DeadlineExceeded, secret)} {
			b := newPackBench(t, 4)
			// Each is to be worked by itself.
			b.store.fail = refuseAll
			b.do(t, false)
			b.store.fail, b.store.sent, b.lines = nil, nil, nil
			b.p.settles.take()
			unread(b, func(ids []string) error {
				if strings.HasSuffix(ids[0], "-001") {
					return bad
				}
				return nil
			})
			for range 2 {
				if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || refused(bad) != (err == nil) {
					t.Fatalf("%s, %v: done %v, %v", name, bad, done, err)
				}
			}
			// The first time that it fails otherwise than by itself it ends the sweep.
			waited := 2
			if !refused(bad) {
				waited = 3 + 1
			}
			if rows, tally := b.under().rows, b.p.settles.take(); len(rows) != 3 || rows["lease-001"] ||
				tally != (settleTally{written: 3, refused: waited}) {
				t.Errorf("%s, %v: finished with %v, %+v", name, bad, rows, tally)
			}
		}
		// In a group it is found by itself, in the same sweep, and named.
		b := newPackBench(t, 4)
		unread(b, func(ids []string) error {
			if slices.ContainsFunc(ids, func(id string) bool { return strings.HasSuffix(id, "-001") }) {
				return status.Error(codes.InvalidArgument, secret)
			}
			return nil
		})
		b.do(t, false)
		if rows := b.under().rows; len(rows) != 3 || rows["lease-001"] || !slices.Equal(b.sizes(), []int{1, 1, 1}) || len(b.pending.wroteOf()) != 3 ||
			!slices.Equal(b.refusals(), []string{"auditor: settle rows refused: lease-001 error=InvalidArgument"}) {
			t.Errorf("%s: finished with %v, sent %v, said %q", name, rows, b.sizes(), b.lines)
		}
	}
}

// The records and outcomes of one group that cannot be written are in no way of the
// rows of the next.
func TestAGroupsRowsWaitForNoOthersRecords(t *testing.T) {
	defer func(was int) { groupBytes = was }(groupBytes)
	groupBytes = 1
	for name, fail := range map[string]func(*packBench){
		"records":  func(b *packBench) { b.pending.failWrite = errStopped },
		"outcomes": func(b *packBench) { b.topic.failAuth = map[string]bool{"lease-000": true} },
	} {
		b := newPackBench(t, 3)
		fail(b)
		if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || err == nil || !slices.Equal(b.sizes(), []int{1, 1, 1}) ||
			len(b.under().rows) != 3 || len(b.under().done) != 0 {
			t.Errorf("%s: done %v, %v, sent %v, finished with %v", name, done, err, b.sizes(), b.under())
		}
		// Nor is the record read again for its rows' sake once they are written.
		b.pending.read = nil
		if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || err == nil || len(b.store.sent) != 3 ||
			!reflect.DeepEqual(b.pending.read, [][]string{{"lease-000", "lease-001", "lease-002"}}) {
			t.Errorf("%s: done %v, %v, sent %v, read %v", name, done, err, b.sizes(), b.pending.read)
		}
		b.pending.failWrite, b.topic.failAuth = nil, nil
		if b.do(t, true); len(b.store.sent) != 3 || len(b.pending.wroteOf()) != 3 {
			t.Errorf("%s: sent %v, wrote %v", name, b.sizes(), b.pending.wroteOf())
		}
	}
}

// Nor is one read again by itself whose rows a refused group had finished with, when
// its records could not be written then either.
func TestARefusedGroupReadsNoRecordForRecordsThatWait(t *testing.T) {
	defer func(was int) { groupBytes = was }(groupBytes)
	b := newPackBench(t, 6)
	groupBytes = 3 * b.evenly()
	b.unmark(t, "gwa-003")
	b.unmark(t, "gwa-004")
	b.topic.failAuth = map[string]bool{"lease-000": true}
	group := 0
	b.store.reading = func() {
		b.store.keyErr = nil
		if group++; group == 2 {
			b.store.keyErr = status.Error(codes.InvalidArgument, "")
		}
	}
	done, err := b.p.Do(context.Background(), b.ref, b.pack)
	if want := [][]string{{"lease-000", "lease-001", "lease-002", "lease-003", "lease-004", "lease-005"},
		{"lease-003", "lease-004", "lease-005"}, {"lease-005"}}; done || err == nil || !reflect.DeepEqual(b.pending.read, want) {
		t.Errorf("done %v, %v, read %v", done, err, b.pending.read)
	}
	if len(b.under().rows) != 6 || !slices.Equal(b.sizes(), []int{3, 1}) {
		t.Errorf("finished with %v, sent %v", b.under().rows, b.sizes())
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
	// failMark is what marking the pack done fails with, and unread says why a read
	// of some winners' records fails.
	failMark error
	unread   func(ids []string) error
	dropped  []string
}

func (s *stagedSome) ReadStagedUpTo(_ context.Context, size int, keys ...store.StagedKey) ([]store.StagedRecord, bool, error) {
	var out []store.StagedRecord
	var asked []string
	for _, k := range keys {
		asked = append(asked, k.AuthorizationID)
	}
	s.read = append(s.read, asked)
	if s.unread != nil {
		if err := s.unread(asked); err != nil {
			return nil, false, err
		}
	}
	// In the order of the table's key, as Spanner gives them.
	for _, k := range slices.SortedFunc(slices.Values(keys), func(a, b store.StagedKey) int {
		return cmp.Compare(a.AuthorizationID, b.AuthorizationID)
	}) {
		if r, has := s.staged[k.AuthorizationID]; has && string(r.Digest) == string(k.Digest) {
			if size -= len(r.Body); size < 0 && len(out) > 0 {
				return out, true, nil
			}
			out = append(out, r)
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
	if s.failMark != nil {
		return false, s.failMark
	}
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
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 1, "lease-002": 1}) || len(b.topic.sent) != 2 {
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
	if len(b.pending.marked) != 0 || len(b.topic.sent) != 2 || len(b.pending.wrote) != 2 {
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
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 1, "lease-001": 1, "lease-002": 1}) ||
		!slices.Equal(b.pending.marked, []int64{9}) || len(b.alerts) != 0 ||
		!slices.Equal(b.pending.dropped, []string{"lease-000", "lease-001", "lease-002"}) {
		t.Fatalf("wrote %v, marked %v, told %v, dropped %v", got, b.pending.marked, b.alerts, b.pending.dropped)
	}
	if got := b.p.settles.take(); got != (settleTally{written: 3, refused: 2}) {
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
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 1, "lease-002": 1}) ||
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
			if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 1, "lease-002": 1}) ||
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
	wrote, want := map[string]string{}, map[string]string{}
	for _, r := range b.pending.wrote {
		wrote[r.AuthorizationID] += r.Kind + " "
	}
	for _, w := range b.pack.Winners {
		if want[w.AuthorizationID] = "generation"; w.Kind == "refund" {
			want[w.AuthorizationID] = "disposition"
		}
		// Of one kind, however often a member that stopped had written it.
		if of := strings.Fields(wrote[w.AuthorizationID]); len(of) == 0 || len(slices.Compact(of)) != 1 || of[0] != want[w.AuthorizationID] {
			t.Errorf("the records of %s: %v, want %s", w.AuthorizationID, of, want[w.AuthorizationID])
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
	for _, reads := range []bool{false, true} {
		twoMembersAtAPack(t, reads)
	}
}

// twoMembersAtAPack has the second do all of it as the first is to write its rows, or
// between its reads of them: it has then read an open row and the rest as settled.
func twoMembersAtAPack(t *testing.T, reads bool) {
	b := mixedPack(t)
	second, err := NewPending(PendingConfig{Store: b.pending, Records: b.topic, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(subject, what string) { b.alerts = append(b.alerts, what+": "+subject) }, Settles: &SettleRowsConfig{Store: b.store, Open: openTest}})
	if err != nil {
		t.Fatal(err)
	}
	meanwhile := func() {
		b.store.fail, b.store.reading = nil, nil
		if done, err := second.Do(context.Background(), b.ref, b.pack); !done || err != nil {
			t.Errorf("done %v, %v", done, err)
		}
	}
	if reads {
		b.store.reading = meanwhile
	} else {
		b.store.fail = func([]store.WonSettle) error { meanwhile(); return nil }
	}
	b.do(t, true)
	b.ended(t)
	if got := b.p.settles.take(); got != (settleTally{already: 2, unmarked: 1, quarantined: 1}) {
		t.Errorf("reads %v: %+v", reads, got)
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

// A pack is worked in groups, none of which is of more winners or more bytes than a
// write takes, but for one record alone. Each winner is in one, also where the read
// ended before it, and a late one holds up no other.
func TestAPackIsWorkedInGroups(t *testing.T) {
	defer func(was int) { groupBytes = was }(groupBytes)
	for name, c := range map[string]struct {
		n     int
		bytes func(of int) int
		long  []int
		want  []int
	}{
		"of many winners":            {2*store.MaxSettleWinners + 33, func(int) int { return store.MaxSettleBytes }, nil, []int{store.MaxSettleWinners, store.MaxSettleWinners, 33}},
		"of two records' bytes":      {7, func(of int) int { return 2 * of }, nil, []int{2, 2, 2, 1}},
		"of one byte less":           {3, func(of int) int { return 2*of - 1 }, nil, []int{1, 1, 1}},
		"of a long one that is last": {4, func(of int) int { return 3 * of }, []int{3}, []int{3, 1}},
		"of a long one amid others":  {4, func(of int) int { return 3 * of }, []int{1}, []int{1, 1, 2}},
	} {
		b := newPackBench(t, c.n)
		groupBytes = c.bytes(b.evenly())
		for _, i := range c.long {
			b.longer(fmt.Sprintf("lease-%03d", i), groupBytes+1)
		}
		b.do(t, true)
		if !slices.Equal(b.sizes(), c.want) || len(b.pending.wroteOf()) != c.n || b.p.settles.take() != (settleTally{written: c.n}) {
			t.Errorf("%s: sent batches of %v, want %v, wrote %v, told %q", name, b.sizes(), c.want, b.pending.wroteOf(), b.alerts)
		}
	}
	b := newPackBench(t, 7)
	groupBytes = 2 * b.evenly()
	delete(b.pending.staged, "lease-003")
	if b.do(t, false); !slices.Equal(b.sizes(), []int{2, 2, 2}) || len(b.pending.wroteOf()) != 6 || len(b.store.settled) != 6 {
		t.Errorf("sent batches of %v, wrote %v", b.sizes(), b.pending.wroteOf())
	}
	if b.do(t, false); len(b.store.sent) != 3 || !slices.Equal(b.pending.read[len(b.pending.read)-1], []string{"lease-003"}) {
		t.Errorf("sent %v, read %v", b.sizes(), b.pending.read)
	}
}

// Each winner is done once its own records are written, whatever becomes of a later
// batch of the group's: none is written or told of again.
func TestAWinnerIsDoneOnceItsOwnRecordsAre(t *testing.T) {
	defer func(was int) { recordBatch.rows = was }(recordBatch.rows)
	recordBatch.rows = 1
	b := newPackBench(t, 4)
	for i := range b.pack.Winners {
		id := b.pack.Winners[i].AuthorizationID
		staged := b.pending.staged[id]
		staged.Body = []byte(fmt.Sprintf(`{"n":%d}`, i))
		sum := sha256.Sum256(staged.Body)
		staged.Digest = sum[:]
		b.pending.staged[id] = staged
		b.pack.Winners[i].Kind, b.pack.Winners[i].Work = "reap", encoded(Work{V: 1, Digest: sum[:]})
	}
	told := func(ids ...int) (out []string) {
		for _, i := range ids {
			out = append(out, fmt.Sprintf("%s: lease-%03d", AlertNoBootBinding, i))
		}
		return out
	}
	// The first batch is the first winner's record alone.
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
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 1, "lease-001": 1, "lease-002": 1, "lease-003": 1}) {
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
	// Nobody is told of until each record is written, and then each is.
	b.pending.failWrite, b.pending.writes = errStopped, 1
	if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(err, errStopped) || len(b.alerts) != 0 {
		t.Fatalf("done %v, %v, told %q", done, err, b.alerts)
	}
	b.pending.failWrite, b.pending.failMark = nil, errStopped
	for range 2 {
		if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(err, errStopped) ||
			!slices.Equal(b.alerts, []string{AlertNoBootBinding + ": lease-000", AlertNoBootBinding + ": lease-001"}) {
			t.Fatalf("done %v, %v, told %q", done, err, b.alerts)
		}
	}
	b.pending.failMark = nil
	if b.do(t, true); len(b.alerts) != 2 {
		t.Fatalf("told %q", b.alerts)
	}
}

// With no settle writer a sweep writes every record of its pack again, so only who was
// told of is kept between two.
func TestWithNoSettleWriterOnlyWhoWasToldOfIsKept(t *testing.T) {
	b := newPackBench(t, 3)
	b.p.settles = nil
	for i, work := range []Work{{V: 1, Boot: []byte("boot")}, {V: 1}, {V: 1}} {
		b.pack.Winners[i].Kind, b.pack.Winners[i].Work = "refund", encoded(work)
	}
	b.pending.failMark = errStopped
	if done, err := b.p.Do(context.Background(), b.ref, b.pack); done || !errors.Is(err, errStopped) ||
		!maps.Equal(b.under().done, map[string]bool{"lease-001": true, "lease-002": true}) {
		t.Fatalf("done %v, %v, kept %v", done, err, b.under().done)
	}
}

// A pack that waits for the record topic says why: no settle's rows are refused,
// and no call of the store's failed.
func TestAnOutcomeThatIsNotPublishedIsSaid(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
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
	})
}

// With no settle writer the error is all there is, as it was before there was one, and
// as the process stops it is no failure of the topic's.
func TestAnOutcomeThatIsNotPublishedIsSaidOfAPackThatWaitsForIt(t *testing.T) {
	for _, stops := range []bool{false, true} {
		b := newPackBench(t, 1)
		ctx, stop := context.WithCancel(context.Background())
		defer stop()
		b.topic.failAuth = map[string]bool{"lease-000": true}
		if stops {
			b.store.reading = stop
		} else {
			b.p.settles = nil
			b.pack.Winners[0].Kind, b.pack.Winners[0].Work = "refund", json.RawMessage(`{"v":1}`)
		}
		if done, err := b.p.Do(ctx, b.ref, b.pack); done || err == nil || errorClass(err) != "other" || len(b.lines) != 0 {
			t.Errorf("stops %v: done %v, %v, said %q", stops, done, err, b.lines)
		}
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
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 1, "lease-refund": 1}) || !slices.Equal(b.alerts, told) {
		t.Fatalf("wrote %v, told %v", got, b.alerts)
	}
	b.pending.staged["lease-reap"] = store.StagedRecord{AuthorizationID: "lease-reap", Digest: reaped[:], Body: []byte(`{"boot":"Ym9vdA=="}`)}
	b.do(t, true)
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 1, "lease-refund": 1, "lease-reap": 1}) ||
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
		"SELECT COUNT(*) FROM tr_lease_record WHERE outcome='settled'":                                             int64(len(v.winners)),
		`SELECT COUNT(*) FROM tr_gateway_authorization WHERE ARRAY_TO_STRING(settle_origins, ',') = 'older,drain'`: int64(written - 1),
	} {
		if got := one(sql); got != want {
			t.Errorf("%s: %d, want %d", sql, got, want)
		}
	}
}
