// Package store reads and writes the fast-admission spike's database
// (fastpath/schema/fastpath.sql). Each operation's guards are conditions in the
// transaction that writes (docs/design/fast-admission-spike.md, §2), and a
// guard that refuses is a result, not an error. Every transaction carries a
// tag naming its operation, so Spanner's statistics tell the operations
// apart. The store reads no clock of this machine: the times it writes are
// Spanner's, and a time the design puts on a node's clock is a parameter.
//
// The store changes rows that exist only with DML. The emulator the tests run
// on resets the columns an update mutation does not name to their defaults,
// which Spanner does not; inserts name what they set and take the defaults
// for the rest, on both.
package store

import (
	"context"
	"errors"
	"fmt"
	"time"

	"cloud.google.com/go/spanner"
	sppb "cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Config holds what the store's statements take from the deployment.
type Config struct {
	// LiveFor is how recent a member's heartbeat must be for the member to
	// be live: three seconds in the spike (spike plan, §4).
	LiveFor time.Duration
	// Window is how far past Spanner's time a grant or a renewal sets a
	// lease's expiry (§4.2).
	Window time.Duration
	// Skew is the allowance for nodes' clocks, and PublishDeadline the
	// owner's deadline for a publish (§4.5); a draining write stores the
	// fence F as the expiry plus both (§4.8).
	Skew            time.Duration
	PublishDeadline time.Duration
	// MaxLife is a hold's longest life, and Grace the reaper's grace (§4.8):
	// a hold is reaped only at a tick past its deadline plus the grace, and a
	// lease whose holds were never listed closes only once its expiry plus
	// both has passed. 2 h 20 min and the grace in production, scaled down
	// for the spike's correctness runs.
	MaxLife time.Duration
	Grace   time.Duration
	// Allowance caps a tier-3 workspace's exposure, across its regions and
	// shards, and AllowanceTier2 and AllowanceTier1 a tier-2 and a tier-1
	// workspace's: the allowance a grant weighs is the one of the
	// workspace's tier, the least of its rows' with a latched row at zero
	// (rowsRefuse). A tier with no allowance, 0, takes no lease, nor does
	// tier 0, which has none; the lower tiers' are 0 unless set, so only
	// tier 3 is leased (docs/design/fast-admission-widening.md, (b)). Floor
	// is the headroom a grant leaves outside leases; RequiredTier is the
	// trust tier that allows leases (§4.2, §4.7, §4.11).
	Allowance      int64
	AllowanceTier2 int64
	AllowanceTier1 int64
	Floor          int64
	RequiredTier   int64
}

// AllowanceAt is the allowance of a workspace at the tier, 0 for none.
func (c Config) AllowanceAt(tier int64) int64 {
	switch tier {
	case 3:
		return c.Allowance
	case 2:
		return c.AllowanceTier2
	case 1:
		return c.AllowanceTier1
	}
	return 0
}

// MaxSetting bounds every duration in Config.
const MaxSetting = 7 * 24 * time.Hour

// MaxSkew bounds Config.Skew. A refill cannot know the allowance that the nodes
// run with, so it takes a tick only this long after the fence.
const MaxSkew = time.Minute

// Store reads and writes the spike's database through client, which its
// caller opens and closes.
type Store struct {
	client *spanner.Client
	cfg    Config
	// leased is the leased inserts' transactions and the client's session
	// (gatewayauth.go).
	leased leasedInserts
	// found is the leases FindLease found, by ID (lease.go).
	found foundLeases
	// armChecked, nil but in a test, is called in Arm's transaction once
	// its check has read the tables (hold.go).
	armChecked func()
	// markStateRead, nil but in a test, is called once MarkPackDone has
	// read a lease that is not closed, before its transaction (close.go).
	markStateRead func()
	// booksAt, nil but in a test, changes the time whose windows WriteSettles
	// books a batch's key usage in (keyusage.go).
	booksAt func(now time.Time) time.Time
	// ageNow, nil but in a test, stands in for Spanner's CURRENT_TIMESTAMP()
	// when Commit, StopForAge and Renew judge a lease's age against
	// MaxLeaseAge.
	ageNow func() time.Time
	// insertDeadline, 0 in production (using InsertDeadline), overrides the
	// transaction deadline of InsertLeasedAuthorization in a test.
	insertDeadline time.Duration
	// usageMoved, nil but in a test, is called once WriteSettles has read where
	// the usage of shards that take none goes, before it tries again.
	usageMoved func()
	// retireAttempt and retireChecked, nil but in a test, run in RetireLease
	// before its first read and after its checks before writing retire_at
	// (retire.go).
	retireAttempt func() error
	retireChecked func() error
	// backfillBeforeWrite, backfillAttempt and backfillAfterPage, nil but in a
	// test, run in BackfillLeaseIDs before a candidate's check/write transaction,
	// at the start of each write transaction attempt, and after processing each
	// non-empty page (backfill.go).
	backfillBeforeWrite func(authorizationID string)
	backfillAttempt     func(authorizationID string) error
	backfillAfterPage   func(page int)
	// censusBeforeLease, censusAttempt and censusAfterSeek, nil but in a test,
	// run in LeaseCensus before a listed lease's transaction, at the start of
	// each write transaction attempt, and after the index seek before commit
	// (census.go).
	censusBeforeLease func(ref LeaseRef)
	censusAttempt     func(ref LeaseRef) error
	censusAfterSeek   func(ref LeaseRef) error
}

// New returns a store of the database client reads and writes.
func New(client *spanner.Client, cfg Config) (*Store, error) {
	if client == nil {
		return nil, errors.New("store: no client")
	}
	if cfg.LiveFor <= 0 || cfg.Window <= 0 || cfg.Skew <= 0 || cfg.PublishDeadline <= 0 || cfg.MaxLife <= 0 || cfg.Grace <= 0 {
		return nil, errors.New("store: LiveFor, Window, Skew, PublishDeadline, MaxLife and Grace must be positive")
	}
	// Spanner's intervals here are whole microseconds; a finer duration
	// would be cut short, and the window or the fence with it. No lease's
	// setting is near a week, and bounding them there keeps every sum of
	// them, and every time they are added to, in range.
	for _, d := range []time.Duration{cfg.Window, cfg.Skew, cfg.PublishDeadline, cfg.MaxLife, cfg.Grace} {
		if d%time.Microsecond != 0 || d > MaxSetting {
			return nil, errors.New("store: Window, Skew, PublishDeadline, MaxLife and Grace must be whole microseconds, " +
				"at most MaxSetting")
		}
	}
	if cfg.Skew > MaxSkew {
		return nil, errors.New("store: the skew must be at most MaxSkew")
	}
	// The ratios §4.5 rests on, which also keep the grace more than twice
	// the skew: an auditor whose clock is at most the skew fast takes a tick
	// past a hold's deadline plus the grace only once the deadline has
	// passed, and every owner publish is received before the grace less
	// twice the skew has.
	if cfg.PublishDeadline >= cfg.Grace-2*cfg.Skew {
		return nil, errors.New("store: the publish deadline must be less than the grace less twice the skew (§4.5)")
	}
	if cfg.Allowance <= 0 || cfg.Floor < 0 || cfg.RequiredTier < 0 || cfg.RequiredTier > 3 {
		return nil, errors.New("store: the allowance must be positive, the floor not negative, and the tier 0 to 3")
	}
	// A lower tier never gets more than a higher one: 0 is none.
	if cfg.AllowanceTier1 < 0 || cfg.AllowanceTier1 > cfg.AllowanceTier2 || cfg.AllowanceTier2 > cfg.Allowance {
		return nil, errors.New("store: the tiers' allowances must be 0 or more and not rise as the tier falls")
	}
	return &Store{client: client, cfg: cfg}, nil
}

// SetBooksAt sets the clock hook WriteSettles uses to pick key usage windows.
// Passing nil restores Spanner's current time.
func (s *Store) SetBooksAt(f func(now time.Time) time.Time) { s.booksAt = f }

// SetInsertDeadline overrides InsertDeadline and ReadBackDeadline for
// InsertLeasedAuthorization. A non-positive duration restores the defaults.
func (s *Store) SetInsertDeadline(d time.Duration) { s.insertDeadline = d }

// readTimestamp is a read-only transaction's timestamp in UTC, as every
// time the store returns is, those it reads from rows included.
func readTimestamp(ro *spanner.ReadOnlyTransaction) (time.Time, error) {
	t, err := ro.Timestamp()
	return t.UTC(), err
}

// tag is the transaction tag of an operation, and the request tag of each of
// its statements.
func tag(operation string) string {
	return "fastpath-" + operation
}

// lowPriority are the options of an audit's statements: the operation's
// request tag, at low priority, so an audit, the fleet audit's of every
// workspace due each hour among them (docs/design/fast-admission-widening.md
// §7), yields to the requests whose rows it reads.
func lowPriority(operation string) spanner.QueryOptions {
	return spanner.QueryOptions{RequestTag: tag(operation), Priority: sppb.RequestOptions_PRIORITY_LOW}
}

// lowPriorityRead is the ReadOptions counterpart of lowPriority.
func lowPriorityRead(operation string) *spanner.ReadOptions {
	return &spanner.ReadOptions{RequestTag: tag(operation), Priority: sppb.RequestOptions_PRIORITY_LOW}
}

// lowPriorityTxn is the TransactionOptions counterpart of lowPriority, setting
// both the transaction tag and LOW commit priority.
func lowPriorityTxn(operation string) spanner.TransactionOptions {
	return spanner.TransactionOptions{
		TransactionTag: tag(operation),
		CommitPriority: sppb.RequestOptions_PRIORITY_LOW,
	}
}

// DefaultTxnTimeout bounds each backfill page read, each per-row backfill
// transaction, and each per-lease census transaction inside the caller's
// overall context deadline when TxnTimeout is 0.
const DefaultTxnTimeout = 20 * time.Second

// sanitizedOpError reports an operational failure from lease-id-backfill or
// lease-census with only the operation name, an optional authorization_id or
// lease_id, and a short code: never a workspace id, key, or raw row key.
type sanitizedOpError struct {
	op       string
	idKind   string
	id       string
	code     string
	grpcCode codes.Code
	cause    error // only context.DeadlineExceeded or context.Canceled
}

func (e *sanitizedOpError) Error() string {
	if e.idKind != "" && e.id != "" {
		return fmt.Sprintf("store: %s (%s=%s): %s", e.op, e.idKind, e.id, e.code)
	}
	return fmt.Sprintf("store: %s: %s", e.op, e.code)
}

func (e *sanitizedOpError) Unwrap() error {
	return e.cause
}

func (e *sanitizedOpError) GRPCStatus() *status.Status {
	return status.New(e.grpcCode, e.Error())
}

func sanitizeOpErr(op, idKind, id string, err error) error {
	if err == nil {
		return nil
	}
	var existing *sanitizedOpError
	if errors.As(err, &existing) {
		return err
	}
	out := &sanitizedOpError{op: op, idKind: idKind, id: id, code: codes.Unknown.String(), grpcCode: codes.Unknown}
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		out.code = codes.DeadlineExceeded.String()
		out.grpcCode = codes.DeadlineExceeded
		out.cause = context.DeadlineExceeded
	case errors.Is(err, context.Canceled):
		out.code = codes.Canceled.String()
		out.grpcCode = codes.Canceled
		out.cause = context.Canceled
	default:
		if c := spanner.ErrCode(err); c != codes.Unknown && c != codes.OK {
			out.code = c.String()
			out.grpcCode = c
			switch c {
			case codes.DeadlineExceeded:
				out.cause = context.DeadlineExceeded
			case codes.Canceled:
				out.cause = context.Canceled
			}
		}
	}
	return out
}

func opCodeError(op, idKind, id, code string) error {
	return &sanitizedOpError{op: op, idKind: idKind, id: id, code: code, grpcCode: codes.Internal}
}
