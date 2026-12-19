package store

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// MaxSettleWinners bounds the winners one WriteSettles takes. At the worst a
// winner changes some 100 cells, as Spanner counts them against a commit's
// 80,000: its authorization and reservation with the entries their settling
// moves in seven indexes, its generation and that table's index, its two
// events, a key's row that no other winner of the batch has, and its
// quarantine. So a batch is a quarter of the limit at the most, and leaves
// room for the rows section 4.5 adds.
const MaxSettleWinners = 200

// MaxSettleBytes bounds the records of one WriteSettles, unless it has one
// winner. What a winner writes is in its record, once in the statement or the
// commit and once more if it is quarantined, so this keeps a statement under
// Spanner's 10 MiB a request.
const MaxSettleBytes = 4 << 20

// The reasons a won settle is kept in tr_lease_quarantine and not written
// (docs/design/fast-admission-terminals.md, section 4.4). WriteSettles finds
// the first four; the rest are its caller's.
const (
	// QuarantineRowMissing: no authorization row.
	QuarantineRowMissing = "row_missing"
	// QuarantineSettledOtherwise: the row has another outcome or cost.
	QuarantineSettledOtherwise = "row_settled_otherwise"
	// QuarantineNotItsRow: the row is another workspace's, key's or lease's.
	QuarantineNotItsRow = "record_not_its_rows"
	// QuarantineReservation: the open row's reservation is missing or settled.
	QuarantineReservation = "reservation_not_open"
	// QuarantineNoRecord: the record was not staged in time.
	QuarantineNoRecord = "record_missing"
	// QuarantineUnreadable: the record cannot be read.
	QuarantineUnreadable = "record_unreadable"
)

// WonSettle is a settle the lease decided won, and the rows to write for it,
// or why none can be.
type WonSettle struct {
	Ref LeaseRef
	// Winner is the pack's entry; Record its staged full record, nil if there
	// is none. Both are kept if the settle is quarantined.
	Winner Winner
	Record []byte
	// Rows are what the record says, checked by the caller against the pack
	// and the row's envelope. Nil with Unwritable set.
	Rows *SettleRows
	// Unwritable is the caller's reason to quarantine it.
	Unwritable string
}

// SettleRows are the rows of a full record (section 4.3), as Python would have
// written them (typed_finalize_leased_result in
// src/trusted_router/storage_gcp.py).
type SettleRows struct {
	KeyHash string
	// Payload is the authorization's, a JSON object without the members a
	// heartbeat writes, which are taken from the row.
	Payload          string
	GatewayRequestID spanner.NullString
	UsageType        string
	// Origins are where the settle came from, the winner's first.
	Origins    []string
	Generation *SettledGeneration
	// Activity and Benchmark are the two events. Every settle has a generation
	// and its activity; Benchmark is nil for the monitor's own requests.
	Activity  *SettleEvent
	Benchmark *SettleEvent
	// Usage is what the key's counters take; 0 for nothing. Shard is
	// KeyUsageShard's, and BYOK says which of the two usages it is.
	Usage int64
	Shard int64
	BYOK  bool
}

// SettledGeneration is a row of tr_generation but for its retention time.
type SettledGeneration struct {
	ID          string
	WorkspaceID string
	KeyHash     string
	CreatedAt   time.Time
	Payload     string
}

// SettleEvent is a row of an analytics outbox but for its commit time. Kind is
// the operational outbox's; the benchmark's has none.
type SettleEvent struct {
	Shard   int64
	Kind    string
	ID      string
	Payload string
}

// SettleDone is what WriteSettles did with a winner.
type SettleDone string

const (
	// SettleWritten: this commit wrote its rows.
	SettleWritten SettleDone = "written"
	// SettleAlready: its row is settled with its outcome and cost.
	SettleAlready SettleDone = "already"
	// SettleUnmarked: its row has no mark, so its records are Python's.
	SettleUnmarked SettleDone = "unmarked"
	// SettleQuarantined: it is in tr_lease_quarantine, for Reason.
	SettleQuarantined SettleDone = "quarantined"
)

