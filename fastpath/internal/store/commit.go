package store

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"sort"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// Authoritative pack and whole-transaction commit budgets.
const (
	// MaxPackBytes is the multi-winner ceiling on tr_lease_winners.pack (4 MiB,
	// 6 MiB below the 10 MiB single-cell limit). A single winner in
	// (MaxPackBytes, MaxPackCellBytes] is still allowed alone.
	MaxPackBytes = 4 << 20
	// MaxPackCellBytes is the hard single-cell limit on tr_lease_winners.pack.
	MaxPackCellBytes = 10 << 20
	// MaxCommitBytes is the provisional whole-transaction byte budget for
	// multi-lease commits (64 MiB, 36 MiB below the 100 MiB transaction limit).
	MaxCommitBytes = 64 << 20
	// MaxCommitMutations is the combined buffered-mutation and DML write budget
	// for multi-lease commits (20,000 below the 80,000 per-limit ceiling).
	MaxCommitMutations = 60_000

	// Per-write mutation counts under the supplied + defaulted + PK model,
	// shared with the auditor's incremental preflight.
	HoldWriteMutations       = 18 // tr_lease_hold: 14 supplied + 1 default + 3 PK
	HoldDeleteWriteMutations = 1  // unindexed point delete
	DropChunksWriteMutations = 1  // unindexed contiguous prefix delete
	ChunkWriteMutations      = 7  // tr_lease_handoff: 4 supplied + 0 default + 3 PK
	LeaseBaseWriteMutations  = 38 // tr_lease UPDATE (14+10+2=26) + tr_lease_winners insert and index (5+0+3+4=12)
)

// LocalError marks a request-local, lease-local, or batch-shape error raised by
// the store itself, distinct from shared-credit, in-transaction anomaly, and
// transport errors. Always construct it as a value, never a pointer.
type LocalError struct {
	Err error
}

// Error returns the wrapped error text, or a default message when Err is nil.
func (e LocalError) Error() string {
	if e.Err == nil {
		return "store: local error"
	}
	return e.Err.Error()
}

// Unwrap returns the underlying error.
func (e LocalError) Unwrap() error {
	return e.Err
}

var (
	errInvalidCommit        = errors.New("store: invalid commit")
	errDuplicateCommitLease = errors.New("store: duplicate lease in commit")
	errPackTooLarge         = errors.New("store: winner pack too large")
	errCommitTooLarge       = errors.New("store: commit exceeds budget")
	errCommitState          = errors.New("store: invalid lease state for commit")
)

// MaxLeaseAge is the oldest a lease without a stored boundary S may be before
// ordinary commits and renewals refuse it. It is six days below the 31 days
// that the settle log's subscriptions keep a message (infra/fastpath.tf),
// leaving time for a person to refill the lease before any record can expire
// unread. Age is judged by Spanner's clock inside each transaction, never by
// a node's.
const MaxLeaseAge = 25 * 24 * time.Hour

// Why the auditor's writes to a lease are refused. Every one of them is
// conditional on the commit version the member read (§4.8: one guard on
// every write); after a refusal the member re-reads the lease and applies
// again from there.
const (
	RefusedVersion  Refusal = "another member has committed since this one read the lease"
	RefusedGap      Refusal = "the lease is stopped at a gap"
	RefusedBoundary Refusal = "the lease's progress is held at its stored boundary S"
	RefusedTooOld   Refusal = "the lease is too old to commit without a stored boundary S"
)

// HoldRow is a stored open hold (§4.8): its estimate and deadline, its
// latest valid snapshot, and what a reap of it needs. Deadline is the one a
// reap waits for, plus the grace: a stream's reap floor when its snapshot
// carries one (record.Snapshot.ReapAfter), else the heartbeat's, or a hold
// with no heartbeat's end of life. Ceiling is a stream's spend ceiling, only
// when above Estimate (record.Record.Ceiling): a reap of the hold charges
// its running charge up to it, else up to Estimate.
type HoldRow struct {
	AuthorizationID  string
	Estimate         int64
	Ceiling          spanner.NullInt64
	Deadline         time.Time
	Listed           bool
	SnapshotSeq      spanner.NullInt64
	SnapshotHash     []byte
	SnapshotUsage    []byte
	RunningCharge    spanner.NullInt64
	SnapshotOwnerSeq spanner.NullInt64
	ReapBasis        []byte
	Boot             []byte
}

var holdColumns = []string{"workspace_id", "lease_id", "authorization_id", "estimate", "deadline", "listed",
	"snapshot_seq", "snapshot_hash", "snapshot_usage", "running_charge", "snapshot_owner_seq", "reap_basis",
	"boot_binding", "ceiling"}

func (h HoldRow) values(ref LeaseRef) []any {
	return []any{ref.Workspace, ref.LeaseID, h.AuthorizationID, h.Estimate, h.Deadline, h.Listed, h.SnapshotSeq,
		h.SnapshotHash, h.SnapshotUsage, h.RunningCharge, h.SnapshotOwnerSeq, h.ReapBasis, h.Boot, h.Ceiling}
}

// reapBound is what a reap of the hold may charge: its ceiling when it has
// one, else its estimate.
func reapBound(estimate int64, ceiling spanner.NullInt64) int64 {
	if ceiling.Valid {
		return ceiling.Int64
	}
	return estimate
}

// Winner is the terminal a commit stores as its authorization's winner, with
// its pending work (§4.8, §4.9): a settle, a refund or a reap, from the
// owner's records or the drain log, its charge (zero for a refund), and the
// record ID that names it.
type Winner struct {
	AuthorizationID string          `json:"a"`
	Kind            string          `json:"kind"`
	Charge          int64           `json:"charge"`
	FromDrain       bool            `json:"from_drain,omitempty"`
	RecordID        string          `json:"record_id"`
	Work            json.RawMessage `json:"work,omitempty"`
}

