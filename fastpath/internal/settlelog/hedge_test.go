package settlelog

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

// calls is a fake Publish call: each call's answer is decided by answer,
// given the call's number from 0 and its context, and every call's messages
// and its start are kept in the order the calls began.
type calls struct {
	mu     sync.Mutex
	sent   [][]string
	began  []time.Time
	ended  []error
	answer func(n int, ctx context.Context) error
}

func (c *calls) publish(ctx context.Context, req *pubsubpb.PublishRequest) (*pubsubpb.PublishResponse, error) {
	c.mu.Lock()
	n := len(c.sent)
	var data []string
	for _, m := range req.Messages {
		data = append(data, string(m.Data))
	}
	c.sent = append(c.sent, data)
	c.began = append(c.began, time.Now())
	c.mu.Unlock()
	err := c.answer(n, ctx)
	c.mu.Lock()
	c.ended = append(c.ended, err)
	c.mu.Unlock()
	if err != nil {
		return nil, err
	}
	ids := make([]string, len(req.Messages))
	for i := range ids {
		ids[i] = fmt.Sprintf("id-%d-%d", n, i)
	}
	return &pubsubpb.PublishResponse{MessageIds: ids}, nil
}

func (c *calls) seen() [][]string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([][]string(nil), c.sent...)
}

// ends are the calls' errors so far, in the order the calls ended.
func (c *calls) ends() []error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]error(nil), c.ended...)
}

// held is a call the server holds until its context ends, as 2026-11-16's
// settle log calls were held until their 5 s deadline cancelled them.
func held(ctx context.Context) error {
	<-ctx.Done()
	return status.FromContextError(ctx.Err()).Err()
}

// until is a call the server holds until the test closes let, and then
// answers with err, unless its context ends first.
func until(ctx context.Context, let <-chan struct{}, err error) error {
	select {
	case <-let:
		return err
	case <-ctx.Done():
		return status.FromContextError(ctx.Err()).Err()
	}
}

// openFake opens a log on c's calls, in the test's synctest bubble. Time in a
// bubble stands still while any of its goroutines can run and then moves to
// the next timer, so a hedge, a deadline and the test's own sleeps come at
// exactly their times, however slow the runner. Every call c holds must end
// with its context: the batch's deadline then ends it, and l.Stop's wait, for
// a test that stops part way.
func openFake(t *testing.T, c *calls, s Settings) *Log {
	t.Helper()
	l, err := openLog(c.publish, "projects/spike/topics/settle-log", s, time.Now)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(l.Stop)
	return l
}

// hedging are the hedge tests' settings: hedges at 100, 300 and 700 ms, all
// inside the deadline.
var hedging = Settings{Deadline: 2 * time.Second, Hedge: 100 * time.Millisecond}

// TestAHeldCallIsHedged: a call the server holds is joined by another
// carrying the same batch, whose answer acknowledges the records long before
// the deadline, and the held call is then cancelled. Without a hedge, the
// same held call holds the key until the deadline fails it: the incident.
func TestAHeldCallIsHedged(t *testing.T) {
	t.Run("hedged", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			c := &calls{answer: func(n int, ctx context.Context) error {
				if n == 0 {
					return held(ctx)
				}
				return nil
			}}
			l := openFake(t, c, hedging)
			began := time.Now()
			p := l.Publish("la", []byte("la#1"), nil)
			id, err := p.Wait(context.Background())
			if took := time.Since(began); err != nil || took != hedging.Hedge {
				t.Fatalf("a held call's hedge: %q, %v after %v", id, err, took)
			}
			if id != "id-1-0" {
				t.Fatalf("the batch's answer is %q, not the hedge's", id)
			}
			if got := c.seen(); len(got) != 2 || !equal(got[0], []string{"la#1"}) || !equal(got[1], []string{"la#1"}) {
				t.Fatalf("the calls carried %v", got)
			}
			synctest.Wait()
			if got := c.ends(); len(got) != 2 || status.Code(got[1]) != codes.Canceled {
				t.Fatalf("the held call was not cancelled: the calls ended %v", got)
			}
			if c := l.TakeCalls(); c != (Calls{Batches: 1, Hedges: 1, Won: 1}) {
				t.Fatalf("the calls: %+v", c)
			}
			if c := l.TakeCalls(); c != (Calls{}) {
				t.Fatalf("the calls taken again: %+v", c)
			}
		})
	})
	t.Run("not hedged", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			c := &calls{answer: func(n int, ctx context.Context) error {
				if n == 0 {
					return held(ctx)
				}
				return nil
			}}
			l := openFake(t, c, Settings{Deadline: hedging.Deadline})
			began := time.Now()
			_, err := l.Publish("la", []byte("la#1"), nil).Wait(context.Background())
			if took := time.Since(began); err == nil || took != hedging.Deadline {
				t.Fatalf("a held call with no hedge: %v after %v", err, took)
			}
			if got := c.seen(); len(got) != 1 {
				t.Fatalf("the calls carried %v", got)
			}
			if err := wait(t, l.Publish("la", []byte("la#2"), nil)); !errors.Is(err, ErrPaused) {
				t.Fatalf("a record after the failed batch: %v", err)
			}
		})
	})
}