// SettleResult is what WriteSettles did with one winner, and the reason it is
// quarantined.
type SettleResult struct {
	Done   SettleDone
	Reason string
}

// MissedUsage is a key's usage that its shard had no row for: booked on shard
// 0, or, for a key with no row at all, a deleted one, not booked.
type MissedUsage struct {
	KeyHash string
	Shard   int64
	Micro   int64
	BYOK    bool
	Booked  bool
}

// SettleWrites is a WriteSettles: each winner's result, in the order given,
// and the key usage that missed its shard.
type SettleWrites struct {
	Winners  []SettleResult
	Missed   []MissedUsage
	CommitTS time.Time
}

// heartbeatMembers are the members of an authorization's payload that a
// heartbeat writes after the row was admitted
// (_AUTHORIZATION_HEARTBEAT_FIELDS in
// src/trusted_router/storage_gcp_request_records.py), and whether each is a
// time. A settle keeps the row's.
var heartbeatMembers = []struct {
	name string
	time bool
}{
	{"heartbeat_seq", false}, {"heartbeat_at", true}, {"heartbeat_hash", false}, {"started_at", true},
	{"selected_endpoint_id", false}, {"delivered_usage", false},
}

// settledPayloadSQL is the payload a settle writes: the record's, with the
// row's live heartbeat members, as _settled_payload_sql in
// src/trusted_router/storage_gcp_request_records.py has it. A heartbeat that
// commits first is in it, and one that commits beside it aborts one of them.
func settledPayloadSQL() string {
	members := ""
	for _, m := range heartbeatMembers {
		value := "a." + m.name
		if m.time {
			value = "FORMAT_TIMESTAMP(IF(MOD(UNIX_MICROS(" + value + "), 1000000) = 0, " +
				"'%Y-%m-%dT%H:%M:%SZ', '%Y-%m-%dT%H:%M:%E6SZ'), " + value + ", 'UTC')"
		}
		live := "IF(a." + m.name + " IS NULL, JSON_QUERY(PARSE_JSON(a.payload), '$." + m.name + "'), TO_JSON(" + value + "))"
		members += ", IF(COALESCE(JSON_TYPE(" + live + "), 'null') = 'null', '', " +
			"CONCAT(',\"" + m.name + "\":', TO_JSON_STRING(" + live + ")))"
	}
	return "TO_JSON_STRING(PARSE_JSON(CONCAT(SUBSTR(r.payload, 1, LENGTH(r.payload) - 1)" + members + ", '}')))"
}

// claimSettlesSQL settles the batch's rows: each only if it is open and
// marked, is the workspace's, the key's and the lease's the record says, and
// has an open reservation, so that what it returns is what this transaction
// may write the rest for. A row's retention starts with it unless an intent
// of the authorization's is unfinished, whose end then starts it. It seeks
// each row by authorization_id, its reservation by reservation_id and its
// intents by the prefix authorization_id.
var claimSettlesSQL = `@{LOCK_SCANNED_RANGES=EXCLUSIVE} UPDATE tr_gateway_authorization AS a
   SET settled = true, finalization_outcome = 'settled',
       payload = (SELECT ` + settledPayloadSQL() + ` FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id),
       finalized_cost_microdollars = (SELECT r.cost FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id),
       gateway_request_id = (SELECT r.request_id FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id),
       settle_origins = (SELECT r.origins FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id),
       terminal_at = IF(EXISTS (SELECT 1 FROM tr_settle_outbox AS o
                                 WHERE o.authorization_id = a.authorization_id AND o.status IN ('pending', 'dead')),
                        NULL, CURRENT_TIMESTAMP())
 WHERE a.authorization_id IN UNNEST(@ids) AND a.settled = false AND a.lease_mark IS NOT NULL
   AND EXISTS (SELECT 1 FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id
                  AND r.workspace = a.workspace_id AND r.key_hash = a.key_hash AND r.lease = a.lease_id)
   AND EXISTS (SELECT 1 FROM tr_reservation AS h WHERE h.reservation_id = a.reservation_id AND h.settled = false)
  THEN RETURN authorization_id, reservation_id, terminal_at IS NULL, CURRENT_TIMESTAMP()`