// pack is a commit's winners as tr_lease_winners stores them: versioned
// JSON, one row per lease per commit.
type pack struct {
	Version int      `json:"v"`
	Winners []Winner `json:"winners"`
}

// Boundary is S, the highest owner sequence number applied when the auditor
// applies its fence tick, with T, the tick's publish time (§4.8).
type Boundary struct {
	S int64
	T time.Time
}

// CommitRequest is one lease's part of an auditor's commit (§4.8): the
// version the member read, its progress, the money its records book or
// return in log order, the holds to store, the winners, whose holds go with
// them, and, optionally, S and T, the sequence number of an applied final
// checkpoint or complete hand-off that listed the open holds, and the
// sequence number of a checkpoint whose audit failed, which revokes the lease
// with the commit and stores the alert: the lease's first, since consumed is
// cumulative and every checkpoint after a difference differs too. A hand-off's chunks applied since
// the last commit are stored (PutChunks) until a later commit ends the
// hand-off and deletes every chunk stored before it (DropChunks).
type CommitRequest struct {
	Ref            LeaseRef
	ReadVersion    int64
	AppliedSeq     int64
	LastTick       int64
	AuditOsum      int64
	Money          []MoneyOp
	PutHolds       []HoldRow
	Winners        []Winner
	Boundary       *Boundary
	HoldsListedSeq *int64
	AuditFault     *int64
	DropChunks     bool
	PutChunks      []Chunk
	// Gap is the gap_seq that a refill's commit names. Nil is every ordinary
	// commit.
	Gap *int64
}

// Chunk is a hand-off chunk as tr_lease_handoff stores it: the owner
// sequence number of its record, and its holds, opaque here.
type Chunk struct {
	Seq   int64
	Holds []byte
}

// CommitResult is one lease's outcome: refused and why, with nothing
// written for the lease; or its new version and state, each fault, the
// part of a booking beyond the allocation, which the commit booked as usage,
// and the audit fault it stored, the request's or a checkpoint's (the
// first by sequence number), if it stored one.
type CommitResult struct {
	Ref        LeaseRef
	Refused    Refusal
	NewVersion int64
	State      string
	Faults     []int64
	AuditFault *int64
}

// CommitStat records transaction-level facts for one successful Store.Commit
// call (excluding refused sibling leases from all sums and maxima).
type CommitStat struct {
	FirstLease       string
	Committed        int
	Refused          int
	EstBytes         int
	BufBytes         int
	EstMutations     int
	StatsPresent     bool
	ActualMutations  int64
	MaxManifestHolds int
	ChargedWinners   int
	ExecutedReturns  int
}

type commitStatSinkKey struct{}

// WithCommitStatSink attaches fn to ctx so Store.Commit invokes it
// synchronously once right before returning a nil error. Passing a nil fn
// clears any sink inherited from ctx.
func WithCommitStatSink(ctx context.Context, fn func(CommitStat)) context.Context {
	return context.WithValue(ctx, commitStatSinkKey{}, fn)
}

// CommitStatSink returns the function WithCommitStatSink attached to ctx, or
// nil. Whatever stands in for a Store calls it as Commit does.
func CommitStatSink(ctx context.Context) func(CommitStat) {
	fn, _ := ctx.Value(commitStatSinkKey{}).(func(CommitStat))
	return fn
}

// SatAdd adds two non-negative integers, clamping at math.MaxInt on overflow.
func SatAdd(a, b int) int {
	if a > math.MaxInt-b {
		return math.MaxInt
	}
	return a + b
}

func satMul(a, b int) int {
	if a <= 0 || b <= 0 {
		return 0
	}
	if a > math.MaxInt/b {
		return math.MaxInt
	}
	return a * b
}

func b64Len(n int) int {
	if n <= 0 {
		return 0
	}
	return satMul((n-1)/3+1, 4)
}

func satSum(vals ...int) int {
	total := 0
	for _, v := range vals {
		if v > 0 {
			total = SatAdd(total, v)
		}
	}
	return total
}

func marshalPack(winners []Winner) ([]byte, error) {
	return json.Marshal(pack{Version: 1, Winners: append([]Winner{}, winners...)})
}

func (r CommitRequest) resolvePackBytes(packBytes int) int {
	if packBytes >= 0 {
		return packBytes
	}
	body, err := marshalPack(r.Winners)
	if err != nil {
		return math.MaxInt
	}
	return len(body)
}

// HoldWriteBytes returns the conservative buffered wire-byte estimate for one
// tr_lease_hold upsert mutation.
func HoldWriteBytes(ref LeaseRef, authID string, hashLen, usageLen, basisLen, bootLen int) int {
	return satSum(len(ref.Workspace), len(ref.LeaseID), len(authID), 512,
		b64Len(hashLen), b64Len(usageLen), b64Len(basisLen), b64Len(bootLen))
}

// HoldDeleteWriteBytes returns the conservative buffered wire-byte estimate for
// one tr_lease_hold point delete mutation.
func HoldDeleteWriteBytes(ref LeaseRef, authID string) int {
	return satSum(len(ref.Workspace), len(ref.LeaseID), len(authID), 96)
}

// DropChunksWriteBytes returns the conservative buffered wire-byte estimate for
// one tr_lease_handoff prefix delete mutation.
func DropChunksWriteBytes(ref LeaseRef) int {
	return SatAdd(satMul(2, SatAdd(len(ref.Workspace), len(ref.LeaseID))), 128)
}

// ChunkWriteBytes returns the conservative buffered wire-byte estimate for one
// tr_lease_handoff upsert mutation.
func ChunkWriteBytes(ref LeaseRef, holdsLen int) int {
	return satSum(len(ref.Workspace), len(ref.LeaseID), 192, b64Len(holdsLen))
}

