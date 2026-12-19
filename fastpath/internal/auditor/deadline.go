package auditor

import (
	"context"
	"errors"
	"fmt"
	"log"
	"sync"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// StoreDeadline bounds each Spanner call the auditor's parts make: the
// runtime's reads and commits, the ticker's, the pending work's and the
// stager's. Spanner's streaming reads have no deadline of their own, and on
// 2026-10-26 one of them held a member's commit loop, and with it every
// acknowledgement of its records, for 37 minutes. A commit of a full batch
// (MaxBatch leases) takes well under a second; Spanner retries an aborted
// transaction inside the call, and 15 s leaves room for many such retries;
// note that on a read-write transaction-body failure the client also runs a
// synchronous Rollback RPC with its own 30 s timeout on a background context
// (up to about 45 s total), still below CommitStall, so a round that meets one
// slow call still finishes before the watchdog's limit.
//
// A call that runs out of time fails as any Spanner failure does, and each
// caller treats a failed write as one whose outcome is unknown: the
// runtime's commit, gap stop and close drop the lease's member, which is
// read again and its records applied again, each write conditional on the
// version the member read, so a write that landed after all refuses the
// second; a reap is refused once its row is in the drain log; the ticker's
// draining write is conditional on the expiry it read; the pending work's
// writes are idempotent. So a timeout never applies anything twice.
const StoreDeadline = 15 * time.Second

// logEvery is how often a kind of failure is logged at most: the first at
// once, then one line a period with how many more there were.
const logEvery = 30 * time.Second

// journal writes the auditor's own lines to the process's standard error,
// which the node's journal keeps, each kind at most once per logEvery.
// Lines carry what failed and a lease ID at most, which the alerts carry
// too; never a workspace, an error's text (the store's name the lease's
// row, its workspace with it) or a record's contents.
type journal struct {
	logf func(format string, args ...any)

	mu       sync.Mutex
	last     map[string]time.Time
	withheld map[string]int
}

func newJournal(logf func(format string, args ...any)) *journal {
	if logf == nil {
		logf = log.Printf
	}
	return &journal{logf: logf, last: map[string]time.Time{}, withheld: map[string]int{}}
}

// printf logs a line of kind key, unless one was logged less than logEvery
// ago, when it is counted and the next line says how many were withheld.
func (j *journal) printf(key, format string, args ...any) {
	j.mu.Lock()
	now := time.Now()
	if last, ok := j.last[key]; ok && now.Sub(last) < logEvery {
		j.withheld[key]++
		j.mu.Unlock()
		return
	}
	n := j.withheld[key]
	j.last[key], j.withheld[key] = now, 0
	j.mu.Unlock()
	line := fmt.Sprintf(format, args...)
	if n > 0 {
		line += fmt.Sprintf(" (and %d more in the last %v)", n, logEvery)
	}
	j.logf("%s", line)
}

// isRequestLocalCommitErr classifies whether a commit error should trigger
// solo fallback and lease quarantine rather than batch-wide recovery. The
// store's own request-local, lease-local, and batch-shape errors are marked
// with store.LocalError; the three gRPC codes are a heuristic operational
// allow-list, not proof of single-request provenance. Unrecognized statusless
// errors, nil GRPCStatus(), context errors, non-local store errors, and all
// other gRPC codes recover without fanout or quarantine.
func isRequestLocalCommitErr(err error) bool {
	if err == nil || errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return false
	}
	var local store.LocalError
	if errors.As(err, &local) {
		return true
	}
	st, ok := status.FromError(err)
	if !ok || st == nil {
		return false
	}
	switch st.Code() {
	case codes.InvalidArgument, codes.FailedPrecondition, codes.OutOfRange:
		return true
	default:
		return false
	}
}

// errorClass is a failure's class, which is all of it a line carries: a
// context ending, a gRPC status code, "local" for an explicit
// store.LocalError, or "other" for unrecognized statusless errors.
func errorClass(err error) string {
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		return codes.DeadlineExceeded.String()
	case errors.Is(err, context.Canceled):
		return codes.Canceled.String()
	}
	if st, ok := status.FromError(err); ok && st != nil {
		return st.Code().String()
	}
	var local store.LocalError
	if errors.As(err, &local) {
		return "local"
	}
	return "other"
}

// bound is a part's deadline on each Spanner call, its journal of the
// calls that fail, and the calls under way, which the runtime's watchdog
// reads: every part's, processCalls unless a test gives its own.
type bound struct {
	d     time.Duration
	j     *journal
	calls *inFlight
}

