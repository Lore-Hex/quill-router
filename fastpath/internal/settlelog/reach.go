package settlelog

import (
	"context"
	"log"
	"sync"
	"sync/atomic"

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
// again once any call is answered.
type reach struct {
	topic string
	lost  atomic.Bool

	mu     sync.Mutex
	failed string // the key of a call that failed since the last that did not
}

// ended notes how a call for key ended. One that the topic refused for what it
// carried says neither.
func (r *reach) ended(key string, err error) {
	if status.Code(err) == codes.InvalidArgument {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	switch {
	case err == nil:
		if r.failed = ""; r.lost.Swap(false) {
			log.Printf("fastpath: topic %s takes this node's records again", r.topic)
		}
	case r.failed == "":
		r.failed = key
	case r.failed != key:
		if !r.lost.Swap(true) {
			log.Printf("fastpath: topic %s no longer takes this node's records: %v", r.topic, err)
		}
	}
}

func (r *reach) probe(ctx context.Context, publish publishFunc, key string) error {
	_, err := publish(ctx, &pubsubpb.PublishRequest{Topic: r.topic, Messages: []*pubsubpb.PubsubMessage{
		{Attributes: map[string]string{ProbeAttr: "1"}, OrderingKey: key}}})
	r.ended(probeKey, err)
	return err
}

// Lost reports whether the settle log no longer takes this node's records.
func (l *Log) Lost() bool { return l.reach.lost.Load() }

// Probe publishes a message that no one reads, and with it the log takes this
// node's records again (Lost).
func (l *Log) Probe(ctx context.Context) error {
	return l.reach.probe(ctx, l.publish, probeKey)
}

// Lost reports whether the record topic no longer takes this node's records.
func (r *Records) Lost() bool { return r.reach.lost.Load() }

// Probe is Log.Probe for the record topic.
func (r *Records) Probe(ctx context.Context) error {
	return r.reach.probe(ctx, r.publish, "")
}
