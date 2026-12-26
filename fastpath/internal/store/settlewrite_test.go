package store

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// sentStatement is a statement Python hands Spanner, as the scripts of
// scripts/fastpath keep it.
type sentStatement struct {
	SQL    string `json:"sql"`
	Params map[string]struct {
		Type  string `json:"type"`
		Value any    `json:"value"`
	} `json:"params"`
}

// with is the statement with the parameters in over given other values.
func (p sentStatement) with(t *testing.T, over map[string]any) spanner.Statement {
	t.Helper()
	params := make(map[string]any, len(p.Params))
	for name, param := range p.Params {
		value, changed := over[name]
		if !changed {
			value = param.Value
		}
		switch v := value.(type) {
		case json.Number:
			n, err := v.Int64()
			if err != nil {
				t.Fatal(err)
			}
			value = n
		case string:
			if param.Type == "TIMESTAMP" {
				at, err := time.Parse(time.RFC3339Nano, v)
				if err != nil {
					t.Fatal(err)
				}
				value = at
			}
		case nil:
			value = map[string]any{"STRING": spanner.NullString{}, "INT64": spanner.NullInt64{},
				"TIMESTAMP": spanner.NullTime{}}[param.Type]
		}
		params[name] = value
	}
	return spanner.Statement{SQL: p.SQL, Params: params}
}

func (p sentStatement) text(name string) string {
	s, _ := p.Params[name].Value.(string)
	return s
}