// TestNothingBehindABatchIsSentBeforeItIsAcknowledged: a record queued while
// a batch's call is held waits for the batch's acknowledgement, the hedge's;
// the hedge carries the batch alone.
func TestNothingBehindABatchIsSentBeforeItIsAcknowledged(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		release := make(chan struct{})
		c := &calls{answer: func(n int, ctx context.Context) error {
			switch n {
			case 0:
				return held(ctx)
			case 1:
				return until(ctx, release, nil)
			}
			return nil
		}}
		l := openFake(t, c, hedging)
		first := l.Publish("la", []byte("la#1"), nil)
		time.Sleep(hedging.Hedge)
		synctest.Wait()
		if got := c.seen(); len(got) != 2 {
			t.Fatalf("at Hedge, the calls carried %v", got)
		}
		second := l.Publish("la", []byte("la#2"), nil)
		// Past la#2's own Hedge, and short of three times la#1's, when its
		// batch is hedged again: a third call by now would carry la#2.
		time.Sleep(hedging.Hedge * 3 / 2)
		synctest.Wait()
		if got := c.seen(); len(got) != 2 {
			t.Fatalf("a record behind an unacknowledged batch was sent: %v", got)
		}
		close(release)
		for _, p := range []*Pending{first, second} {
			if err := wait(t, p); err != nil {
				t.Fatal(err)
			}
		}
		got := c.seen()
		if len(got) != 3 || !equal(got[0], []string{"la#1"}) || !equal(got[1], []string{"la#1"}) ||
			!equal(got[2], []string{"la#2"}) {
			t.Fatalf("the calls carried %v", got)
		}
	})
}

// TestHedgesEndAtTheirLimitAndTheDeadline: a batch every call of which is
// held is sent at most 1+maxHedges times, at Hedge, three and seven times
// Hedge, none at or past the deadline, and fails at the deadline, the key
// paused as before.
func TestHedgesEndAtTheirLimitAndTheDeadline(t *testing.T) {
	const ms = time.Millisecond
	for _, tc := range []struct {
		name     string
		settings Settings
		calls    []time.Duration // when each is sent
	}{
		{"the limit", hedging, []time.Duration{0, 100 * ms, 300 * ms, 700 * ms}},
		// The second hedge would come at 300 ms.
		{"the deadline", Settings{Deadline: 200 * ms, Hedge: 100 * ms}, []time.Duration{0, 100 * ms}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				c := &calls{answer: func(_ int, ctx context.Context) error { return held(ctx) }}
				l := openFake(t, c, tc.settings)
				began := time.Now()
				_, err := l.Publish("la", []byte("la#1"), nil).Wait(context.Background())
				if took := time.Since(began); err == nil || took != tc.settings.Deadline {
					t.Fatalf("a batch whose every call is held: %v after %v", err, took)
				}
				var sent []time.Duration
				c.mu.Lock()
				for _, at := range c.began {
					sent = append(sent, at.Sub(began))
				}
				c.mu.Unlock()
				if !slices.Equal(sent, tc.calls) {
					t.Fatalf("calls sent at %v, want %v", sent, tc.calls)
				}
				if c := l.TakeCalls(); c != (Calls{Batches: 1, Hedges: int64(len(tc.calls) - 1)}) {
					t.Fatalf("the calls: %+v", c)
				}
				if err := wait(t, l.Publish("la", []byte("la#2"), nil)); !errors.Is(err, ErrPaused) {
					t.Fatalf("a record after the failed batch: %v", err)
				}
			})
		})
	}
}