func packBufferedWriteBytes(ref LeaseRef, packBytes int) int {
	return satSum(len(ref.Workspace), len(ref.LeaseID), 256, b64Len(packBytes))
}

// PackWriteBytes returns the conservative byte estimate for one
// tr_lease_winners insert mutation plus its tr_lease_winners_by_work index.
func PackWriteBytes(ref LeaseRef, packBytes int) int {
	return satSum(packBufferedWriteBytes(ref, packBytes), len(ref.Workspace), len(ref.LeaseID), 128)
}

// LeaseBaseWriteBytes returns the conservative byte estimate for one tr_lease
// UPDATE DML statement plus the CommitRequest envelope overhead.
func LeaseBaseWriteBytes(ref LeaseRef) int {
	wsKey := max(len(ref.Workspace), 256)
	leaseKey := max(len(ref.LeaseID), 32)
	return SatAdd(satMul(26, SatAdd(wsKey, leaseKey)), 4096)
}

// MoneyWriteBytes returns the conservative DML byte estimate for a lease's
// tr_lease_donor and tr_credit_balance updates given ClassifyMoneyOp counts.
func MoneyWriteBytes(ref LeaseRef, hasBookWrite bool, returnOps int) int {
	if !hasBookWrite && returnOps <= 0 {
		return 0
	}
	wsKey := max(len(ref.Workspace), 256)
	leaseKey := max(len(ref.LeaseID), 32)
	keySum := SatAdd(wsKey, leaseKey)
	total := satMul(MaxCreditShards, SatAdd(satMul(6, keySum), 320))
	creditRow := SatAdd(satMul(12, wsKey), 1024)
	if hasBookWrite {
		total = SatAdd(total, satMul(3*MaxCreditShards, creditRow))
	}
	if returnOps >= 1 {
		relRows := SatAdd(satMul(3, returnOps), 445)
		total = SatAdd(total, satMul(relRows, creditRow))
	}
	return total
}

// MoneyWriteMutations returns the conservative DML mutation estimate for a
// lease's tr_lease_donor and tr_credit_balance updates.
func MoneyWriteMutations(hasBookWrite bool, returnOps int) int {
	if !hasBookWrite && returnOps <= 0 {
		return 0
	}
	total := 384 // 64 * (2+1+3) tr_lease_donor updates
	if hasBookWrite {
		total = SatAdd(total, 2176) // 64*12 agg + 128*11 square/in_debt
	}
	if returnOps >= 1 {
		total = SatAdd(total, SatAdd(satMul(33, returnOps), 4895)) // 11 * (3*k + 445)
	}
	return total
}

func countMoneyOps(ops []MoneyOp) (hasBookWrite bool, returnOps int) {
	for _, op := range ops {
		isReturn, isBooking := ClassifyMoneyOp(op)
		if isBooking {
			hasBookWrite = true
		}
		if isReturn {
			returnOps = SatAdd(returnOps, 1)
		}
	}
	return hasBookWrite, returnOps
}

// BufferedWriteBytes returns the conservative protobuf wire-byte estimate for
// this request's buffered mutations in CommitRequest. When packBytes < 0, the
// winner pack is marshalled to measure its exact length.
func (r CommitRequest) BufferedWriteBytes(packBytes int) int {
	packBytes = r.resolvePackBytes(packBytes)
	total := packBufferedWriteBytes(r.Ref, packBytes)
	for _, h := range r.PutHolds {
		total = SatAdd(total, HoldWriteBytes(r.Ref, h.AuthorizationID,
			len(h.SnapshotHash), len(h.SnapshotUsage), len(h.ReapBasis), len(h.Boot)))
	}
	for _, w := range r.Winners {
		total = SatAdd(total, HoldDeleteWriteBytes(r.Ref, w.AuthorizationID))
	}
	if r.DropChunks {
		total = SatAdd(total, DropChunksWriteBytes(r.Ref))
	}
	for _, c := range r.PutChunks {
		total = SatAdd(total, ChunkWriteBytes(r.Ref, len(c.Holds)))
	}
	return total
}

func (r CommitRequest) writeBytesWithBuffered(packBytes int) (est, buf int) {
	packBytes = r.resolvePackBytes(packBytes)
	buf = r.BufferedWriteBytes(packBytes)
	est = satSum(buf, len(r.Ref.Workspace), len(r.Ref.LeaseID), 128, LeaseBaseWriteBytes(r.Ref))
	hasBookWrite, returnOps := countMoneyOps(r.Money)
	est = SatAdd(est, MoneyWriteBytes(r.Ref, hasBookWrite, returnOps))
	return est, buf
}

// WriteBytes returns the conservative whole-transaction byte estimate for this
// request (buffered mutations, winner index, lease DML, envelope, and money
// DML). When packBytes < 0, the winner pack is marshalled to measure its exact
// length.
func (r CommitRequest) WriteBytes(packBytes int) int {
	est, _ := r.writeBytesWithBuffered(packBytes)
	return est
}

// WriteMutations returns the conservative combined buffered-mutation and DML
// write estimate for this request.
func (r CommitRequest) WriteMutations() int {
	total := LeaseBaseWriteMutations
	total = SatAdd(total, satMul(len(r.PutHolds), HoldWriteMutations))
	total = SatAdd(total, satMul(len(r.Winners), HoldDeleteWriteMutations))
	if r.DropChunks {
		total = SatAdd(total, DropChunksWriteMutations)
	}
	total = SatAdd(total, satMul(len(r.PutChunks), ChunkWriteMutations))
	hasBookWrite, returnOps := countMoneyOps(r.Money)
	return SatAdd(total, MoneyWriteMutations(hasBookWrite, returnOps))
}