// settleRow is a row of @rows in claimSettlesSQL.
type settleRow struct {
	ID        string             `spanner:"id"`
	Workspace string             `spanner:"workspace"`
	KeyHash   string             `spanner:"key_hash"`
	Lease     string             `spanner:"lease"`
	Payload   string             `spanner:"payload"`
	Cost      int64              `spanner:"cost"`
	RequestID spanner.NullString `spanner:"request_id"`
	Origins   []string           `spanner:"origins"`
}

// claimReservationsSQL settles the claimed rows' reservations, which hold
// nothing: the lease held the estimate and books the charge
// (claim_reservation_statement in src/trusted_router/storage_gcp_counter_dml.py
// as typed_finalize_leased_result calls it). It seeks by reservation_id.
const claimReservationsSQL = `@{LOCK_SCANNED_RANGES=EXCLUSIVE} UPDATE tr_reservation AS h
   SET settled = true, actual_micro = 0,
       settled_usage_type = (SELECT r.usage_type FROM UNNEST(@rows) AS r WHERE r.id = h.reservation_id),
       terminal_at = (SELECT r.terminal_at FROM UNNEST(@rows) AS r WHERE r.id = h.reservation_id)
 WHERE h.reservation_id IN UNNEST(@ids) AND h.settled = false`

// reservationRow is a row of @rows in claimReservationsSQL.
type reservationRow struct {
	ID         string           `spanner:"id"`
	UsageType  string           `spanner:"usage_type"`
	TerminalAt spanner.NullTime `spanner:"terminal_at"`
}

// readSettledSQL says why a row was not claimed. It seeks by authorization_id.
const readSettledSQL = `SELECT a.authorization_id, a.lease_mark IS NOT NULL, a.settled, a.finalization_outcome,
       a.finalized_cost_microdollars, a.workspace_id, a.key_hash, a.lease_id
  FROM tr_gateway_authorization AS a
 WHERE a.authorization_id IN UNNEST(@ids)`

// WriteSettles writes the rows of a batch of won settles, at most
// MaxSettleWinners and MaxSettleBytes, in one transaction, as Python writes
// one settle's (section 4.4): it settles each open marked row and its
// reservation, adds the batch's usage to each key's counters, summed, in the
// windows the commit falls in, and inserts the generations and the two
// events. A row that is settled already with the winner's outcome and cost
// has its rows, and one with no mark is Python's: both are left as they are.
// A winner that cannot be written, for want of an open row, for a row that is
// another's or is settled otherwise, or for the caller's reason, goes to
// tr_lease_quarantine in the same commit, and is taken out by the commit that
// finds it written. So a batch may be sent again, or by two nodes at once.
//
// One winner's unexpected failure fails the batch, such as a generation that
// is there without its settle; the caller sends the batch in parts.
func (s *Store) WriteSettles(ctx context.Context, won []WonSettle) (SettleWrites, error) {
	if err := checkWonSettles(won); err != nil {
		return SettleWrites{}, err
	}
	if len(won) == 0 {
		return SettleWrites{}, nil
	}
	var out SettleWrites
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		out = SettleWrites{Winners: make([]SettleResult, len(won))}
		kept, err := quarantined(ctx, txn, won)
		if err != nil {
			return err
		}
		written, err := writeClaimed(ctx, txn, won, &out)
		if err != nil {
			return err
		}
		if err := settleTheRest(ctx, txn, won, written, kept, &out); err != nil {
			return err
		}
		var mutations []*spanner.Mutation
		for i, w := range won {
			id, got := w.Winner.AuthorizationID, out.Winners[i]
			reason, has := kept[id]
			switch {
			case has && (got.Done == SettleWritten || got.Done == SettleAlready):
				mutations = append(mutations, spanner.Delete("tr_lease_quarantine", spanner.Key{id}))
			case got.Done == SettleQuarantined && got.Reason != reason:
				m, err := quarantine(w, got.Reason, has)
				if err != nil {
					return err
				}
				mutations = append(mutations, m)
			}
		}
		return txn.BufferWrite(mutations)
	}, spanner.TransactionOptions{TransactionTag: tag("write-settles")})
	if err != nil {
		return SettleWrites{}, err
	}
	out.CommitTS = resp.CommitTs.UTC()
	return out, nil
}

