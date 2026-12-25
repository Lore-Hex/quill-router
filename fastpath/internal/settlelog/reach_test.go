package settlelog

import (
	"context"
	"errors"
	"slices"
	"testing"
	"time"

	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"cloud.google.com/go/pubsub/v2/pstest"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

// lostTopic is a topic whose calls end as the test says.
type lostTopic struct{ err error }

func (l *lostTopic) publish(_ context.Context, req *pubsubpb.PublishRequest) (*pubsubpb.PublishResponse, error) {
	if l.err != nil {
		return nil, l.err
	}
	return &pubsubpb.PublishResponse{MessageIds: make([]string, len(req.Messages))}, nil
}

// TestATopicIsLostOnceTwoKeysFail: with no call answered between them. One
// key's failures say nothing, nor does a record that is refused for itself,
// and any answer brings the topic back.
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
			topic := &lostTopic{}
			log, err := openLog(topic.publish, "settle-log", settings, time.Now)
			if err != nil {
				t.Fatal(err)
			}
			defer log.Stop()
			records, err := openRecords(topic.publish, "records", settings, time.Now)
			if err != nil {
				t.Fatal(err)
			}
			defer records.Stop()
			for i, c := range calls {
				topic.err = c.err
				log.Resume(c.key)
				_ = wait(t, log.Publish(c.key, []byte("x"), nil))
				_ = wait(t, records.Publish(c.key, FullRecord, []byte("x")))
				if log.Lost() != c.lost || records.Lost() != c.lost {
					t.Errorf("%s: after call %d, for %s: the log lost %v, the records %v, want %v", name, i, c.key,
						log.Lost(), records.Lost(), c.lost)
				}
			}
		})
	}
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
		for _, key := range []string{"a", "b"} {
			if err := wait(t, log.Publish(key, []byte("x"), nil)); !errors.Is(err, ErrDeadline) || log.Lost() {
				t.Errorf("%s: %v, lost %v; want its deadline passed, and the log not lost", key, err, log.Lost())
			}
		}
	})
}

// probed is a topic's own publisher, of either kind.
type probed interface {
	Lost() bool
	Probe(ctx context.Context) error
}

// TestAProbeBringsATopicBack: once it is answered. It is a call for a key as
// any other, so those that are not answered do not lose a topic by themselves.
func TestAProbeBringsATopicBack(t *testing.T) {
	down := errors.New("no answer")
	topic := &lostTopic{}
	log, err := openLog(topic.publish, "settle-log", settings, time.Now)
	if err != nil {
		t.Fatal(err)
	}
	records, err := openRecords(topic.publish, "records", settings, time.Now)
	if err != nil {
		t.Fatal(err)
	}
	for to, reach := range map[probed]*reach{log: &log.reach, records: &records.reach} {
		topic.err = down
		for range 3 {
			if err := to.Probe(context.Background()); !errors.Is(err, down) || to.Lost() {
				t.Errorf("%T: a probe that is not answered: %v, lost %v", to, err, to.Lost())
			}
		}
		reach.ended("a", down)
		reach.ended("b", down)
		if err := to.Probe(context.Background()); !errors.Is(err, down) || !to.Lost() {
			t.Errorf("%T: a lost topic's probe: %v, lost %v; want it lost still", to, err, to.Lost())
		}
		topic.err = nil
		if err := to.Probe(context.Background()); err != nil || to.Lost() {
			t.Errorf("%T: a probe that is answered: %v, lost %v", to, err, to.Lost())
		}
	}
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
			var to probed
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