// problem is what no commit writes of a hold, or "". It names an authorization,
// its ceiling, if any, is above its estimate, it has a whole snapshot or none,
// and a column with no bytes is NULL.
func (h HoldRow) problem() string {
	if h.AuthorizationID == "" {
		return "has no authorization"
	}
	if h.Estimate < 0 || (h.Ceiling.Valid && h.Ceiling.Int64 <= h.Estimate) {
		return "has an estimate below 0 or a ceiling not above it"
	}
	has := h.SnapshotOwnerSeq.Valid
	if h.SnapshotSeq.Valid != has || h.RunningCharge.Valid != has || (has && h.SnapshotOwnerSeq.Int64 < 1) {
		return "has part of a snapshot"
	}
	for _, b := range [][]byte{h.SnapshotHash, h.SnapshotUsage, h.ReapBasis} {
		switch {
		case b != nil && !has:
			return "has part of a snapshot"
		case b != nil && len(b) == 0:
			return "has empty snapshot bytes"
		}
	}
	if err := record.ValidateStoredHoldUsage(h.SnapshotUsage); err != nil {
		return fmt.Sprintf("has snapshot usage that does not decode: %v", err)
	}
	return ""
}

// validate checks what a request says of itself.
func (r CommitRequest) validate() error {
	if r.Ref.Workspace == "" || r.Ref.LeaseID == "" || r.ReadVersion < 0 || r.AppliedSeq < 0 || r.LastTick < 0 {
		return LocalError{Err: fmt.Errorf("%w: a commit names its lease, and its version and progress are not negative",
			errInvalidCommit)}
	}
	if r.Boundary != nil && r.Boundary.S != r.AppliedSeq {
		return LocalError{Err: fmt.Errorf("%w: S %d is stored with the progress it ends, not %d (§4.8)",
			errInvalidCommit, r.Boundary.S, r.AppliedSeq)}
	}
	if r.Gap != nil && *r.Gap < 1 {
		return LocalError{Err: fmt.Errorf("%w: a refill's gap %d is below 1", errInvalidCommit, *r.Gap)}
	}
	for _, op := range r.Money {
		if op.Check && op.Book {
			return LocalError{Err: fmt.Errorf("%w: a money operation cannot set both Check and Book", errInvalidCommit)}
		}
	}
	won := map[string]bool{}
	for _, w := range r.Winners {
		if w.AuthorizationID == "" || w.RecordID == "" || w.Charge < 0 || won[w.AuthorizationID] {
			return LocalError{Err: fmt.Errorf("%w: winner %+v is not one winner of an authorization", errInvalidCommit, w)}
		}
		if !validWinnerKind(w.Kind) {
			return LocalError{Err: fmt.Errorf("%w: winner of kind %q", errInvalidCommit, w.Kind)}
		}
		won[w.AuthorizationID] = true
	}
	put := map[string]bool{}
	for _, h := range r.PutHolds {
		if put[h.AuthorizationID] || won[h.AuthorizationID] {
			return LocalError{Err: fmt.Errorf("%w: hold %s is not one open hold", errInvalidCommit, h.AuthorizationID)}
		}
		if why := h.problem(); why != "" {
			return LocalError{Err: fmt.Errorf("%w: hold %s %s", errInvalidCommit, h.AuthorizationID, why)}
		}
		put[h.AuthorizationID] = true
	}
	chunks := map[int64]bool{}
	for _, c := range r.PutChunks {
		if c.Seq < 1 || c.Seq > r.AppliedSeq || chunks[c.Seq] || len(c.Holds) == 0 {
			return LocalError{Err: fmt.Errorf("%w: chunk %d is not one applied record's holds", errInvalidCommit, c.Seq)}
		}
		chunks[c.Seq] = true
	}
	return nil
}