// processCalls is the process's auditor Store calls under way, of every
// part: the runtime, the ticker, the pending work and the stager. A
// process runs one auditor member, whose runtime's watchdog fails it when
// any of them has been under way past CommitStall, wherever it was made:
// a ticker wedged in a scan would publish no tick again, and no lease would
// drain, its reservation held, with nothing else to see it. A test gives a
// part a set of its own.
var processCalls = newInFlight()

func newInFlight() *inFlight { return &inFlight{began: map[uint64]callUnderWay{}} }

// inFlight is the Store calls under way: each one's name and when it
// began.
type inFlight struct {
	mu    sync.Mutex
	next  uint64
	began map[uint64]callUnderWay
}

type callUnderWay struct {
	op string
	at time.Time
}

// start notes a call begun, and returns what notes it ended. A nil
// inFlight notes nothing.
func (f *inFlight) start(op string) (end func()) {
	if f == nil {
		return func() {}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	id := f.next
	f.next++
	f.began[id] = callUnderWay{op: op, at: time.Now()}
	return func() {
		f.mu.Lock()
		defer f.mu.Unlock()
		delete(f.began, id)
	}
}

// oldest is the call under way longest, if any.
func (f *inFlight) oldest() (op string, at time.Time, ok bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, c := range f.began {
		if !ok || c.at.Before(at) {
			op, at, ok = c.op, c.at, true
		}
	}
	return op, at, ok
}

// call runs f under the deadline and logs its failure, unless ctx itself
// ended, as when the process stops, or the failure is an answer the
// callers act on (no such lease, a lease retired).
func call[T any](b bound, ctx context.Context, op, lease string, f func(context.Context) (T, error)) (T, error) {
	defer b.calls.start(op)()
	cctx, cancel := context.WithTimeout(ctx, b.d)
	defer cancel()
	v, err := f(cctx)
	b.failed(ctx, op, lease, err)
	return v, err
}

// call2 is call for the store's calls that answer a commit timestamp too.
func call2[T any](b bound, ctx context.Context, op, lease string,
	f func(context.Context) (T, time.Time, error)) (T, time.Time, error) {
	defer b.calls.start(op)()
	cctx, cancel := context.WithTimeout(ctx, b.d)
	defer cancel()
	v, at, err := f(cctx)
	b.failed(ctx, op, lease, err)
	return v, at, err
}

func (b bound) failed(ctx context.Context, op, lease string, err error) {
	if err == nil || ctx.Err() != nil || errors.Is(err, store.ErrNoLease) || errors.Is(err, store.ErrRetired) {
		return
	}
	of := ""
	if lease != "" {
		of = " of lease " + lease
	}
	b.j.printf("spanner "+op, "auditor: spanner %s%s failed: %s", op, of, errorClass(err))
}

// boundStore is the runtime's Store, each call under the deadline.
type boundStore struct {
	s Store
	bound
}

func (s boundStore) FindLease(ctx context.Context, leaseID string) (store.LeaseRef, error) {
	return call(s.bound, ctx, "find lease", leaseID, func(ctx context.Context) (store.LeaseRef, error) {
		return s.s.FindLease(ctx, leaseID)
	})
}

func (s boundStore) Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
	return call(s.bound, ctx, "load", ref.LeaseID, func(ctx context.Context) (store.Loaded, error) {
		return s.s.Load(ctx, ref)
	})
}

func (s boundStore) ReadLease(ctx context.Context, ref store.LeaseRef) (store.Lease, time.Time, error) {
	return call2(s.bound, ctx, "read lease", ref.LeaseID, func(ctx context.Context) (store.Lease, time.Time, error) {
		return s.s.ReadLease(ctx, ref)
	})
}

func (s boundStore) LoadWinners(ctx context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	return call2(s.bound, ctx, "load winners", ref.LeaseID, func(ctx context.Context) ([]store.Pack, time.Time, error) {
		return s.s.LoadWinners(ctx, ref)
	})
}

func (s boundStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	return call2(s.bound, ctx, "commit", "", func(ctx context.Context) ([]store.CommitResult, time.Time, error) {
		return s.s.Commit(ctx, reqs)
	})
}

func (s boundStore) StopForGap(ctx context.Context, ref store.LeaseRef, readVersion, seq int64) (bool, time.Time, error) {
	return call2(s.bound, ctx, "stop for gap", ref.LeaseID, func(ctx context.Context) (bool, time.Time, error) {
		return s.s.StopForGap(ctx, ref, readVersion, seq)
	})
}

func (s boundStore) ReadDrainSince(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error) {
	return call2(s.bound, ctx, "read drain", ref.LeaseID, func(ctx context.Context) ([]store.DrainRow, time.Time, error) {
		return s.s.ReadDrainSince(ctx, ref, cursor)
	})
}

