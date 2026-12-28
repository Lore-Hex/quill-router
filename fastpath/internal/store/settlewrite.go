package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// MaxSettleWinners bounds the winners one WriteSettles takes. At the worst a
// winner changes some 170 cells, as Spanner counts them against a commit's
// 80,000: its authorization and reservation with the entries their settling
// moves in seven indexes, its generation and that table's index, its two
// events, a key's row that no other winner of the batch has, its quarantine,
// and four follow-ups, its workspace's and its key's in three windows, with
// their index. So a batch is under half the limit at the most.
const MaxSettleWinners = 200

// MaxSettleBytes bounds the records of one WriteSettles, unless it has one
// winner. What a winner writes is in its record, once in the statement or the
// commit and once more if it is quarantined, so this keeps a statement under
// Spanner's 10 MiB a request.
const MaxSettleBytes = 4 << 20

// The reasons a won settle is kept in tr_lease_quarantine
// (docs/design/fast-admission-terminals.md, section 4.4). None of its rows is
// written, but for QuarantineUnbooked. WriteSettles finds the first five; the
// rest are its caller's.
const (
	// QuarantineRowMissing: no authorization row.
	QuarantineRowMissing = "row_missing"
	// QuarantineSettledOtherwise: the row has another outcome or cost.
	QuarantineSettledOtherwise = "row_settled_otherwise"
	// QuarantineNotItsRow: the row is another workspace's, key's or lease's, or is
	// settled and has not all that its settle writes there and in its reservation.
	QuarantineNotItsRow = "record_not_its_rows"
	// QuarantineReservation: the open row's reservation is missing, settled,
	// another's, or holds something.
	QuarantineReservation = "reservation_not_open"
	// QuarantineUnbooked: its rows are written but for its usage, since its key
	// has no row of counters at all, which no deletion of a key leaves behind.
	// It is kept in the commit that writes them, so that a lost reply or a crash
	// after it loses no charge that no counter has.
	QuarantineUnbooked = "usage_unbooked"
	// QuarantineUnreadable: the record cannot be read.
	QuarantineUnreadable = "record_unreadable"
)

// WonSettle is a settle the lease decided won, and the rows to write for it,
// or why none can be.
type WonSettle struct {
	Ref LeaseRef
	// Row is the id of the settle's authorization row, which the router made.
	// Winner has the lease's own id for it, another one, and only the envelope
	// sealed on the row ties the two. So it is the id of a row whose envelope the
	// caller opened and found to be for this winner, which no row loses: another
	// request of the same lease can be settled for the same cost. Empty if the
	// caller found none, and then Rows is nil and the settle is quarantined.
	// Envelope is that envelope, which the row still has when it is written.
	Row, Envelope string
	// Winner is the pack's entry, and Record the staged record it won with.
	// Both are kept if the settle is quarantined, by the lease's id. A settle
	// whose record is not staged is not for WriteSettles: without it nothing
	// says whether the settle is written.
	Winner Winner
	Record []byte
	// Payload is the authorization's that the record has, a JSON object without
	// the members a heartbeat writes, which are taken from the row. It is there
	// also of a settle that has no rows to write, if its record can be read: what
	// a settled row has says whether it is the winner's.
	Payload string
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
	KeyHash          string
	GatewayRequestID spanner.NullString
	UsageType        string
	// Origins are where the settle came from, the winner's first.
	Origins    []string
	Generation *SettledGeneration
	// Model and Provider are the generation's, as the workspace's follow-up has
	// them for its milestone.
	Model, Provider string
	// Activity and Benchmark are the two events. Every settle has a generation
	// and its activity; Benchmark is nil for the monitor's own requests.
	Activity  *SettleEvent
	Benchmark *SettleEvent
	// Shard is KeyUsageShard's: the row of the key's counters that takes the
	// charge, as the usage that UsageType says.
	Shard int64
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
	// SettleAlready: its row is settled with its outcome and cost, and one that is
	// marked as this settles it.
	SettleAlready SettleDone = "already"
	// SettleUnmarked: its open row has no mark, so Python writes its records.
	SettleUnmarked SettleDone = "unmarked"
	// SettleQuarantined: it is in tr_lease_quarantine, for Reason.
	SettleQuarantined SettleDone = "quarantined"
)