// Commit is the auditor's per-lease commit (§4.8): one transaction for
// many leases. Each lease's part is conditional on the version the member
// read, on the lease not being closed, its row kept or deleted since, on no
// gap, and, once S is stored, on the request's progress being S, since no
// owner record past S is applied; for an ordinary commit (Gap == nil) without
// a stored S, it is also refused with RefusedTooOld if granted_at is NULL or
// at least MaxLeaseAge before Spanner's clock. A refill's commit (Gap != nil)
// is not refused for age. A lease refused writes nothing, and the others
// commit. A closed lease's remainder is returned and its row may be
// going, so nothing more is booked on it or left pending in a pack. For a
// lease it commits, it advances the version by one, stores the progress,
// books and returns the money in log order against the row as read in the
// transaction (applyMoney), so a raise an owner or a front door made since
// the member loaded the lease is kept, and stores the holds and, if it has
// winners, one pack of them, each of whose holds goes with it. S, once stored, does not
// change; a winner from the drain log needs it stored by an earlier commit,
// since the drain log is applied only once S is durable. Then, for each
// workspace,
// the credit rows take the bookings and raises in ascending shard order and
// are squared (§4.7), and each return frees its money, repaying any debt
// first. Money that would pass int64's range is an error, and nothing is
// written.
func (s *Store) Commit(ctx context.Context, reqs []CommitRequest) ([]CommitResult, time.Time, error) {
	leases := map[LeaseRef]bool{}
	bodies := make([][]byte, len(reqs))
	estBytes := make([]int, len(reqs))
	bufBytes := make([]int, len(reqs))
	estMutations := make([]int, len(reqs))
	var sumBytes, sumMutations int
	for i, r := range reqs {
		if err := r.validate(); err != nil {
			return nil, time.Time{}, err
		}
		if leases[r.Ref] {
			return nil, time.Time{}, LocalError{Err: fmt.Errorf("%w: lease %v twice in one commit",
				errDuplicateCommitLease, r.Ref)}
		}
		leases[r.Ref] = true
		body, err := marshalPack(r.Winners)
		if err != nil {
			return nil, time.Time{}, LocalError{Err: fmt.Errorf("%w: lease %v pack: %v", errInvalidCommit, r.Ref, err)}
		}
		if (len(r.Winners) > 1 && len(body) > MaxPackBytes) || len(body) > MaxPackCellBytes {
			return nil, time.Time{}, LocalError{Err: fmt.Errorf("%w: lease %v pack is %d bytes (%d winners)",
				errPackTooLarge, r.Ref, len(body), len(r.Winners))}
		}
		bodies[i] = body
		estBytes[i], bufBytes[i] = r.writeBytesWithBuffered(len(body))
		estMutations[i] = r.WriteMutations()
		sumBytes = SatAdd(sumBytes, estBytes[i])
		sumMutations = SatAdd(sumMutations, estMutations[i])
	}
	if len(reqs) > 1 && (sumBytes > MaxCommitBytes || sumMutations > MaxCommitMutations) {
		return nil, time.Time{}, LocalError{Err: fmt.Errorf("%w: %d leases need %d bytes and %d mutations",
			errCommitTooLarge, len(reqs), sumBytes, sumMutations)}
	}
	var out []CommitResult
	var executedReturns int
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		out = make([]CommitResult, len(reqs))
		executedReturns = 0
		shards := map[string]map[int64]shardMoney{}
		releases := map[string][]creditRelease{}
		var mutations []*spanner.Mutation
		var cutoff spanner.NullTime
		for i, r := range reqs {
			out[i] = CommitResult{Ref: r.Ref}
			l, money, err := readLeaseMoney(ctx, txn, r.Ref, "commit")
			if errors.Is(err, ErrNoLease) {
				// Closed, and its row deleted since: a member that stalled
				// past both learns it here, and the batch's others commit.
				out[i].Refused = RefusedClosed
				continue
			}
			if err != nil {
				return err
			}
			if r.Gap == nil {
				switch {
				case l.CommitVersion != r.ReadVersion:
					out[i].Refused = RefusedVersion
				case l.State == "closed":
					out[i].Refused = RefusedClosed
				case l.GapSeq.Valid:
					out[i].Refused = RefusedGap
				case l.BoundarySeq.Valid && l.BoundarySeq.Int64 != r.AppliedSeq:
					out[i].Refused = RefusedBoundary
				case !l.BoundarySeq.Valid:
					if !l.grantedAt.Valid {
						out[i].Refused = RefusedTooOld
					} else {
						if !cutoff.Valid {
							now, err := s.leaseAgeNow(ctx, txn, "commit")
							if err != nil {
								return err
							}
							cutoff = spanner.NullTime{Time: now.Add(-MaxLeaseAge), Valid: true}
						}
						if !l.grantedAt.Time.After(cutoff.Time) {
							out[i].Refused = RefusedTooOld
						}
					}
				}
			} else {
				switch {
				case l.CommitVersion != r.ReadVersion:
					out[i].Refused = RefusedVersion
				case l.State == "closed":
					out[i].Refused = RefusedClosed
				case l.State != "draining":
					out[i].Refused = RefusedNotDraining
				case !l.GapSeq.Valid || l.GapSeq.Int64 != *r.Gap:
					out[i].Refused = RefusedGap
				case l.BoundarySeq.Valid:
					out[i].Refused = RefusedBoundary
				}
			}
			if out[i].Refused != "" {
				continue
			}
			if r.Boundary != nil && l.State == "open" {
				return LocalError{Err: fmt.Errorf("%w: S is stored on a draining lease, and %v is open",
					errCommitState, r.Ref)}
			}
			for _, w := range r.Winners {
				if w.FromDrain && !l.BoundarySeq.Valid {
					return LocalError{Err: fmt.Errorf("%w: a winner from the drain log of %v before S is stored (§4.8)",
						errCommitState, r.Ref)}
				}
			}
			eff, err := applyMoney(money, r.Money)
			if err != nil {
				return err
			}
			out[i].Faults = eff.Faults
			if f := eff.AuditFault; f > 0 && (r.AuditFault == nil || f < *r.AuditFault) {
				r.AuditFault = &f
			}
			if l.AuditFaultSeq.Valid {
				// The first fault stands, and this commit stores none.
				r.AuditFault = nil
			}
			out[i].AuditFault = r.AuditFault
			if err := writeLeaseCommit(ctx, txn, r, eff.After, money, cutoff, &out[i]); err != nil {
				return err
			}
			if shards[r.Ref.Workspace] == nil {
				shards[r.Ref.Workspace] = map[int64]shardMoney{}
			}
			for shard, d := range eff.Shards {
				t := shards[r.Ref.Workspace][shard]
				if t.Reserved, err = plus(t.Reserved, d.Reserved); err != nil {
					return LocalError{Err: err}
				}
				if t.Usage, err = plus(t.Usage, d.Usage); err != nil {
					return LocalError{Err: err}
				}
				shards[r.Ref.Workspace][shard] = t
			}
			releases[r.Ref.Workspace] = append(releases[r.Ref.Workspace], eff.Releases...)
			executedReturns = SatAdd(executedReturns, eff.ExecutedReturns)
			for _, h := range r.PutHolds {
				mutations = append(mutations, spanner.InsertOrUpdate("tr_lease_hold", holdColumns, h.values(r.Ref)))
			}
			for _, w := range r.Winners {
				mutations = append(mutations, spanner.Delete("tr_lease_hold", spanner.Key{r.Ref.Workspace, r.Ref.LeaseID, w.AuthorizationID}))
			}
			// A commit's mutations apply in order: the chunks it puts
			// outlive the ones it drops.
			if r.DropChunks {
				mutations = append(mutations, spanner.Delete("tr_lease_handoff",
					spanner.Key{r.Ref.Workspace, r.Ref.LeaseID}.AsPrefix()))
			}
			for _, c := range r.PutChunks {
				mutations = append(mutations, spanner.InsertOrUpdate("tr_lease_handoff",
					[]string{"workspace_id", "lease_id", "chunk_seq", "holds"},
					[]any{r.Ref.Workspace, r.Ref.LeaseID, c.Seq, c.Holds}))
			}
			// Most commits move a lease's progress alone. A pack of no winner
			// would have no work, and a transaction more to say so.
			if len(r.Winners) > 0 {
				mutations = append(mutations, spanner.Insert("tr_lease_winners",
					[]string{"workspace_id", "lease_id", "commit_version", "pack", "winner_count"},
					[]any{r.Ref.Workspace, r.Ref.LeaseID, out[i].NewVersion, bodies[i], int64(len(r.Winners))}))
			}
		}
		workspaces := make([]string, 0, len(shards))
		for w := range shards {
			workspaces = append(workspaces, w)
		}
		sort.Strings(workspaces)
		for _, w := range workspaces {
			if err := settleCreditRows(ctx, txn, w, shards[w], releases[w], "commit"); err != nil {
				return err
			}
		}
		return txn.BufferWrite(mutations)
	}, spanner.TransactionOptions{
		TransactionTag: tag("commit-v2"),
		CommitOptions:  spanner.CommitOptions{ReturnCommitStats: true},
	})
	if err != nil {
		return nil, time.Time{}, err
	}
	if sink := CommitStatSink(ctx); sink != nil {
		stat := CommitStat{
			StatsPresent:    resp.CommitStats != nil,
			ActualMutations: resp.CommitStats.GetMutationCount(),
			ExecutedReturns: executedReturns,
		}
		for i, r := range reqs {
			if out[i].Refused != "" {
				stat.Refused++
				continue
			}
			if stat.Committed == 0 {
				stat.FirstLease = r.Ref.LeaseID
			}
			stat.Committed++
			stat.EstBytes = SatAdd(stat.EstBytes, estBytes[i])
			stat.BufBytes = SatAdd(stat.BufBytes, bufBytes[i])
			stat.EstMutations = SatAdd(stat.EstMutations, estMutations[i])
			if r.HoldsListedSeq != nil && len(r.PutHolds) > stat.MaxManifestHolds {
				stat.MaxManifestHolds = len(r.PutHolds)
			}
			for _, w := range r.Winners {
				if w.Charge > 0 {
					stat.ChargedWinners = SatAdd(stat.ChargedWinners, 1)
				}
			}
		}
		sink(stat)
	}
	return out, resp.CommitTs.UTC(), nil
}

