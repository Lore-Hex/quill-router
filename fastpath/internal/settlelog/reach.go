package settlelog

import (
	"context"
	"fmt"
	"sync"
	"time"

	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// ProbeAttr marks a message that says only that its publisher reached the
// topic (Log.Probe, Records.Probe). Both subscriptions acknowledge one as it
// comes and hand it to no one.
const ProbeAttr = "probe"

// probeKey is the settle log's probes' ordering key, which no lease has: the
// archive's reader wants one on each message, and passes over another lease's.
const probeKey = "probe"

// reach is whether a topic takes what this node publishes. It does not once
// the calls for two keys have failed with none answered since the first of
// them: one lease's failures, however many, say nothing of the topic. It does
// again once any call is answered. A publisher that no one watches has none
// (nil), and keeps nothing.
type reach struct {
	topic   string
	changed func()

	mu     sync.Mutex
	failed string // the key of a call that failed since the last answered one
	lost   error
}

// ended notes how a call for key ended. One that the topic refused for what it
// carried says neither.
func (r *reach) ended(key string, err error) {
	if r == nil || status.Code(err) == codes.InvalidArgument {
		return
	}
	r.mu.Lock()
	was := r.lost
	switch {
	case err == nil:
		r.failed, r.lost = "", nil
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
	ctx, cancel := context.WithTimeout(ctx, within)
	defer cancel()
	_, err := publish(ctx, &pubsubpb.PublishRequest{Topic: topic, Messages: []*pubsubpb.PubsubMessage{
		{Attributes: map[string]string{ProbeAttr: "1"}, OrderingKey: key}}})
	if err == nil {
		r.ended(key, nil)
	}
	return err
}

// Watch has the log keep, from now on, whether it takes this node's records
// (Lost), and call changed, which must not wait, each time that turns.
func (l *Log) Watch(changed func()) { l.reach.Store(&reach{topic: l.topic, changed: changed}) }

// Lost is why the settle log no longer takes this node's records; nil while it
// does, and while no one watches.
func (l *Log) Lost() error { return l.reach.Load().why() }

// Probe tries whether the settle log takes this node's records again.
func (l *Log) Probe(ctx context.Context) error {
	return l.reach.Load().probe(ctx, l.publish, l.topic, probeKey, l.deadline)
}

// Watch is Log.Watch for the record topic.
func (r *Records) Watch(changed func()) { r.reach.Store(&reach{topic: r.topic, changed: changed}) }

// Lost is Log.Lost for the record topic.
func (r *Records) Lost() error { return r.reach.Load().why() }

// Probe is Log.Probe for the record topic.
func (r *Records) Probe(ctx context.Context) error {
	return r.reach.Load().probe(ctx, r.publish, r.topic, "", r.deadline)
}