func (p sentStatement) whole(t *testing.T, name string) int64 {
	t.Helper()
	n, err := p.Params[name].Value.(json.Number).Int64()
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func readVectors(t *testing.T, name string, into any) {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("..", "..", "testdata", name))
	if err != nil {
		t.Fatal(err)
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	if err := dec.Decode(into); err != nil {
		t.Fatal(err)
	}
}

// pythonSettle is one golden settle: how Python admits it, and what it commits
// for it when it has no intent to finish.
type pythonSettle struct {
	Name      string          `json:"name"`
	Authorize []sentStatement `json:"authorize"`
	Settle    []sentStatement `json:"settle"`
	Rest      []sentStatement `json:"rest"`
}

// pythonSettles are the golden settles, one of each authorization: a wire and
// the drain of its intent commit the same. Each one's payloads say that it is
// marked, as the authorize has it and as its record does. The last is of a row that
// Python would have marked, as it would write that one, and that it reads
// (scripts/fastpath/marked_row_vectors.py).
func pythonSettles(t *testing.T) []pythonSettle {
	t.Helper()
	var all, out, marked []pythonSettle
	readVectors(t, "leased_rows_v1.json", &all)
	readVectors(t, "marked_settle_v1.json", &marked)
	seen := map[string]bool{}
	for _, p := range all {
		if id := p.Settle[0].text("authorization_id"); !seen[id] {
			seen[id] = true
			for _, s := range append(slices.Clone(p.Authorize), p.Settle[0]) {
				if payload, has := s.Params["payload"]; has {
					text, _ := payload.Value.(string)
					payload.Value = strings.Replace(text, `"model_id":`, `"lease_mark":"settle","model_id":`, 1)
					if payload.Value == text {
						t.Fatalf("%s has no place for the mark", p.Name)
					}
					s.Params["payload"] = payload
				}
			}
			out = append(out, p)
		}
	}
	if len(all) != 24 || len(out) != 20 {
		t.Fatalf("%d golden settles of %d authorizations, want 24 of 20", len(all), len(out))
	}
	if len(marked) != 1 || !strings.Contains(marked[0].Settle[0].text("payload"), `"lease_mark":"settle"`) {
		t.Fatalf("%d golden settles of rows that Python marks", len(marked))
	}
	return append(out, marked...)
}

const vectorLease = "LEASE-ID"

// as is the settle with ids of its own.
func (p pythonSettle) as(t *testing.T, name string) pythonSettle {
	t.Helper()
	b, err := json.Marshal(p)
	if err != nil {
		t.Fatal(err)
	}
	text := string(b)
	// The reservation's id has the authorization's in it.
	for _, id := range []string{p.Settle[0].text("authorization_id"), p.Settle[2].text("generation_id"),
		p.Rest[1].text("event_id"), p.Authorize[0].text("idempotency_scope")} {
		if id == "" || !strings.Contains(text, id) {
			t.Fatalf("%s has no id %q", p.Name, id)
		}
		text = strings.ReplaceAll(text, id, name+"-"+id)
	}
	dec := json.NewDecoder(strings.NewReader(text))
	dec.UseNumber()
	var out pythonSettle
	if err := dec.Decode(&out); err != nil {
		t.Fatal(err)
	}
	return out
}

// won is the settle as the writer takes it, from the parameters Python gives
// Spanner.
func (p pythonSettle) won(t *testing.T) WonSettle {
	t.Helper()
	settled, reservation, generation := p.Settle[0], p.Settle[1], p.Settle[2]
	created, err := time.Parse(time.RFC3339Nano, generation.text("created_at"))
	if err != nil {
		t.Fatal(err)
	}
	rows := &SettleRows{
		KeyHash: p.Authorize[1].text("key_hash"), UsageType: reservation.text("sut"),
		Origins: []string{"async_v1"},
		Generation: &SettledGeneration{ID: generation.text("generation_id"), WorkspaceID: generation.text("workspace_id"),
			KeyHash: generation.text("key_hash"), CreatedAt: created, Payload: generation.text("payload")},
	}
	var served struct{ Model, Provider string }
	if err := json.Unmarshal([]byte(rows.Generation.Payload), &served); err != nil || served.Model == "" || served.Provider == "" {
		t.Fatalf("%s was served by %+v, %v", p.Name, served, err)
	}
	rows.Model, rows.Provider = served.Model, served.Provider
	if id := settled.Params["gateway_request_id"].Value; id != nil {
		rows.GatewayRequestID = spanner.NullString{StringVal: id.(string), Valid: true}
	}
	for _, s := range p.Rest {
		switch {
		case strings.Contains(s.SQL, " tr_operational_analytics_outbox "):
			rows.Activity = &SettleEvent{Shard: s.whole(t, "shard"), Kind: s.text("event_kind"), ID: s.text("event_id"), Payload: s.text("payload")}
		case strings.Contains(s.SQL, " tr_analytics_outbox "):
			rows.Benchmark = &SettleEvent{Shard: s.whole(t, "shard"), ID: s.text("event_id"), Payload: s.text("payload")}
		case strings.Contains(s.SQL, " tr_key_limit "):
			rows.Shard = s.whole(t, "shard")
		}
	}
	id, payload := settled.text("authorization_id"), settled.text("payload")
	var admitted struct {
		Envelope string `json:"fastpath_envelope"`
	}
	if err := json.Unmarshal([]byte(payload), &admitted); err != nil || admitted.Envelope == "" {
		t.Fatalf("%s has no envelope, %v", p.Name, err)
	}
	return WonSettle{
		Ref: LeaseRef{Workspace: p.Authorize[1].text("workspace_id"), LeaseID: vectorLease},
		Row: id, Envelope: admitted.Envelope,
		Winner: Winner{AuthorizationID: "lease's " + id, Kind: "settle", Charge: settled.whole(t, "finalized_cost_microdollars"), RecordID: "o1", Work: settleWorkOf(t, rows.Origins[0])},
		Record: []byte("the record of " + id), Payload: payload, Rows: rows,
	}
}

// settleWorkOf is a settle's work, as its pack has it, of one that came from origin.
func settleWorkOf(t *testing.T, origin string) json.RawMessage {
	t.Helper()
	work := fmt.Sprintf(`{"v":1,"digest":%q,"est":5,"origin":%q}`, base64.StdEncoding.EncodeToString(make([]byte, record.DigestSize)), origin)
	if _, _, got, err := SettleWork([]byte(work)); err != nil || got.Origin != origin {
		t.Fatalf("%s is of %+v, %v", work, got, err)
	}
	return json.RawMessage(work)
}

// settleDB is a database of its own with the golden settles admitted, each
// row marked.
func settleDB(t *testing.T, settles []pythonSettle) (*Store, *spanner.Client) {
	t.Helper()
	s, db := isolatedCompareStore(t)
	var admit []spanner.Statement
	for _, p := range settles {
		for _, stmt := range p.Authorize {
			admit = append(admit, stmt.with(t, nil))
		}
	}
	// A reservation's created_at is its commit's, which is not a settle's doing.
	admit = append(admit, spanner.Statement{SQL: `UPDATE tr_gateway_authorization SET lease_mark = 'settle' WHERE true`},
		spanner.Statement{SQL: `UPDATE tr_reservation SET created_at = TIMESTAMP '2026-10-14T12:00:00Z' WHERE true`})
	run(t, db, admit...)
	return s, db
}

// rewrite sets columns of an authorization's row, and what its payload says of them.
func rewrite(t *testing.T, db *spanner.Client, id string, columns map[string]any) {
	t.Helper()
	inPayload(t, db, id, func(members map[string]any) {
		for column, member := range map[string]string{"workspace_id": "workspace_id", "key_hash": "key_hash",
			"reservation_id": "credit_reservation_id", "lease_mark": "lease_mark", "settled": "settled",
			"finalization_outcome": "finalization_outcome", "finalized_cost_microdollars": "finalized_cost_microdollars"} {
			if value, has := columns[column]; has {
				if members[member] = value; value == (spanner.NullString{}) {
					delete(members, member)
				}
			}
		}
	})
	columns = maps.Clone(columns)
	columns["authorization_id"] = id
	apply(t, db, spanner.UpdateMap("tr_gateway_authorization", columns))
}

// asEnded has the row of a settle and its reservation as WriteSettles leaves them.
func asEnded(t *testing.T, db *spanner.Client, w WonSettle) {
	t.Helper()
	rowEnded(t, db, w)
	run(t, db, spanner.Statement{SQL: `UPDATE tr_reservation SET settled = true, actual_micro = 0, settled_usage_type = @type,
		terminal_at = CURRENT_TIMESTAMP() WHERE authorization_id = @id`, Params: map[string]any{"id": w.Row, "type": w.usageType(t)}})
}

// rowEnded has the row alone so.
func rowEnded(t *testing.T, db *spanner.Client, w WonSettle) {
	t.Helper()
	run(t, db, spanner.Statement{SQL: `UPDATE tr_gateway_authorization AS a SET settled = true, finalization_outcome = 'settled',
		finalized_cost_microdollars = @cost, gateway_request_id = JSON_VALUE(@payload, '$.gateway_request_id'),
		settle_origins = ['async_v1'], terminal_at = CURRENT_TIMESTAMP(), payload = (SELECT ` + settledPayloadSQL("PARSE_JSON") + ` FROM UNNEST(@rows) AS r)
		WHERE a.authorization_id = @id`, Params: map[string]any{"id": w.Row, "cost": w.Winner.Charge, "payload": w.Payload,
		"rows": []settledRow{{ID: w.Row, Payload: w.Payload}}}})
}

// usageType is what its payload says that the settle was charged as.
func (w WonSettle) usageType(t *testing.T) string {
	t.Helper()
	var says struct {
		Type string `json:"finalized_usage_type"`
	}
	if err := json.Unmarshal([]byte(w.Payload), &says); err != nil || says.Type == "" {
		t.Fatalf("%s was charged as %q, %v", w.Row, says.Type, err)
	}
	return says.Type
}

// inPayload changes the payload of an authorization's row, and none of its columns.
func inPayload(t *testing.T, db *spanner.Client, id string, change func(map[string]any)) {
	t.Helper()
	row, err := db.Single().ReadRow(context.Background(), "tr_gateway_authorization", spanner.Key{id}, []string{"payload"})
	if err != nil {
		t.Fatal(err)
	}
	var text string
	if err := row.Columns(&text); err != nil {
		t.Fatal(err)
	}
	dec := json.NewDecoder(strings.NewReader(text))
	dec.UseNumber()
	var members map[string]any
	if err := dec.Decode(&members); err != nil {
		t.Fatal(err)
	}
	change(members)
	out, err := json.Marshal(members)
	if err != nil {
		t.Fatal(err)
	}
	apply(t, db, spanner.UpdateMap("tr_gateway_authorization", map[string]any{"authorization_id": id, "payload": string(out)}))
}

// run runs statements in one transaction.
func run(t *testing.T, db *spanner.Client, statements ...spanner.Statement) []int64 {
	t.Helper()
	var counts []int64
	if _, err := db.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		var err error
		counts, err = txn.BatchUpdate(ctx, statements)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	return counts
}

func apply(t *testing.T, db *spanner.Client, mutations ...*spanner.Mutation) {
	t.Helper()
	if _, err := db.Apply(context.Background(), mutations); err != nil {
		t.Fatal(err)
	}
}

// keyRow is a key's counters on a shard, its windows begun at start.
func keyRow(key string, shard int64, start spanner.NullTime, more map[string]any) *spanner.Mutation {
	row := map[string]any{"key_hash": key, "shard": shard, "usage": int64(1000), "byok_usage": int64(500),
		"reserved": int64(40), "include_byok": true, "day_usage": int64(10), "week_usage": int64(20), "month_usage": int64(30),
		"day_start": start, "week_start": start, "month_start": start}
	maps.Copy(row, more)
	return spanner.InsertOrUpdateMap("tr_key_limit", row)
}

// settleTables are the tables a settle writes, and the columns left out of
// what wrote reads: the time of a commit, or of its transaction, and the
// origins, which Python does not write.
var settleTables = map[string][]string{
	"tr_gateway_authorization": {"settle_origins"}, "tr_reservation": nil, "tr_generation": nil, "tr_key_limit": nil,
	"tr_settle_outbox": nil, "tr_operational_analytics_outbox": {"commit_ts"}, "tr_analytics_outbox": {"commit_ts"},
	"tr_lease_quarantine": {"quarantined_at"}, "tr_settle_followup": {"due_at", "pending_since"},
}

// wrote is every row of a settle's tables, as text, in order, without the
// columns that two databases differ in.
func wrote(t *testing.T, db *spanner.Client) []string { return tableRows(t, db, false) }

// whole is wrote with every column, to compare a database with itself.
func whole(t *testing.T, db *spanner.Client) []string { return tableRows(t, db, true) }

func tableRows(t *testing.T, db *spanner.Client, whole bool) []string {
	t.Helper()
	var out []string
	for table, but := range settleTables {
		if err := db.Single().Query(context.Background(), spanner.Statement{SQL: "SELECT * FROM " + table}).Do(func(row *spanner.Row) error {
			line := table
			for i, name := range row.ColumnNames() {
				if !whole && slices.Contains(but, name) {
					continue
				}
				var v spanner.GenericColumnValue
				if err := row.Column(i, &v); err != nil {
					return err
				}
				line += fmt.Sprintf(" %s=%v", name, v.Value.AsInterface())
			}
			out = append(out, line)
			return nil
		}); err != nil {
			t.Fatal(err)
		}
	}
	slices.Sort(out)
	return out
}

// same wants the two databases' rows alike, each as many times, and says which
// are not.
func same(t *testing.T, got, want []string) {
	t.Helper()
	times := map[string]int{}
	for _, row := range got {
		times[row]++
	}
	for _, row := range want {
		times[row]--
	}
	for row, n := range times {
		if n != 0 {
			t.Errorf("written %+d times more than wanted:\n%s", n, row)
		}
	}
}

func results(done ...SettleDone) []SettleResult {
	out := make([]SettleResult, len(done))
	for i, d := range done {
		out[i].Done = d
	}
	return out
}

func writeSettles(t *testing.T, s *Store, won ...WonSettle) SettleWrites {
	t.Helper()
	got, err := s.WriteSettles(context.Background(), won)
	if err != nil {
		t.Fatal(err)
	}
	return got
}

// The writer's rows are Python's, cell for cell: a batch of every golden
// settle, all of one key, against the statements Python commits for each one
// by itself when no intent is there to finish. The rows have what can be on
// them by then: heartbeats, and intents finished and not.
func TestWriteSettlesWritesWhatPythonWrites(t *testing.T) {
	settles := pythonSettles(t)
	settles = append(settles, settles[len(settles)-1].as(t, "beaten"))
	ids := make([]string, len(settles))
	won := make([]WonSettle, len(settles))
	for i, p := range settles {
		won[i] = p.won(t)
		ids[i] = won[i].Row
	}
	beat := time.Date(2026, 10, 14, 12, 0, 3, 250_000_000, time.UTC)
	seed := func(db *spanner.Client) {
		apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{Time: beat, Valid: true}, nil))
		rewrite(t, db, ids[len(ids)-1], aHeartbeat(beat))
		for i, status := range []string{"pending", "dead", "done", "release_approved", "abandoned"} {
			apply(t, db, spanner.InsertMap("tr_settle_outbox", map[string]any{"authorization_id": ids[3+i], "intent_kind": "refund",
				"settle_origin": "typed", "actual_cost_micro": int64(0), "status": status}))
		}
	}
	s, ours := settleDB(t, settles)
	seed(ours)
	var booked time.Time
	s.booksAt = func(now time.Time) time.Time { booked = now; return now }
	got := writeSettles(t, s, won...)
	if !reflect.DeepEqual(got.Winners, results(slices.Repeat([]SettleDone{SettleWritten}, len(won))...)) || got.Missed != nil || got.CommitTS.IsZero() {
		t.Fatalf("%+v", got)
	}
	// The time the transaction gave its rows.
	row, err := ours.Single().ReadRow(context.Background(), "tr_generation", spanner.Key{won[0].Rows.Generation.ID}, []string{"terminal_at"})
	if err != nil {
		t.Fatal(err)
	}
	var now time.Time
	if err := row.Columns(&now); err != nil {
		t.Fatal(err)
	}
	if now.After(booked) || booked.After(got.CommitTS) {
		t.Errorf("the rows' time %v, the usage's %v and the commit's %v are not in order", now, booked, got.CommitTS)
	}
	_, theirs := settleDB(t, settles)
	seed(theirs)
	day, week, month := keywindow.Floors(booked)
	over := map[string]any{"day_floor": day, "week_floor": week, "month_floor": month}
	for _, p := range settles {
		if _, err := theirs.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			booked := false
			for _, stmt := range slices.Concat(p.Settle, p.Rest) {
				usage := strings.Contains(stmt.SQL, " tr_key_limit ")
				if usage && booked {
					continue
				}
				if stmt.Params["terminal_at"].Value != nil {
					over["terminal_at"] = now
				} else {
					delete(over, "terminal_at")
				}
				n, err := txn.Update(ctx, stmt.with(t, over))
				if err != nil {
					return err
				}
				booked = booked || usage && n == 1
				if n != 1 && !usage && !strings.Contains(stmt.SQL, "NOT EXISTS") {
					return fmt.Errorf("%d rows of %s", n, stmt.SQL)
				}
			}
			return nil
		}); err != nil {
			t.Fatalf("%s: %v", p.Name, err)
		}
	}
	checks := func(row string) bool { return strings.HasPrefix(row, "tr_settle_followup ") }
	same(t, slices.DeleteFunc(wrote(t, ours), checks), wrote(t, theirs))

	// What Python has no statement for: where each settle came from.
	var origins int64
	if err := ours.Single().Query(context.Background(), spanner.Statement{SQL: `SELECT COUNT(*) FROM tr_gateway_authorization
		 WHERE ARRAY_LENGTH(settle_origins) = 1 AND settle_origins[OFFSET(0)] = 'async_v1'`}).Do(func(r *spanner.Row) error {
		return r.Columns(&origins)
	}); err != nil || origins != int64(len(won)) {
		t.Errorf("%d rows have their origin, %v", origins, err)
	}

	// And when it was committed, which each event takes from Spanner.
	for _, table := range []string{"tr_operational_analytics_outbox", "tr_analytics_outbox"} {
		events, of := 0, 0
		if err := ours.Single().Read(context.Background(), table, spanner.AllKeys(), []string{"commit_ts"}).Do(func(r *spanner.Row) error {
			var at time.Time
			if err := r.Columns(&at); err != nil {
				return err
			}
			if events++; at.Equal(got.CommitTS) {
				of++
			}
			return nil
		}); err != nil || events == 0 || of != events {
			t.Errorf("%d of %d events of %s are of the commit, %v", of, events, table, err)
		}
	}

	// The same batch again, as after a crash, finds every row written.
	before := whole(t, ours)
	if again := writeSettles(t, s, won...); !reflect.DeepEqual(again.Winners,
		results(slices.Repeat([]SettleDone{SettleAlready}, len(won))...)) || again.Missed != nil {
		t.Errorf("again: %+v", again)
	}
	same(t, whole(t, ours), before)
}