// checkWonSettles refuses a batch that is over the bounds, names an
// authorization twice, or has a winner that is no settle or has both rows and
// a reason to write none.
func checkWonSettles(won []WonSettle) error {
	if len(won) > MaxSettleWinners {
		return fmt.Errorf("store: %d settles in one batch, over %d", len(won), MaxSettleWinners)
	}
	size := 0
	seen := make(map[string]bool, len(won))
	for _, w := range won {
		id := w.Winner.AuthorizationID
		size += len(w.Record)
		switch {
		case id == "" || w.Ref.Workspace == "" || w.Ref.LeaseID == "":
			return errors.New("store: a won settle with no authorization or no lease")
		case seen[id]:
			return fmt.Errorf("store: authorization %s twice in one batch of settles", id)
		case w.Winner.Kind != "settle" || w.Winner.Charge < 0:
			return fmt.Errorf("store: authorization %s was not won by a settle", id)
		case (w.Rows == nil) == (w.Unwritable == ""):
			return fmt.Errorf("store: authorization %s needs its rows, or why it has none", id)
		}
		seen[id] = true
		if w.Rows != nil {
			if err := w.Rows.Check(); err != nil {
				return fmt.Errorf("store: authorization %s: %w", id, err)
			}
		}
	}
	if len(won) > 1 && size > MaxSettleBytes {
		return fmt.Errorf("store: %d bytes of records in one batch of settles, over %d", size, MaxSettleBytes)
	}
	return nil
}

// Check says what keeps rows from being written: what would fail the
// statement they are in, and every other winner's with them.
func (r *SettleRows) Check() error {
	var members map[string]json.RawMessage
	if err := json.Unmarshal([]byte(r.Payload), &members); err != nil || len(members) == 0 ||
		r.Payload[0] != '{' || r.Payload[len(r.Payload)-1] != '}' {
		return errors.New("its payload is not a JSON object with a member")
	}
	for _, m := range heartbeatMembers {
		if _, has := members[m.name]; has {
			return fmt.Errorf("its payload has a heartbeat's %s", m.name)
		}
	}
	switch {
	case r.KeyHash == "" || r.UsageType == "":
		return errors.New("it has no key or no usage type")
	case r.Usage < 0 || r.Shard < 0 || r.Shard >= keywindow.MaxShards:
		return errors.New("its key usage is negative or on no shard")
	case r.Generation == nil || r.Activity == nil:
		return errors.New("it has no generation or no activity event")
	}
	return nil
}

// KeyUsageShard is the shard of a key's counters that takes an
// authorization's usage, of a key with shards of them
// (leased_key_usage_shard in src/trusted_router/storage_gcp_counters.py).
func KeyUsageShard(authorizationID string, shards int64) (int64, error) {
	if shards < 1 || shards > keywindow.MaxShards {
		return 0, fmt.Errorf("store: a key has 1 to %d usage shards, not %d", keywindow.MaxShards, shards)
	}
	sum := sha256.Sum256([]byte(authorizationID))
	return int64(binary.BigEndian.Uint64(sum[:8]) % uint64(shards)), nil // #nosec G115 -- under 64
}

// quarantined reads which of the batch are in tr_lease_quarantine, by key,
// and each one's reason.
func quarantined(ctx context.Context, txn *spanner.ReadWriteTransaction, won []WonSettle) (map[string]string, error) {
	ids := make([]string, len(won))
	for i, w := range won {
		ids[i] = w.Winner.AuthorizationID
	}
	kept := map[string]string{}
	err := txn.ReadWithOptions(ctx, "tr_lease_quarantine", stringKeySet(ids), []string{"authorization_id", "reason"},
		&spanner.ReadOptions{RequestTag: tag("write-settles")}).Do(func(row *spanner.Row) error {
		var id, reason string
		if err := row.Columns(&id, &reason); err != nil {
			return err
		}
		kept[id] = reason
		return nil
	})
	return kept, err
}

