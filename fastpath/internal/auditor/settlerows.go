package auditor

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"sync"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"

	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// SettleRowStore is what the settle writer reads and writes in Spanner;
// *store.Store has it.
type SettleRowStore interface {
	ReadSettleAuthorizations(ctx context.Context, ids []string) (map[string]store.CompareAuthRow, error)
	ReadSettleReservations(ctx context.Context, ids []string) (map[string]store.CompareReservationRow, error)
	ReadSettleGenerations(ctx context.Context, ids []string) (map[string]store.CompareGenerationRow, error)
	ReadKeyUsageShards(ctx context.Context, keyHashes []string) (map[string]int64, error)
	WriteSettles(ctx context.Context, won []store.WonSettle) (store.SettleWrites, error)
}

// SettleRowsConfig is the settle writer's.
type SettleRowsConfig struct {
	Store SettleRowStore
	// Open opens the envelope sealed on an authorization's row, with the fleet's
	// key and those it still accepts (CompareConfig.Open).
	Open func(sealed string) (SealedHold, bool)
}

// settleWriter writes the rows of the settles that a lease says won and whose
// authorization is marked (docs/design/fast-admission-terminals.md, sections
// 4.3 and 4.4): the rows Python writes for every other. The settle's full
// record is those rows, as Python sends it. The writer holds it, the row it
// finds and that row's reservation to the same rules as the record comparer
// holds a settle to, before it writes anything, and then writes each batch in
// one transaction (store.WriteSettles), which checks again what could have
// changed since. A settle that breaks a rule is never written: it goes to
// tr_lease_quarantine with the reason, and a person is told.
type settleWriter struct {
	store SettleRowStore
	open  func(string) (SealedHold, bool)
	alert func(subject, what string)

	mu    sync.Mutex
	tally settleTally
}

// settleTally is what the writer did since its last line.
type settleTally struct {
	written, already, unmarked, quarantined int
	// missed is the key usage whose shard had no row, and unbooked the part of
	// it on keys that have no row left.
	missed, unbooked int64
}

func newSettleWriter(cfg SettleRowsConfig, b bound, alert func(subject, what string)) (*settleWriter, error) {
	if cfg.Store == nil || cfg.Open == nil {
		return nil, errors.New("auditor: the settle writer needs a store and the fleet's envelope keys")
	}
	return &settleWriter{store: boundSettleRowStore{s: cfg.Store, bound: b}, open: cfg.Open, alert: alert}, nil
}

// take gives the tally, and starts it again.
func (w *settleWriter) take() settleTally {
	w.mu.Lock()
	defer w.mu.Unlock()
	t := w.tally
	w.tally = settleTally{}
	return t
}

// wonSettle is a settle under way through the writer.
type wonSettle struct {
	*winnerWork
	s    packSettle
	read readRecord
	// id is its authorization row's, where a record or a row says so.
	id string
	c  *settleCompare
	// reason is why it cannot be written, with the names of what was wrong.
	reason string
	names  []string
	rows   *store.SettleRows
}

// write writes the rows of a pack's settles whose records are staged. Without
// an error it has finished with each: it has written it, or found it written,
// left it to Python, or quarantined it. done has those it finished with before,
// by the lease's id, and gains those it does now, so a pack that waits for
// another's record writes none of them again. One that fails holds up no other.
func (w *settleWriter) write(ctx context.Context, ref store.LeaseRef, winners []winnerWork, done map[string]bool) error {
	var todo []*winnerWork
	for i := range winners {
		if w := &winners[i]; w.Kind == "settle" && w.found && !done[w.AuthorizationID] {
			todo = append(todo, w)
		}
	}
	var failed error
	for batch := range slices.Chunk(todo, store.MaxSettleWinners) {
		if failed = errors.Join(failed, w.batch(ctx, ref, batch, done)); ctx.Err() != nil {
			return ctx.Err()
		}
	}
	return failed
}