// Each winner's end is its own: whatever is wrong with the others of its
// batch, the one that can be is written, and of them nothing is but their
// quarantine.
func TestWriteSettlesSaysWhatBecameOfEach(t *testing.T) {
	settles := pythonSettles(t)[:12]
	// More of the first, each by itself under an id of its own.
	for i := range 42 {
		settles = append(settles, settles[0].as(t, fmt.Sprintf("more-%d", i)))
	}
	s, db := settleDB(t, settles)
	id := func(i int) string { return settles[i].Settle[0].text("authorization_id") }
	set := func(i int, columns map[string]any) { rewrite(t, db, id(i), columns) }
	reservation := func(i int) string { return settles[i].Settle[1].text("rid") }
	won := make([]WonSettle, len(settles))
	want := make([]SettleResult, len(settles))
	for i, p := range settles {
		won[i] = p.won(t)
		want[i] = SettleResult{Done: SettleQuarantined}
	}
	asWon := map[string]any{"settled": true, "finalization_outcome": "settled", "finalized_cost_microdollars": won[3].Winner.Charge}
	want[0] = SettleResult{Done: SettleWritten}
	apply(t, db, spanner.Delete("tr_gateway_authorization", spanner.Key{won[1].Row}))
	want[1].Reason = QuarantineRowMissing
	set(2, map[string]any{"lease_mark": spanner.NullString{}})
	want[2] = SettleResult{Done: SettleUnmarked}
	asEnded(t, db, won[3])
	want[3] = SettleResult{Done: SettleAlready}
	set(4, map[string]any{"settled": true, "finalization_outcome": "settled", "finalized_cost_microdollars": won[4].Winner.Charge + 1})
	want[4].Reason = QuarantineSettledOtherwise
	// Reaped at nothing, with the records of the settle that came after it.
	set(5, map[string]any{"settled": true, "finalization_outcome": "refunded", "finalized_cost_microdollars": 0,
		"zero_reap_at": time.Date(2026, 10, 14, 12, 5, 0, 0, time.UTC), "finalized_generation_id": "gen-5"})
	want[5].Reason = QuarantineSettledOtherwise
	// Settled for what another lease's winner cost, and by its settle.
	set(6, map[string]any{"lease_id": "another", "settled": true, "finalization_outcome": "settled",
		"finalized_cost_microdollars": won[6].Winner.Charge})
	want[6].Reason = QuarantineNotItsRow
	set(7, map[string]any{"key_hash": "another"})
	want[7].Reason = QuarantineNotItsRow
	set(8, map[string]any{"workspace_id": "another"})
	want[8].Reason = QuarantineNotItsRow
	apply(t, db, spanner.Delete("tr_reservation", spanner.Key{reservation(9)}))
	want[9].Reason = QuarantineReservation
	apply(t, db, spanner.UpdateMap("tr_reservation", map[string]any{"reservation_id": reservation(10), "settled": true}))
	want[10].Reason = QuarantineReservation
	won[11].Row, won[11].Envelope, won[11].Rows, won[11].Unwritable = "", "", nil, QuarantineUnreadable
	want[11].Reason = QuarantineUnreadable

	// An open row of another lease's request.
	set(12, map[string]any{"lease_id": "another"})
	want[12].Reason = QuarantineNotItsRow
	// A reservation that is open, and is another row's or holds something.
	set(13, map[string]any{"reservation_id": reservation(0)})
	want[13].Reason = QuarantineReservation
	for i, column := range map[int]string{14: "credit_reserved_micro", 15: "key_reserved_micro"} {
		apply(t, db, spanner.UpdateMap("tr_reservation", map[string]any{"reservation_id": reservation(i), column: int64(1)}))
		want[i].Reason = QuarantineReservation
	}
	// A settled row needs no mark to be the winner's, or not to be.
	unmarked := maps.Clone(asWon)
	unmarked["lease_mark"], unmarked["finalized_cost_microdollars"] = spanner.NullString{}, won[16].Winner.Charge
	set(16, unmarked)
	want[16] = SettleResult{Done: SettleAlready}
	refunded := maps.Clone(unmarked)
	refunded["finalization_outcome"] = "refunded"
	set(17, refunded)
	want[17].Reason = QuarantineSettledOtherwise
	dearer := maps.Clone(unmarked)
	dearer["finalized_cost_microdollars"] = won[18].Winner.Charge + 1
	set(18, dearer)
	want[18].Reason = QuarantineSettledOtherwise
	// What the caller cannot write, of an open row and of one written already.
	won[19].Rows, won[19].Unwritable = nil, QuarantineUnreadable
	want[19].Reason = QuarantineUnreadable
	won[20].Rows, won[20].Unwritable = nil, QuarantineNotItsRow
	asEnded(t, db, won[20])
	want[20] = SettleResult{Done: SettleAlready}
	// Others' rows, named by what they were won for.
	set(21, map[string]any{"lease_mark": spanner.NullString{}, "workspace_id": "another"})
	want[21].Reason = QuarantineNotItsRow
	want[22] = SettleResult{Done: SettleWritten}
	// One whose payload and columns tell of two requests is nobody's to write, and
	// not written: Python reads no such row either.
	for i, member := range []string{"id", "workspace_id", "key_hash", "credit_reservation_id", "lease_mark"} {
		inPayload(t, db, id(23+i), func(p map[string]any) { p[member] = "another" })
	}
	for i := 23; i < len(won); i++ {
		want[i].Reason = QuarantineNotItsRow
	}
	// A mark in one of its two places, of an open row and of one as it was won.
	apply(t, db, spanner.UpdateMap("tr_gateway_authorization", map[string]any{"authorization_id": id(28), "lease_mark": spanner.NullString{}}))
	set(29, maps.Clone(asWon))
	inPayload(t, db, id(29), func(p map[string]any) { delete(p, "lease_mark") })
	// No id in an open one that is not marked.
	set(30, map[string]any{"lease_mark": spanner.NullString{}})
	inPayload(t, db, id(30), func(p map[string]any) { delete(p, "id") })
	// And one whose envelope is not the one that the caller opened any more.
	set(32, maps.Clone(asWon))
	for i := 31; i < 33; i++ {
		inPayload(t, db, id(i), func(p map[string]any) { p["fastpath_envelope"] = "another" })
	}
	// Nor an open one with something that only an end fills, in its column or in both
	// places, nor one that has ended in its columns alone, or in its payload.
	at := time.Date(2026, 10, 14, 12, 5, 0, 0, time.UTC)
	for i, columns := range []map[string]any{
		{"zero_reap_at": at}, {"finalized_generation_id": won[34].Rows.Generation.ID}, {"terminal_at": at},
		{"settle_origins": []string{"async_v1"}}, {"finalization_outcome": "settled"},
		{"finalized_cost_microdollars": won[38].Winner.Charge}, {"finalized_cost_microdollars": 0},
	} {
		set(33+i, columns)
	}
	asWon["finalized_cost_microdollars"] = won[40].Winner.Charge
	columns := maps.Clone(asWon)
	columns["authorization_id"] = id(40)
	apply(t, db, spanner.UpdateMap("tr_gateway_authorization", columns))
	inPayload(t, db, id(41), func(p map[string]any) { maps.Copy(p, asWon) })
	for i, member := range []string{"settled", "finalization_outcome", "finalized_cost_microdollars"} {
		set(42+i, maps.Clone(asWon))
		inPayload(t, db, id(42+i), func(p map[string]any) { p[member] = nil })
	}
	// A mark that is not there is not an empty one, or one of another kind.
	for i, mark := range []any{"", map[string]any{}, 0} {
		set(45+i, map[string]any{"lease_mark": spanner.NullString{}})
		inPayload(t, db, id(45+i), func(p map[string]any) { p["lease_mark"] = mark })
	}
	inPayload(t, db, id(48), func(p map[string]any) { p["lease_mark"] = []string{"settle"} })
	// One with no mark that the caller found no front door to take is nobody's either,
	// and one that ended so has nothing more to be written.
	set(49, map[string]any{"lease_mark": spanner.NullString{}})
	won[49].Rows, won[49].Unwritable = nil, QuarantineNotItsRow
	set(50, map[string]any{"lease_mark": spanner.NullString{}})
	won[50].Rows, won[50].Unwritable = nil, QuarantineUnreadable
	want[50] = SettleResult{Done: SettleUnmarked}
	asEnded(t, db, won[51])
	want[51] = SettleResult{Done: SettleAlready}
	// One whose record says nothing of how it ended is not found to be the winner's, and
	// nor is one that ended as it did but is not what its settle writes.
	asEnded(t, db, won[52])
	won[52].Payload, won[52].Rows, won[52].Unwritable = "", nil, QuarantineUnreadable
	want[52].Reason = QuarantineUnreadable
	set(53, maps.Clone(asWon))
	want[53].Reason = QuarantineNotItsRow
	// A heartbeat that no column has is none, and its authorize's 0 is no heartbeat.
	inPayload(t, db, id(22), func(p map[string]any) { p["heartbeat_seq"], p["heartbeat_hash"] = 3, "old" })
	inPayload(t, db, id(0), func(p map[string]any) { p["heartbeat_seq"] = 0 })

	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
	before := wrote(t, db)
	got := writeSettles(t, s, won...)
	if !reflect.DeepEqual(got.Winners, want) {
		for i := range want {
			if got.Winners[i] != want[i] {
				t.Errorf("%d: %+v, want %+v", i, got.Winners[i], want[i])
			}
		}
	}
	// Only the one written changed a row or made one, but for the quarantine.
	for _, row := range wrote(t, db) {
		if slices.Contains(before, row) || strings.HasPrefix(row, "tr_lease_quarantine ") || strings.HasPrefix(row, "tr_key_limit ") ||
			strings.HasPrefix(row, "tr_settle_followup ") {
			continue
		}
		if !slices.ContainsFunc([]WonSettle{won[0], won[22]}, func(w WonSettle) bool {
			return strings.Contains(row, w.Row+" ") || strings.Contains(row, w.Rows.Generation.ID) ||
				w.Rows.Benchmark != nil && strings.Contains(row, w.Rows.Benchmark.ID)
		}) {
			t.Errorf("a row of a settle not written:\n%s", row)
		}
	}
	if usage := keyUsage(t, db, "key-vec-1", 0); usage[0] != 1000+won[0].Winner.Charge+won[22].Winner.Charge {
		t.Errorf("the key's usage is %d", usage[0])
	}
	kept := readQuarantine(t, db)
	if len(kept) != 46 {
		t.Errorf("%d quarantined, want 46", len(kept))
	}
	for _, i := range []int{22, 0} {
		inPayload(t, db, id(i), func(p map[string]any) {
			if p["settled"] != true || p["heartbeat_seq"] != json.Number("0") || p["heartbeat_hash"] != nil {
				t.Errorf("%d: settled with a heartbeat that its columns do not have: %v", i, p)
			}
		})
	}
	for i, w := range won {
		q, has := kept[w.Winner.AuthorizationID]
		if has != (want[i].Done == SettleQuarantined) {
			t.Errorf("%d: quarantined is %v", i, has)
		}
		if !has {
			continue
		}
		var entry Winner
		if err := json.Unmarshal(q.winner, &entry); err != nil || !reflect.DeepEqual(entry, w.Winner) {
			t.Errorf("%d: the winner kept is %s, %v", i, q.winner, err)
		}
		if q.ref != w.Ref || q.reason != want[i].Reason || !bytes.Equal(q.record, w.Record) ||
			!q.at.Equal(got.CommitTS) || q.searched.Valid {
			t.Errorf("%d: kept %+v", i, q)
		}
	}
}

