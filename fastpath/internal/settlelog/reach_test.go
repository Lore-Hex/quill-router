package settlelog

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"cloud.google.com/go/pubsub/v2/pstest"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

// lostTopic is a topic whose calls end as the test says.
type lostTopic struct {
	err  error
	call func(ctx context.Context) error // if set, a call's error
	more int                             // how many message IDs too many it answers with
}

func (l *lostTopic) publish(ctx context.Context, req *pubsubpb.PublishRequest) (*pubsubpb.PublishResponse, error) {
	err := l.err
	if l.call != nil {
		err = l.call(ctx)
	}
	if err != nil {
		return nil, err
	}
	ids := make([]string, len(req.Messages)+l.more)
	for i := range ids {
		ids[i] = fmt.Sprintf("m%d", i+1)
	}
	return &pubsubpb.PublishResponse{MessageIds: ids}, nil
}

// watched is a topic's own publisher, of either kind, watched: say has it
// publish a record for key and wait, turns counts the calls of changed.
type watched struct {
	name  string
	topic *lostTopic
	turns atomic.Int64
	say   func(key string)
	send  func(key string, data []byte) error
	publisher
}

type publisher interface {
	Watch(changed func())
	Lost() error
	Probe(ctx context.Context) error
	Stop()
}

// bothTopics are a settle log and a record topic, watched unless the test
// watches them itself.
func bothTopics(t *testing.T, watch bool) []*watched {
	t.Helper()
	return bothTopicsBy(t, watch, time.Now)
}

func bothTopicsBy(t *testing.T, watch bool, clock func() time.Time) []*watched {
	t.Helper()
	down, up := &lostTopic{}, &lostTopic{}
	log, err := openLog(down.publish, "settle-log", settings, clock)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(log.Stop)
	records, err := openRecords(up.publish, "records", settings, clock)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(records.Stop)
	both := []*watched{
		{name: "the settle log", topic: down, publisher: log, send: func(key string, data []byte) error {
			log.Resume(key)
			return wait(t, log.Publish(key, data, nil))
		}},
		{name: "the record topic", topic: up, publisher: records, send: func(key string, data []byte) error {
			return wait(t, records.Publish(key, FullRecord, data))
		}},
	}
	for _, w := range both {
		w.say = func(key string) { _ = w.send(key, []byte("x")) }
		if watch {
			w.Watch(func() { w.turns.Add(1) })
		}
	}
	return both
}

// TestATopicIsLostOnceTwoKeysFail: with no call answered between them. One
// key's failures say nothing, and any answer brings the topic back. Who watches
// hears of each turn.
func TestATopicIsLostOnceTwoKeysFail(t *testing.T) {
	down, refused := status.Error(codes.Unavailable, "no answer"), status.Error(codes.InvalidArgument, "no such topic's name")
	type call struct {
		key  string
		err  error
		lost bool
	}
	for name, calls := range map[string][]call{
		"one key fails again and again": {{"a", down, false}, {"a", down, false}, {"a", down, false}},
		"two keys fail":                 {{"a", down, false}, {"b", down, true}, {"a", down, true}, {"b", nil, false}},
		"an answer between":             {{"a", down, false}, {"c", nil, false}, {"b", down, false}, {"c", down, true}},
		"an answer, and one more fails": {{"a", down, false}, {"b", down, true}, {"c", nil, false}, {"b", down, false}},
		"a topic that refuses all":      {{"a", refused, false}, {"b", refused, true}},
		"a refusal is no answer":        {{"a", down, false}, {"b", down, true}, {"c", refused, true}},
		"an access that was taken away": {{"a", status.Error(codes.PermissionDenied, "no"), false}, {"b", context.DeadlineExceeded, true}},
	} {
		bubble.Test(t, func(t *testing.T) {
			for _, w := range bothTopics(t, true) {
				turns, was := int64(0), false
				for i, c := range calls {
					w.topic.err = c.err
					w.say(c.key)
					if c.lost != was {
						was = c.lost
						turns++
					}
					if err := w.Lost(); (err != nil) != c.lost {
						t.Errorf("%s: %s after call %d, for %s: lost %v, want %v", name, w.name, i, c.key, err, c.lost)
					}
					if got := w.turns.Load(); got != turns {
						t.Errorf("%s: %s after call %d: it said %d times that it turned, want %d", name, w.name, i, got, turns)
					}
				}
			}
		})
	}
}

