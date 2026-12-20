package auditor

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"sync"
	"time"

	"cloud.google.com/go/spanner"
	"golang.org/x/crypto/blake2b"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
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
	ReadQuarantined(ctx context.Context, ids []string) (map[string]string, error)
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
// tr_lease_quarantine with the reason, and a person is told. So does one that
// Python has settled otherwise than the lease, marked or not.
type settleWriter struct {
	store SettleRowStore
	open  func(string) (SealedHold, bool)
	alert func(subject, what string)
	clock func() time.Time

	logf func(format string, args ...any)

	mu    sync.Mutex
	tally settleTally
	// told is how many settles were told of since spanStart.
	told      int
	spanStart time.Time
}

// settleTally is what the writer did since its last line.
type settleTally struct {
	written, already, unmarked, quarantined int
	// refused are the settles that wait since a write that they were in failed, and
	// untold the quarantined settles that maxAlerts held back.
	refused, untold int
	// missed is the key usage whose shard had no row, and unbooked the part of
	// it on keys that have no row left.
	missed, unbooked int64
}

func newSettleWriter(cfg SettleRowsConfig, b bound, alert func(subject, what string), logf func(string, ...any),
	clock func() time.Time) (*settleWriter, error) {
	if cfg.Store == nil || cfg.Open == nil {
		return nil, errors.New("auditor: the settle writer needs a store and the fleet's envelope keys")
	}
	return &settleWriter{store: boundSettleRowStore{s: cfg.Store, bound: b}, open: cfg.Open, alert: alert, logf: logf,
		clock: clock}, nil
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
	// id is a row's that its record names, and row that one, with its payload,
	// if there is any; own is whether the envelope on it was sealed for this
	// winner, and admission what it was sealed with then.
	id      string
	row     store.CompareAuthRow
	payload map[string]any
	own     bool

	admission string
	c         *settleCompare
	// reason is why it cannot be written, with the names of what was wrong.
	reason string
	names  []string
	// settled is the payload that its row has once it is settled, as its record says
	// it, and rows the rest; empty and nil if nothing can be made of the record.
	settled string
	rows    *store.SettleRows
}

// find picks the settle's row of those its record names: the one whose envelope
// was sealed for this winner, and with none the first there is.
func (w *settleWriter) find(s *wonSettle, auths map[string]store.CompareAuthRow) {
	for _, id := range s.read.ids() {
		row, found := auths[id]
		if !found {
			continue
		}
		payload, _ := decodePayload(row.Payload.StringVal)
		var hold SealedHold
		if hold, s.own = (&settleCompare{s: s.s, open: w.open}).hold(payload); s.own || s.id == "" {
			s.id, s.row, s.payload, s.admission = id, row, payload, hold.Admission
		}
		if s.own {
			return
		}
	}
}

// unlike names what the row and its payload say otherwise than one another of
// whose the request is and who writes its records, and, of a marked row, of its end.
// Python reads no such row (_authorization_of in
// src/trusted_router/storage_gcp_request_records.py), and the store takes none for
// written or for Python's (readSettledSQL). Nor is an open one with no mark
// Python's to settle once it says that it was admitted with something else than its
// envelope was sealed with: the front door opens that for no such row (section 4.2).
func (s *wonSettle) unlike() []string {
	row, differ := s.row, names{}
	const payload = "authorization.payload."
	differ.twice(payload, s.payload, []twice{{"id", s.id}, {"workspace_id", row.WorkspaceID},
		{"key_hash", row.KeyHash}, {"credit_reservation_id", columnValue(row.ReservationID)}, {"lease_mark", columnValue(row.LeaseMark)}})
	if row.LeaseMark.Valid {
		var cost any
		if row.FinalizedCostMicrodollars.Valid {
			cost = number(row.FinalizedCostMicrodollars.Int64)
		}
		differ.twice(payload, s.payload, []twice{{"settled", row.Settled},
			{"finalization_outcome", columnValue(row.FinalizationOutcome)}, {"finalized_cost_microdollars", cost}})
	} else if !row.Settled && s.admission != "" {
		// Each as Python's reader has it, with the column's fingerprint if there is one.
		key, _ := s.payload["idempotency_key"].(string)
		fingerprint, _ := s.payload["idempotency_fingerprint"].(string)
		if row.IdempotencyFingerprint.Valid {
			fingerprint = row.IdempotencyFingerprint.StringVal
		}
		// Python has 0.0 for another text than 0, and reads no row with no estimate.
		estimate, whole := s.payload["estimated_microdollars"].(json.Number)
		held, err := estimate.Int64()
		differ.when(!whole || err != nil || s.admission != marks.Admission(s.id, row.ReservationID.StringVal,
			gwauth.ScopeOf(row.WorkspaceID, row.KeyHash, key), fingerprint, held), payload+"fastpath_envelope")
	}
	return differ.list
}