// SettleResult is what WriteSettles did with one winner, and the reason it is in
// tr_lease_quarantine, if it is: one written, or found written, can be there for
// QuarantineUnbooked.
type SettleResult struct {
	Done   SettleDone
	Reason string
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
// src/trusted_router/storage_gcp_request_records.py), each with the column that
// it wrote it in, as the payload says it. A settle keeps the row's. One that had none
// has 0 for its sequence if its payload has any, as its authorize wrote it: Python
// reads no marked row whose payload says another than its column.
var heartbeatMembers = []heartbeatMember{
	{"heartbeat_seq", "COALESCE(a.heartbeat_seq, IF(JSON_QUERY(a.payload, '$.heartbeat_seq') IS NULL, NULL, 0))"},
	{"heartbeat_at", timeText("a.heartbeat_at")},
	{"heartbeat_hash", "a.heartbeat_hash"}, {"started_at", timeText("a.started_at")},
	{"selected_endpoint_id", "a.selected_endpoint_id"}, {"delivered_usage", "a.delivered_usage"},
}

type heartbeatMember struct{ name, value string }

// timeText is a time as Python writes one.
func timeText(column string) string {
	return "FORMAT_TIMESTAMP(IF(MOD(UNIX_MICROS(" + column + "), 1000000) = 0, " +
		"'%Y-%m-%dT%H:%M:%SZ', '%Y-%m-%dT%H:%M:%E6SZ'), " + column + ", 'UTC')"
}

// settledPayloadSQL is the payload a settle writes: the record's, with the
// row's live heartbeat members, as _settled_payload_sql in
// src/trusted_router/storage_gcp_request_records.py has it, but that they are the
// columns' alone: a heartbeat of a marked row writes nothing in its payload, and
// Python reads no settled one that tells another. A heartbeat that commits first
// is in it, and one that commits beside it aborts one of them. parse is the function
// that reads the text. What it makes of a row that it has settled is the same text
// again, which readSettledSQL tells the winner's row by: a change here is one of that
// rule too, for the rows that a release before it settled.
func settledPayloadSQL(parse string) string {
	members := eachBeat(", ", func(name, value string) string {
		return "IF(" + value + " IS NULL, '', CONCAT(',\"" + name + "\":', " + textJSON(value) + "))"
	}, heartbeatMembers)
	return "TO_JSON_STRING(" + parse + "(CONCAT(SUBSTR(r.payload, 1, LENGTH(r.payload) - 1), " + members + ", '}')))"
}

// asWrittenSQL is whether an authorization's payload names what its columns do: the
// request, its workspace, key and reservation, and whether the row is marked. Of a
// marked row it is too whether the payload says the same of its end, none of the
// columns of an end is filled while it is open, and all of a heartbeat's are or none
// is, since the first writes every one. Python reads no marked row that is otherwise
// (_authorization_of in src/trusted_router/storage_gcp_request_records.py).
var asWrittenSQL = `(COALESCE(JSON_VALUE(a.payload, '$.id') = a.authorization_id
   AND JSON_VALUE(a.payload, '$.workspace_id') = a.workspace_id AND JSON_VALUE(a.payload, '$.key_hash') = a.key_hash
   AND JSON_VALUE(a.payload, '$.credit_reservation_id') = a.reservation_id, false)
   AND ` + memberJSON("lease_mark") + ` = ` + textJSON("a.lease_mark") + `
   AND (a.lease_mark IS NULL OR
        ` + memberJSON("settled") + ` = IF(a.settled, 'true', 'false')
    AND ` + memberJSON("finalization_outcome") + ` = ` + textJSON("a.finalization_outcome") + `
    AND ` + memberJSON("finalized_cost_microdollars") + ` = COALESCE(CAST(a.finalized_cost_microdollars AS STRING), 'null')
    AND (a.settled OR a.finalization_outcome IS NULL AND a.finalized_cost_microdollars IS NULL AND a.zero_reap_at IS NULL
                      AND a.finalized_generation_id IS NULL AND a.terminal_at IS NULL AND a.settle_origins IS NULL)
    AND COALESCE(a.heartbeat_seq, 0) >= 0 AND ` + eachBeat(" AND ", func(name, value string) string {
	return "(" + value + " IS NULL) = (COALESCE(a.heartbeat_seq, 0) = 0)"
}, heartbeatMembers[1:]) + `))`

// memberJSON is a member of an authorization's payload as JSON, null if it has none:
// not its value, since one that is empty is not one that is not there.
func memberJSON(name string) string {
	return "COALESCE(JSON_QUERY(a.payload, '$." + name + "'), 'null')"
}

// textJSON is a column's value as JSON, null if it is NULL.
func textJSON(value string) string {
	return "TO_JSON_STRING(TO_JSON(" + value + "))"
}

// eachBeat is what it says of each of some members of a heartbeat, joined.
func eachBeat(by string, says func(name, value string) string, of []heartbeatMember) string {
	each := make([]string, len(of))
	for i, m := range of {
		each[i] = says(m.name, m.value)
	}
	return strings.Join(each, by)
}

// claimSettlesSQL settles the batch's rows: each only if it is open and
// marked, is as it was written (asWrittenSQL) with the envelope that the caller
// opened, is the workspace's, the key's and the lease's the record says, and
// has an open reservation of its own that holds nothing, so that what it
// returns is what this transaction may write the rest for. A row's retention starts with it unless an intent
// of the authorization's is unfinished, whose end then starts it. It seeks
// each row by authorization_id, its reservation by reservation_id and its
// intents by the prefix authorization_id.
var claimSettlesSQL = `@{LOCK_SCANNED_RANGES=EXCLUSIVE} UPDATE tr_gateway_authorization AS a
   SET settled = true, finalization_outcome = 'settled',
       payload = (SELECT ` + settledPayloadSQL("PARSE_JSON") + ` FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id),
       finalized_cost_microdollars = (SELECT r.cost FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id),
       gateway_request_id = (SELECT r.request_id FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id),
       settle_origins = (SELECT r.origins FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id),
       terminal_at = IF(EXISTS (SELECT 1 FROM tr_settle_outbox AS o
                                 WHERE o.authorization_id = a.authorization_id AND o.status IN ('pending', 'dead')),
                        NULL, CURRENT_TIMESTAMP())
 WHERE a.authorization_id IN UNNEST(@ids) AND a.settled = false AND a.lease_mark IS NOT NULL
   AND ` + asWrittenSQL + `
   AND EXISTS (SELECT 1 FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id
                  AND r.workspace = a.workspace_id AND r.key_hash = a.key_hash AND r.lease = a.lease_id
                  AND r.envelope = JSON_VALUE(a.payload, '$.fastpath_envelope'))
   AND EXISTS (SELECT 1 FROM tr_reservation AS h WHERE h.reservation_id = a.reservation_id AND h.settled = false
                  AND h.authorization_id = a.authorization_id AND h.credit_reserved_micro = 0 AND h.key_reserved_micro = 0)
  THEN RETURN authorization_id, reservation_id, terminal_at IS NULL, CURRENT_TIMESTAMP()`

// settleRow is a row of @rows in claimSettlesSQL.
type settleRow struct {
	ID        string             `spanner:"id"`
	Workspace string             `spanner:"workspace"`
	KeyHash   string             `spanner:"key_hash"`
	Lease     string             `spanner:"lease"`
	Envelope  string             `spanner:"envelope"`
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

// readSettledSQL says why a row was not claimed, and whether a settled one has what
// the settle that won writes: of one with no mark that is Python's to say, and one
// with a mark has what claimSettlesSQL and claimReservationsSQL write: the very
// payload, with its request id in its column too, the winner's origin first, if the
// lease knew one, nothing that only a zero reap writes, and a settled reservation,
// but for one that its retention has deleted. What admission wrote in its other
// columns is not compared again, nor when the two rows are deleted, which the end of an
// intent changes. It seeks by authorization_id and reservation_id.
var readSettledSQL = `SELECT a.authorization_id, a.lease_mark IS NOT NULL, a.settled, a.finalization_outcome,
       a.finalized_cost_microdollars, a.workspace_id, a.key_hash, a.lease_id, ` + asWrittenSQL + `,
       JSON_VALUE(a.payload, '$.fastpath_envelope'),
       a.lease_mark IS NULL OR a.zero_reap_at IS NULL AND a.finalized_generation_id IS NULL
         AND ` + memberJSON("gateway_request_id") + ` = ` + textJSON("a.gateway_request_id") + `
         AND COALESCE((SELECT a.payload = ` + settledPayloadSQL("SAFE.PARSE_JSON") + `
                          AND (r.origin = '' OR a.settle_origins[SAFE_OFFSET(0)] = r.origin)
                         FROM UNNEST(@rows) AS r WHERE r.id = a.authorization_id), false)
         AND COALESCE((SELECT h.settled AND h.actual_micro = 0
                          AND h.settled_usage_type = JSON_VALUE(a.payload, '$.finalized_usage_type')
                         FROM tr_reservation AS h WHERE h.reservation_id = a.reservation_id),
                      NOT EXISTS (SELECT 1 FROM tr_reservation AS h WHERE h.reservation_id = a.reservation_id))
  FROM tr_gateway_authorization AS a
 WHERE a.authorization_id IN UNNEST(@ids)`

// settledRow is a row of @rows in readSettledSQL.
type settledRow struct {
	ID      string `spanner:"id"`
	Payload string `spanner:"payload"`
	Origin  string `spanner:"origin"`
}

// WriteSettles writes the rows of a batch of won settles, at most
// MaxSettleWinners and MaxSettleBytes, in one transaction, as Python writes
// one settle's (section 4.4): it settles each open marked row and its
// reservation, adds the batch's usage to each key's counters, summed, in the
// windows of the time just before, and inserts the generations and the two
// events. It asks for the checks that follow a settle of those it wrote
// (followUps). A row that is settled already with the winner's outcome and cost
// has its rows, and an open one with no mark is Python's: both are left as
// they are.
// A winner that cannot be written, for want of an open row, for a row that is
// another's or is settled otherwise, or for the caller's reason, goes to
// tr_lease_quarantine in the same commit, and is taken out by the commit that
// finds it written or Python's. So a batch may be sent again, or by two nodes
// at once.
//
// One winner's unexpected failure fails the batch, such as a generation that
// is there without its settle; the caller then sends each by itself. A failure of
// the store's own for what is in the batch is a LocalError.
func (s *Store) WriteSettles(ctx context.Context, won []WonSettle) (SettleWrites, error) {
	if err := checkWonSettles(won); err != nil {
		return SettleWrites{}, err
	}
	if len(won) == 0 {
		return SettleWrites{}, nil
	}
	// A shard that has no row is found out by the commit it fails, and where
	// its usage goes by a read outside it, so every commit locks its keys' rows
	// in the one order.
	moved := map[keyShard]movedUsage{}
	for range 3 {
		out, err := s.writeSettles(ctx, won, moved)
		var gone *shardsGone
		if !errors.As(err, &gone) {
			return out, err
		}
		if err := s.moveUsage(ctx, gone.rows, moved); err != nil {
			return SettleWrites{}, err
		}
	}
	return SettleWrites{}, errors.New("store: the keys' shards changed under a batch of settles")
}

// writeSettles is WriteSettles with the usage of the shards in moved booked
// where moved says. It fails with shardsGone if there are others.
func (s *Store) writeSettles(ctx context.Context, won []WonSettle, moved map[keyShard]movedUsage) (SettleWrites, error) {
	var out SettleWrites
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		out = SettleWrites{Winners: make([]SettleResult, len(won))}
		kept, err := readQuarantined(ctx, txn, leaseAuths(won), sppb.ReadRequest_LOCK_HINT_EXCLUSIVE)
		if err != nil {
			return err
		}
		claimed, now, err := claimSettles(ctx, txn, won)
		if err != nil {
			return err
		}
		// Read before a key's row is locked: another batch can hold a row that this
		// one waits to read, and wait for a key that this one would hold.
		if err := settleTheRest(ctx, txn, won, claimed, &out); err != nil {
			return err
		}
		if err := s.writeClaimed(ctx, txn, won, claimed, now, moved, &out); err != nil {
			return err
		}
		var mutations []*spanner.Mutation
		for i, w := range won {
			id, got := w.Winner.AuthorizationID, &out.Winners[i]
			reason, has := kept[id]
			switch {
			case reason == QuarantineUnbooked:
				// Its rows are written, and stay so; the usage, and the entry, are for
				// a hand.
				got.Reason = reason
			case has && got.Reason == "":
				mutations = append(mutations, spanner.Delete("tr_lease_quarantine", spanner.Key{id}))
			case got.Reason != "":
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
// authorization twice, or has a winner that is no settle, has no record, or
// has both rows and a reason to write none.
func checkWonSettles(won []WonSettle) error {
	if err := wonSettlesRefused(won); err != nil {
		return LocalError{Err: err}
	}
	return nil
}

func wonSettlesRefused(won []WonSettle) error {
	if len(won) > MaxSettleWinners {
		return fmt.Errorf("store: %d settles in one batch, over %d", len(won), MaxSettleWinners)
	}
	size := 0
	seen, rows := make(map[string]bool, len(won)), make(map[string]bool, len(won))
	for _, w := range won {
		id := w.Winner.AuthorizationID
		size += len(w.Record)
		switch {
		case id == "" || w.Ref.Workspace == "" || w.Ref.LeaseID == "":
			return errors.New("store: a won settle with no authorization or no lease")
		case seen[id] || w.Row != "" && rows[w.Row]:
			return fmt.Errorf("store: authorization %s twice in one batch of settles", id)
		case w.Winner.Kind != "settle" || w.Winner.Charge < 0:
			return fmt.Errorf("store: authorization %s was not won by a settle", id)
		case len(w.Record) == 0:
			return fmt.Errorf("store: authorization %s has no record", id)
		case (w.Rows == nil) == (w.Unwritable == ""):
			return fmt.Errorf("store: authorization %s needs its rows, or why it has none", id)
		case w.Rows != nil && w.Row == "" || (w.Row == "") != (w.Envelope == ""):
			return fmt.Errorf("store: authorization %s has rows to write and no row of its own, or no envelope with it", id)
		case w.Rows != nil || w.Payload != "":
			if err := CheckPayload(w.Payload); err != nil {
				return fmt.Errorf("store: authorization %s: %w", id, err)
			}
		}
		seen[id], rows[w.Row] = true, true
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

// CheckPayload says what keeps a payload from being a WonSettle's: what would fail
// the statement it is in, and every other winner's with it.
func CheckPayload(payload string) error {
	var members map[string]json.RawMessage
	if err := json.Unmarshal([]byte(payload), &members); err != nil || len(members) == 0 ||
		payload[0] != '{' || payload[len(payload)-1] != '}' {
		return errors.New("its payload is not a JSON object with a member")
	}
	for _, m := range heartbeatMembers {
		if _, has := members[m.name]; has {
			return fmt.Errorf("its payload has a heartbeat's %s", m.name)
		}
	}
	return nil
}

// Check says what keeps rows from being written, as CheckPayload does.
func (r *SettleRows) Check() error {
	switch {
	case r.KeyHash == "" || r.UsageType == "":
		return errors.New("it has no key or no usage type")
	case r.Shard < 0 || r.Shard >= keywindow.MaxShards:
		return errors.New("its key usage is on no shard")
	case r.Generation == nil || r.Activity == nil:
		return errors.New("it has no generation or no activity event")
	}
	return nil
}

// ReadQuarantined reads which of some winners are in tr_lease_quarantine, by the
// lease's id, its primary key, and each one's reason.
func (s *Store) ReadQuarantined(ctx context.Context, ids []string) (map[string]string, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	ro := s.client.Single()
	defer ro.Close()
	return readQuarantined(ctx, ro, ids, sppb.ReadRequest_LOCK_HINT_UNSPECIFIED)
}

func leaseAuths(won []WonSettle) []string {
	ids := make([]string, len(won))
	for i, w := range won {
		ids[i] = w.Winner.AuthorizationID
	}
	return ids
}

// readQuarantined reads them with a lock: a transaction that goes on to write an
// entry takes the one it will need, since two that each had the lesser would wait
// for one another.
func readQuarantined(ctx context.Context, from interface {
	ReadWithOptions(context.Context, string, spanner.KeySet, []string, *spanner.ReadOptions) *spanner.RowIterator
}, ids []string, lock sppb.ReadRequest_LockHint) (map[string]string, error) {
	kept := map[string]string{}
	err := from.ReadWithOptions(ctx, "tr_lease_quarantine", stringKeySet(ids), []string{"authorization_id", "reason"},
		&spanner.ReadOptions{RequestTag: tag("write-settles"), LockHint: lock}).Do(func(row *spanner.Row) error {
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

// claimSettles settles the rows it can of the winners that have rows. It returns
// which they are, by id, and the time it did.
func claimSettles(ctx context.Context, txn *spanner.ReadWriteTransaction, won []WonSettle) (map[string]claimedSettle, time.Time, error) {
	var now time.Time
	var ids []string
	var rows []settleRow
	for _, w := range won {
		if w.Rows == nil {
			continue
		}
		ids = append(ids, w.Row)
		rows = append(rows, settleRow{ID: w.Row, Workspace: w.Ref.Workspace, KeyHash: w.Rows.KeyHash,
			Lease: w.Ref.LeaseID, Envelope: w.Envelope, Payload: w.Payload, Cost: w.Winner.Charge, RequestID: w.Rows.GatewayRequestID,
			Origins: w.Rows.Origins})
	}
	claimed := map[string]claimedSettle{}
	if len(ids) == 0 {
		return claimed, now, nil
	}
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
	return claimed, now, err
}

// usageOf is the usage counter that takes a winner's charge.
func (w WonSettle) usageOf() usageRow {
	return usageRow{keyShard{w.Rows.KeyHash, w.Rows.Shard}, w.Rows.UsageType == "BYOK"}
}

// writeClaimed writes everything else of the claimed winners'.
func (s *Store) writeClaimed(ctx context.Context, txn *spanner.ReadWriteTransaction, won []WonSettle,
	claimed map[string]claimedSettle, now time.Time, moved map[keyShard]movedUsage, out *SettleWrites) error {
	if len(claimed) == 0 {
		return nil
	}
	var reservations []string
	var reserved []reservationRow
	var err error
	usage := map[usageRow]int64{}
	var settled []WonSettle
	var mutations []*spanner.Mutation
	for i, w := range won {
		c, ok := claimed[w.Row]
		if !ok {
			continue
		}
		out.Winners[i].Done = SettleWritten
		settled = append(settled, w)
		reservations = append(reservations, c.reservation)
		reserved = append(reserved, reservationRow{ID: c.reservation, UsageType: w.Rows.UsageType, TerminalAt: c.terminalAt})
		if w.Winner.Charge > 0 {
			r := w.usageOf()
			if usage[r], err = plus(usage[r], w.Winner.Charge); err != nil {
				return LocalError{Err: err}
			}
		}
		mutations = append(mutations, w.Rows.mutations(now)...)
	}
	n, err := txn.UpdateWithOptions(ctx, spanner.Statement{SQL: claimReservationsSQL,
		Params: map[string]any{"ids": reservations, "rows": reserved}}, spanner.QueryOptions{RequestTag: tag("write-settles")})
	if err != nil {
		return err
	}
	if n != int64(len(claimed)) {
		return fmt.Errorf("store: %d reservations of %d settles", n, len(claimed))
	}
	var booked []windowUsage
	if out.Missed, booked, err = s.bookKeyUsage(ctx, txn, usage, moved); err != nil {
		return err
	}
	unbooked := map[usageRow]bool{}
	for _, m := range out.Missed {
		unbooked[usageRow{keyShard{m.KeyHash, m.Shard}, m.BYOK}] = !m.Booked
	}
	for i, w := range won {
		if out.Winners[i].Done == SettleWritten && w.Winner.Charge > 0 && unbooked[w.usageOf()] {
			out.Winners[i].Reason = QuarantineUnbooked
		}
	}
	checks, err := followUps(ctx, txn, settled, booked, now)
	if err != nil {
		return err
	}
	return txn.BufferWrite(append(mutations, checks...))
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

// settleTheRest says what became of each winner that was not claimed: the
// transaction reads its row, so an answer stands when it commits.
func settleTheRest(ctx context.Context, txn *spanner.ReadWriteTransaction, won []WonSettle, claimed map[string]claimedSettle,
	out *SettleWrites) error {
	var ids []string
	var payloads []settledRow
	for _, w := range won {
		if _, ours := claimed[w.Row]; ours {
			continue
		}
		ids = append(ids, w.Row)
		if w.Payload != "" {
			// One that cannot be read gives none.
			_, _, won, _ := SettleWork(w.Winner.Work)
			payloads = append(payloads, settledRow{ID: w.Row, Payload: w.Payload, Origin: won.Origin})
		}
	}
	type row struct {
		marked, settled    bool
		outcome            spanner.NullString
		cost               spanner.NullInt64
		workspace, keyHash string
		lease, envelope    spanner.NullString
		asWritten, asWon   bool
	}
	rows := map[string]row{}
	if len(ids) > 0 {
		err := txn.QueryWithOptions(ctx, spanner.Statement{SQL: readSettledSQL,
			Params: map[string]any{"ids": ids, "rows": payloads}},
			spanner.QueryOptions{RequestTag: tag("write-settles")}).Do(func(r *spanner.Row) error {
			var id string
			var got row
			if err := r.Columns(&id, &got.marked, &got.settled, &got.outcome, &got.cost, &got.workspace, &got.keyHash,
				&got.lease, &got.asWritten, &got.envelope, &got.asWon); err != nil {
				return err
			}
			rows[id] = got
			return nil
		})
		if err != nil {
			return err
		}
	}
	for i, w := range won {
		if _, ours := claimed[w.Row]; ours {
			continue
		}
		got, has := rows[w.Row]
		result := &out.Winners[i]
		quarantine := func(reason string) { *result = SettleResult{Done: SettleQuarantined, Reason: reason} }
		switch {
		case w.Row == "":
			quarantine(w.Unwritable)
		case !has:
			quarantine(QuarantineRowMissing)
		case got.workspace != w.Ref.Workspace || got.lease.StringVal != w.Ref.LeaseID || w.Rows != nil && got.keyHash != w.Rows.KeyHash ||
			!got.asWritten || got.envelope.StringVal != w.Envelope:
			quarantine(QuarantineNotItsRow)
		case got.settled && (got.outcome.StringVal != "settled" || !got.cost.Valid || got.cost.Int64 != w.Winner.Charge):
			quarantine(QuarantineSettledOtherwise)
		case got.settled && got.asWon:
			result.Done = SettleAlready
		case got.settled && w.Payload != "":
			quarantine(QuarantineNotItsRow)
		case got.settled:
			quarantine(w.Unwritable)
		case !got.marked && w.Unwritable != QuarantineNotItsRow:
			result.Done = SettleUnmarked
		case !got.marked:
			// Nor is Python's one that the caller found to be no winner's as it is: the
			// front door opens no envelope for it.
			quarantine(w.Unwritable)
		case w.Rows == nil:
			quarantine(w.Unwritable)
		default:
			quarantine(QuarantineReservation)
		}
	}
	return nil
}

// quarantine keeps a winner for a person, with its record. One that
// is there for another reason keeps its place in the archive and its time.
func quarantine(w WonSettle, reason string, has bool) (*spanner.Mutation, error) {
	row := map[string]any{"authorization_id": w.Winner.AuthorizationID, "reason": reason, "record": w.Record}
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