// readLeaseMoney reads a lease's row and its donors inside a transaction.
func readLeaseMoney(ctx context.Context, txn *spanner.ReadWriteTransaction, ref LeaseRef, operation string) (Lease, leaseMoney, error) {
	columns := leaseColumns
	if operation == "commit" {
		columns = commitLeaseColumns
	}
	row, err := txn.ReadRowWithOptions(ctx, "tr_lease", ref.key(), columns, &spanner.ReadOptions{RequestTag: tag(operation)})
	if errors.Is(err, spanner.ErrRowNotFound) {
		return Lease{}, leaseMoney{}, fmt.Errorf("%w: %v", ErrNoLease, ref)
	}
	if err != nil {
		return Lease{}, leaseMoney{}, err
	}
	l := Lease{Ref: ref}
	if operation == "commit" {
		err = l.scanCommit(row)
	} else {
		err = l.scan(row)
	}
	if err != nil {
		return Lease{}, leaseMoney{}, err
	}
	money := leaseMoney{Allocation: l.Allocation, Consumed: l.Consumed, ShortfallTotal: l.ShortfallTotal,
		Returned: l.Returned, FaultUsage: l.FaultUsage}
	err = txn.QueryWithOptions(ctx, spanner.Statement{
		SQL: `SELECT credit_shard, allocation, consumed FROM tr_lease_donor
		       WHERE workspace_id = @w AND lease_id = @l ORDER BY credit_shard`,
		Params: ref.params(),
	}, spanner.QueryOptions{RequestTag: tag(operation)}).Do(func(row *spanner.Row) error {
		var d donorMoney
		if err := row.Columns(&d.Shard, &d.Allocation, &d.Consumed); err != nil {
			return err
		}
		if d.Shard < 0 || d.Shard >= MaxCreditShards {
			return LocalError{Err: fmt.Errorf("%w: %v donor shard %d", errTooManyCreditShards, ref, d.Shard)}
		}
		money.Donors = append(money.Donors, d)
		return nil
	})
	return l, money, err
}

// A normal auditor commit does not depend on expiry or revocation. Reading
// those columns here would hold shared locks against the owner's renewals.
// Reading granted_at is safe because it is written once, at the grant, so no
// renewal writes it or waits on a shared lock held on it. CloseLease still
// uses the full row, including its expiry fence.
var commitLeaseColumns = []string{"state", "allocation", "consumed", "shortfall_total", "returned", "fault_usage",
	"commit_version", "audit_fault_seq", "gap_seq", "boundary_seq", "granted_at"}

func (l *Lease) scanCommit(row *spanner.Row) error {
	return row.Columns(&l.State, &l.Allocation, &l.Consumed, &l.ShortfallTotal, &l.Returned, &l.FaultUsage,
		&l.CommitVersion, &l.AuditFaultSeq, &l.GapSeq, &l.BoundarySeq, &l.grantedAt)
}

func (s *Store) ageNowParam() spanner.NullTime {
	if s.ageNow == nil {
		return spanner.NullTime{}
	}
	return spanner.NullTime{Time: s.ageNow().UTC(), Valid: true}
}

