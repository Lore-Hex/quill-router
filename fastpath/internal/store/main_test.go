package store

import (
	"context"
	"fmt"
	"os"
	"slices"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// guard is a real time that no passing test comes near.
const guard = 2 * time.Minute

// The test binary's emulator instance, and the spike database its tests
// share; tests use their own IDs (storetest.UniqueID), so they do not see
// one another's rows. The emulator runs one read-write transaction at a
// time, so the tests do not run in parallel.
var (
	emulator *storetest.Emulator
	skipped  string
	shared   *spanner.Client
)

func TestMain(m *testing.M) {
	// No timeout comes unless a test ends it (manualDeadline): a slow emulator
	// is not a spent insert.
	withTimeout = neverEnds
	ctx := context.Background()
	var err error
	if emulator, skipped, err = storetest.Start(ctx); err != nil {
		fmt.Fprintln(os.Stderr, "store tests:", err)
		os.Exit(1)
	}
	if emulator != nil {
		if shared, err = emulator.Database(ctx, "spike", nil); err != nil {
			fmt.Fprintln(os.Stderr, "store tests:", err)
			_ = emulator.Close(ctx)
			os.Exit(1)
		}
	}
	code := m.Run()
	if emulator != nil {
		shared.Close()
		if err := emulator.Close(ctx); err != nil {
			fmt.Fprintln(os.Stderr, "store tests: deleting the emulator's instance:", err)
			code = 1
		}
	}
	os.Exit(code)
}

// boundsKey is where a context from withTimeout keeps the time it was asked
// for, after those of the contexts it is under.
type boundsKey struct{}

// boundsOf is every time withTimeout was asked for on the way to a call's
// context, outermost first, so a fault can tell which bounds its call is under.
func boundsOf(ctx context.Context) []time.Duration {
	bounds, _ := ctx.Value(boundsKey{}).([]time.Duration)
	return bounds
}

func withBound(ctx context.Context, d time.Duration) context.Context {
	return context.WithValue(ctx, boundsKey{}, append(slices.Clone(boundsOf(ctx)), d))
}

// callersKey marks a context a test passes in, so a fault can tell that a
// call is under it.
type callersKey struct{}

// farOff is added to every bound no test ends, which a passing test never reaches.
const farOff = time.Hour

// endKey is where a context from neverEnds keeps the time it ends.
type endKey struct{}

func neverEnds(ctx context.Context, d time.Duration) (context.Context, context.CancelFunc) {
	at := time.Now().Add(d + farOff)
	return context.WithDeadline(context.WithValue(withBound(ctx, d), endKey{}, at), at)
}

// underOnly is whether a call ends by one bound, of d, and no other. The
// call's own deadline must be that bound's: a context freed of its deadline
// keeps its values, and the client then gives the call a deadline of its own.
func underOnly(ctx context.Context, d time.Duration) bool {
	at, bounded := ctx.Deadline()
	end, _ := ctx.Value(endKey{}).(time.Time)
	return bounded && at.Equal(end) && slices.Equal(boundsOf(ctx), []time.Duration{d})
}

// underDefaultTxnTimeout is whether a call ends by DefaultTxnTimeout and no
// other bound, on the context its test passed in.
func underDefaultTxnTimeout(ctx context.Context) bool {
	return ctx.Value(callersKey{}) != nil && underOnly(ctx, DefaultTxnTimeout)
}

// manualDeadline is a time that comes when the test ends it.
type manualDeadline struct {
	t *testing.T
	// at is when a context under it says it ends.
	at   time.Time
	once sync.Once
	done chan struct{}
}

func newDeadline(t *testing.T) *manualDeadline {
	return &manualDeadline{t: t, at: time.Now().Add(farOff), done: make(chan struct{})}
}

func (d *manualDeadline) end() { d.once.Do(func() { close(d.done) }) }

// expire ends the deadline a call is under, and answers as the call does then.
// A call under another deadline, or none, fails the test.
func (d *manualDeadline) expire(ctx context.Context) error {
	if at, bounded := ctx.Deadline(); !bounded || !at.Equal(d.at) {
		d.t.Errorf("the call is not under the deadline the test ends")
		return status.Error(codes.FailedPrecondition, "under another deadline")
	}
	d.end()
	<-ctx.Done()
	return status.FromContextError(ctx.Err()).Err()
}

// expireInsert ends an insert's deadline at a call of its transaction, whose
// context is apart from the deadline's: the insert cancels it when the
// deadline ends. A minute is the limit for an insert that does not.
func (d *manualDeadline) expireInsert(ctx context.Context) error {
	d.end()
	select {
	case <-ctx.Done():
	case <-time.After(time.Minute):
		d.t.Error("the insert's deadline did not end its transaction")
	}
	return status.FromContextError(ctx.Err()).Err()
}

// manualContext is a withTimeout context whose time is a manualDeadline: it
// ends with that, with the context it is under, or when it is cancelled.
type manualContext struct {
	context.Context
	at   time.Time
	once sync.Once
	done chan struct{}
	err  error // Set before done is closed.
}

func (d *manualDeadline) under(ctx context.Context) (context.Context, context.CancelFunc) {
	c := &manualContext{Context: ctx, at: d.at, done: make(chan struct{})}
	if outer, bounded := ctx.Deadline(); bounded && outer.Before(c.at) {
		c.at = outer
	}
	go func() {
		select {
		case <-d.done:
			c.finish(context.DeadlineExceeded)
		case <-ctx.Done():
			c.finish(ctx.Err())
		case <-c.done:
		}
	}()
	return c, func() { c.finish(context.Canceled) }
}

func (c *manualContext) finish(err error) {
	c.once.Do(func() {
		c.err = err
		close(c.done)
	})
}

func (c *manualContext) Deadline() (time.Time, bool) { return c.at, true }
func (c *manualContext) Done() <-chan struct{}       { return c.done }

func (c *manualContext) Err() error {
	select {
	case <-c.done:
		return c.err
	default:
		return nil
	}
}

// deadlinesAre gives the test's withTimeout contexts their deadlines, by the
// time each asks for. One asked for that is not here never comes.
func deadlinesAre(t *testing.T, by map[time.Duration]*manualDeadline) {
	t.Helper()
	before := withTimeout
	t.Cleanup(func() { withTimeout = before })
	withTimeout = func(ctx context.Context, d time.Duration) (context.Context, context.CancelFunc) {
		if deadline := by[d]; deadline != nil {
			return deadline.under(withBound(ctx, d))
		}
		return neverEnds(ctx, d)
	}
}

// testConfig is a configuration every test can run with; a test changes
// what it is about.
func testConfig() Config {
	return Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second, PublishDeadline: 5 * time.Second,
		MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000, Floor: 0, RequiredTier: 3}
}

// spikeStore is a store of the shared database with testConfig as changes
// leave it, or skips the test without the emulator, saying why.
func spikeStore(t *testing.T, changes ...func(*Config)) *Store {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	cfg := testConfig()
	for _, change := range changes {
		change(&cfg)
	}
	s, err := New(shared, cfg)
	if err != nil {
		t.Fatal(err)
	}
	return s
}