// TestAFailedCallEndsTheBatchOnlyWithNoneUnderWay: a call that fails while a
// hedge is under way leaves the batch to the hedge; a call that fails with
// none under way fails the batch at once, as with no hedge, since the client
// library has already retried what it could.
func TestAFailedCallEndsTheBatchOnlyWithNoneUnderWay(t *testing.T) {
	t.Run("a hedge under way", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			fail, answer := make(chan struct{}), make(chan struct{})
			c := &calls{answer: func(n int, ctx context.Context) error {
				if n == 0 {
					return until(ctx, fail, status.Error(codes.Internal, "refused after a wait"))
				}
				return until(ctx, answer, nil)
			}}
			l := openFake(t, c, hedging)
			p := l.Publish("la", []byte("la#1"), nil)
			time.Sleep(hedging.Hedge)
			synctest.Wait()
			if got := c.seen(); len(got) != 2 {
				t.Fatalf("at Hedge, the calls carried %v", got)
			}
			close(fail)
			synctest.Wait()
			if got := c.ends(); len(got) != 1 || status.Code(got[0]) != codes.Internal {
				t.Fatalf("the first call did not fail alone: the calls ended %v", got)
			}
			// The failure leaves the hedges' schedule as it was: the next is
			// due at three times Hedge. One the failure had timed afresh
			// would come at twice Hedge, before the answer.
			time.Sleep(hedging.Hedge * 3 / 2)
			synctest.Wait()
			select {
			case <-p.done:
				t.Fatalf("the batch ended with its hedge under way: %v", p.err)
			default:
			}
			close(answer)
			if err := wait(t, p); err != nil {
				t.Fatalf("the hedge's answer: %v", err)
			}
			if c := l.TakeCalls(); c != (Calls{Batches: 1, Hedges: 1, Won: 1}) {
				t.Fatalf("the calls: %+v", c)
			}
		})
	})
	t.Run("none under way", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			c := &calls{answer: func(int, context.Context) error { return status.Error(codes.InvalidArgument, "refused") }}
			l := openFake(t, c, hedging)
			began := time.Now()
			err := wait(t, l.Publish("la", []byte("la#1"), nil))
			if took := time.Since(began); status.Code(err) != codes.InvalidArgument || took != 0 {
				t.Fatalf("a refused call: %v after %v", err, took)
			}
			if got := c.seen(); len(got) != 1 {
				t.Fatalf("a refused call was hedged: %v", got)
			}
		})
	})
}

// lateFirstPublish holds the connection's first Publish call: its caller
// waits until its context ends, and the server is sent the call only once
// gate opens, though the caller has gone by then, as a held call the client
// cancelled can still be stored. sent closes once the server has answered it.
func lateFirstPublish(gate <-chan struct{}, sent chan<- error) grpc.DialOption {
	var once sync.Once
	return grpc.WithChainUnaryInterceptor(func(ctx context.Context, method string, req, reply any,
		cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
		r, ok := req.(*pubsubpb.PublishRequest)
		first := false
		if ok && strings.HasSuffix(method, "/Publish") {
			once.Do(func() { first = true })
		}
		if !first {
			return invoker(ctx, method, req, reply, cc, opts...)
		}
		late := proto.Clone(r)
		go func() {
			<-gate
			sent <- invoker(context.WithoutCancel(ctx), method, late, new(pubsubpb.PublishResponse), cc, opts...)
		}()
		<-ctx.Done()
		return status.FromContextError(ctx.Err()).Err()
	})
}