// leaseAgeNow reads Spanner's current time inside a transaction (or s.ageNow
// in a test) to judge lease age without using any node's clock.
func (s *Store) leaseAgeNow(ctx context.Context, txn *spanner.ReadWriteTransaction, operation string) (time.Time, error) {
	var now time.Time
	err := txn.QueryWithOptions(ctx, spanner.Statement{
		SQL:    "SELECT COALESCE(@age_now, CURRENT_TIMESTAMP())",
		Params: map[string]any{"age_now": s.ageNowParam()},
	}, spanner.QueryOptions{RequestTag: tag(operation)}).Do(func(row *spanner.Row) error {
		return row.Column(0, &now)
	})
	return now.UTC(), err
}

// writeLeaseCommit writes a lease's row and its donors for a commit. The
// row's statement repeats the guards the transaction checked on its read.
func writeLeaseCommit(ctx context.Context, txn *spanner.ReadWriteTransaction, r CommitRequest, after, before leaseMoney,
	cutoff spanner.NullTime, result *CommitResult) error {
	rows := 0
	err := txn.QueryWithOptions(ctx, commitLeaseStatement(r, after, cutoff), spanner.QueryOptions{RequestTag: tag("commit")}).Do(func(row *spanner.Row) error {
		rows++
		return row.Columns(&result.State, &result.NewVersion)
	})
	if err != nil {
		return err
	}
	if rows != 1 {
		return fmt.Errorf("store: lease %v changed inside its commit's transaction", r.Ref)
	}
	for i, d := range after.Donors {
		if d == before.Donors[i] {
			continue
		}
		p := r.Ref.params()
		p["shard"], p["allocation"], p["consumed"] = d.Shard, d.Allocation, d.Consumed
		n, err := txn.UpdateWithOptions(ctx, spanner.Statement{
			SQL: `UPDATE tr_lease_donor SET allocation = @allocation, consumed = @consumed
			       WHERE workspace_id = @w AND lease_id = @l AND credit_shard = @shard`,
			Params: p,
		}, spanner.QueryOptions{RequestTag: tag("commit")})
		if err != nil {
			return err
		}
		if n != 1 {
			return fmt.Errorf("store: donor %d of %v changed inside its commit's transaction", d.Shard, r.Ref)
		}
	}
	return nil
}

func commitLeaseStatement(r CommitRequest, after leaseMoney, cutoff spanner.NullTime) spanner.Statement {
	params := r.Ref.params()
	params["read"], params["applied"], params["tick"], params["osum"] = r.ReadVersion, r.AppliedSeq, r.LastTick, r.AuditOsum
	params["allocation"], params["consumed"], params["total"] = after.Allocation, after.Consumed, after.ShortfallTotal
	params["returned"], params["fault"] = after.Returned, after.FaultUsage
	params["s"], params["t"] = spanner.NullInt64{}, spanner.NullTime{}
	if r.Boundary != nil {
		params["s"] = spanner.NullInt64{Int64: r.Boundary.S, Valid: true}
		params["t"] = spanner.NullTime{Time: r.Boundary.T, Valid: true}
	}
	params["listed"], params["fault_seq"] = spanner.NullInt64{}, spanner.NullInt64{}
	if r.HoldsListedSeq != nil {
		params["listed"] = spanner.NullInt64{Int64: *r.HoldsListedSeq, Valid: true}
	}
	revoke := ""
	if r.AuditFault != nil {
		params["fault_seq"] = spanner.NullInt64{Int64: *r.AuditFault, Valid: true}
		// Keep fault publication and revocation atomic, without rewriting the
		// renewal guard on every ordinary commit.
		revoke = ", revoked = TRUE"
	}
	if r.Gap == nil {
		params["cutoff"] = cutoff
		return spanner.Statement{
			SQL: `UPDATE tr_lease
		         SET commit_version = commit_version + 1, applied_seq = @applied, last_tick = @tick, audit_osum = @osum,
		             allocation = @allocation, consumed = @consumed, shortfall_total = @total, returned = @returned,
		             fault_usage = @fault,
		             boundary_seq = COALESCE(boundary_seq, @s),
		             boundary_publish_time = COALESCE(boundary_publish_time, @t),
		             holds_listed_seq = COALESCE(@listed, holds_listed_seq),
		             audit_fault_seq = COALESCE(audit_fault_seq, @fault_seq)` + revoke + `
		       WHERE workspace_id = @w AND lease_id = @l AND commit_version = @read AND state != 'closed'
		         AND gap_seq IS NULL AND (boundary_seq IS NULL OR boundary_seq = @applied)
		         AND (boundary_seq IS NOT NULL OR (granted_at IS NOT NULL AND granted_at > @cutoff))
		      THEN RETURN state, commit_version`,
			Params: params,
		}
	}
	params["gap"] = *r.Gap
	clearGap := ""
	if r.Boundary != nil {
		clearGap = ", gap_seq = NULL"
	}
	return spanner.Statement{
		SQL: `UPDATE tr_lease
		         SET commit_version = commit_version + 1, applied_seq = @applied, last_tick = @tick, audit_osum = @osum,
		             allocation = @allocation, consumed = @consumed, shortfall_total = @total, returned = @returned,
		             fault_usage = @fault,
		             boundary_seq = COALESCE(boundary_seq, @s),
		             boundary_publish_time = COALESCE(boundary_publish_time, @t),
		             holds_listed_seq = COALESCE(@listed, holds_listed_seq),
		             audit_fault_seq = COALESCE(audit_fault_seq, @fault_seq)` + revoke + clearGap + `
		       WHERE workspace_id = @w AND lease_id = @l AND commit_version = @read AND state = 'draining'
		         AND gap_seq = @gap AND boundary_seq IS NULL
		      THEN RETURN state, commit_version`,
		Params: params,
	}
}