func (s boundStore) Reap(ctx context.Context, ref store.LeaseRef, readVersion int64, tick time.Time,
	r store.ReapRow) (store.Refusal, time.Time, error) {
	return call2(s.bound, ctx, "reap", ref.LeaseID, func(ctx context.Context) (store.Refusal, time.Time, error) {
		return s.s.Reap(ctx, ref, readVersion, tick, r)
	})
}

func (s boundStore) CloseLease(ctx context.Context, ref store.LeaseRef, readVersion int64,
	drainRead, now time.Time) (store.CloseResult, error) {
	return call(s.bound, ctx, "close", ref.LeaseID, func(ctx context.Context) (store.CloseResult, error) {
		return s.s.CloseLease(ctx, ref, readVersion, drainRead, now)
	})
}

func (s boundStore) ScanUnretired(ctx context.Context, after store.LeaseRef, limit int) ([]store.LeaseRef, error) {
	return call(s.bound, ctx, "scan unretired", "", func(ctx context.Context) ([]store.LeaseRef, error) {
		return s.s.ScanUnretired(ctx, after, limit)
	})
}

func (s boundStore) RetireLease(ctx context.Context, ref store.LeaseRef) (store.RetireResult, error) {
	return call(s.bound, ctx, "retire lease", ref.LeaseID, func(ctx context.Context) (store.RetireResult, error) {
		return s.s.RetireLease(ctx, ref)
	})
}

// boundTickStore is the ticker's TickStore, each call under the deadline.
type boundTickStore struct {
	s TickStore
	bound
}

func (s boundTickStore) ScanExpired(ctx context.Context, now time.Time, limit int) ([]store.Expired, time.Time, error) {
	return call2(s.bound, ctx, "scan expired", "", func(ctx context.Context) ([]store.Expired, time.Time, error) {
		return s.s.ScanExpired(ctx, now, limit)
	})
}

func (s boundTickStore) AuditorMarkDraining(ctx context.Context, ref store.LeaseRef, readExpiry time.Time) (bool, time.Time, error) {
	return call2(s.bound, ctx, "mark draining", ref.LeaseID, func(ctx context.Context) (bool, time.Time, error) {
		return s.s.AuditorMarkDraining(ctx, ref, readExpiry)
	})
}

func (s boundTickStore) ScanDraining(ctx context.Context, region string, after store.LeaseRef, limit int) ([]store.LeaseRef, error) {
	return call(s.bound, ctx, "scan draining", "", func(ctx context.Context) ([]store.LeaseRef, error) {
		return s.s.ScanDraining(ctx, region, after, limit)
	})
}

// boundPendingStore is the pending work's PendingStore, each call under the
// deadline.
type boundPendingStore struct {
	s PendingStore
	bound
}

func (s boundPendingStore) PendingPacks(ctx context.Context, after store.PendingPack, limit int) ([]store.PendingPack, error) {
	return call(s.bound, ctx, "pending packs", "", func(ctx context.Context) ([]store.PendingPack, error) {
		return s.s.PendingPacks(ctx, after, limit)
	})
}

func (s boundPendingStore) LoadWinners(ctx context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	return call2(s.bound, ctx, "load winners", ref.LeaseID, func(ctx context.Context) ([]store.Pack, time.Time, error) {
		return s.s.LoadWinners(ctx, ref)
	})
}

func (s boundPendingStore) ReadStagedBatch(ctx context.Context, keys ...store.StagedKey) ([]store.StagedRecord, error) {
	return call(s.bound, ctx, "read staged", "", func(ctx context.Context) ([]store.StagedRecord, error) {
		return s.s.ReadStagedBatch(ctx, keys...)
	})
}

func (s boundPendingStore) ReadStagedUpTo(ctx context.Context, size int, keys ...store.StagedKey) ([]store.StagedRecord, bool, error) {
	more := false
	records, err := call(s.bound, ctx, "read staged", "", func(ctx context.Context) (records []store.StagedRecord, err error) {
		records, more, err = s.s.ReadStagedUpTo(ctx, size, keys...)
		return records, err
	})
	return records, more, err
}

func (s boundPendingStore) WriteRecords(ctx context.Context, records []store.LeaseRecord) error {
	_, err := call(s.bound, ctx, "write records", "", func(ctx context.Context) (struct{}, error) {
		return struct{}{}, s.s.WriteRecords(ctx, records)
	})
	return err
}

func (s boundPendingStore) MarkPackDone(ctx context.Context, ref store.LeaseRef, version int64) (bool, error) {
	return call(s.bound, ctx, "mark pack done", ref.LeaseID, func(ctx context.Context) (bool, error) {
		return s.s.MarkPackDone(ctx, ref, version)
	})
}