// TestALateCopyOfAHedgedBatchIsADuplicateBehindTheLog: on the fake server,
// a held call that the server stores after its hedge, and after the batch
// behind it, reaches the subscriber as a copy of a record already delivered,
// after the later one: what the auditor skips as an owner record at or
// below its progress. Nothing is delivered before a record ahead of it.
func TestALateCopyOfAHedgedBatchIsADuplicateBehindTheLog(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		gate, sent := make(chan struct{}), make(chan error, 1)
		openGate := sync.OnceFunc(func() { close(gate) })
		f := newFakeLog(t, true, lateFirstPublish(gate, sent))
		l, err := OpenLog(f.client, f.topic, Settings{Deadline: 30 * time.Second, Hedge: 50 * time.Millisecond})
		if err != nil {
			t.Fatal(err)
		}
		defer l.Stop()
		defer openGate()
		// The budget allows one hedge in all: la#1's call earns its last tenth,
		// and la#2's only a tenth of another.
		l.calls.mu.Lock()
		l.calls.tenths = hedgeShare - 1
		l.calls.mu.Unlock()
		if _, err := l.Publish("la", []byte("la#1"), nil).Wait(context.Background()); err != nil {
			t.Fatalf("the hedged batch: %v", err)
		}
		if _, err := l.Publish("la", []byte("la#2"), nil).Wait(context.Background()); err != nil {
			t.Fatal(err)
		}
		openGate()
		select {
		case err := <-sent:
			if err != nil {
				t.Fatalf("the late copy: %v", err)
			}
		case <-time.After(30 * time.Second):
			t.Fatal("the late copy was never answered")
		}
		got := f.receive(t, 3, 30*time.Second, nil)
		if !equal(got["la"], []string{"la#1", "la#2", "la#1"}) {
			t.Fatalf("the log holds %v", got)
		}
		f.reactor.mu.Lock()
		defer f.reactor.mu.Unlock()
		if !equal(f.reactor.sent, []string{"la#1", "la#2", "la#1"}) {
			t.Fatalf("the server was sent %v", f.reactor.sent)
		}
	})
}

// heldOnce answers calls as the server held 2026-11-16's: the first call
// carrying a batch whose first record's data begins "held" is held until its
// context ends; every other call is answered at once.
func heldOnce(c *calls) func(n int, ctx context.Context) error {
	var mu sync.Mutex
	seen := map[string]bool{}
	return func(n int, ctx context.Context) error {
		first := c.seen()[n][0]
		mu.Lock()
		again := seen[first]
		seen[first] = true
		mu.Unlock()
		if strings.HasPrefix(first, "held") && !again {
			return held(ctx)
		}
		return nil
	}
}

// TestALargeBatchIsNotHedged: a batch whose request passes maxHedgeBytes is
// sent once, however long its call is held, and the hedge withheld is
// counted; one at the bound is hedged.
func TestALargeBatchIsNotHedged(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		c := &calls{}
		c.answer = heldOnce(c)
		l := openFake(t, c, hedging)
		// A record whose request is exactly the bound, and one a byte past it.
		pad := func(n int) []byte {
			data := []byte("held-" + strings.Repeat("x", n))
			for requestSize(&pubsubpb.PubsubMessage{Data: data, OrderingKey: "la"}) > n {
				data = data[:len(data)-1]
			}
			return data
		}
		at, past := pad(maxHedgeBytes), pad(maxHedgeBytes)
		past = append(past, 'y')
		if got := requestSize(&pubsubpb.PubsubMessage{Data: at, OrderingKey: "la"}); got != maxHedgeBytes {
			t.Fatalf("the bound's record is %d bytes, want %d", got, maxHedgeBytes)
		}
		if err := wait(t, l.Publish("la", at, nil)); err != nil {
			t.Fatalf("a batch at the bound: %v", err)
		}
		if got := c.seen(); len(got) != 2 {
			t.Fatalf("a batch at the bound was sent %d times, want 2", len(got))
		}
		_, err := l.Publish("lb", past, nil).Wait(context.Background())
		if err == nil {
			t.Fatal("a held batch past the bound succeeded")
		}
		if got := c.seen(); len(got) != 3 {
			t.Fatalf("a batch past the bound was hedged: %d calls in all, want 3", len(got))
		}
		if got := l.TakeCalls(); got != (Calls{Batches: 2, Hedges: 1, Won: 1, Withheld: 1, WithheldSize: 1}) {
			t.Fatalf("the calls: %+v", got)
		}
	})
}