// TestACallThatAnAnswerOvertookSaysNothing: a record's, or a probe's. The calls
// were out when it came, and fail after it: the topic stays, or is back.
func TestACallThatAnAnswerOvertookSaysNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		down := errors.New("no answer")
		for _, w := range bothTopics(t, true) {
			// out has a call each for two keys out, until the test fails them.
			out := func(keys ...string) (fail func()) {
				let := make(chan struct{})
				w.topic.call = func(context.Context) error {
					<-let
					return down
				}
				var said sync.WaitGroup
				for _, key := range keys {
					said.Go(func() { w.say(key) })
				}
				synctest.Wait()
				w.topic.call = nil
				return func() {
					close(let)
					said.Wait()
				}
			}
			now := func(when string, lost bool, turns int64) {
				t.Helper()
				if (w.Lost() != nil) != lost || w.turns.Load() != turns {
					t.Errorf("%s: %s: lost %v, turned %d times; want %v, %d", w.name, when, w.Lost(), w.turns.Load(), lost, turns)
				}
			}
			fail := out("a", "b")
			w.say("c")
			fail()
			now("two fail that a record's answer overtook", false, 0)
			w.topic.err = down
			w.say("a")
			now("one fails that began after it", false, 0)
			w.say("b")
			now("a second one", true, 1)
			fail = out("c", "d")
			w.topic.err = nil
			if err := w.Probe(context.Background()); err != nil {
				t.Errorf("%s: the probe: %v", w.name, err)
			}
			now("a probe answered", false, 2)
			fail()
			now("two fail that the probe's answer overtook", false, 2)
		}
	})
}

// TestStopWaitsForAProbeAndTakesNoMore: as with a record, so that nothing is
// sent on a client that is closed once its publishers are stopped.
func TestStopWaitsForAProbeAndTakesNoMore(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		for _, w := range bothTopics(t, true) {
			let, calls := make(chan struct{}), 0
			w.topic.call = func(context.Context) error {
				calls++
				<-let
				return nil
			}
			probed, stopped := make(chan error, 1), make(chan struct{})
			go func() { probed <- w.Probe(context.Background()) }()
			synctest.Wait()
			go func() {
				defer close(stopped)
				w.Stop()
			}()
			synctest.Wait()
			select {
			case <-stopped:
				t.Errorf("%s: stopped with a probe out", w.name)
			default:
			}
			close(let)
			<-stopped
			if err := <-probed; err != nil {
				t.Errorf("%s: the probe that was out: %v", w.name, err)
			}
			if err := w.Probe(context.Background()); !errors.Is(err, ErrStopped) || calls != 1 {
				t.Errorf("%s: a probe once stopped: %v, %d calls; want none", w.name, err, calls-1)
			}
		}
	})
}

// TestATopicThatNoOneWatchesKeepsNothing: a node with no range publishes as it
// did, however its calls end.
func TestATopicThatNoOneWatchesKeepsNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		for _, w := range bothTopics(t, false) {
			w.topic.err = errors.New("no answer")
			w.say("a")
			w.say("b")
			if w.Lost() != nil {
				t.Errorf("%s: lost %v with no one watching", w.name, w.Lost())
			}
			w.Watch(func() { w.turns.Add(1) })
			w.say("b")
			if w.Lost() != nil || w.turns.Load() != 0 {
				t.Errorf("%s: lost %v for a call from before it was watched", w.name, w.Lost())
			}
			w.say("a")
			if w.Lost() == nil || w.turns.Load() != 1 {
				t.Errorf("%s: not lost once two failed, watched", w.name)
			}
		}
	})
}

// TestARecordNeverSentSaysNothing: one whose deadline passed while it was
// queued, or that is too large for a request by itself, had no call.
func TestARecordNeverSentSaysNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		now := time.Now()
		late := func() time.Time {
			now = now.Add(settings.Deadline)
			return now
		}
		log, err := openLog(nil, "settle-log", settings, late)
		if err != nil {
			t.Fatal(err)
		}
		defer log.Stop()
		records, err := openRecords(nil, "records", settings, late)
		if err != nil {
			t.Fatal(err)
		}
		defer records.Stop()
		log.Watch(func() { t.Error("the log turned") })
		records.Watch(func() { t.Error("the record topic turned") })
		for _, key := range []string{"a", "b"} {
			if err := wait(t, log.Publish(key, []byte("x"), nil)); !errors.Is(err, ErrDeadline) || log.Lost() != nil {
				t.Errorf("%s: %v, lost %v; want its deadline passed, and the log not lost", key, err, log.Lost())
			}
			if err := wait(t, records.Publish(key, FullRecord, []byte("x"))); !errors.Is(err, ErrDeadline) || records.Lost() != nil {
				t.Errorf("%s: %v, lost %v; want its deadline passed, and the record topic not lost", key, err, records.Lost())
			}
		}
	})
	bubble.Test(t, func(t *testing.T) {
		for _, w := range bothTopics(t, true) {
			w.topic.call = func(context.Context) error {
				t.Errorf("%s: a record too large for a request was sent", w.name)
				return nil
			}
			for _, key := range []string{"a", "b"} {
				if err := w.send(key, make([]byte, maxBatchBytes)); !errors.Is(err, ErrTooLarge) || w.Lost() != nil {
					t.Errorf("%s: %s: %v, lost %v; want it too large, and the topic not lost", w.name, key, err, w.Lost())
				}
			}
		}
	})
}