// batch is write for as many settles as one transaction takes.
func (w *settleWriter) batch(ctx context.Context, ref store.LeaseRef, batch []*winnerWork, done map[string]bool) error {
	var send, read []*wonSettle
	quarantine := func(s *wonSettle, reason string, names ...string) {
		s.reason, s.names = reason, names
		send = append(send, s)
	}
	var auths keys
	for _, winner := range batch {
		s := &wonSettle{winnerWork: winner}
		digest, estimate, origin, err := store.SettleWork(winner.Work)
		s.s = packSettle{lease: ref, leaseAuth: winner.AuthorizationID, charge: winner.Charge, digest: digest,
			estimate: estimate, origin: origin, misread: err != nil}
		s.read = readFullRecord(leaseRecordOf(ref, *winner, "generation"), true, s.s)
		ids := s.read.ids()
		switch {
		case len(ids) > 0:
			auths.add(ids...)
			read = append(read, s)
		case s.read.short:
			// The load generator's, which has no rows.
			done[winner.AuthorizationID] = true
		default:
			quarantine(s, store.QuarantineUnreadable, s.read.diffs.list...)
		}
	}

	var rows compareRows
	var err error
	if rows.auths, err = readKeys(ctx, auths, w.store.ReadSettleAuthorizations); err != nil {
		return err
	}
	var reservations, generations, hashes keys
	var open []*wonSettle
	for _, s := range read {
		s.id = s.read.ids()[0]
		if s.read.full != nil {
			s.c = &settleCompare{s: s.s, rec: s.read.full, rows: &rows, open: w.open, diffs: s.read.diffs}
			s.c.id = s.c.authorizationOf()
			s.id = s.c.id
		}
		row, found := rows.auths[s.id]
		switch {
		case !found:
			quarantine(s, store.QuarantineRowMissing)
		case !row.Marked:
			done[s.AuthorizationID] = true
			w.add(settleTally{unmarked: 1})
		case row.Settled:
			// Written already, unless WriteSettles finds another outcome or cost.
			quarantine(s, store.QuarantineSettledOtherwise)
		case s.c == nil:
			names := s.read.diffs.list
			if s.read.short {
				names = []string{"record.v"}
			}
			quarantine(s, store.QuarantineUnreadable, names...)
		default:
			payload, _ := decodePayload(row.Payload.StringVal)
			reservations.add(reservationsNamed(row, payload)...)
			generations.add(generationIDForAuthorization(s.id))
			hashes.add(s.c.rec.keyHash)
			open = append(open, s)
		}
	}
	if rows.reservations, err = readKeys(ctx, reservations, w.store.ReadSettleReservations); err != nil {
		return err
	}
	if rows.generations, err = readKeys(ctx, generations, w.store.ReadSettleGenerations); err != nil {
		return err
	}
	shards, err := readKeys(ctx, hashes, w.store.ReadKeyUsageShards)
	if err != nil {
		return err
	}
	for _, s := range open {
		if reason, names := s.c.unwritable(); reason != "" {
			quarantine(s, reason, names...)
			continue
		}
		built, wrong := s.c.settleRows(s.origins, shards[s.c.rec.keyHash])
		if wrong != nil {
			quarantine(s, store.QuarantineUnreadable, "record.rows")
			continue
		}
		s.rows = built
		send = append(send, s)
	}
	var failed error
	for part := range settleParts(send) {
		failed = errors.Join(failed, w.send(ctx, ref, part, done))
		if ctx.Err() != nil {
			break
		}
	}
	return failed
}

// settleParts are the settles in batches that WriteSettles takes.
func settleParts(all []*wonSettle) func(yield func([]*wonSettle) bool) {
	return func(yield func([]*wonSettle) bool) {
		for len(all) > 0 {
			n, size := 0, 0
			for n < len(all) && n < store.MaxSettleWinners && (n == 0 || size+len(all[n].body) <= store.MaxSettleBytes) {
				size += len(all[n].body)
				n++
			}
			if !yield(all[:n]) {
				return
			}
			all = all[n:]
		}
	}
}

// send writes one batch, and one that fails in halves, so that a settle that
// cannot be written holds up no other. One that could not be reached, or ran
// out of time, waits for the next sweep whole.
func (w *settleWriter) send(ctx context.Context, ref store.LeaseRef, batch []*wonSettle, done map[string]bool) error {
	won := make([]store.WonSettle, len(batch))
	for i, s := range batch {
		won[i] = store.WonSettle{Ref: ref, Row: s.id, Winner: s.Winner, Record: s.body, Rows: s.rows, Unwritable: s.reason}
	}
	wrote, err := w.store.WriteSettles(ctx, won)
	if err != nil {
		if len(batch) == 1 || ctx.Err() != nil || transient(err) {
			return err
		}
		half := len(batch) / 2
		return errors.Join(w.send(ctx, ref, batch[:half], done), w.send(ctx, ref, batch[half:], done))
	}
	var t settleTally
	for i, s := range batch {
		done[s.AuthorizationID] = true
		switch result := wrote.Winners[i]; result.Done {
		case store.SettleWritten:
			t.written++
		case store.SettleAlready:
			t.already++
		case store.SettleUnmarked:
			t.unmarked++
		case store.SettleQuarantined:
			t.quarantined++
			w.tell(s, result.Reason)
		}
	}
	for _, m := range wrote.Missed {
		t.missed += m.Micro
		if !m.Booked {
			t.unbooked += m.Micro
		}
	}
	w.add(t)
	return nil
}

// tell tells a person of a settle that was quarantined. The subject has the two
// ids, the reason, and the fixed names of what was wrong, never a value.
func (w *settleWriter) tell(s *wonSettle, reason string) {
	subject := s.AuthorizationID
	if s.id != "" && s.id != s.AuthorizationID {
		subject = s.id + " lease_auth=" + s.AuthorizationID
	}
	subject += " reason=" + reason
	if reason == s.reason {
		subject += shownDiffs(s.names)
	}
	w.alert(subject, AlertSettleQuarantined)
}