// TestHedgesAreBudgeted: with no hedge banked, a held batch is sent once and
// the hedge withheld is counted, not as one withheld for its size; every batch's first call earns a tenth of a
// hedge, and the tenth call since the budget ran dry earns the hedge the next
// held batch takes.
func TestHedgesAreBudgeted(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		c := &calls{}
		c.answer = heldOnce(c)
		l := openFake(t, c, hedging)
		l.calls.mu.Lock()
		l.calls.tenths = 0
		l.calls.mu.Unlock()
		// A dry budget: held-a earns a tenth and is not hedged.
		if _, err := l.Publish("la", []byte("held-a"), nil).Wait(context.Background()); err == nil {
			t.Fatal("a held batch with no hedge banked succeeded")
		}
		// Seven quick batches: eight tenths, and held-b's own call a ninth.
		for i := range 7 {
			if err := wait(t, l.Publish("lq", []byte(fmt.Sprintf("q#%d", i)), nil)); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := l.Publish("lb", []byte("held-b"), nil).Wait(context.Background()); err == nil {
			t.Fatal("a held batch with nine tenths of a hedge banked succeeded")
		}
		// held-c's own call is the tenth: it is hedged, and the hedge answers.
		if err := wait(t, l.Publish("lc", []byte("held-c"), nil)); err != nil {
			t.Fatalf("a held batch with a hedge banked: %v", err)
		}
		if got := len(c.seen()); got != 1+7+1+2 {
			t.Fatalf("%d calls, want 11", got)
		}
		if got := l.TakeCalls(); got != (Calls{Batches: 10, Hedges: 1, Won: 1, Withheld: 2}) {
			t.Fatalf("the calls: %+v", got)
		}
	})
}

// TestAHedgeWaitsForTheCallItJoins: this process stood still before a batch's
// first call, for longer than Hedge. The hedge comes Hedge after that call,
// from what the call itself has earned, and none after an answer.
func TestAHedgeWaitsForTheCallItJoins(t *testing.T) {
	for _, tc := range []struct {
		name         string
		credit, left int64 // tenths of a hedge
		held         bool
		counts       Calls
	}{
		{"answered at once", 10, 11, false, Calls{Batches: 1}},
		{"earns the last tenth", 9, 0, true, Calls{Batches: 1, Hedges: 1, Won: 1}},
		{"a tenth short", 8, 9, true, Calls{Batches: 1, Withheld: 1}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				const pause = 5 * 100 * time.Millisecond
				began := time.Now()
				c := &calls{answer: func(n int, ctx context.Context) error {
					if n == 0 && tc.held {
						return held(ctx)
					}
					return nil
				}}
				var looks atomic.Int64
				l, err := openLog(c.publish, "projects/spike/topics/settle-log", hedging, func() time.Time {
					if looks.Add(1) == 2 { // as the record is handed over, and before its call
						time.Sleep(pause)
					}
					return time.Now()
				})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(l.Stop)
				l.calls.tenths = tc.credit
				if err := wait(t, l.Publish("la", []byte("la#1"), nil)); (err != nil) != (tc.counts.Withheld > 0) {
					t.Fatal(err)
				}
				synctest.Wait()
				if got := l.TakeCalls(); got != tc.counts || l.calls.tenths != tc.left {
					t.Errorf("counted %+v, %d tenths left; want %+v, %d", got, l.calls.tenths, tc.counts, tc.left)
				}
				want := []time.Duration{pause, pause + hedging.Hedge}[:1+tc.counts.Hedges]
				for i, at := range c.began {
					if len(c.began) != len(want) || at.Sub(began) != want[i] {
						t.Errorf("call %d of %d began after %v, want %v", i, len(c.began), at.Sub(began), want)
					}
				}
			})
		})
	}
}

