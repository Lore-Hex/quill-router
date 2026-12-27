package settlelog

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
)

// ProbeAttr marks a message that says only that its publisher reached the
// topic (Log.Probe, Records.Probe). Both subscriptions acknowledge one as it
// comes and hand it to no one.
const ProbeAttr = "probe"

// probeKey is the settle log's probes' ordering key, which no lease has: the
// archive's reader wants one on each message, and passes over another lease's.
const probeKey = "probe"

// reach is whether a topic takes what this node publishes. It does not once
// the calls for two keys have failed that both began after the last one that
// was answered: one lease's failures, however many, say nothing of the topic,
// nor does a call that an answer overtook. Nor does a record that is refused
// for itself: one too large for Pub/Sub is not sent (sendable), so a refusal is
// the topic's. It does again once any call is answered. A publisher that no one
// watches has none (nil), and keeps nothing.
type reach struct {
	topic   string
	changed func()

	mu      sync.Mutex
	answers int    // the calls answered so far
	failed  string // the key of a call that began and failed since the last of them
	lost    error
}

// begin is what a call that begins now hands to ended.
func (r *reach) begin() int {
	if r == nil {
		return 0
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.answers
}

// ended notes how a call for key ended, which began when so many had been
// answered. One that was never made says nothing.
func (r *reach) ended(key string, answers int, err error) {
	if r == nil || errors.Is(err, ErrDeadline) || errors.Is(err, ErrTooLarge) {
		return
	}
	r.mu.Lock()
	was := r.lost
	switch {
	case err == nil:
		r.answers++
		r.failed, r.lost = "", nil
	case answers != r.answers:
	case r.failed == "":
		r.failed = key
	case r.failed != key:
		r.lost = fmt.Errorf("topic %s: %w", r.topic, err)
	}
	turned := (was == nil) != (r.lost == nil)
	r.mu.Unlock()
	if turned {
		r.changed()
	}
}

// why is why the topic does not take this node's records; nil while it does.
func (r *reach) why() error {
	if r == nil {
		return nil
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.lost
}

// probe publishes a message that no one reads, within the deadline that a
// record has. Answered, the topic takes this node's records again; if not, it
// says nothing: a record's call may have been answered meanwhile.
func (r *reach) probe(ctx context.Context, publish publishFunc, topic, key string, within time.Duration) error {
	began := r.begin()
	ctx, cancel := context.WithTimeout(ctx, within)
	defer cancel()
	resp, err := publish(ctx, &pubsubpb.PublishRequest{Topic: topic, Messages: []*pubsubpb.PubsubMessage{
		{Attributes: map[string]string{ProbeAttr: "1"}, OrderingKey: key}}})
	if n := len(resp.GetMessageIds()); err == nil && n != 1 {
		err = fmt.Errorf("settlelog: %d message IDs for one probe", n)
	}
	if err == nil {
		r.ended(key, began, nil)
	}
	return err
}

// join counts a call among those that Stop waits for, unless it has begun.
func join(mu *sync.Mutex, stopped *bool, calls *sync.WaitGroup) error {
	mu.Lock()
	defer mu.Unlock()
	if *stopped {
		return ErrStopped
	}
	calls.Add(1)
	return nil
}

// Watch has the log keep, from now on, whether it takes this node's records
// (Lost), and call changed, which must not wait, each time that turns.
func (l *Log) Watch(changed func()) { l.reach.Store(&reach{topic: l.topic, changed: changed}) }

// Lost is why the settle log no longer takes this node's records; nil while it
// does, and while no one watches.
func (l *Log) Lost() error { return l.reach.Load().why() }

// Probe tries whether the settle log takes this node's records again.
func (l *Log) Probe(ctx context.Context) error {
	if err := join(&l.mu, &l.stopped, &l.senders); err != nil {
		return err
	}
	defer l.senders.Done()
	return l.reach.Load().probe(ctx, l.publish, l.topic, probeKey, l.deadline)
}

// Watch is Log.Watch for the record topic.
func (r *Records) Watch(changed func()) { r.reach.Store(&reach{topic: r.topic, changed: changed}) }

// Lost is Log.Lost for the record topic.
func (r *Records) Lost() error { return r.reach.Load().why() }

// Probe is Log.Probe for the record topic.
func (r *Records) Probe(ctx context.Context) error {
	if err := join(&r.mu, &r.stopped, &r.calls); err != nil {
		return err
	}
	defer r.calls.Done()
	return r.reach.Load().probe(ctx, r.publish, r.topic, "", r.deadline)
}