// claimedSettle is a row claimSettlesSQL settled.
type claimedSettle struct {
	reservation string
	terminalAt  spanner.NullTime
}

// writeClaimed settles the rows it can of the winners that have rows, and
// writes everything else of those winners' alone. It returns which they are.
func writeClaimed(ctx context.Context, txn *spanner.ReadWriteTransaction, won []WonSettle, out *SettleWrites) (map[string]bool, error) {
	var ids []string
	var rows []settleRow
	for _, w := range won {
		if w.Rows == nil {
			continue
		}
		ids = append(ids, w.Winner.AuthorizationID)
		rows = append(rows, settleRow{ID: w.Winner.AuthorizationID, Workspace: w.Ref.Workspace, KeyHash: w.Rows.KeyHash,
			Lease: w.Ref.LeaseID, Payload: w.Rows.Payload, Cost: w.Winner.Charge, RequestID: w.Rows.GatewayRequestID,
			Origins: w.Rows.Origins})
	}
	if len(ids) == 0 {
		return nil, nil
	}
	claimed := map[string]claimedSettle{}
	var now time.Time
	err := txn.QueryWithOptions(ctx, spanner.Statement{SQL: claimSettlesSQL, Params: map[string]any{"ids": ids, "rows": rows}},
		spanner.QueryOptions{RequestTag: tag("write-settles")}).Do(func(row *spanner.Row) error {
		var id string
		var c claimedSettle
		var waits bool
		if err := row.Columns(&id, &c.reservation, &waits, &now); err != nil {
			return err
		}
		c.terminalAt = spanner.NullTime{Time: now, Valid: !waits}
		claimed[id] = c
		return nil
	})
	if err != nil || len(claimed) == 0 {
		return nil, err
	}
	written := make(map[string]bool, len(claimed))
	var reservations []string
	var reserved []reservationRow
	usage := map[usageRow]int64{}
	var mutations []*spanner.Mutation
	for i, w := range won {
		c, ok := claimed[w.Winner.AuthorizationID]
		if !ok {
			continue
		}
		written[w.Winner.AuthorizationID] = true
		out.Winners[i].Done = SettleWritten
		reservations = append(reservations, c.reservation)
		reserved = append(reserved, reservationRow{ID: c.reservation, UsageType: w.Rows.UsageType, TerminalAt: c.terminalAt})
		if w.Rows.Usage > 0 {
			usage[usageRow{w.Rows.KeyHash, w.Rows.Shard, w.Rows.BYOK}] += w.Rows.Usage
		}
		mutations = append(mutations, w.Rows.mutations(now)...)
	}
	n, err := txn.UpdateWithOptions(ctx, spanner.Statement{SQL: claimReservationsSQL,
		Params: map[string]any{"ids": reservations, "rows": reserved}}, spanner.QueryOptions{RequestTag: tag("write-settles")})
	if err != nil {
		return nil, err
	}
	if n != int64(len(claimed)) {
		return nil, fmt.Errorf("store: %d reservations of %d settles", n, len(claimed))
	}
	if out.Missed, err = bookKeyUsage(ctx, txn, usage, now); err != nil {
		return nil, err
	}
	return written, txn.BufferWrite(mutations)
}

// mutations are the rows that only the settle makes. Spanner applies them at
// the commit, whose time the events take.
func (r *SettleRows) mutations(now time.Time) []*spanner.Mutation {
	g, e := r.Generation, r.Activity
	out := []*spanner.Mutation{
		spanner.InsertMap("tr_generation", map[string]any{"generation_id": g.ID, "workspace_id": g.WorkspaceID,
			"key_hash": g.KeyHash, "created_at": g.CreatedAt, "terminal_at": now, "payload": g.Payload}),
		spanner.InsertMap("tr_operational_analytics_outbox", map[string]any{"shard": e.Shard,
			"commit_ts": spanner.CommitTimestamp, "event_kind": e.Kind, "event_id": e.ID, "payload": e.Payload}),
	}
	if e := r.Benchmark; e != nil {
		out = append(out, spanner.InsertMap("tr_analytics_outbox", map[string]any{"shard": e.Shard,
			"commit_ts": spanner.CommitTimestamp, "event_id": e.ID, "payload": e.Payload}))
	}
	return out
}