func (s boundPendingStore) DropStaged(ctx context.Context, keys ...store.StagedKey) error {
	_, err := call(s.bound, ctx, "drop staged", "", func(ctx context.Context) (struct{}, error) {
		return struct{}{}, s.s.DropStaged(ctx, keys...)
	})
	return err
}

func (s boundPendingStore) RetiredStaged(ctx context.Context, limit int) ([]store.StagedKey, error) {
	return call(s.bound, ctx, "retired staged", "", func(ctx context.Context) ([]store.StagedKey, error) {
		return s.s.RetiredStaged(ctx, limit)
	})
}

func (s boundPendingStore) QuarantineUnstaged(ctx context.Context, ref store.LeaseRef, version int64, winners []store.UnstagedWinner) ([]string, error) {
	return call(s.bound, ctx, "quarantine unstaged", ref.LeaseID, func(ctx context.Context) ([]string, error) {
		return s.s.QuarantineUnstaged(ctx, ref, version, winners)
	})
}

func (s boundPendingStore) ReadQuarantine(ctx context.Context, after string, limit int) ([]store.QuarantineEntry, error) {
	return call(s.bound, ctx, "read quarantine", "", func(ctx context.Context) ([]store.QuarantineEntry, error) {
		return s.s.ReadQuarantine(ctx, after, limit)
	})
}

func (s boundPendingStore) ClearMissing(ctx context.Context, ids []string) error {
	_, err := call(s.bound, ctx, "clear missing", "", func(ctx context.Context) (struct{}, error) {
		return struct{}{}, s.s.ClearMissing(ctx, ids)
	})
	return err
}

func (s boundPendingStore) Retired(ctx context.Context, refs []store.LeaseRef) (map[store.LeaseRef]bool, error) {
	return call(s.bound, ctx, "retired leases", "", func(ctx context.Context) (map[store.LeaseRef]bool, error) {
		return s.s.Retired(ctx, refs)
	})
}

// boundSettleRowStore is the settle writer's SettleRowStore, each call under
// the deadline.
type boundSettleRowStore struct {
	s SettleRowStore
	bound
}

func (s boundSettleRowStore) ReadSettleAuthorizations(ctx context.Context, ids []string) (map[string]store.CompareAuthRow, error) {
	return call(s.bound, ctx, "settle authorizations", "", func(ctx context.Context) (map[string]store.CompareAuthRow, error) {
		return s.s.ReadSettleAuthorizations(ctx, ids)
	})
}

func (s boundSettleRowStore) ReadSettleReservations(ctx context.Context, ids []string) (map[string]store.CompareReservationRow, error) {
	return call(s.bound, ctx, "settle reservations", "", func(ctx context.Context) (map[string]store.CompareReservationRow, error) {
		return s.s.ReadSettleReservations(ctx, ids)
	})
}

func (s boundSettleRowStore) ReadSettleGenerations(ctx context.Context, ids []string) (map[string]store.CompareGenerationRow, error) {
	return call(s.bound, ctx, "settle generations", "", func(ctx context.Context) (map[string]store.CompareGenerationRow, error) {
		return s.s.ReadSettleGenerations(ctx, ids)
	})
}

func (s boundSettleRowStore) ReadKeyUsageShards(ctx context.Context, keyHashes []string) (map[string]int64, error) {
	return call(s.bound, ctx, "settle keys", "", func(ctx context.Context) (map[string]int64, error) {
		return s.s.ReadKeyUsageShards(ctx, keyHashes)
	})
}

func (s boundSettleRowStore) ReadQuarantined(ctx context.Context, ids []string) (map[string]string, error) {
	return call(s.bound, ctx, "settle quarantine", "", func(ctx context.Context) (map[string]string, error) {
		return s.s.ReadQuarantined(ctx, ids)
	})
}

func (s boundSettleRowStore) WriteSettles(ctx context.Context, won []store.WonSettle) (store.SettleWrites, error) {
	return call(s.bound, ctx, "write settles", "", func(ctx context.Context) (store.SettleWrites, error) {
		return s.s.WriteSettles(ctx, won)
	})
}

// boundStagingStore is the stager's StagingStore, each call under the
// deadline.
type boundStagingStore struct {
	s StagingStore
	bound
}

func (s boundStagingStore) FindLease(ctx context.Context, leaseID string) (store.LeaseRef, error) {
	return call(s.bound, ctx, "find lease", leaseID, func(ctx context.Context) (store.LeaseRef, error) {
		return s.s.FindLease(ctx, leaseID)
	})
}

func (s boundStagingStore) StageRecords(ctx context.Context, rs []store.StagedRecord) ([]error, error) {
	return call(s.bound, ctx, "stage records", "", func(ctx context.Context) ([]error, error) {
		return s.s.StageRecords(ctx, rs)
	})
}