// aHeartbeat is what a heartbeat writes in its row, beside its count of them.
func aHeartbeat(at time.Time) map[string]any {
	return map[string]any{"heartbeat_seq": int64(7), "heartbeat_at": at, "heartbeat_hash": "hash-7",
		"started_at": at.Truncate(time.Second), "selected_endpoint_id": "endpoint \"7\"", "delivered_usage": `{"output_tokens":5}`}
}

// A marked row that has a part of a heartbeat alone is not written, nor taken for
// written: Python reads neither.
func TestWriteSettlesHoldsAHeartbeatsColumnsToOneAnother(t *testing.T) {
	first := pythonSettles(t)[0]
	var settles []pythonSettle
	var rows []map[string]any
	var want []SettleResult
	add := func(columns map[string]any, result SettleResult) {
		settles = append(settles, first.as(t, fmt.Sprintf("beat-%d", len(settles))))
		rows, want = append(rows, columns), append(want, result)
	}
	whole := func(column string, value any) map[string]any {
		columns := aHeartbeat(time.Date(2026, 10, 14, 12, 0, 3, 250_000_000, time.UTC))
		columns[column] = value
		return columns
	}
	half := SettleResult{Done: SettleQuarantined, Reason: QuarantineNotItsRow}
	// Python's own are its to hold.
	for _, seq := range []int64{1, -1} {
		add(map[string]any{"heartbeat_seq": seq, "lease_mark": spanner.NullString{}}, SettleResult{Done: SettleUnmarked})
	}
	add(whole("heartbeat_seq", int64(1)), SettleResult{Done: SettleWritten})
	add(map[string]any{"heartbeat_seq": int64(0)}, SettleResult{Done: SettleWritten})
	add(whole("heartbeat_seq", int64(0)), half)
	add(whole("heartbeat_seq", int64(-1)), half)
	for column, value := range whole("heartbeat_seq", int64(1)) {
		// None of it, and nothing but it.
		add(whole(column, nil), half)
		add(map[string]any{column: value}, half)
	}
	won := make([]WonSettle, len(settles))
	for i, p := range settles {
		won[i] = p.won(t)
	}
	for _, settled := range []bool{false, true} {
		s, db := settleDB(t, settles)
		apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
		for i, columns := range rows {
			if settled {
				inPayload(t, db, won[i].Row, func(p map[string]any) { maps.Copy(p, saidOf(columns)) })
				maps.Copy(columns, map[string]any{"settled": true, "finalization_outcome": "settled",
					"finalized_cost_microdollars": won[i].Winner.Charge})
				if want[i].Done != SettleQuarantined {
					want[i].Done = SettleAlready
				}
			}
			rewrite(t, db, won[i].Row, columns)
			if _, python := columns["lease_mark"]; settled && !python {
				asEnded(t, db, won[i])
			}
		}
		for i, got := range writeSettles(t, s, won...).Winners {
			if got != want[i] {
				t.Errorf("settled is %v: %v: %+v, want %+v", settled, rows[i], got, want[i])
			}
		}
	}
}

// saidOf is what the payload of a row that ended says of some columns of a
// heartbeat.
func saidOf(columns map[string]any) map[string]any {
	out := map[string]any{}
	for _, m := range heartbeatMembers {
		value, has := columns[m.name]
		if at, is := value.(time.Time); is {
			value = at.Format("2006-01-02T15:04:05.000000Z")
			if at.Nanosecond() == 0 {
				value = at.Format(time.RFC3339)
			}
		}
		if has {
			out[m.name] = value
		}
	}
	return out
}

// A marked row that says it was settled is found written only if it is what the settle
// writes, to the letter, with the heartbeat that its columns have, and has nothing that
// only a zero reap writes. How one with no mark is damaged is Python's to find.
func TestWriteSettlesFindsOnlyAWholeRowWritten(t *testing.T) {
	first := pythonSettles(t)[0]
	at := time.Date(2026, 10, 14, 12, 0, 3, 250_000_000, time.UTC)
	type change struct {
		name             string
		python           bool
		columns, payload map[string]any
		// reservation is of the row's, and gone whether it has been deleted.
		reservation map[string]any
		gone        bool
		// unknown is whether the lease knew no origin of the winner's.
		unknown bool
		// written is whether it is the winner's all the same.
		written bool
	}
	zeroReap := []change{{name: "a zero reap's time", columns: map[string]any{"zero_reap_at": at}},
		{name: "a zero reap's generation", columns: map[string]any{"finalized_generation_id": "gen-1"}}}
	changes := append([]change{{name: "whole"}, {name: "whole", python: true}}, zeroReap...)
	for _, c := range zeroReap {
		c.python = true
		changes = append(changes, c)
	}
	for column, value := range map[string]any{"heartbeat_seq": int64(8), "heartbeat_at": at.Add(time.Microsecond), "heartbeat_hash": "another",
		"started_at": at, "selected_endpoint_id": "another", "delivered_usage": "{}"} {
		changes = append(changes, change{name: column, columns: map[string]any{column: value}},
			change{name: column, python: true, columns: map[string]any{column: value}})
	}
	// The request id is in two places, and the first origin is the winner's: another
	// wire's request can be noted after it.
	for name, columns := range map[string]map[string]any{
		"no request id in its column": {"gateway_request_id": spanner.NullString{}}, "another request id": {"gateway_request_id": "another"},
		"no origin": {"settle_origins": []string(nil)}, "none of its origins": {"settle_origins": []string{}},
		"another origin": {"settle_origins": []string{"another", "async_v1"}},
	} {
		changes = append(changes, change{name: name, columns: columns}, change{name: name, python: true, columns: columns})
	}
	changes = append(changes, change{name: "one more origin", written: true,
		columns: map[string]any{"settle_origins": []string{"async_v1", "another"}}},
		change{name: "another origin, and the lease knew none", written: true, unknown: true,
			columns: map[string]any{"settle_origins": []string{"another"}}})
	// Its reservation ends with it, and is deleted by a retention of its own.
	for name, columns := range map[string]map[string]any{
		"an open reservation": {"settled": false}, "a reservation that was charged": {"actual_micro": int64(1)}, "one that does not say what": {"actual_micro": spanner.NullInt64{}},
		"one of another usage": {"settled_usage_type": "BYOK"}, "one of no usage": {"settled_usage_type": spanner.NullString{}},
	} {
		changes = append(changes, change{name: name, reservation: columns}, change{name: name, python: true, reservation: columns})
	}
	changes = append(changes, change{name: "no reservation", gone: true, written: true})
	var members map[string]any
	if err := json.Unmarshal([]byte(first.won(t).Payload), &members); err != nil {
		t.Fatal(err)
	}
	maps.Copy(members, aHeartbeat(at))
	members["one more"] = nil
	for member := range members {
		changes = append(changes, change{name: "another " + member, payload: map[string]any{member: "another"}})
	}
	changes = append(changes, change{name: "another model_id", python: true, payload: map[string]any{"model_id": "another"}})
	var settles []pythonSettle
	for i := range changes {
		settles = append(settles, first.as(t, fmt.Sprintf("ended-%d", i)))
	}
	s, db := settleDB(t, settles)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
	won := make([]WonSettle, len(settles))
	for i, p := range settles {
		won[i] = p.won(t)
		rewrite(t, db, won[i].Row, aHeartbeat(at))
	}
	for i, got := range writeSettles(t, s, won...).Winners {
		if got != (SettleResult{Done: SettleWritten}) {
			t.Fatalf("%d: %+v", i, got)
		}
	}
	for i, c := range changes {
		if won[i].Rows, won[i].Unwritable = nil, QuarantineSettledOtherwise; c.python {
			rewrite(t, db, won[i].Row, map[string]any{"lease_mark": spanner.NullString{}})
		}
		if c.columns != nil {
			apply(t, db, spanner.UpdateMap("tr_gateway_authorization", with(c.columns, "authorization_id", won[i].Row)))
		}
		if c.payload != nil {
			inPayload(t, db, won[i].Row, func(p map[string]any) { maps.Copy(p, c.payload) })
		}
		if c.unknown {
			won[i].Winner.Work = json.RawMessage(`{"v":1}`)
		}
		held := settles[i].Settle[1].text("rid")
		if c.reservation != nil {
			apply(t, db, spanner.UpdateMap("tr_reservation", with(c.reservation, "reservation_id", held)))
		}
		if c.gone {
			apply(t, db, spanner.Delete("tr_reservation", spanner.Key{held}))
		}
	}
	for i, got := range writeSettles(t, s, won...).Winners {
		want := SettleResult{Done: SettleAlready}
		if !changes[i].python && !changes[i].written && i > 0 {
			want = SettleResult{Done: SettleQuarantined, Reason: QuarantineNotItsRow}
		}
		if got != want {
			t.Errorf("%s, python's %v: %+v, want %+v", changes[i].name, changes[i].python, got, want)
		}
	}
}