// settleTheRest says what became of each winner that was not written: the
// transaction reads its row, so an answer stands when it commits.
func settleTheRest(ctx context.Context, txn *spanner.ReadWriteTransaction, won []WonSettle, written map[string]bool,
	kept map[string]string, out *SettleWrites) error {
	var ids []string
	for _, w := range won {
		if !written[w.Winner.AuthorizationID] {
			ids = append(ids, w.Winner.AuthorizationID)
		}
	}
	if len(ids) == 0 {
		return nil
	}
	type row struct {
		marked, settled    bool
		outcome            spanner.NullString
		cost               spanner.NullInt64
		workspace, keyHash string
		lease              spanner.NullString
	}
	rows := map[string]row{}
	err := txn.QueryWithOptions(ctx, spanner.Statement{SQL: readSettledSQL, Params: map[string]any{"ids": ids}},
		spanner.QueryOptions{RequestTag: tag("write-settles")}).Do(func(r *spanner.Row) error {
		var id string
		var got row
		if err := r.Columns(&id, &got.marked, &got.settled, &got.outcome, &got.cost, &got.workspace, &got.keyHash,
			&got.lease); err != nil {
			return err
		}
		rows[id] = got
		return nil
	})
	if err != nil {
		return err
	}
	for i, w := range won {
		if written[w.Winner.AuthorizationID] {
			continue
		}
		got, has := rows[w.Winner.AuthorizationID]
		result := &out.Winners[i]
		quarantine := func(reason string) { *result = SettleResult{Done: SettleQuarantined, Reason: reason} }
		switch {
		case !has:
			quarantine(QuarantineRowMissing)
		case !got.marked:
			result.Done = SettleUnmarked
		case got.settled && got.outcome.StringVal == "settled" && got.cost.Valid && got.cost.Int64 == w.Winner.Charge:
			result.Done = SettleAlready
		case got.settled:
			quarantine(QuarantineSettledOtherwise)
		case w.Rows == nil:
			quarantine(w.Unwritable)
		case got.workspace != w.Ref.Workspace || got.keyHash != w.Rows.KeyHash || got.lease.StringVal != w.Ref.LeaseID:
			quarantine(QuarantineNotItsRow)
		default:
			quarantine(QuarantineReservation)
		}
	}
	return nil
}

// quarantine keeps a winner that cannot be written, with its record. One that
// is there for another reason keeps its place in the archive and its time.
func quarantine(w WonSettle, reason string, has bool) (*spanner.Mutation, error) {
	row := map[string]any{"authorization_id": w.Winner.AuthorizationID, "reason": reason}
	if w.Record != nil {
		row["record"] = w.Record
	}
	if has {
		return spanner.UpdateMap("tr_lease_quarantine", row), nil
	}
	entry, err := json.Marshal(w.Winner)
	if err != nil {
		return nil, err
	}
	row["workspace_id"], row["lease_id"], row["winner"] = w.Ref.Workspace, w.Ref.LeaseID, entry
	row["quarantined_at"] = spanner.CommitTimestamp
	return spanner.InsertMap("tr_lease_quarantine", row), nil
}

// usageRow is one usage counter of a key's row.
type usageRow struct {
	keyHash string
	shard   int64
	byok    bool
}

