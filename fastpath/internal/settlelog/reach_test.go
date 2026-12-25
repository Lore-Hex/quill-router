package settlelog

import (
	"context"
	"errors"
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
}

func (l *lostTopic) publish(ctx context.Context, req *pubsubpb.PublishRequest) (*pubsubpb.PublishResponse, error) {
	err := l.err
	if l.call != nil {
		err = l.call(ctx)
	}
	if err != nil {
		return nil, err
	}
	return &pubsubpb.PublishResponse{MessageIds: make([]string, len(req.Messages))}, nil
}

// watched is a topic's own publisher, of either kind, watched: say has it
// publish a record for key and wait, turns counts the calls of changed.
type watched struct {
	name  string
	topic *lostTopic
	turns atomic.Int64
	say   func(key string)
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
	down, up := &lostTopic{}, &lostTopic{}
	log, err := openLog(down.publish, "settle-log", settings, time.Now)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(log.Stop)
	records, err := openRecords(up.publish, "records", settings, time.Now)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(records.Stop)
	both := []*watched{
		{name: "the settle log", topic: down, publisher: log, say: func(key string) {
			log.Resume(key)
			_ = wait(t, log.Publish(key, []byte("x"), nil))
		}},
		{name: "the record topic", topic: up, publisher: records, say: func(key string) {
			_ = wait(t, records.Publish(key, FullRecord, []byte("x")))
		}},
	}
	if watch {
		for _, w := range both {
			w.Watch(func() { w.turns.Add(1) })
		}
	}
	return both
}

// TestATopicIsLostOnceTwoKeysFail: with no call answered between them. One
// key's failures say nothing, nor does a record that is refused for itself,
// and any answer brings the topic back. Who watches hears of each turn.
func TestATopicIsLostOnceTwoKeysFail(t *testing.T) {
	down, refused := status.Error(codes.Unavailable, "no answer"), status.Error(codes.InvalidArgument, "too large")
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
		"a record refused for itself":   {{"a", refused, false}, {"b", refused, false}, {"c", down, false}, {"d", refused, false}},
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
// queued had no call.
func TestARecordNeverSentSaysNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		now := time.Now()
		log, err := openLog(nil, "settle-log", settings, func() time.Time {
			now = now.Add(settings.Deadline)
			return now
		})
		if err != nil {
			t.Fatal(err)
		}
		defer log.Stop()
		log.Watch(func() { t.Error("the log turned") })
		for _, key := range []string{"a", "b"} {
			if err := wait(t, log.Publish(key, []byte("x"), nil)); !errors.Is(err, ErrDeadline) || log.Lost() != nil {
				t.Errorf("%s: %v, lost %v; want its deadline passed, and the log not lost", key, err, log.Lost())
			}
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