// with is a map with one more.
func with(of map[string]any, name string, value any) map[string]any {
	out := maps.Clone(of)
	out[name] = value
	return out
}

// keptWinner is a row of tr_lease_quarantine.
type keptWinner struct {
	ref            LeaseRef
	reason         string
	winner, record []byte
	searched       spanner.NullString
	at             time.Time
}

func readQuarantine(t *testing.T, db *spanner.Client) map[string]keptWinner {
	t.Helper()
	out := map[string]keptWinner{}
	if err := db.Single().Read(context.Background(), "tr_lease_quarantine", spanner.AllKeys(), []string{"authorization_id",
		"workspace_id", "lease_id", "reason", "winner", "record", "searched_to", "quarantined_at"}).Do(func(row *spanner.Row) error {
		var id string
		var q keptWinner
		if err := row.Columns(&id, &q.ref.Workspace, &q.ref.LeaseID, &q.reason, &q.winner, &q.record, &q.searched, &q.at); err != nil {
			return err
		}
		out[id] = q
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	return out
}

// keyUsage is a key's row: its usage, BYOK usage and three windows'.
func keyUsage(t *testing.T, db *spanner.Client, key string, shard int64) [5]int64 {
	t.Helper()
	row, err := db.Single().ReadRow(context.Background(), "tr_key_limit", spanner.Key{key, shard},
		[]string{"usage", "byok_usage", "day_usage", "week_usage", "month_usage"})
	if err != nil {
		t.Fatal(err)
	}
	var out [5]int64
	if err := row.Columns(&out[0], &out[1], &out[2], &out[3], &out[4]); err != nil {
		t.Fatal(err)
	}
	return out
}

// A winner stays in quarantine, with how far the archive was read for it,
// until a commit writes it, or finds it written or Python's. One whose reason
// changes says the new one, with its record.
func TestWriteSettlesKeepsAQuarantineUntilItsSettleIsWritten(t *testing.T) {
	settles := pythonSettles(t)[:2]
	s, db := settleDB(t, settles)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
	first, second := settles[0].won(t), settles[1].won(t)
	ids := []string{first.Winner.AuthorizationID, second.Winner.AuthorizationID}
	want := func(when string, won []WonSettle, results ...SettleResult) map[string]keptWinner {
		t.Helper()
		if got := writeSettles(t, s, won...); !reflect.DeepEqual(got.Winners, results) {
			t.Fatalf("%s: %+v, want %+v", when, got.Winners, results)
		}
		return readQuarantine(t, db)
	}
	without := func(w WonSettle, why string) WonSettle {
		w.Rows, w.Unwritable = nil, why
		return w
	}
	bad := SettleResult{Done: SettleQuarantined, Reason: QuarantineUnreadable}
	waits := []WonSettle{without(first, QuarantineUnreadable), without(second, QuarantineUnreadable)}
	if began := want("not to be read", waits, bad, bad); len(began) != 2 {
		t.Fatalf("kept %+v", began)
	}
	for _, id := range ids {
		apply(t, db, spanner.UpdateMap("tr_lease_quarantine", map[string]any{"authorization_id": id, "searched_to": "2026/10/14/a"}))
	}
	searched := readQuarantine(t, db)
	if kept := want("again", waits, bad, bad); !reflect.DeepEqual(kept, searched) {
		t.Errorf("again: kept %+v, want %+v", kept, searched)
	}
	for _, c := range []struct{ of, in []string }{{[]string{ids[1], "another"}, ids[1:]}, {nil, nil}} {
		got, err := s.ReadQuarantined(context.Background(), c.of)
		if err != nil || len(got) != len(c.in) || len(c.in) > 0 && got[ids[1]] != QuarantineUnreadable {
			t.Errorf("of %v, %v are in quarantine, %v", c.of, got, err)
		}
	}
	changed := want("another reason", []WonSettle{without(first, QuarantineNotItsRow)},
		SettleResult{Done: SettleQuarantined, Reason: QuarantineNotItsRow})
	expect := searched[ids[0]]
	expect.reason = QuarantineNotItsRow
	if !reflect.DeepEqual(changed[ids[0]], expect) || !reflect.DeepEqual(changed[ids[1]], searched[ids[1]]) {
		t.Errorf("changed: kept %+v", changed)
	}
	if kept := want("can be written", []WonSettle{first}, SettleResult{Done: SettleWritten}); len(kept) != 1 || kept[ids[1]].reason == "" {
		t.Errorf("written: kept %+v", kept)
	}
	// The second is Python's after all, and then is written by it.
	rewrite(t, db, second.Row, map[string]any{"lease_mark": spanner.NullString{}})
	if kept := want("Python's", waits[1:], SettleResult{Done: SettleUnmarked}); len(kept) != 0 {
		t.Errorf("Python's: kept %+v", kept)
	}
	rewrite(t, db, second.Row, map[string]any{"lease_mark": "settle"})
	if kept := want("marked", waits[1:], bad); len(kept) != 1 {
		t.Errorf("marked: kept %+v", kept)
	}
	// Or by a hand, once it has mended the whole row.
	ended := map[string]any{"authorization_id": second.Row, "settled": true, "finalization_outcome": "settled",
		"finalized_cost_microdollars": second.Winner.Charge}
	apply(t, db, spanner.UpdateMap("tr_gateway_authorization", ended))
	if kept := want("mended in its columns alone", waits[1:], SettleResult{Done: SettleQuarantined, Reason: QuarantineNotItsRow}); len(kept) != 1 {
		t.Errorf("mended in its columns alone: kept %+v", kept)
	}
	rewrite(t, db, second.Row, ended)
	if kept := want("mended otherwise than it is written", waits[1:], SettleResult{Done: SettleQuarantined, Reason: QuarantineNotItsRow}); len(kept) != 1 {
		t.Errorf("mended otherwise than it is written: kept %+v", kept)
	}
	rowEnded(t, db, second)
	if kept := want("mended, but for its reservation", waits[1:], SettleResult{Done: SettleQuarantined, Reason: QuarantineNotItsRow}); len(kept) != 1 {
		t.Errorf("mended, but for its reservation: kept %+v", kept)
	}
	asEnded(t, db, second)
	if kept := want("found written", waits[1:], SettleResult{Done: SettleAlready}); len(kept) != 0 {
		t.Errorf("found written: kept %+v", kept)
	}
}

// charging has a settle cost something else, as its winner and its payload say.
func charging(t *testing.T, w *WonSettle, cost int64) {
	t.Helper()
	const member = `"finalized_cost_microdollars":%d,`
	was := fmt.Sprintf(member, w.Winner.Charge)
	if strings.Count(w.Payload, was) != 1 {
		t.Fatalf("the payload of %s has no %s", w.Row, was)
	}
	w.Winner.Charge, w.Payload = cost, strings.Replace(w.Payload, was, fmt.Sprintf(member, cost), 1)
}

// chargedAs has a settle charged as another usage, as its rows and its payload say.
func chargedAs(t *testing.T, w *WonSettle, usage string) {
	t.Helper()
	const member = `"finalized_usage_type":%q,`
	was := fmt.Sprintf(member, w.usageType(t))
	if strings.Count(w.Payload, was) != 1 || w.Rows.UsageType != w.usageType(t) {
		t.Fatalf("the payload of %s has no %s, or its rows have another", w.Row, was)
	}
	w.Rows.UsageType, w.Payload = usage, strings.Replace(w.Payload, was, fmt.Sprintf(member, usage), 1)
}

// rekey makes a settle another key's, in its row and in what is to be written.
func rekey(t *testing.T, db *spanner.Client, w *WonSettle, key string) {
	t.Helper()
	was, is := fmt.Sprintf(`"key_hash":%q`, w.Rows.KeyHash), fmt.Sprintf(`"key_hash":%q`, key)
	if strings.Count(w.Payload, was) != 1 {
		t.Fatalf("the payload of %s has no %s", w.Row, was)
	}
	rewrite(t, db, w.Row, map[string]any{"key_hash": key})
	w.Rows.KeyHash, w.Payload = key, strings.Replace(w.Payload, was, is, 1)
}

// A batch's usage is summed for each shard of each key. A shard that is gone,
// or that takes nothing, books on the first, and a deleted key's usage is told
// and nowhere booked.
func TestWriteSettlesBooksEachShardOnce(t *testing.T) {
	settles := pythonSettles(t)[:8]
	s, db := settleDB(t, settles)
	for shard := range int64(2) {
		apply(t, db, keyRow("key-vec-1", shard, spanner.NullTime{}, nil))
	}
	apply(t, db, keyRow("key-vec-1", 5, spanner.NullTime{}, map[string]any{"reserved": int64(-1)}))
	won := make([]WonSettle, len(settles))
	for i, p := range settles {
		won[i] = p.won(t)
		charging(t, &won[i], 1<<i)
		chargedAs(t, &won[i], "Credits")
	}
	for i, shard := range []int64{0, 1, 1, 0, 9, 3, 9, 5} {
		won[i].Rows.Shard = shard
	}
	chargedAs(t, &won[3], "BYOK")
	for _, i := range []int{5, 6} {
		rekey(t, db, &won[i], "deleted")
	}
	got := writeSettles(t, s, won...)
	want := results(slices.Repeat([]SettleDone{SettleWritten}, len(won))...)
	want[5].Reason, want[6].Reason = QuarantineUnbooked, QuarantineUnbooked
	if !reflect.DeepEqual(got.Winners, want) {
		t.Fatalf("%+v", got.Winners)
	}
	if want := []MissedUsage{{KeyHash: "deleted", Shard: 3, Micro: 32}, {KeyHash: "deleted", Shard: 9, Micro: 64},
		{KeyHash: "key-vec-1", Shard: 5, Micro: 128, Booked: true}, {KeyHash: "key-vec-1", Shard: 9, Micro: 16, Booked: true}}; !reflect.DeepEqual(got.Missed, want) {
		t.Errorf("missed %+v, want %+v", got.Missed, want)
	}
	if zero := keyUsage(t, db, "key-vec-1", 0); zero != [5]int64{1000 + 1 + 16 + 128, 500 + 8, 153, 153, 153} {
		t.Errorf("shard 0 has %v", zero)
	}
	if one := keyUsage(t, db, "key-vec-1", 1); one != [5]int64{1000 + 2 + 4, 500, 6, 6, 6} {
		t.Errorf("shard 1 has %v", one)
	}
	if five := keyUsage(t, db, "key-vec-1", 5); five != [5]int64{1000, 500, 10, 20, 30} {
		t.Errorf("shard 5 has %v", five)
	}
	// The charges that no counter has are kept, with their records, and stay when
	// the batch is sent again, as after a reply that was lost.
	kept := readQuarantine(t, db)
	if len(kept) != 2 {
		t.Fatalf("kept %+v", kept)
	}
	for _, w := range won[5:7] {
		q := kept[w.Winner.AuthorizationID]
		if q.reason != QuarantineUnbooked || q.ref != w.Ref || !bytes.Equal(q.record, w.Record) || !q.at.Equal(got.CommitTS) {
			t.Errorf("kept %+v", q)
		}
	}
	before := whole(t, db)
	won[5].Record = append(slices.Clone(won[5].Record), ' ')
	for i := range want {
		want[i].Done = SettleAlready
	}
	if again := writeSettles(t, s, won...); !reflect.DeepEqual(again.Winners, want) || again.Missed != nil {
		t.Errorf("again: %+v", again)
	}
	same(t, whole(t, db), before)
}

// What finds no shard 0 is told of as booked nowhere only with all of it told of:
// shard 0's own usage, which nothing has said is moved, fails the commit first.
func TestAKeysUsageIsBookedNowhereOnlyOnceAllOfItIsToldOf(t *testing.T) {
	s, db := isolatedCompareStore(t)
	zero, nine := keyShard{"gone", 0}, keyShard{"gone", 9}
	type usages = map[usageRow]int64
	usage := usages{{zero, false}: 5, {nine, false}: 7, {nine, true}: 11}
	book := func(usage usages, moved map[keyShard]movedUsage) (missed []MissedUsage, err error) {
		_, err = db.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) (err error) {
			missed, _, err = s.bookKeyUsage(ctx, txn, usage, moved)
			return err
		})
		return missed, err
	}
	var gone *shardsGone
	if missed, err := book(usage, map[keyShard]movedUsage{nine: toNowhere}); !errors.As(err, &gone) ||
		!slices.Equal(gone.rows, []usageRow{{zero, false}}) {
		t.Errorf("missed %+v, %v", missed, err)
	}
	// So does what was moved to a shard 0 that is no longer there.
	gone = nil
	if missed, err := book(usages{{nine, false}: 7}, map[keyShard]movedUsage{nine: toShardZero}); !errors.As(err, &gone) ||
		!slices.Equal(gone.rows, []usageRow{{zero, false}}) {
		t.Errorf("missed %+v, %v", missed, err)
	}
	// More than a counter holds is for a hand, and not to be tried again.
	if missed, err := book(usages{{zero, false}: math.MaxInt64, {nine, false}: 1}, map[keyShard]movedUsage{nine: toShardZero}); !errors.As(err, new(LocalError)) {
		t.Errorf("missed %+v, %v", missed, err)
	}
	all := map[keyShard]movedUsage{zero: toNowhere, nine: toNowhere}
	want := []MissedUsage{{KeyHash: "gone", Micro: 5}, {KeyHash: "gone", Shard: 9, Micro: 7}, {KeyHash: "gone", Shard: 9, Micro: 11, BYOK: true}}
	if missed, err := book(usage, all); err != nil || !reflect.DeepEqual(missed, want) {
		t.Errorf("missed %+v, %v, want %+v", missed, err, want)
	}
	// A hand has put a counter back since that none of it can go to, and then shard
	// 0's, and then its own.
	gone = nil
	apply(t, db, keyRow("gone", 5, spanner.NullTime{}, nil))
	if missed, err := book(usage, all); !errors.As(err, &gone) {
		t.Errorf("missed %+v, %v", missed, err)
	}
	apply(t, db, keyRow("gone", 0, spanner.NullTime{}, nil))
	want = want[1:]
	for i := range want {
		want[i].Booked = true
	}
	if missed, err := book(usage, all); err != nil || !reflect.DeepEqual(missed, want) {
		t.Errorf("missed %+v, %v, want %+v", missed, err, want)
	}
	apply(t, db, keyRow("gone", 9, spanner.NullTime{}, map[string]any{"reserved": int64(-1)}))
	if missed, err := book(usage, all); err != nil || !reflect.DeepEqual(missed, want) {
		t.Errorf("missed %+v, %v, want %+v", missed, err, want)
	}
	apply(t, db, keyRow("gone", 9, spanner.NullTime{}, nil))
	if missed, err := book(usage, all); err != nil || missed != nil {
		t.Errorf("missed %+v, %v, want none", missed, err)
	}
	if zero, nine := keyUsage(t, db, "gone", 0), keyUsage(t, db, "gone", 9); zero[0] != 1029 || zero[1] != 522 || nine[0] != 1007 || nine[1] != 511 {
		t.Errorf("the key has %v and %v", zero, nine)
	}
}