// python is whether the settle's row is one that Python writes, as its lease has
// it: with no mark, and open or settled with the winner's outcome and cost. How it is
// damaged otherwise is Python's to find, as it is with no writer here. One that is
// marked is the store's to find written, since it holds one to more (asWrittenSQL).
func (s *wonSettle) python() bool {
	row := s.row
	return !row.LeaseMark.Valid && row.WorkspaceID == s.s.lease.Workspace && row.LeaseID.StringVal == s.s.lease.LeaseID &&
		(!row.Settled || row.FinalizationOutcome.StringVal == "settled" &&
			row.FinalizedCostMicrodollars == spanner.NullInt64{Int64: s.Charge, Valid: true})
}

// read reads the rows of the settles among some winners of a pack whose records are
// staged, and returns those that send is to write, or to quarantine. One that is
// finished with is in work.rows, and is passed over the next time: it is written, or
// was found written, left to Python or quarantined.
func (w *settleWriter) read(ctx context.Context, ref store.LeaseRef, winners []winnerWork, work *packWork) ([]*wonSettle, error) {
	var send, read []*wonSettle
	quarantine := func(s *wonSettle, reason string, names ...string) {
		s.reason, s.names = reason, names
		send = append(send, s)
	}
	var auths keys
	for i := range winners {
		winner := &winners[i]
		if winner.Kind != "settle" || !winner.found || work.rows[winner.AuthorizationID] {
			continue
		}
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
			work.rows[winner.AuthorizationID] = true
		default:
			quarantine(s, store.QuarantineUnreadable, s.read.diffs.list...)
		}
	}

	var rows compareRows
	var err error
	if rows.auths, err = readKeys(ctx, auths, w.store.ReadSettleAuthorizations); err != nil {
		return nil, err
	}
	var pythons []*wonSettle
	var entries, reservations, generations, hashes keys
	var open []*wonSettle
	for _, s := range read {
		w.find(s, rows.auths)
		if s.read.full != nil {
			if a := s.read.full.authorization; a != nil && store.CheckPayload(a.payload) == nil {
				s.settled = a.payload
			}
		}
		switch {
		case s.id == "":
			quarantine(s, store.QuarantineRowMissing)
		case !s.own:
			quarantine(s, store.QuarantineNotItsRow, "authorization.payload.fastpath_envelope")
		case len(s.unlike()) > 0:
			quarantine(s, store.QuarantineNotItsRow, s.unlike()...)
		case s.python():
			pythons = append(pythons, s)
			entries.add(s.AuthorizationID)
		case s.read.full == nil:
			names := s.read.diffs.list
			if s.read.short {
				names = []string{"record.v"}
			}
			quarantine(s, store.QuarantineUnreadable, names...)
		case s.settled == "":
			quarantine(s, store.QuarantineUnreadable, "record.rows")
		case s.row.Settled:
			quarantine(s, store.QuarantineSettledOtherwise)
		default:
			s.c = &settleCompare{s: s.s, rec: s.read.full, rows: &rows, open: w.open, diffs: s.read.diffs, id: s.id}
			payload, _ := decodePayload(s.row.Payload.StringVal)
			reservations.add(reservationsNamed(s.row, payload)...)
			generations.add(generationIDForAuthorization(s.id))
			hashes.add(s.row.KeyHash)
			open = append(open, s)
		}
	}
	// Nothing is to be written for those, unless an entry is there to take out.
	kept, err := readKeys(ctx, entries, w.store.ReadQuarantined)
	if err != nil {
		return nil, err
	}
	var t settleTally
	for _, s := range pythons {
		if _, has := kept[s.AuthorizationID]; has {
			quarantine(s, store.QuarantineSettledOtherwise)
			continue
		}
		work.rows[s.AuthorizationID] = true
		t.unmarked++
	}
	w.add(t)
	if rows.reservations, err = readKeys(ctx, reservations, w.store.ReadSettleReservations); err != nil {
		return nil, err
	}
	if rows.generations, err = readKeys(ctx, generations, w.store.ReadSettleGenerations); err != nil {
		return nil, err
	}
	shards, err := readKeys(ctx, hashes, w.store.ReadKeyUsageShards)
	if err != nil {
		return nil, err
	}
	for _, s := range open {
		if reason, names := s.c.unwritable(); reason != "" {
			quarantine(s, reason, names...)
			continue
		}
		built, wrong := s.c.settleRows(s.origins, shards[s.row.KeyHash])
		if wrong != nil {
			quarantine(s, store.QuarantineUnreadable, "record.rows")
			continue
		}
		s.rows = built
		send = append(send, s)
	}
	return send, nil
}