// settleCreditRows applies a workspace's credit changes from one commit: the
// bookings, raises and faults, each shard's in one statement in ascending
// order, squared once if any row ends negative; then each return's release,
// in order, which repays debt first on a marked workspace (§4.7).
func settleCreditRows(ctx context.Context, txn *spanner.ReadWriteTransaction, workspace string, changes map[int64]shardMoney,
	releases []creditRelease, operation string) error {
	order := make([]int64, 0, len(changes))
	for shard := range changes {
		order = append(order, shard)
	}
	sort.Slice(order, func(i, j int) bool { return order[i] < order[j] })
	negative := false
	for _, shard := range order {
		c := changes[shard]
		if c == (shardMoney{}) {
			continue
		}
		var headroom int64
		rows := 0
		err := txn.QueryWithOptions(ctx, spanner.Statement{
			SQL: `UPDATE tr_credit_balance
			         SET reserved = reserved + @r, total_usage = total_usage + @u, updated_at = CURRENT_TIMESTAMP()
			       WHERE workspace_id = @w AND shard = @shard AND reserved >= -@r
			      THEN RETURN total_credits - total_usage - reserved`,
			Params: map[string]any{"r": c.Reserved, "u": c.Usage, "w": workspace, "shard": shard},
		}, spanner.QueryOptions{RequestTag: tag(operation)}).Do(func(row *spanner.Row) error {
			rows++
			return row.Column(0, &headroom)
		})
		if err != nil {
			return err
		}
		if rows != 1 {
			return fmt.Errorf("%w: %s/%d has no row, or less reserved than is taken off it", ErrCreditRowsChanged, workspace, shard)
		}
		negative = negative || headroom < 0
	}
	if negative {
		if _, err := squareCreditRows(ctx, txn, workspace, operation); err != nil {
			return err
		}
	}
	for _, r := range releases {
		if err := release(ctx, txn, workspace, r.Shard, r.Amount, operation); err != nil {
			return err
		}
	}
	return nil
}

// StopForGap stores the gap that stops a lease (§4.8): seq is a record's
// sequence number beyond the next one after the stored progress. It is
// conditional on the version the member read, so a member another member
// overtook does not stop the lease for a gap the log does not have; on no
// gap stored; and on S not stored, since records past S are not applied
// and leave no gap. It does not advance the version. It reports whether the
// lease took it.
func (s *Store) StopForGap(ctx context.Context, ref LeaseRef, readVersion, seq int64) (bool, time.Time, error) {
	if seq < 1 {
		return false, time.Time{}, fmt.Errorf("store: a gap at sequence number %d", seq)
	}
	params := ref.params()
	params["read"], params["seq"] = readVersion, seq
	return s.conditional(ctx, "stop-for-gap", spanner.Statement{
		SQL: `UPDATE tr_lease SET gap_seq = @seq
		       WHERE workspace_id = @w AND lease_id = @l AND commit_version = @read AND gap_seq IS NULL
		         AND boundary_seq IS NULL AND applied_seq < @seq - 1`,
		Params: params,
	})
}

// StopForAge stores a gap at GREATEST(applied_seq + 1, seen) to stop a lease
// that is too old to commit without a stored boundary S (§4.8). A negative
// seen is refused with an error before any write. The write is conditional on
// the version the member read, the lease not being closed, no gap stored, no
// boundary S stored, and granted_at being NULL or at least MaxLeaseAge before
// Spanner's clock. It does not advance the version. It reports whether the
// lease took it, and the commit timestamp.
func (s *Store) StopForAge(ctx context.Context, ref LeaseRef, readVersion, seen int64) (bool, time.Time, error) {
	if seen < 0 {
		return false, time.Time{}, fmt.Errorf("store: a gap seen sequence number %d", seen)
	}
	var n int64
	resp, err := s.client.ReadWriteTransactionWithOptions(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		n = 0
		params := ref.params()
		params["read"] = readVersion
		params["seen"] = seen
		params["max_age"] = MaxLeaseAge.Microseconds()
		params["age_now"] = s.ageNowParam()
		var err error
		n, err = txn.UpdateWithOptions(ctx, spanner.Statement{
			SQL: `UPDATE tr_lease SET gap_seq = GREATEST(applied_seq + 1, @seen)
			       WHERE workspace_id = @w AND lease_id = @l AND commit_version = @read
			         AND gap_seq IS NULL AND boundary_seq IS NULL AND state != 'closed'
			         AND (granted_at IS NULL OR granted_at <= TIMESTAMP_SUB(COALESCE(@age_now, CURRENT_TIMESTAMP()), INTERVAL @max_age MICROSECOND))`,
			Params: params,
		}, spanner.QueryOptions{RequestTag: tag("stop-for-age")})
		return err
	}, spanner.TransactionOptions{TransactionTag: tag("stop-for-age")})
	if err != nil {
		return false, time.Time{}, err
	}
	return n == 1, resp.CommitTs.UTC(), nil
}

// GrantedAt reads a lease's granted_at timestamp by primary key. It returns
// (t, true, nil) when set, (time.Time{}, false, nil) when NULL, and ErrNoLease
// when there is no row. It is separate from ReadLease and Load so a binary can
// run before the column is added.
func (s *Store) GrantedAt(ctx context.Context, ref LeaseRef) (time.Time, bool, error) {
	ro := s.client.Single()
	defer ro.Close()
	row, err := ro.ReadRowWithOptions(ctx, "tr_lease", ref.key(), []string{"granted_at"},
		&spanner.ReadOptions{RequestTag: tag("granted-at")})
	if errors.Is(err, spanner.ErrRowNotFound) {
		return time.Time{}, false, ErrNoLease
	}
	if err != nil {
		return time.Time{}, false, err
	}
	var grantedAt spanner.NullTime
	if err := row.Column(0, &grantedAt); err != nil {
		return time.Time{}, false, err
	}
	return grantedAt.Time, grantedAt.Valid, nil
}