// A key deleted between the read that moves its usage to shard 0 and the commit
// that books it there has that usage told, and not booked; one whose shards
// never stop changing fails its batch.
func TestWriteSettlesOfKeysThatChangeUnderIt(t *testing.T) {
	settles := pythonSettles(t)[:3]
	s, db := settleDB(t, settles)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
	won := []WonSettle{settles[0].won(t), settles[1].won(t)}
	won[0].Rows.Shard = 9
	reads := 0
	s.usageMoved = func() {
		if reads++; reads == 1 {
			apply(t, db, spanner.Delete("tr_key_limit", spanner.Key{"key-vec-1", int64(0)}))
		}
	}
	got := writeSettles(t, s, won...)
	unbooked := SettleResult{Done: SettleWritten, Reason: QuarantineUnbooked}
	if !reflect.DeepEqual(got.Winners, []SettleResult{unbooked, unbooked}) || reads != 2 {
		t.Fatalf("%+v after %d reads", got.Winners, reads)
	}
	if want := []MissedUsage{{KeyHash: "key-vec-1", Shard: 0, Micro: won[1].Winner.Charge},
		{KeyHash: "key-vec-1", Shard: 9, Micro: won[0].Winner.Charge}}; !reflect.DeepEqual(got.Missed, want) {
		t.Errorf("missed %+v, want %+v", got.Missed, want)
	}

	s, db = settleDB(t, settles)
	won = []WonSettle{settles[0].won(t), settles[1].won(t), settles[2].won(t)}
	for i := range won {
		key := fmt.Sprintf("key-%d", i)
		won[i].Rows.KeyHash = key
		apply(t, db, keyRow(key, 0, spanner.NullTime{}, nil))
		rewrite(t, db, won[i].Row, map[string]any{"key_hash": key})
	}
	gone := func() {
		apply(t, db, spanner.Delete("tr_key_limit", spanner.Key{fmt.Sprintf("key-%d", reads), int64(0)}))
	}
	reads = 0
	gone()
	s.usageMoved = func() { reads++; gone() }
	if got, err := s.WriteSettles(context.Background(), won); err == nil || reads != 3 {
		t.Errorf("wrote %+v, %v, after %d reads", got, err, reads)
	}
	for _, row := range wrote(t, db) {
		if !strings.HasPrefix(row, "tr_gateway_authorization ") && !strings.HasPrefix(row, "tr_reservation ") || strings.Contains(row, " settled=true ") {
			t.Errorf("a batch that failed wrote\n%s", row)
		}
	}
}

// listening is a store of the database's that tells of each request before it is sent,
// in the order they are.
func listening(t *testing.T, db *spanner.Client, hears func(request any)) *Store {
	t.Helper()
	name := db.DatabaseName()
	client, err := emulator.Client(context.Background(), name[strings.LastIndex(name, "/")+1:], option.WithGRPCDialOption(
		grpc.WithChainStreamInterceptor(storetest.FaultStreamInterceptor(func(_ context.Context, _ string, request any) error {
			hears(request)
			return nil
		}))), option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(func(ctx context.Context, method string, request, reply any, conn *grpc.ClientConn,
		call grpc.UnaryInvoker, opts ...grpc.CallOption) error {
		hears(request)
		return call(ctx, method, request, reply, conn, opts...)
	})))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	s, err := New(client, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	return s
}

// A key's usage is booked in the windows of the time just before it is, not of
// the claims', which may have waited since.
func TestWriteSettlesBooksInTheWindowsOfItsTime(t *testing.T) {
	settle := pythonSettles(t)[0]
	_, db := settleDB(t, []pythonSettle{settle})
	var asked []string
	s := listening(t, db, func(request any) {
		switch r := request.(type) {
		case *sppb.ReadRequest:
			asked = append(asked, "read "+r.Table)
		case *sppb.ExecuteSqlRequest:
			asked = append(asked, strings.Join(strings.Fields(r.Sql), " "))
		}
	})
	booked := time.Date(2026, 12, 19, 12, 0, 0, 0, time.UTC)
	s.booksAt = func(time.Time) time.Time { return booked }
	// Usage of another day, week and month.
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{Time: booked.AddDate(0, -1, 0), Valid: true}, nil))
	won := settle.won(t)
	if got := writeSettles(t, s, won); !reflect.DeepEqual(got.Winners, results(SettleWritten)) {
		t.Fatalf("%+v", got.Winners)
	}
	// It asks for the time once the claims and the key's rows are its own, and before
	// it reads what the key has then.
	at := func(what string) int {
		return slices.IndexFunc(asked, func(sql string) bool { return strings.Contains(sql, what) })
	}
	claim, reservation := at(" UPDATE tr_gateway_authorization "), at(" UPDATE tr_reservation ")
	clock, counters := slices.Index(asked, "SELECT CURRENT_TIMESTAMP()"), slices.Index(asked, "read tr_key_limit")
	if claim < 0 || reservation < claim || counters < reservation || clock < counters || slices.Index(asked[clock:], "read tr_key_limit") < 0 {
		t.Errorf("it asked, in this order:\n%s", strings.Join(asked, "\n"))
	}
	charge := won.Winner.Charge
	if got := keyUsage(t, db, "key-vec-1", 0); got != [5]int64{1000 + charge, 500, charge, charge, charge} {
		t.Errorf("the key has %v", got)
	}
	row, err := db.Single().ReadRow(context.Background(), "tr_key_limit", spanner.Key{"key-vec-1", int64(0)},
		[]string{"day_start", "week_start", "month_start"})
	if err != nil {
		t.Fatal(err)
	}
	var starts [3]time.Time
	if err := row.Columns(&starts[0], &starts[1], &starts[2]); err != nil {
		t.Fatal(err)
	}
	day, week, month := keywindow.Floors(booked)
	if starts != [3]time.Time{day, week, month} {
		t.Errorf("the windows began at %v, want %v", starts, [3]time.Time{day, week, month})
	}
}