// TestARecordNeverSentIsNoAnswer: it hides no failure from before it, and does
// not bring a lost topic back, for Pub/Sub answered nothing.
func TestARecordNeverSentIsNoAnswer(t *testing.T) {
	down := errors.New("no answer")
	for _, unsent := range []struct {
		name string
		late bool // each look at the clock is a deadline after the one before
		data []byte
		want error
	}{
		{"its deadline passed", true, []byte("x"), ErrDeadline},
		{"too large for a request", false, make([]byte, maxBatchBytes), ErrTooLarge},
	} {
		bubble.Test(t, func(t *testing.T) {
			var late atomic.Bool
			var looks atomic.Int64
			clock := func() time.Time {
				if !late.Load() {
					return time.Now()
				}
				return time.Now().Add(time.Duration(looks.Add(1)) * settings.Deadline)
			}
			for _, w := range bothTopicsBy(t, true, clock) {
				var calls atomic.Int64
				answer := down
				w.topic.call = func(context.Context) error {
					calls.Add(1)
					return answer
				}
				for i, step := range []struct {
					key   string // of the record sent, or of the one that is not
					sent  bool
					err   error
					lost  bool
					turns int64
				}{
					{"a", true, down, false, 0},
					{"c", false, nil, false, 0},
					{"b", true, down, true, 1},
					{"c", false, nil, true, 1},
					{"a", false, nil, true, 1},
					{"c", true, nil, false, 2},
				} {
					before, data, want := calls.Load(), []byte("x"), step.err
					if answer = step.err; !step.sent {
						data, want = unsent.data, unsent.want
						late.Store(unsent.late)
					}
					err := w.send(step.key, data)
					late.Store(false)
					if !errors.Is(err, want) || (calls.Load() != before) != step.sent {
						t.Fatalf("%s: %s, step %d: %v after %d calls; want %v, and a call: %v",
							unsent.name, w.name, i, err, calls.Load()-before, want, step.sent)
					}
					if lost := w.Lost(); (lost != nil) != step.lost || w.turns.Load() != step.turns {
						t.Errorf("%s: %s, step %d: lost %v after %d turns; want lost %v after %d",
							unsent.name, w.name, i, lost, w.turns.Load(), step.lost, step.turns)
					}
				}
			}
		})
	}
}

// TestAPauseBeforeACallSaysNothing: this process stood still as it looked for a
// record's time, and no call was made if none was left. Nor is one counted.
func TestAPauseBeforeACallSaysNothing(t *testing.T) {
	const credit = 3 // tenths of a hedge
	for _, tc := range []struct {
		before bool // whether it stood still before it read the clock, or after
		pause  time.Duration
		want   error
		counts Calls
	}{
		{true, settings.Deadline - 1, nil, Calls{Batches: 2}}, {true, settings.Deadline + 1, ErrDeadline, Calls{}},
		{false, settings.Deadline - 1, nil, Calls{Batches: 2}}, {false, settings.Deadline + 1, ErrDeadline, Calls{}},
	} {
		bubble.Test(t, func(t *testing.T) {
			var asked, calls atomic.Int64
			// The time is asked for as a record is handed over, and once more
			// right before its call.
			pausing := func() time.Time {
				now := time.Now()
				if asked.Add(1) == 2 {
					time.Sleep(tc.pause)
					if tc.before {
						now = time.Now()
					}
				}
				return now
			}
			topic := &lostTopic{call: func(ctx context.Context) error {
				calls.Add(1)
				return ctx.Err()
			}}
			log, err := openLog(topic.publish, "settle-log", settings, pausing)
			if err != nil {
				t.Fatal(err)
			}
			defer log.Stop()
			records, err := openRecords(topic.publish, "records", settings, pausing)
			if err != nil {
				t.Fatal(err)
			}
			defer records.Stop()
			log.Watch(func() { t.Error("the log turned") })
			records.Watch(func() { t.Error("the record topic turned") })
			log.calls.tenths = credit
			for _, key := range []string{"a", "b"} {
				asked.Store(0)
				if err := wait(t, log.Publish(key, []byte("x"), nil)); !errors.Is(err, tc.want) || log.Lost() != nil {
					t.Errorf("%s, %+v: %v, lost %v; want the log not lost", key, tc, err, log.Lost())
				}
				asked.Store(0)
				if err := wait(t, records.Publish(key, FullRecord, []byte("x"))); !errors.Is(err, tc.want) || records.Lost() != nil {
					t.Errorf("%s, %+v: %v, lost %v; want the record topic not lost", key, tc, err, records.Lost())
				}
			}
			if got := log.TakeCalls(); got != tc.counts || calls.Load() != 2*got.Batches || log.calls.tenths != credit+got.Batches {
				t.Errorf("%+v: %d calls, counted %+v, credit %d", tc, calls.Load(), got, log.calls.tenths)
			}
		})
	}
}