func (w *settleWriter) add(t settleTally) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.tally.written += t.written
	w.tally.already += t.already
	w.tally.unmarked += t.unmarked
	w.tally.quarantined += t.quarantined
	w.tally.missed += t.missed
	w.tally.unbooked += t.unbooked
}

// transient is whether a failed write says nothing of what was in it.
func transient(err error) bool {
	if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
		return true
	}
	switch spanner.ErrCode(err) {
	case codes.Unavailable, codes.DeadlineExceeded, codes.Canceled, codes.Aborted, codes.ResourceExhausted:
		return true
	default:
		return false
	}
}

// readKeys reads the rows of some primary keys, a batch at a time.
func readKeys[T any](ctx context.Context, of keys, read func(context.Context, []string) (map[string]T, error)) (map[string]T, error) {
	rows := map[string]T{}
	for ids := range slices.Chunk(of.ids, store.MaxCompareBatch) {
		some, err := read(ctx, ids)
		if err != nil {
			return nil, err
		}
		for id, row := range some {
			rows[id] = row
		}
	}
	return rows, nil
}

// unwritable compares an open marked row with its record, and says why the
// settle cannot be written, with the names of what is wrong; "" if it can: the
// authorization and its reservation are there and open, its generation is not
// there, and nothing differs.
func (c *settleCompare) unwritable() (reason string, names []string) {
	c.compare()
	missing := map[string]bool{}
	for _, name := range c.missing.list {
		missing[name] = true
	}
	switch {
	case len(c.diffs.list) > 0:
		return store.QuarantineNotItsRow, c.diffs.list
	case !missing["generation"]:
		return store.QuarantineNotItsRow, []string{"generation"}
	case !missing["reservation_unsettled"] || missing["reservation"]:
		return store.QuarantineReservation, nil
	}
	return "", nil
}

// settleRows are the rows of a record that unwritable found nothing wrong with.
// What the record gives the settle's end as its time, the generation and the
// two events, has the authorization's here, as Python's rows do
// (HarmlessGenerationTime), so a row says the same whoever wrote it. The rest
// is the record's own. staged are the origins the record was staged with, and
// shards how many the key's usage counters have.
func (c *settleCompare) settleRows(staged []string, shards int64) (*store.SettleRows, error) {
	rec := c.rec
	var failed error
	timed := func(payload string) string {
		tree, _ := pyjson.Decode([]byte(payload))
		members, _ := tree.(pyjson.Object)
		at := slices.IndexFunc(members, func(m pyjson.Member) bool { return m.Key == "created_at" })
		if at < 0 || members[at].Value != rec.finishedAt {
			failed = errors.New("auditor: a record's generation or event has another time than its settle's end")
			return ""
		}
		members[at].Value = pyjson.ISOFormat(c.created)
		out, err := pyjson.Canonical(members)
		if err != nil {
			failed = err
		}
		return string(out)
	}
	event := func(of map[string]any) *store.SettleEvent {
		if of == nil {
			return nil
		}
		kind, _ := of["event_kind"].(string)
		id, _ := of["event_id"].(string)
		payload, _ := of["payload"].(string)
		return &store.SettleEvent{Shard: wholeOf(of["shard"]), Kind: kind, ID: id, Payload: timed(payload)}
	}
	rows := &store.SettleRows{KeyHash: rec.keyHash, Payload: rec.authorization.payload, UsageType: rec.usageType,
		Generation: &store.SettledGeneration{ID: rec.generation.generationID, WorkspaceID: rec.generation.workspaceID,
			KeyHash: rec.generation.keyHash, CreatedAt: c.created, Payload: timed(rec.generation.payload)},
		Activity: event(rec.activity), Benchmark: event(rec.benchmark)}
	if id := rec.authorization.gatewayRequestID; id != nil {
		rows.GatewayRequestID = spanner.NullString{StringVal: *id, Valid: true}
	}
	for _, origin := range append([]string{c.s.origin.Origin}, staged...) {
		if origin != "" && !slices.Contains(rows.Origins, origin) {
			rows.Origins = append(rows.Origins, origin)
		}
	}
	if rec.keyUsage != nil {
		rows.Usage = wholeOf(rec.keyUsage["amount"])
		rows.BYOK, _ = rec.keyUsage["book_to_byok"].(bool)
		shard, err := store.KeyUsageShard(c.id, shards)
		if err != nil {
			return nil, err
		}
		rows.Shard = shard
	}
	if failed != nil {
		return nil, failed
	}
	return rows, rows.Check()
}

// wholeOf is a member that the record's reader found to be a whole number.
func wholeOf(v any) int64 {
	n, _ := v.(json.Number)
	whole, _ := n.Int64()
	return whole
}

// line is the writer's line for what it did, "" if that was nothing but to
// leave Python its rows.
func (t settleTally) line() string {
	if t == (settleTally{unmarked: t.unmarked}) {
		return ""
	}
	return fmt.Sprintf("auditor: settle rows: written=%d already=%d unmarked=%d quarantined=%d usage_off_its_shard=%d usage_unbooked=%d",
		t.written, t.already, t.unmarked, t.quarantined, t.missed, t.unbooked)
}