// A settled row is eligible for deletion 30 days after its terminal_at. Once
// Spanner deletes the authorization, reservation, and generation rows, a pack
// worked again finds no row, writes nothing twice, and quarantines the winner.
func TestWriteSettlesQuarantinesSettledRowDeletedByRetention(t *testing.T) {
	settle := pythonSettles(t)[0]
	s, db := settleDB(t, []pythonSettle{settle})
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
	won := settle.won(t)
	if got := writeSettles(t, s, won); !reflect.DeepEqual(got.Winners, results(SettleWritten)) {
		t.Fatalf("first write: %+v", got)
	}
	resID := settle.Settle[1].text("rid")
	for table, key := range map[string]spanner.Key{
		"tr_gateway_authorization": {won.Row},
		"tr_reservation":           {resID},
		"tr_generation":            {won.Rows.Generation.ID},
	} {
		row, err := db.Single().ReadRow(context.Background(), table, key, []string{"terminal_at"})
		if err != nil {
			t.Fatalf("%s terminal_at read: %v", table, err)
		}
		var terminalAt spanner.NullTime
		if err := row.Columns(&terminalAt); err != nil || !terminalAt.Valid {
			t.Fatalf("%s terminal_at = %v, %v; want set", table, terminalAt, err)
		}
	}

	// Simulate Spanner's background row deletion policy removing the settled rows.
	apply(t, db,
		spanner.Delete("tr_gateway_authorization", spanner.Key{won.Row}),
		spanner.Delete("tr_reservation", spanner.Key{resID}),
		spanner.Delete("tr_generation", spanner.Key{won.Rows.Generation.ID}),
	)
	afterDelete := whole(t, db)

	again := writeSettles(t, s, won)
	want := []SettleResult{{Done: SettleQuarantined, Reason: QuarantineRowMissing}}
	if !reflect.DeepEqual(again.Winners, want) || again.Missed != nil {
		t.Fatalf("replay after deletion: %+v, want %+v", again, want)
	}
	kept := readQuarantine(t, db)
	q, has := kept[won.Winner.AuthorizationID]
	if len(kept) != 1 || !has || q.reason != QuarantineRowMissing || !bytes.Equal(q.record, won.Record) {
		t.Fatalf("quarantine after deletion: %+v", kept)
	}
	nonQuarantine := func(rows []string) []string {
		return slices.DeleteFunc(slices.Clone(rows), func(row string) bool {
			return strings.HasPrefix(row, "tr_lease_quarantine ")
		})
	}
	same(t, nonQuarantine(whole(t, db)), nonQuarantine(afterDelete))
}

// A settle that charges nothing leaves its key alone, as Python does: its
// windows are not turned, and a deleted key is not told of.
func TestWriteSettlesOfNoChargeLeavesTheKeyAlone(t *testing.T) {
	settles := pythonSettles(t)[:2]
	s, db := settleDB(t, settles)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{Time: time.Date(2020, 1, 1, 0, 0, 0, 0, time.UTC), Valid: true}, nil))
	key := func() (out []string) {
		for _, row := range whole(t, db) {
			if strings.HasPrefix(row, "tr_key_limit") {
				out = append(out, row)
			}
		}
		return out
	}
	before := key()
	first, second := settles[0].won(t), settles[1].won(t)
	first.Winner.Charge, second.Winner.Charge = 0, 0
	second.Rows.KeyHash = first.Rows.KeyHash
	got := writeSettles(t, s, first, second)
	if !reflect.DeepEqual(got.Winners, results(SettleWritten, SettleWritten)) || len(got.Missed) != 0 {
		t.Fatalf("%+v", got)
	}
	if after := key(); len(before) != 1 || !slices.Equal(after, before) {
		t.Errorf("the key has %v, want %v", after, before)
	}

	// Nor is it kept for a hand beside one of the key's whose usage no counter took.
	s, _ = settleDB(t, settles)
	first, second = settles[0].won(t), settles[1].won(t)
	second.Winner.Charge = 0
	got = writeSettles(t, s, first, second)
	if want := []SettleResult{{Done: SettleWritten, Reason: QuarantineUnbooked}, {Done: SettleWritten}}; first.usageOf() != second.usageOf() ||
		!reflect.DeepEqual(got.Winners, want) {
		t.Errorf("%+v, want %+v", got.Winners, want)
	}
}

// A claimed settle's reservation is settled in the same commit, or neither is.
func TestWriteSettlesNeedsEachReservation(t *testing.T) {
	settles := pythonSettles(t)[:2]
	s, db := settleDB(t, settles)
	before := wrote(t, db)
	won := []WonSettle{settles[0].won(t), settles[1].won(t)}
	_, err := db.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		claimed, now, err := claimSettles(ctx, txn, won)
		if err != nil || len(claimed) != 2 {
			t.Fatalf("claimed %v, %v", claimed, err)
		}
		claimed[won[1].Row] = claimedSettle{reservation: "gone"}
		return s.writeClaimed(ctx, txn, won, claimed, now, nil, &SettleWrites{Winners: make([]SettleResult, 2)})
	})
	if err == nil || !strings.Contains(err.Error(), "1 reservations of 2 settles") {
		t.Errorf("wrote them, %v", err)
	}
	same(t, wrote(t, db), before)
}

// What fails one winner's rows past its claim fails the batch, whole.
func TestWriteSettlesWritesAllOrNothing(t *testing.T) {
	settles := pythonSettles(t)[:3]
	for name, spoil := range map[string]func(db *spanner.Client, won []WonSettle){
		// Spanner refuses this one, and the store the others: each by an error that
		// says it is of what was sent.
		"a_generation_is_there": func(db *spanner.Client, won []WonSettle) {
			g := won[2].Rows.Generation
			apply(t, db, spanner.InsertMap("tr_generation", map[string]any{"generation_id": g.ID, "workspace_id": "w", "key_hash": "k",
				"created_at": g.CreatedAt, "terminal_at": g.CreatedAt, "payload": "{}"}))
		},
		"a_key_has_shards_but_no_first": func(db *spanner.Client, won []WonSettle) {
			apply(t, db, spanner.Delete("tr_key_limit", spanner.Key{"key-vec-1", int64(0)}), keyRow("key-vec-1", 2, spanner.NullTime{}, nil))
			won[2].Rows.Shard = 1
		},
		"a_sum_past_the_range": func(_ *spanner.Client, won []WonSettle) {
			won[0].Winner.Charge, won[2].Winner.Charge = 1<<62, 1<<62
		},
	} {
		t.Run(name, func(t *testing.T) {
			s, db := settleDB(t, settles)
			apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
			won := []WonSettle{settles[0].won(t), settles[1].won(t), settles[2].won(t)}
			won[1].Rows, won[1].Unwritable = nil, QuarantineUnreadable
			spoil(db, won)
			before := wrote(t, db)
			got, err := s.WriteSettles(context.Background(), won)
			if err == nil {
				t.Fatalf("wrote %+v", got)
			}
			var local LocalError
			if errors.As(err, &local) == (status.Code(err) == codes.AlreadyExists) || errors.As(err, &local) == (name == "a_generation_is_there") {
				t.Errorf("the error is %v", err)
			}
			same(t, wrote(t, db), before)
		})
	}
}

// Another node writes a batch while this one has claimed its rows and not
// committed: this one's transaction is tried again, and finds every row written, or
// kept as the other left it. So does one whose own reply was lost. Each batch is
// written once, whole.
func TestWriteSettlesFromTwoNodesAtOnce(t *testing.T) {
	settles := pythonSettles(t)
	s, db := settleDB(t, settles)
	other, err := New(db, testConfig())
	if err != nil {
		t.Fatal(err)
	}
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
	won := make([]WonSettle, len(settles))
	written, found := make([]SettleResult, len(won)), make([]SettleResult, len(won))
	var usage int64
	for i, p := range settles {
		won[i] = p.won(t)
		written[i].Done, found[i].Done = SettleWritten, SettleAlready
		usage += won[i].Winner.Charge
	}
	won[4].Rows, won[4].Unwritable = nil, QuarantineUnreadable
	written[4] = SettleResult{Done: SettleQuarantined, Reason: QuarantineUnreadable}
	found[4] = written[4]
	usage -= won[4].Winner.Charge
	// One whose key has no counters, so its charge is in quarantine alone.
	rekey(t, db, &won[2], "gone")
	written[2].Reason, found[2].Reason = QuarantineUnbooked, QuarantineUnbooked
	usage -= won[2].Winner.Charge

	var once []string
	s.booksAt = func(now time.Time) time.Time {
		if once == nil {
			if got := writeSettles(t, other, won...); !reflect.DeepEqual(got.Winners, written) {
				t.Errorf("the other: %+v, want %+v", got.Winners, written)
			}
			once = whole(t, db)
		}
		return now
	}
	for _, when := range []string{"at once", "again"} {
		if got := writeSettles(t, s, won...); !reflect.DeepEqual(got.Winners, found) || got.Missed != nil || once == nil {
			t.Errorf("%s: %+v, want %+v", when, got, found)
		}
		same(t, whole(t, db), once)
	}
	if got := keyUsage(t, db, "key-vec-1", 0)[0]; got != 1000+usage {
		t.Errorf("the key's usage is %d, want %d", got, 1000+usage)
	}
	if kept := readQuarantine(t, db); len(kept) != 2 {
		t.Errorf("kept %+v", kept)
	}
}