// bookUsageSQL adds @micro to one usage of a key's row and to its three
// windows, which a BYOK usage counts toward only if the key includes it, as
// release_key_statement in src/trusted_router/storage_gcp_counter_dml.py does
// for a settle that held nothing on the key. The current form matches only a
// row whose windows are all the commit's, and leaves their starts unwritten;
// the other starts each window that is over. Each seeks one row by
// (key_hash, shard).
func bookUsageSQL(byok, current bool) string {
	column, counted := "usage", "@micro"
	if byok {
		column, counted = "byok_usage", "IF(include_byok, @micro, 0)"
	}
	set, where := column+" = "+column+" + @micro", ""
	for _, w := range []string{"day", "week", "month"} {
		usage, start, floor := w+"_usage", w+"_start", "@"+w
		if current {
			set += ", " + usage + " = COALESCE(" + usage + ", 0) + " + counted
			where += " AND " + start + " IS NOT NULL AND " + start + " >= " + floor
			continue
		}
		over := start + " IS NULL OR " + start + " < " + floor
		set += ", " + usage + " = IF(" + over + ", " + counted + ", COALESCE(" + usage + ", 0) + " + counted + ")" +
			", " + start + " = IF(" + over + ", " + floor + ", " + start + ")"
	}
	return "@{LOCK_SCANNED_RANGES=EXCLUSIVE} UPDATE tr_key_limit SET " + set +
		" WHERE key_hash = @key AND shard = @shard AND reserved >= 0" + where
}

// bookKeyUsage adds the batch's usage to the keys' counters, a row at a time
// in one order, so that two batches queue rather than abort each other. A
// shard with no row books on shard 0, and a key with no row is a deleted one,
// whose usage is told and not booked (_release_key_or_skip_deleted in
// src/trusted_router/storage_gcp_authorize.py).
func bookKeyUsage(ctx context.Context, txn *spanner.ReadWriteTransaction, usage map[usageRow]int64, now time.Time) ([]MissedUsage, error) {
	missed, err := addUsage(ctx, txn, usage, now)
	if err != nil || len(missed) == 0 {
		return nil, err
	}
	onZero := map[usageRow]int64{}
	for _, r := range missed {
		if r.shard != 0 {
			onZero[usageRow{r.keyHash, 0, r.byok}] += usage[r]
		}
	}
	none, err := addUsage(ctx, txn, onZero, now)
	if err != nil {
		return nil, err
	}
	out := make([]MissedUsage, len(missed))
	for i, r := range missed {
		booked := r.shard != 0 && !slices.Contains(none, usageRow{r.keyHash, 0, r.byok})
		out[i] = MissedUsage{KeyHash: r.keyHash, Shard: r.shard, Micro: usage[r], BYOK: r.byok, Booked: booked}
		if booked {
			continue
		}
		exists := false
		if err := txn.ReadWithOptions(ctx, "tr_key_limit", spanner.Key{r.keyHash}.AsPrefix(), []string{"shard"},
			&spanner.ReadOptions{Limit: 1, RequestTag: tag("write-settles")}).Do(func(*spanner.Row) error {
			exists = true
			return nil
		}); err != nil {
			return nil, err
		}
		if exists {
			return nil, fmt.Errorf("store: a key's usage found neither shard %d nor a shard 0 that takes it", r.shard)
		}
	}
	return out, nil
}

// addUsage adds to each row, and returns those that are not there.
func addUsage(ctx context.Context, txn *spanner.ReadWriteTransaction, usage map[usageRow]int64, now time.Time) ([]usageRow, error) {
	rows := make([]usageRow, 0, len(usage))
	for r := range usage {
		rows = append(rows, r)
	}
	slices.SortFunc(rows, func(a, b usageRow) int {
		byok := func(r usageRow) int {
			if r.byok {
				return 1
			}
			return 0
		}
		return cmp.Or(cmp.Compare(a.keyHash, b.keyHash), cmp.Compare(a.shard, b.shard), cmp.Compare(byok(a), byok(b)))
	})
	day, week, month := keywindow.Floors(now)
	for _, current := range []bool{true, false} {
		if len(rows) == 0 {
			break
		}
		statements := make([]spanner.Statement, len(rows))
		for i, r := range rows {
			statements[i] = spanner.Statement{SQL: bookUsageSQL(r.byok, current), Params: map[string]any{"micro": usage[r],
				"key": r.keyHash, "shard": r.shard, "day": day, "week": week, "month": month}}
		}
		counts, err := txn.BatchUpdateWithOptions(ctx, statements, spanner.QueryOptions{RequestTag: tag("write-settles")})
		if err != nil {
			return nil, err
		}
		var left []usageRow
		for i, n := range counts {
			if n == 0 {
				left = append(left, rows[i])
			}
		}
		rows = left
	}
	return rows, nil
}
