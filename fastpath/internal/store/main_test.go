package store

import (
	"context"
	"fmt"
	"os"
	"sync"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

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

// timeoutKey is where a context from withTimeout keeps the time it was asked
// for, so a fault can tell which bound the call it sees is under.
type timeoutKey struct{}

// callersKey marks a context a test passes in, so a fault can tell that a
// call is under it.
type callersKey struct{}

func neverEnds(ctx context.Context, d time.Duration) (context.Context, context.CancelFunc) {
	return context.WithCancel(context.WithValue(ctx, timeoutKey{}, d))
}

// manualDeadline is a withTimeout context the test ends itself.
type manualDeadline struct {
	context.Context
	once sync.Once
	done chan struct{}
}

func newDeadline() *manualDeadline {
	return &manualDeadline{Context: context.Background(), done: make(chan struct{})}
}

func (d *manualDeadline) end()                  { d.once.Do(func() { close(d.done) }) }
func (d *manualDeadline) Done() <-chan struct{} { return d.done }

func (d *manualDeadline) Err() error {
	select {
	case <-d.done:
		return context.DeadlineExceeded
	default:
		return nil
	}
}

// expire ends the deadline a call is under, and answers as the call does then.
func (d *manualDeadline) expire(ctx context.Context) error {
	d.end()
	<-ctx.Done()
	return status.FromContextError(ctx.Err()).Err()
}

// deadlinesAre gives the test's withTimeout contexts their deadlines, by the
// time each asks for. One asked for that is not here never comes.
func deadlinesAre(t *testing.T, by map[time.Duration]*manualDeadline) {
	t.Helper()
	before := withTimeout
	t.Cleanup(func() { withTimeout = before })
	withTimeout = func(ctx context.Context, d time.Duration) (context.Context, context.CancelFunc) {
		if deadline := by[d]; deadline != nil {
			return context.WithValue(deadline, timeoutKey{}, d), func() {}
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