// A commit that Spanner has tried again says what its last try did, and nothing of
// the one before.
func TestWriteSettlesSaysNothingOfATryThatFailed(t *testing.T) {
	settles := pythonSettles(t)[:2]
	s, db := settleDB(t, settles)
	apply(t, db, keyRow("key-vec-1", 0, spanner.NullTime{}, nil))
	won := []WonSettle{settles[0].won(t), settles[1].won(t)}
	mark := func(v any) {
		apply(t, db, spanner.UpdateMap("tr_gateway_authorization", map[string]any{"authorization_id": won[1].Row, "workspace_id": v}))
	}
	mark("another")
	tries := 0
	s.booksAt = func(now time.Time) time.Time {
		if tries++; tries == 1 {
			mark(won[1].Ref.Workspace)
		}
		return now
	}
	if got := writeSettles(t, s, won...); !reflect.DeepEqual(got.Winners, results(SettleWritten, SettleWritten)) || tries < 2 {
		t.Errorf("%+v after %d tries", got.Winners, tries)
	}
	if kept := readQuarantine(t, db); len(kept) != 0 {
		t.Errorf("kept %+v", kept)
	}
}

// Usage that finds no row to take it goes to shard 0 if that one does, waits for a
// hand if the key has others alone, and goes nowhere if it has none, with all of
// the key's that was to move before.
func TestMoveUsageSaysWhereAKeysUsageGoes(t *testing.T) {
	s, db := isolatedCompareStore(t)
	deleted := map[string]any{"reserved": int64(-1)}
	apply(t, db, keyRow("whole", 0, spanner.NullTime{}, nil), keyRow("other", 3, spanner.NullTime{}, nil),
		keyRow("closed", 0, spanner.NullTime{}, deleted), keyRow("closed", 3, spanner.NullTime{}, nil))
	type moves = map[keyShard]movedUsage
	at := func(key string, shard int64) keyShard { return keyShard{key, shard} }
	for name, tc := range map[string]struct {
		gone          []keyShard
		before, after moves
		refused       string
	}{
		"to_shard_0":         {[]keyShard{at("whole", 9)}, moves{}, moves{at("whole", 9): toShardZero}, ""},
		"shard_0_is_back":    {[]keyShard{at("whole", 0)}, moves{}, moves{}, ""},
		"shard_0_is_not":     {[]keyShard{at("other", 9)}, moves{}, nil, "neither shard 9"},
		"shard_0_takes_none": {[]keyShard{at("closed", 9)}, moves{}, nil, "neither shard 9"},
		"its_own_takes_none": {[]keyShard{at("closed", 0)}, moves{}, nil, "neither shard 0"},
		"a_deleted_key":      {[]keyShard{at("gone", 9)}, moves{}, moves{at("gone", 9): toNowhere}, ""},
		"deleted_as_it_moved": {[]keyShard{at("gone", 0)}, moves{at("gone", 9): toShardZero, at("whole", 9): toShardZero},
			moves{at("gone", 9): toNowhere, at("gone", 0): toNowhere, at("whole", 9): toShardZero}, ""},
		"two_keys": {[]keyShard{at("gone", 1), at("whole", 1), at("whole", 2)}, moves{},
			moves{at("gone", 1): toNowhere, at("whole", 1): toShardZero, at("whole", 2): toShardZero}, ""},
	} {
		var gone []usageRow
		for _, k := range tc.gone {
			gone = append(gone, usageRow{keyShard: k})
		}
		err := s.moveUsage(context.Background(), gone, tc.before)
		if tc.refused != "" {
			if local := (LocalError{}); !errors.As(err, &local) || !strings.Contains(err.Error(), tc.refused) {
				t.Errorf("%s: %v, want %q", name, err, tc.refused)
			}
			continue
		}
		if err != nil || !reflect.DeepEqual(tc.before, tc.after) {
			t.Errorf("%s: %v, %v, want %v", name, tc.before, err, tc.after)
		}
	}
}

// A batch that cannot be what its caller means is refused before Spanner is
// asked anything.
func TestWriteSettlesRefusesABatch(t *testing.T) {
	s := spikeStore(t)
	good := pythonSettles(t)[0].won(t)
	many := func(n, bytes int) []WonSettle {
		out := make([]WonSettle, n)
		for i := range out {
			out[i] = good
			out[i].Row, out[i].Winner.AuthorizationID = storetest.UniqueID("gwa"), storetest.UniqueID("gwa")
			out[i].Record = make([]byte, bytes)
		}
		return out
	}
	rows := func(change func(*SettleRows)) []WonSettle {
		w, r := good, *good.Rows
		change(&r)
		w.Rows = &r
		return []WonSettle{w}
	}
	won := func(change func(*WonSettle)) []WonSettle {
		w := good
		change(&w)
		return []WonSettle{w}
	}
	for name, tc := range map[string]struct {
		won []WonSettle
		why string
	}{
		"too_many": {many(MaxSettleWinners+1, 1), "201 settles in one batch, over 200"},
		"too_long": {many(2, MaxSettleBytes/2+1), "bytes of records in one batch"},
		"twice":    {[]WonSettle{good, good}, "twice in one batch"},
		"one_winner_twice": {func() []WonSettle {
			two := many(2, 1)
			two[1].Winner.AuthorizationID = two[0].Winner.AuthorizationID
			return two
		}(), "twice in one batch"},
		"one_row_twice": {func() []WonSettle {
			two := many(2, 1)
			two[1].Row = two[0].Row
			return two
		}(), "twice in one batch"},
		"rows_of_no_row":     {won(func(w *WonSettle) { w.Row, w.Envelope = "", "" }), "no row of its own"},
		"no_envelope":        {won(func(w *WonSettle) { w.Envelope = "" }), "no envelope with it"},
		"no_row_to_envelope": {won(func(w *WonSettle) { w.Row, w.Rows, w.Unwritable = "", nil, QuarantineRowMissing }), "no envelope with it"},
		"no_authorization":   {won(func(w *WonSettle) { w.Winner.AuthorizationID = "" }), "no authorization or no lease"},
		"no_workspace":       {won(func(w *WonSettle) { w.Ref.Workspace = "" }), "no authorization or no lease"},
		"no_lease":           {won(func(w *WonSettle) { w.Ref.LeaseID = "" }), "no authorization or no lease"},
		"a_refund":           {won(func(w *WonSettle) { w.Winner.Kind = "refund" }), "not won by a settle"},
		"below_nought":       {won(func(w *WonSettle) { w.Winner.Charge = -1 }), "not won by a settle"},
		"no_rows_and_no_why": {won(func(w *WonSettle) { w.Rows = nil }), "or why it has none"},
		"rows_and_a_why":     {won(func(w *WonSettle) { w.Unwritable = QuarantineUnreadable }), "or why it has none"},
		"no_record":          {won(func(w *WonSettle) { w.Record = nil }), "has no record"},
		"no_payload":         {won(func(w *WonSettle) { w.Payload = "" }), "not a JSON object with a member"},
		"an_empty_payload":   {won(func(w *WonSettle) { w.Payload = "{}" }), "not a JSON object with a member"},
		"a_list":             {won(func(w *WonSettle) { w.Payload = "[1]" }), "not a JSON object with a member"},
		"cut_short":          {won(func(w *WonSettle) { w.Payload = w.Payload[:len(w.Payload)-1] }), "not a JSON object with a member"},
		"a_space_before":     {won(func(w *WonSettle) { w.Payload = " " + w.Payload }), "not a JSON object with a member"},
		"a_space_after":      {won(func(w *WonSettle) { w.Payload += " " }), "not a JSON object with a member"},
		"a_heartbeat":        {won(func(w *WonSettle) { w.Payload = `{"a":1,"delivered_usage":null}` }), "a heartbeat's delivered_usage"},
		"nor_of_one_with_no_rows": {won(func(w *WonSettle) { w.Payload, w.Rows, w.Unwritable = "[1]", nil, QuarantineUnreadable }),
			"not a JSON object with a member"},
		"no_key":        {rows(func(r *SettleRows) { r.KeyHash = "" }), "no key or no usage type"},
		"no_usage_type": {rows(func(r *SettleRows) { r.UsageType = "" }), "no key or no usage type"},
		"a_shard_below": {rows(func(r *SettleRows) { r.Shard = -1 }), "on no shard"},
		"a_shard_past":  {rows(func(r *SettleRows) { r.Shard = keywindow.MaxShards }), "on no shard"},
		"no_generation": {rows(func(r *SettleRows) { r.Generation = nil }), "no generation or no activity event"},
		"no_activity":   {rows(func(r *SettleRows) { r.Activity = nil }), "no generation or no activity event"},
	} {
		_, err := s.WriteSettles(context.Background(), tc.won)
		if local := (LocalError{}); !errors.As(err, &local) || !strings.Contains(err.Error(), tc.why) {
			t.Errorf("%s: %v, want %q", name, err, tc.why)
		}
	}
	if err := checkWonSettles(many(MaxSettleWinners, MaxSettleBytes/MaxSettleWinners)); err != nil {
		t.Errorf("a full batch: %v", err)
	}
	if err := checkWonSettles(many(1, 2*MaxSettleBytes)); err != nil {
		t.Errorf("one long record: %v", err)
	}
	lost := many(2, 1)
	for i := range lost {
		lost[i].Row, lost[i].Envelope, lost[i].Rows, lost[i].Unwritable = "", "", nil, QuarantineRowMissing
	}
	if err := checkWonSettles(lost); err != nil {
		t.Errorf("two with no row: %v", err)
	}
	if got, err := s.WriteSettles(context.Background(), nil); err != nil || !reflect.DeepEqual(got, SettleWrites{}) {
		t.Errorf("no settles: %+v, %v", got, err)
	}
}