// TestNoHedgeIsWithheldWithNoTimeLeft: a hedge that comes due at the deadline,
// after this process stood still, was not withheld by the budget or its size.
func TestNoHedgeIsWithheldWithNoTimeLeft(t *testing.T) {
	for _, size := range []int{1, maxHedgeBytes + 1} {
		bubble.Test(t, func(t *testing.T) {
			c := &calls{answer: func(_ int, ctx context.Context) error { return held(ctx) }}
			var looks atomic.Int64
			l, err := openLog(c.publish, "projects/spike/topics/settle-log", hedging, func() time.Time {
				if looks.Add(1) > 2 { // the hedge's
					return time.Now().Add(hedging.Deadline)
				}
				return time.Now()
			})
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(l.Stop)
			l.calls.tenths = 0
			if err := wait(t, l.Publish("la", make([]byte, size), nil)); err == nil {
				t.Fatal("a held call succeeded")
			}
			if got := l.TakeCalls(); got != (Calls{Batches: 1}) || looks.Load() < 3 {
				t.Errorf("%d bytes: counted %+v after %d looks at the clock, want one batch", size, got, looks.Load())
			}
		})
	}
}

// TestTheBudgetBanksAtMostTheBurst: however many calls earn it, at most
// hedgeBurst hedges are banked, and a log starts with them.
func TestTheBudgetBanksAtMostTheBurst(t *testing.T) {
	for _, earned := range []int{0, 1000} {
		b := newHedgeBudget()
		for range earned {
			b.sent()
		}
		for i := range hedgeBurst {
			if !b.take() {
				t.Fatalf("after %d calls, hedge %d of the burst was withheld", earned, i+1)
			}
		}
		if b.take() {
			t.Fatalf("after %d calls, a hedge past the burst was taken", earned)
		}
		for range hedgeShare - 1 {
			b.sent()
		}
		if b.take() {
			t.Fatal("a hedge was taken with nine tenths banked")
		}
		b.sent()
		if !b.take() {
			t.Fatal("a hedge was withheld with ten tenths banked")
		}
	}
}

// TestAStallAcrossKeysIsHedged: a node's calls held together, one batch on
// each of a hundred lease keys at once, are each hedged from a fresh log's
// bank, and every hedge answers. With a bank of ten, the batches past the
// tenth would be sent once and held to the deadline. (2026-12-11: one owner
// node's records waited seconds to be acknowledged while the other node's
// did not; the minute totals fit such a stall, not proving it.)
func TestAStallAcrossKeysIsHedged(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		c := &calls{}
		c.answer = heldOnce(c)
		l := openFake(t, c, hedging)
		const keys = 100
		pending := make([]*Pending, keys)
		for i := range keys {
			pending[i] = l.Publish(fmt.Sprintf("l%d", i), []byte(fmt.Sprintf("held-%d", i)), nil)
		}
		for i, p := range pending {
			if err := wait(t, p); err != nil {
				t.Fatalf("the batch on key %d: %v", i, err)
			}
		}
		if got := len(c.seen()); got != 2*keys {
			t.Fatalf("%d calls, want %d: each batch's held call and its hedge", got, 2*keys)
		}
		if got := l.TakeCalls(); got != (Calls{Batches: keys, Hedges: keys, Won: keys}) {
			t.Fatalf("the calls: %+v", got)
		}
	})
}

func TestANegativeHedgeIsRefused(t *testing.T) {
	c := &calls{answer: func(int, context.Context) error { return nil }}
	if _, err := openLog(c.publish, "t", Settings{Deadline: time.Second, Hedge: -time.Millisecond}, time.Now); err == nil {
		t.Fatal("a log opens with a negative hedge")
	}
}