// refusal says which winner was refused by itself, once an overdueAgain, with the kind
// of the error alone: its text can be a row's. batch is what it was sent in, if it was.
// Of one that has no rows to be written it is the read of its staged record that was.
func (w *settleWriter) refusal(of winnerWork, batch []*wonSettle, work *packWork, err error) {
	f, now := work.failed[of.AuthorizationID], w.clock()
	if !f.named.IsZero() && now.Sub(f.named) < overdueAgain {
		return
	}
	f.named = now
	work.failed[of.AuthorizationID] = f
	what, subject := "settle rows", of.AuthorizationID
	if !work.needsRows(of) {
		what = "a staged record"
	} else if len(batch) == 1 {
		subject = batch[0].subject()
	}
	w.logf("auditor: %s refused: %s error=%s", what, subject, errorClass(err))
}

// refused is whether a failure says that Spanner, or the store, does not take what was
// written, or give what was read: the codes are those of the auditor's own commits,
// which a row that cannot be read has too, and that of a row that is there already.
func refused(err error) bool {
	return isRequestLocalCommitErr(err) || status.Code(err) == codes.AlreadyExists
}

// send writes one batch, and one that Spanner refuses writes none of it.
func (w *settleWriter) send(ctx context.Context, ref store.LeaseRef, batch []*wonSettle, work *packWork) error {
	if len(batch) == 0 {
		return nil
	}
	won := make([]store.WonSettle, len(batch))
	for i, s := range batch {
		won[i] = store.WonSettle{Ref: ref, Winner: s.Winner, Record: s.body, Rows: s.rows, Unwritable: s.reason}
		if s.own {
			won[i].Row, won[i].Payload = s.id, s.settled
			won[i].Envelope, _ = s.payload["fastpath_envelope"].(string)
		}
	}
	wrote, err := w.store.WriteSettles(ctx, won)
	if err != nil {
		return err
	}
	var t settleTally
	for i, s := range batch {
		work.rows[s.AuthorizationID] = true
		result := wrote.Winners[i]
		switch result.Done {
		case store.SettleWritten:
			t.written++
		case store.SettleAlready:
			t.already++
		case store.SettleUnmarked:
			t.unmarked++
		case store.SettleQuarantined:
			t.quarantined++
		}
		if result.Reason != "" && !w.tell(s, result.Reason) {
			t.untold++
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

// tell tells a person of a settle that is in tr_lease_quarantine, unless
// maxAlerts were told of in this alertSpan, and reports whether it did. The
// spans are fixed ones, so twice as many may be told of around the turn of one.
// The subject has the reason too, and the fixed names of what was wrong, never a
// value.
func (w *settleWriter) tell(s *wonSettle, reason string) bool {
	w.mu.Lock()
	if now := w.clock(); now.Sub(w.spanStart) >= alertSpan {
		w.spanStart, w.told = now, 0
	}
	if w.told == maxAlerts {
		w.mu.Unlock()
		return false
	}
	w.told++
	w.mu.Unlock()
	subject := s.subject() + " reason=" + reason
	if reason == s.reason {
		subject += shownDiffs(s.names)
	}
	w.alert(subject, AlertSettleQuarantined)
	return true
}

// subject is the lease's id for a settle, and the row's once its envelope has shown
// whose it is.
func (s *wonSettle) subject() string {
	if s.own {
		return s.id + " lease_auth=" + s.AuthorizationID
	}
	return s.AuthorizationID
}

func (w *settleWriter) add(t settleTally) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.tally.written += t.written
	w.tally.already += t.already
	w.tally.unmarked += t.unmarked
	w.tally.quarantined += t.quarantined
	w.tally.refused += t.refused
	w.tally.untold += t.untold
	w.tally.missed += t.missed
	w.tally.unbooked += t.unbooked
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
// there, and nothing differs. It holds the record to more than the comparer does,
// which has Python's rows to hold it to.
func (c *settleCompare) unwritable() (reason string, names []string) {
	c.compare()
	c.repeated()
	missing := map[string]bool{}
	for _, name := range c.missing.list {
		missing[name] = true
	}
	switch {
	case len(c.diffs.list) > 0:
		return store.QuarantineNotItsRow, c.diffs.list
	case !missing["generation"]:
		return store.QuarantineNotItsRow, []string{"generation"}
	case !missing["reservation_unsettled"]:
		return store.QuarantineReservation, nil
	}
	return "", nil
}

// What an event says of its generation under the generation's own names, beside what
// each has in repeated. A null and one left out are the same.
var (
	bothEventsSay = []string{"model", "provider_name", "app", "usage_type", "speed_tokens_per_second", "finish_reason",
		"status", "streamed", "elapsed_milliseconds", "first_token_milliseconds", "ttfb_milliseconds", "region"}
	activitySays = append([]string{"request_id", "requested_model", "tokens_prompt", "tokens_completion",
		"cached_input_tokens", "reasoning_tokens", "app_markup_microdollars", "custom_model_markup_microdollars",
		"usage_estimated", "user", "session_id", "http_referer", "app_categories", "tags", "gateway_request_id",
		"synthetic", "client_source", "client_sdk", "client_sdk_version", "client_lang", "client_runtime", "client_os",
		"client_arch", "client_timeout_ms", "client_attempt", "client_prev_outcome", "client_prev_error_class",
		"client_prev_host", "client_prev_elapsed_ms", "client_since_first_ms", "client_stream", "client_failover_used"},
		bothEventsSay...)
	benchmarkSays = append([]string{"route_type", "video_input_mode", "video_duration_seconds", "video_resolution",
		"video_aspect_ratio", "video_generate_audio"}, bothEventsSay...)
)

// repeated holds the record's two events to what they are made from, as
// activity_payload in src/trusted_router/storage_operational_analytics.py and
// ProviderBenchmarkSample.from_generation in src/trusted_router/storage_models.py
// make them: each goes to the shard of its outbox that its id gives, and says what
// the generation does. No row keeps either once it is drained, so nothing would show
// a wrong one. The authorization's request id is the generation's too, if it had none.
func (c *settleCompare) repeated() {
	defer c.outlive()
	g := c.product
	if g == nil {
		return
	}
	// Python gives one admitted without a request id its generation's
	// (GatewayAuthorization._record_generation_facts).
	c.diffs.when(!c.rows.auths[c.id].GatewayRequestID.Valid && c.requestID != g["gateway_request_id"],
		"record.authorization.gateway_request_id")
	// Both events say what the generation does.
	admitted, _ := decodePayload(c.rec.authorization.payload)
	c.diffs.when(!wholeNumbersFit(admitted) || !wholeNumbersFit(g), "record.numbers")
	surrogate := func(of, id string) string {
		sum := sha256.Sum256([]byte("trustedrouter:" + of + ":" + id))
		return hex.EncodeToString(sum[:])
	}
	ids := map[string]any{"workspace_id": c.s.lease.Workspace, "created_at": c.rec.finishedAt,
		"total_cost_microdollars": number(c.s.charge)}
	c.repeats("record.activity", c.rec.activity, "activity:", 32, activitySays, ids, map[string]any{
		"generation_id": c.generationID, "tenant_id": surrogate("workspace", c.s.lease.Workspace),
		"key_id": surrogate("api-key", c.rec.keyHash), "provider": or(g["provider"], ""), "app_id": or(g["app_id"], nil)})
	model, _ := g["model"].(string)
	provider, _, _ := strings.Cut(model, "/")
	sample := map[string]any{"id": "bench-" + uuidOf(c.generationID), "source": "organic", "input_tokens": g["tokens_prompt"],
		"output_tokens": g["tokens_completion"], "provider": or(g["provider"], provider)}
	if speed, _ := g["speed_tokens_per_second"].(json.Number); g["elapsed_milliseconds"] == nil && strings.Trim(string(speed), "0.") == "" {
		// A generation with no time says 0 for its speed, and a sample nothing.
		sample["speed_tokens_per_second"] = nil
	}
	c.repeats("record.benchmark", c.rec.benchmark, "", 16, benchmarkSays, ids, sample)
}

// repeats holds an event to the shard that its id, after prefix, has of its outbox's,
// and its payload to members, the generation's own, unless another map has one's
// value. What differs is named without the member, whose name can be the record's.
func (c *settleCompare) repeats(name string, event map[string]any, prefix string, shards uint64, members []string, others ...map[string]any) {
	if event == nil {
		return
	}
	id, _ := event["event_id"].(string)
	hash, _ := blake2b.New(8, nil)
	_, _ = hash.Write([]byte(prefix + id))
	c.diffs.when(event["shard"] != number(int64(binary.BigEndian.Uint64(hash.Sum(nil))%shards)), name+".shard") // #nosec G115 -- under 32
	text, _ := event["payload"].(string)
	says, _ := decodePayload(text)
	want := map[string]any{}
	for _, m := range members {
		want[m] = c.product[m]
	}
	for _, of := range others {
		maps.Copy(want, of)
	}
	for m, v := range want {
		c.diffs.when(!jsonEqual(says[m], v), name+".payload")
	}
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
		if at < 0 { // unwritable found the settle's end there.
			failed = errors.New("auditor: a record's generation or event has no time")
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
	rows := &store.SettleRows{KeyHash: rec.keyHash, UsageType: rec.usageType,
		Generation: &store.SettledGeneration{ID: rec.generation.generationID, WorkspaceID: rec.generation.workspaceID,
			KeyHash: rec.generation.keyHash, CreatedAt: c.created, Payload: timed(rec.generation.payload)},
		Activity: event(rec.activity), Benchmark: event(rec.benchmark)}
	rows.Model, _ = rec.product["model"].(string)
	rows.Provider, _ = rec.product["provider"].(string)
	if id := rec.authorization.gatewayRequestID; id != nil {
		rows.GatewayRequestID = spanner.NullString{StringVal: *id, Valid: true}
	}
	for _, origin := range append([]string{c.s.origin.Origin}, staged...) {
		if origin != "" && !slices.Contains(rows.Origins, origin) {
			rows.Origins = append(rows.Origins, origin)
		}
	}
	shard, err := store.KeyUsageShard(c.id, shards)
	rows.Shard = shard
	if err = cmp.Or(failed, err); err != nil {
		return nil, err
	}
	return rows, rows.Check()
}

// wholeNumbersFit is whether every whole number in v is an INT64. Spanner refuses the
// JSON of one that it cannot keep, or makes a float of it, and so the commit that
// has it (fits_a_row in src/trusted_router/storage_codec.py).
func wholeNumbersFit(v any) bool {
	fits := true
	switch v := v.(type) {
	case json.Number:
		_, err := v.Int64()
		fits = !isInteger(v) || err == nil
	case []any:
		for _, each := range v {
			fits = fits && wholeNumbersFit(each)
		}
	case map[string]any:
		for _, each := range v {
			fits = fits && wholeNumbersFit(each)
		}
	case pyjson.Object:
		for _, each := range v {
			fits = fits && wholeNumbersFit(each.Value)
		}
	}
	return fits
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
	return fmt.Sprintf("auditor: settle rows: written=%d already=%d unmarked=%d quarantined=%d untold=%d refused=%d "+
		"usage_off_its_shard=%d usage_unbooked=%d",
		t.written, t.already, t.unmarked, t.quarantined, t.untold, t.refused, t.missed, t.unbooked)
}