// TestACallMadeAfterAnAnswerIsNotOvertakenByIt: one lease's process stood still
// right before its call while another's was answered. What its own call then
// meets is of after that answer, so the topic is lost once a second fails.
func TestACallMadeAfterAnAnswerIsNotOvertakenByIt(t *testing.T) {
	refused := status.Error(codes.InvalidArgument, "no such topic's name")
	for _, name := range []string{"the settle log", "the record topic"} {
		bubble.Test(t, func(t *testing.T) {
			answered, resumed := make(chan struct{}), make(chan struct{})
			publish := func(ctx context.Context, req *pubsubpb.PublishRequest) (*pubsubpb.PublishResponse, error) {
				if string(req.Messages[0].Data) != "c" {
					return nil, refused
				}
				return &pubsubpb.PublishResponse{MessageIds: []string{"m1"}}, until(ctx, answered, nil)
			}
			// While it is armed, the second look at the clock waits.
			var armed atomic.Bool
			var asked atomic.Int64
			clock := func() time.Time {
				now := time.Now()
				if armed.Load() && asked.Add(1) == 2 {
					<-resumed
				}
				return now
			}
			var w publisher
			var send func(key string) *Pending
			if name == "the settle log" {
				log, err := openLog(publish, "settle-log", settings, clock)
				if err != nil {
					t.Fatal(err)
				}
				w, send = log, func(key string) *Pending { return log.Publish(key, []byte(key), nil) }
			} else {
				records, err := openRecords(publish, "records", settings, clock)
				if err != nil {
					t.Fatal(err)
				}
				w, send = records, func(key string) *Pending { return records.Publish(key, FullRecord, []byte(key)) }
			}
			defer w.Stop()
			w.Watch(func() {})
			c := send("c")
			synctest.Wait() // c is in its call
			armed.Store(true)
			a := send("a")
			synctest.Wait() // a is about to make its own
			armed.Store(false)
			close(answered)
			if err := wait(t, c); err != nil {
				t.Fatalf("%s: %v", name, err)
			}
			close(resumed)
			if err := wait(t, a); !errors.Is(err, refused) || w.Lost() != nil {
				t.Errorf("%s: %v, lost %v; want one refusal, and the topic not lost", name, err, w.Lost())
			}
			if err := wait(t, send("b")); !errors.Is(err, refused) || w.Lost() == nil {
				t.Errorf("%s: %v, not lost; want it lost at the second refusal", name, err)
			}
		})
	}
}

// TestAHedgeThatIsNotMadeHidesNoFailure: a batch's first call fails, and the
// one beside it found no time left, so it is neither made nor counted. The
// topic failed the first, whichever of the two the batch hears of last.
func TestAHedgeThatIsNotMadeHidesNoFailure(t *testing.T) {
	for _, order := range []struct {
		name  string
		after time.Duration // the end of the first call, after its deadline
	}{{"the call fails last", 2 * hedging.Hedge}, {"the call fails first", 0}} {
		t.Run(order.name, func(t *testing.T) { hedgeNotMade(t, order.after) })
	}
}

func hedgeNotMade(t *testing.T, after time.Duration) {
	const credit = 2 * hedgeShare
	bubble.Test(t, func(t *testing.T) {
		once := Settings{Deadline: 2 * hedging.Hedge, Hedge: hedging.Hedge} // time for one hedge
		down := errors.New("no answer")
		var calls atomic.Int64
		topic := &lostTopic{call: func(ctx context.Context) error {
			calls.Add(1)
			if ctx.Err() != nil {
				t.Error("a call was made with no time left")
			}
			<-ctx.Done()
			time.Sleep(after) // the hedge's look at the clock ends half of the deadline after it
			return down
		}}
		// At the hedge's own time the clock is looked at twice: as the wait
		// for it ends, and right before its call. This process stands still
		// at the second.
		var began time.Time
		var looks, late atomic.Int64
		clock := func() time.Time {
			now := time.Now()
			if now.Equal(began.Add(once.Hedge)) && looks.Add(1) == 2 {
				late.Add(1)
				time.Sleep(once.Deadline)
			}
			return now
		}
		log, err := openLog(topic.publish, "settle-log", once, clock)
		if err != nil {
			t.Fatal(err)
		}
		defer log.Stop()
		log.Watch(func() {})
		log.calls.tenths = credit
		for n, key := range []string{"a", "b"} {
			began = time.Now()
			looks.Store(0)
			if err := wait(t, log.Publish(key, []byte("x"), nil)); !errors.Is(err, down) || looks.Load() != 2 {
				t.Errorf("%s: %v after %d looks at the clock at the hedge's time; want its call's own failure after 2", key, err, looks.Load())
			}
			if tries := int64(n + 1); calls.Load() != tries || late.Load() != tries {
				t.Errorf("%s: %d calls, %d hedges with no time left; want %d of each", key, calls.Load(), late.Load(), tries)
			}
		}
		if got := log.TakeCalls(); got != (Calls{Batches: 2}) || log.calls.tenths != credit+2 {
			t.Errorf("counted %+v, credit %d; want two batches, and no hedge spent", got, log.calls.tenths)
		}
		if log.Lost() == nil {
			t.Error("not lost once two leases' calls failed")
		}
	})
}

// TestABatchThatAHedgeSavesIsNoFailure: the first calls of two leases fail, and
// the calls beside them are answered. A batch is one call of its lease's here.
func TestABatchThatAHedgeSavesIsNoFailure(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		down, let := errors.New("no answer"), make(chan struct{})
		c := &calls{answer: func(n int, ctx context.Context) error {
			if n < 2 {
				time.Sleep(hedging.Hedge * 2) // past the hedge
				return down
			}
			return until(ctx, let, nil)
		}}
		l := openFake(t, c, hedging)
		l.Watch(func() { t.Error("the log turned") })
		first, second := l.Publish("la", []byte("la#1"), nil), l.Publish("lb", []byte("lb#1"), nil)
		time.Sleep(hedging.Hedge * 5 / 2)
		synctest.Wait()
		if got := c.ends(); len(got) != 2 || !errors.Is(got[0], down) || !errors.Is(got[1], down) || l.Lost() != nil {
			t.Fatalf("the calls that ended: %v, lost %v; want the two first ones failed, and the log not lost", got, l.Lost())
		}
		close(let)
		if err := errors.Join(wait(t, first), wait(t, second)); err != nil || l.Lost() != nil {
			t.Errorf("the hedges' answers: %v, lost %v", err, l.Lost())
		}
	})
}

// TestAProbeBringsATopicBack: once it is answered, for which it has as long as
// a record has. One that is not answered says nothing.
func TestAProbeBringsATopicBack(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		down := errors.New("no answer")
		for _, w := range bothTopics(t, true) {
			w.topic.err = down
			w.say("a")
			w.say("b")
			if err := w.Probe(context.Background()); !errors.Is(err, down) || w.Lost() == nil {
				t.Errorf("%s: a lost topic's probe: %v, lost %v; want it lost still", w.name, err, w.Lost())
			}
			// An answer that does not name one message is none, as a record's.
			w.topic.err = nil
			for _, more := range []int{-1, 1} {
				w.topic.more = more
				if err := w.Probe(context.Background()); err == nil || w.Lost() == nil {
					t.Errorf("%s: a probe with %d message IDs: %v, lost %v; want it lost still", w.name, 1+more, err, w.Lost())
				}
				if err := w.send("c", []byte("x")); err == nil || w.Lost() == nil {
					t.Errorf("%s: a record with %d message IDs: %v, lost %v; want it lost still", w.name, 1+more, err, w.Lost())
				}
			}
			w.topic.more = 0
			// Answered just before a record's deadline.
			w.topic.call = func(ctx context.Context) error {
				select {
				case <-time.After(settings.Deadline - 1):
					return nil
				case <-ctx.Done():
					return ctx.Err()
				}
			}
			if err := w.Probe(context.Background()); err != nil || w.Lost() != nil || w.turns.Load() != 2 {
				t.Errorf("%s: a probe that is answered: %v, lost %v, turned %d times", w.name, err, w.Lost(), w.turns.Load())
			}
			// Never answered.
			w.topic.call = func(ctx context.Context) error {
				<-ctx.Done()
				return ctx.Err()
			}
			began := time.Now()
			if err := w.Probe(context.Background()); !errors.Is(err, context.DeadlineExceeded) || time.Since(began) != settings.Deadline {
				t.Errorf("%s: a probe with no answer ended after %v: %v", w.name, time.Since(began), err)
			}
		}
	})
}

// TestAProbeThatFailsIsNoFailureOfALease: a record is answered while the probe
// is out, which then is not. The next lease's failure is the first, after
// another probe that fails too.
func TestAProbeThatFailsIsNoFailureOfALease(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		down := errors.New("no answer")
		for _, w := range bothTopics(t, true) {
			w.topic.err = down
			w.say("a")
			w.say("b")
			w.topic.call = func(context.Context) error { // the probe's
				w.topic.call, w.topic.err = nil, nil
				w.say("c")
				w.topic.err = down
				return down
			}
			if err := w.Probe(context.Background()); !errors.Is(err, down) || w.Lost() != nil {
				t.Errorf("%s: the probe: %v, lost %v; want it not answered, and the topic back", w.name, err, w.Lost())
			}
			if err := w.Probe(context.Background()); !errors.Is(err, down) { // and one that nothing overtook
				t.Errorf("%s: a second probe: %v", w.name, err)
			}
			w.say("a")
			if w.Lost() != nil {
				t.Errorf("%s: lost %v after one lease's failure", w.name, w.Lost())
			}
			w.say("b")
			if w.Lost() == nil {
				t.Errorf("%s: not lost after two", w.name)
			}
		}
	})
}

// TestAProbeIsHandedToNoOne: each subscription acknowledges it as it comes,
// and goes on with the record behind it. It has an ordering key on the settle
// log, without which the archive's reader takes a file for damaged.
func TestAProbeIsHandedToNoOne(t *testing.T) {
	for _, ordered := range []bool{true, false} {
		bubble.Test(t, func(t *testing.T) {
			f := newFakeLog(t, ordered)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			var to publisher
			var publish func() *Pending
			var receive func(handed func(data []byte)) error
			if ordered {
				l := f.log(t)
				to, publish = l, func() *Pending { return l.Publish("la", []byte("record"), nil) }
				receive = func(handed func([]byte)) error {
					return Subscribe(f.client, f.sub, 1).Receive(ctx, func(_ context.Context, d *Delivery) {
						handed(d.Data)
						d.Ack()
					})
				}
			} else {
				r, err := OpenRecords(f.client, f.topic, settings)
				if err != nil {
					t.Fatal(err)
				}
				defer r.Stop()
				to, publish = r, func() *Pending { return r.Publish("gwa-1", FullRecord, []byte("record")) }
				receive = func(handed func([]byte)) error {
					return SubscribeRecords(f.client, f.sub, 1).Receive(ctx, func(_ context.Context, d *RecordDelivery) {
						handed(d.Data)
						d.Ack()
					})
				}
			}
			if err := to.Probe(ctx); err != nil {
				t.Fatal(err)
			}
			if err := wait(t, publish()); err != nil {
				t.Fatal(err)
			}
			var got []string
			received := make(chan error, 1)
			go func() { received <- receive(func(data []byte) { got = append(got, string(data)) }) }()
			f.waitMessages(t, "the probe or the record was not acknowledged", func(ms []*pstest.Message) bool {
				return len(ms) == 2 && ms[0].Acks == 1 && ms[1].Acks == 1
			})
			cancel()
			if err := <-received; err != nil || !slices.Equal(got, []string{"record"}) {
				t.Errorf("Receive: %v; handed %q, want the record alone", err, got)
			}
			for _, m := range f.srv.Messages() {
				if (m.OrderingKey != "") != ordered {
					t.Errorf("ordered %v: %q with %v has the key %q", ordered, m.Data, m.Attributes, m.OrderingKey)
				}
			}
		})
	}
}
