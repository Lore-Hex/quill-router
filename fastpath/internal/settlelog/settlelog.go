// Package settlelog is the spike's Pub/Sub (design §4.1, §4.5, §4.9; spike
// plan §2): the settle log, where an owner's records for a lease go in order
// on one ordering key per lease, through the lease's region's locational
// endpoint; the record topic, where each request's full record and each
// winner's outcome go, unordered, keyed by authorization; and the auditor's
// ordered subscription to the settle log. What the records say is the
// owner's and the auditor's business: this package carries their bytes and
// keeps their order.
//
// It publishes through Pub/Sub's Publish call, not the client library's
// publisher: that publisher starts a publish's timeout only when its batch
// begins sending, after its batching and its key's queue, so a record could
// be stored long after its deadline, past the fence the auditor sets from
// it (§4.8); and resuming a paused key can send a record queued behind the
// failed one before the failed one's republish. Here each record's deadline
// runs from its hand-over, through its queue and every retry, a record is
// never sent once its deadline has passed, and a failure fails every record
// queued behind it before the key can be resumed.
package settlelog

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"sync"
	"sync/atomic"
	"time"

	"cloud.google.com/go/pubsub/v2"
	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/proto"
)

// Endpoint is a region's locational endpoint. Pub/Sub keeps one key's
// messages in the order it receives them only across publishers in one
// region (design §4.1; the spike's probe P1), so every publisher of a
// lease's records, its owner's and the auditor's ticks, uses the lease's
// region's.
func Endpoint(region string) string { return region + "-pubsub.googleapis.com:443" }

// FirstRegion is the first cell's, whose topics and subscriptions keep the
// names that they were made with (docs/design/fast-admission-regions.md,
// section 5).
const FirstRegion = "us-central1"

// Names are a region's own: the settle log's topic and the record topic,
// and the auditor's subscription to each, in that order. Those of any region
// but the first end in the region's name, so that no node of one publishes
// to the other's log by a setting left out.
func Names(region string) (topics, subscriptions []string) {
	end := nameEnd(region)
	return []string{"settle-log" + end, "records" + end}, []string{"auditor" + end, "stager" + end}
}

// Archive is a region's own archive of its settle log: the subscription that
// writes it, and its bucket in project. The bucket of any region but the first
// has a shorter name, since one with the region in it would be longer than the
// 63 characters that Cloud Storage takes.
func Archive(region, project string) (subscription, bucket string) {
	if region == FirstRegion {
		return "settle-log-archive", "tr-fastpath-archive-settle-log-" + project
	}
	return "settle-log-archive" + nameEnd(region), "tr-fp-settle-log" + nameEnd(region) + "-" + project
}

func nameEnd(region string) string {
	if region == FirstRegion {
		return ""
	}
	return "-" + region
}

// Errors a publish can end with besides Pub/Sub's own.
var (
	// ErrDeadline: the record's deadline passed before it could be sent.
	ErrDeadline = errors.New("settlelog: the record's publish deadline passed")
	// ErrTooLarge: the record by itself is past what a request may carry.
	ErrTooLarge = errors.New("settlelog: the record is too large for a request")
	// ErrPaused: the lease's key is paused by an earlier failure.
	ErrPaused = errors.New("settlelog: the lease's key is paused by an earlier failure; resume it")
	// ErrStopped: the publisher is stopped.
	ErrStopped = errors.New("settlelog: the publisher is stopped")
)

// Settings are a publisher's. Deadline bounds each publish from its
// hand-over, through its queue and every retry (§4.5): shorter than the
// reaper's grace less twice the skew allowance, for the settle log.
//
// Hedge, the settle log's alone, is how long a batch's Publish call may go
// unanswered before the same batch is sent again beside it; zero sends each
// batch once. A call the server holds for seconds while others are answered
// in milliseconds would otherwise hold the lease's key, and every answer
// waiting on its records, until the deadline fails it (2026-11-16: calls
// held to the 5 s deadline and cancelled, while most took under 30 ms).
type Settings struct {
	Deadline time.Duration
	Hedge    time.Duration
}

// maxHedges is the most calls a batch is sent again in, after Hedge, three
// times Hedge and seven times Hedge, each within its deadline.
const maxHedges = 3

// A hedge's bounds, so a broad slowdown, when every call is slow, does not
// send every batch four times over:
//
//   - maxHedgeBytes: a batch whose request is larger is never hedged.
//     Pub/Sub takes about 1 MB/s on one ordering key, and a batch hedged to
//     the limit is sent four times, so 64 KiB keeps its copies to a quarter
//     of a second's allowance on its lease's key, and its copies' memory
//     small. A heartbeat's or a terminal's record is a few hundred bytes to
//     a few KiB (a first heartbeat's basis and boot binding included), so
//     the records whose answers wait on a call, a stream's heartbeats among
//     them, stay hedged; a batch past it is a large backlog or a hand-off's
//     records, which no heartbeat answer waits on alone.
//   - a budget: every batch's first call earns a tenth of a hedge
//     (hedgeShare), up to hedgeBurst hedges banked, and each hedge spends
//     one, so hedges stay within about a tenth of calls beyond a burst. A
//     log starts with the burst banked.
//
// The burst is for a stall on one node: its calls are held together, so
// the lease keys with a batch under way ask for hedges at about the same
// time, and a batch the bank cannot hedge gets no copy and, if its call
// stays held, fails at its deadline. On 2026-12-11 one owner node's
// records waited seconds to be acknowledged, over hours, while the other
// node's did not (the owner's minute line times the wait from hand-over,
// not each call). The hedges it sent nearly all won, nearly every publish
// failure of the week before came in a minute in which a hedge was
// withheld (a first hedge or a later one), and its busiest minute asked for
// about ten times the hedges a bank of ten holds. Minute totals do not show
// the order within a minute; they fit a bank of ten spent early in a
// stall. The bank's hundred hedges carry at most
// 6.25 MiB of messages beyond the first calls (each hedge spends one, a
// batch's second and third included; the client library's own retries
// within a call are apart); past the bank, the tenth of calls holds as
// before. Every node starts with the bank full.
//
// A hedge either bound withholds is counted (Calls.Withheld; one withheld
// for its size also in Calls.WithheldSize), and that batch is sent no more
// copies.
const (
	maxHedgeBytes = 64 << 10
	hedgeShare    = 10
	hedgeBurst    = 100
)

// Pub/Sub's limits on one Publish call: its messages, and its request's
// size, 10 MB, which a batch keeps under with room for the topic's name.
const (
	maxBatchMessages = 1000
	maxBatchBytes    = 9 << 20
)

// requestSize is a message's part of a Publish call's request: its
// encoding, attributes and ordering key included, with its field's tag and
// length.
func requestSize(m *pubsubpb.PubsubMessage) int {
	n := proto.Size(m)
	return protowire.SizeTag(2) + protowire.SizeVarint(uint64(n)) + n
}

// publishFunc is Pub/Sub's Publish call.
type publishFunc func(ctx context.Context, req *pubsubpb.PublishRequest) (*pubsubpb.PublishResponse, error)

func publisherOf(client *pubsub.Client) publishFunc {
	return func(ctx context.Context, req *pubsubpb.PublishRequest) (*pubsubpb.PublishResponse, error) {
		// The call's own retries end with ctx, at the deadline.
		return client.TopicAdminClient.Publish(ctx, req)
	}
}

// Pending is a record handed over and not yet acknowledged.
type Pending struct {
	msg      *pubsubpb.PubsubMessage
	size     int
	deadline time.Time
	done     chan struct{}
	id       string
	err      error
}

func newPending(msg *pubsubpb.PubsubMessage, deadline time.Time) *Pending {
	return &Pending{msg: msg, size: requestSize(msg), deadline: deadline, done: make(chan struct{})}
}

func (p *Pending) finish(id string, err error) {
	p.id, p.err = id, err
	close(p.done)
}

// Wait waits for the record's acknowledgement and returns its message ID,
// or its failure. A failure on the settle log pauses the lease's key: every
// record handed to it after this one fails too, until Resume. A Wait that
// gives up on ctx leaves the publish under way, within its deadline.
func (p *Pending) Wait(ctx context.Context) (string, error) {
	select {
	case <-p.done:
		return p.id, p.err
	case <-ctx.Done():
		return "", ctx.Err()
	}
}

// Log publishes a region's settle log: one sender per lease key, one batch
// at a time, each carrying every record queued for the key. A batch is sent
// in one Publish call, and, with Settings.Hedge, again in another beside it
// when the first is slow (sendBatch).
type Log struct {
	publish  publishFunc
	topic    string
	deadline time.Duration
	hedge    time.Duration
	clock    func() time.Time

	mu      sync.Mutex
	keys    map[string]*key
	stopped bool
	senders sync.WaitGroup

	calls hedgeBudget
	reach atomic.Pointer[reach] // while someone watches (Watch)
}

// Calls are a Log's Publish calls over a period: the batches sent (each
// batch's first call), the calls a batch was sent again in, the batches a
// hedge's answer acknowledged, and the batches a hedge was withheld from by
// its size or the budget, and of those, the ones withheld for their size.
type Calls struct {
	Batches, Hedges, Won, Withheld, WithheldSize int64
}

// hedgeBudget is the Log's hedge budget, in tenths of a hedge, and its
// period's calls, under one lock.
type hedgeBudget struct {
	mu     sync.Mutex
	tenths int64
	c      Calls
}

func newHedgeBudget() hedgeBudget { return hedgeBudget{tenths: hedgeBurst * hedgeShare} }

// sent counts a batch's first call, which earns a tenth of a hedge.
func (b *hedgeBudget) sent() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.c.Batches++
	b.tenths = min(b.tenths+1, hedgeBurst*hedgeShare)
}

// take spends a hedge if one is banked, and reports whether it was.
func (b *hedgeBudget) take() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.tenths < hedgeShare {
		b.c.Withheld++
		return false
	}
	b.tenths -= hedgeShare
	return true
}

// hedged counts a hedge's call, which take has let through.
func (b *hedgeBudget) hedged() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.c.Hedges++
}

// unmade gives back a hedge that found no time left for its call.
func (b *hedgeBudget) unmade() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.tenths = min(b.tenths+hedgeShare, hedgeBurst*hedgeShare)
}

// tooLarge counts a hedge withheld for its batch's size.
func (b *hedgeBudget) tooLarge() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.c.Withheld++
	b.c.WithheldSize++
}

func (b *hedgeBudget) won() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.c.Won++
}

// TakeCalls returns the calls since the last taken, and starts the next.
func (l *Log) TakeCalls() Calls {
	l.calls.mu.Lock()
	defer l.calls.mu.Unlock()
	c := l.calls.c
	l.calls.c = Calls{}
	return c
}

// key is a lease's ordering key: the records handed over and not yet sent,
// whether a sender is at work on it, and whether a failure paused it.
type key struct {
	queue   []*Pending
	sending bool
	paused  bool
}

// OpenLog opens the settle log's topic for publishing, through client's
// endpoint, which is the region's (Endpoint).
func OpenLog(client *pubsub.Client, topic string, s Settings) (*Log, error) {
	return openLog(publisherOf(client), topic, s, time.Now)
}

func openLog(publish publishFunc, topic string, s Settings, clock func() time.Time) (*Log, error) {
	if s.Deadline <= 0 || topic == "" {
		return nil, fmt.Errorf("settlelog: a topic %q and a deadline of %v", topic, s.Deadline)
	}
	if s.Hedge < 0 {
		return nil, fmt.Errorf("settlelog: a hedge of %v", s.Hedge)
	}
	return &Log{publish: publish, topic: topic, deadline: s.Deadline, hedge: s.Hedge, clock: clock,
		keys: map[string]*key{}, calls: newHedgeBudget()}, nil
}

// Publish hands a record to its lease's key without waiting. Records handed
// to one key are stored in the order of the calls, so an owner hands them
// over under the lease's lock and waits outside it (§4.2).
func (l *Log) Publish(lease string, data []byte, attrs map[string]string) *Pending {
	p := newPending(&pubsubpb.PubsubMessage{Data: data, Attributes: attrs, OrderingKey: lease}, l.clock().Add(l.deadline))
	if lease == "" {
		p.finish("", errors.New("settlelog: a record needs its lease's key"))
		return p
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.stopped {
		p.finish("", ErrStopped)
		return p
	}
	k := l.keys[lease]
	if k == nil {
		k = &key{}
		l.keys[lease] = k
	}
	if k.paused {
		p.finish("", ErrPaused)
		return p
	}
	k.queue = append(k.queue, p)
	if !k.sending {
		k.sending = true
		l.senders.Add(1)
		go l.send(lease, k)
	}
	return p
}

// Resume lets a lease's paused key take records again. Every record queued
// when the key failed has failed already, so the owner's republish, from the
// first that failed, with its sequence numbers, comes before anything new
// (§4.5).
func (l *Log) Resume(lease string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if k := l.keys[lease]; k != nil {
		k.paused = false
		if !k.sending && len(k.queue) == 0 {
			delete(l.keys, lease)
		}
	}
}

// Stop sends what was handed over, waits for it, and takes no more.
func (l *Log) Stop() {
	l.mu.Lock()
	l.stopped = true
	l.mu.Unlock()
	l.senders.Wait()
}

// send is a key's sender: it takes what is queued, a batch at a time, and
// sends each before its first record's deadline, which is the earliest. A
// batch whose deadline has passed is not sent. A failure fails the batch
// and every record queued behind it, and pauses the key.
func (l *Log) send(lease string, k *key) {
	defer l.senders.Done()
	for {
		l.mu.Lock()
		if len(k.queue) == 0 {
			k.sending = false
			if !k.paused {
				delete(l.keys, lease)
			}
			l.mu.Unlock()
			return
		}
		batch := takeBatch(&k.queue)
		l.mu.Unlock()
		reach := l.reach.Load()
		ids, began, err := l.sendBatch(reach, batch)
		reach.ended(lease, began, err)
		if err == nil {
			for i, p := range batch {
				p.finish(ids[i], nil)
			}
			continue
		}
		// The key is paused, and every record queued behind the batch
		// failed, before anyone learns the batch failed: so a resume and a
		// republish that follow the failure find the key paused no more.
		l.mu.Lock()
		k.paused = true
		for _, p := range k.queue {
			p.finish("", ErrPaused)
		}
		k.queue = nil
		k.sending = false
		for _, p := range batch {
			p.finish("", err)
		}
		l.mu.Unlock()
		return
	}
}

// publishBy makes a call with ctx, which ends at deadline, and returns a message
// ID for each of its records, or its error. A deadline that has passed, while
// they were queued or in a pause of this process, leaves it unmade
// (ErrDeadline): the topic has said nothing then. begins runs right before the
// call, and only if it is made.
func publishBy(ctx context.Context, publish publishFunc, req *pubsubpb.PublishRequest, deadline time.Time,
	clock func() time.Time, begins func()) ([]string, error) {
	if !clock().Before(deadline) || ctx.Err() != nil {
		return nil, ErrDeadline
	}
	begins()
	resp, err := publish(ctx, req)
	if err != nil {
		return nil, err
	}
	ids := resp.GetMessageIds()
	if len(ids) != len(req.Messages) {
		return nil, fmt.Errorf("settlelog: %d message IDs for %d records", len(ids), len(req.Messages))
	}
	return ids, nil
}

// takeBatch takes records from the front of queue, within Pub/Sub's limits.
// A record too large for a request by itself goes alone, and fails unsent.
func takeBatch(queue *[]*Pending) []*Pending {
	n, size := 0, 0
	for n < len(*queue) && n < maxBatchMessages {
		size += (*queue)[n].size
		if n > 0 && size > maxBatchBytes {
			break
		}
		n++
	}
	batch := (*queue)[:n:n]
	*queue = (*queue)[n:]
	return batch
}

// sendBatch sends one batch and returns its message IDs, or its error, all
// within its first record's deadline, the earliest, and what reach had for
// the first of its calls as that began.
//
// With Hedge, a call not answered that long after it began is joined by
// another sending the same batch, and again at three and seven times Hedge
// (maxHedges), each
// only before the deadline and within the hedge's bounds (maxHedgeBytes,
// the budget); the first call answered with the batch's
// message IDs is the batch's answer, and the rest are cancelled. Every call
// carries the same records with the same owner sequence numbers, so a copy
// stored beside another, or later, after a batch behind this one, is a
// duplicate the auditor skips (an owner record at or below its progress), as
// a republish's is; and nothing behind the batch is sent before one call
// acknowledges it, so a hedge never stores a record before one ahead of it.
// A call that fails ends the batch only once no other is under way: the
// client library retries within a call what can be retried, so a hedge
// answers a slow call, never an error.
func (l *Log) sendBatch(reach *reach, batch []*Pending) ([]string, int, error) {
	deadline := batch[0].deadline
	msgs := make([]*pubsubpb.PubsubMessage, len(batch))
	size := 0
	for i, p := range batch {
		msgs[i] = p.msg
		size += p.size
	}
	if size > maxBatchBytes {
		return nil, 0, ErrTooLarge
	}
	req := &pubsubpb.PublishRequest{Topic: l.topic, Messages: msgs}
	ctx, cancel := context.WithDeadline(context.Background(), deadline)
	defer cancel()
	type answer struct {
		ids   []string
		err   error
		hedge bool
	}
	// Room for every call's answer, so a call that ends after the batch's
	// answer never blocks.
	answers := make(chan answer, 1+maxHedges)
	// Written as the first call is made, and then made is closed: no hedge is
	// sent, or asked of the budget, before the call that it joins.
	made := make(chan struct{})
	var began int
	call := func(hedge bool) {
		r := req
		if hedge {
			// Its own copy: the client library and the transport read a
			// request while its call runs, and the first call may still.
			r = proto.CloneOf(req)
		}
		ids, err := publishBy(ctx, l.publish, r, deadline, l.clock, func() {
			if hedge {
				l.calls.hedged()
				return
			}
			began = reach.begin()
			l.calls.sent()
			close(made)
		})
		if hedge && errors.Is(err, ErrDeadline) {
			l.calls.unmade()
		}
		answers <- answer{ids: ids, err: err, hedge: hedge}
	}
	go call(false)
	under, hedged := 1, 0
	var start <-chan struct{}
	if l.hedge > 0 {
		start = made
	}
	var next <-chan time.Time
	wait := l.hedge
	var timer *time.Timer
	var failed error
	for {
		select {
		case a := <-answers:
			under--
			if a.err == nil {
				if a.hedge {
					l.calls.won()
				}
				return a.ids, began, nil
			}
			if failed == nil || errors.Is(failed, ErrDeadline) { // a call that was made says more
				failed = a.err
			}
			if under == 0 {
				return nil, began, failed
			}
		case <-start:
			start = nil
			timer = time.NewTimer(wait)
			defer timer.Stop()
			next = timer.C
		case <-next:
			if !l.clock().Before(deadline) { // nothing is withheld: no time is left
				next = nil
				continue
			}
			if size > maxHedgeBytes {
				l.calls.tooLarge()
				next = nil
				continue
			}
			if !l.calls.take() {
				next = nil
				continue
			}
			go call(true)
			under++
			hedged++
			if hedged == maxHedges {
				next = nil
				continue
			}
			wait *= 2
			timer.Reset(wait)
		}
	}
}

// Records publishes the record topic, unordered, each record in its own
// Publish call within its deadline.
type Records struct {
	publish  publishFunc
	topic    string
	deadline time.Duration
	clock    func() time.Time

	mu      sync.Mutex
	stopped bool
	calls   sync.WaitGroup
	reach   atomic.Pointer[reach] // while someone watches (Watch)
}

// OpenRecords opens the record topic for publishing.
func OpenRecords(client *pubsub.Client, topic string, s Settings) (*Records, error) {
	return openRecords(publisherOf(client), topic, s, time.Now)
}

func openRecords(publish publishFunc, topic string, s Settings, clock func() time.Time) (*Records, error) {
	if s.Deadline <= 0 || topic == "" {
		return nil, fmt.Errorf("settlelog: a topic %q and a deadline of %v", topic, s.Deadline)
	}
	return &Records{publish: publish, topic: topic, deadline: s.Deadline, clock: clock}, nil
}

// The record topic's attributes: the authorization a message is keyed by,
// its kind, which the staging consumer and the export's reader both read
// (§4.9), and OriginAttr, set on a settle's full record when the settle
// states an origin (ignored by stagers of the release before).
const (
	AuthorizationAttr = "authorization"
	KindAttr          = "kind"
	OriginAttr        = "origin"
	FullRecord        = "record"
	Outcome           = "outcome"
)

// Publish hands a full record or an outcome to the record topic with no origin
// attribute.
func (r *Records) Publish(authorization, kind string, data []byte) *Pending {
	return r.PublishWithOrigin(authorization, kind, "", data)
}

// PublishWithOrigin hands a full record or an outcome to the record topic,
// attaching OriginAttr when origin is non-empty.
func (r *Records) PublishWithOrigin(authorization, kind, origin string, data []byte) *Pending {
	attrs := map[string]string{AuthorizationAttr: authorization, KindAttr: kind}
	if origin != "" {
		attrs[OriginAttr] = origin
	}
	p := newPending(&pubsubpb.PubsubMessage{Data: data, Attributes: attrs}, r.clock().Add(r.deadline))
	if authorization == "" || (kind != FullRecord && kind != Outcome) {
		p.finish("", fmt.Errorf("settlelog: a record topic message keyed %q, of kind %q", authorization, kind))
		return p
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.stopped {
		p.finish("", ErrStopped)
		return p
	}
	r.calls.Add(1)
	go func() {
		defer r.calls.Done()
		if p.size > maxBatchBytes {
			p.finish("", ErrTooLarge)
			return
		}
		ctx, cancel := context.WithDeadline(context.Background(), p.deadline)
		defer cancel()
		reach := r.reach.Load()
		var began int
		ids, err := publishBy(ctx, r.publish,
			&pubsubpb.PublishRequest{Topic: r.topic, Messages: []*pubsubpb.PubsubMessage{p.msg}}, p.deadline, r.clock,
			func() { began = reach.begin() })
		reach.ended(authorization, began, err)
		if err != nil {
			p.finish("", err)
			return
		}
		p.finish(ids[0], nil)
	}()
	return p
}

// Stop waits for the records handed over, and takes no more.
func (r *Records) Stop() {
	r.mu.Lock()
	r.stopped = true
	r.mu.Unlock()
	r.calls.Wait()
}

// shutdownTimeout bounds how long a stopping member waits for the client
// library to ask for its outstanding records again.
var shutdownTimeout = 10 * time.Second

// beforeKeeping, when a test sets it, runs as each delivery's callback
// begins, before the delivery is kept: as when the client library, stopping,
// stopped waiting for a callback that had not yet run.
var beforeKeeping func()

// ackExtension is how long the log holds a record for a member at a time:
// each extension of its deadline the client library asks for, and the
// deadline of each record the log sends on the member's stream, the one the
// stream opens with and any the library sends it later. A record the log
// sends and the member never receives is held that long: as when the client
// library, stopping, asks for the member's records again and the log sends
// one straight back on the member's stream before that stream is closed.
// Once the deadline passes the log may deliver the record again, as the
// subscription's retry policy allows. Unset, the library asks for a minute,
// and on a subscription with exactly-once delivery for a minute at least
// once it learns of it, and the record's lease waits behind the hold; so
// both the least and the most each extension may be are set to it.
const ackExtension = 10 * time.Second

// maxExtension is how long the client library goes on extending a record's
// deadline for a member that holds it unacknowledged; then the record lapses
// and the log delivers it again (the library's default is an hour). It is a
// redelivery backstop behind auditor.CommitStall (60 s), not a guarantee that
// every delivery finishes before lapse: a delivery can remain retained past
// 300 s while the member is healthy, across byte- or mutation-split batches,
// solo fallbacks after request-local failures, paused prefixes, synchronous
// rollbacks past auditor.StoreDeadline (15 s), drain reads and reaping, or an
// inline gap-stop commit. maxOutstanding (MaxOutstandingMessages) bounds only
// unacknowledged, unexpired messages inside the Pub/Sub client; once a
// delivery lapses, the client drops extension tracking and stops counting it,
// while Subscription and the auditor keep the retained delivery until
// acknowledged or shutdown, so fresh deliveries and redeliveries can continue
// arriving. Redelivery skips already-applied records or is refused on
// conditional commit version, and lets another member take the lease's key,
// though a lapsed record may come back to the same member. A test shortens it.
var maxExtension = 5 * time.Minute

// Subscription is the auditor's subscription to a region's settle log,
// which must have message ordering on. It runs one Receive at a time.
type Subscription struct {
	sub *pubsub.Subscriber

	mu          sync.Mutex
	active      map[string]bool
	outstanding map[*pubsub.Message]bool
	// left are the outstanding records that were left to the log, each until it
	// comes again or by, when the client library has let go of it.
	left []leftRecord
}

type leftRecord struct {
	msg *pubsub.Message
	by  time.Time
}

// Reads returns an error unless subscription reads topic, both by their full
// names, and in order if ordered. A subscription keeps the topic it was made on,
// and whether it has message ordering, for good.
func Reads(ctx context.Context, client *pubsub.Client, subscription, topic string, ordered bool) error {
	got, err := client.SubscriptionAdminClient.GetSubscription(ctx, &pubsubpb.GetSubscriptionRequest{Subscription: subscription})
	if err != nil {
		return fmt.Errorf("settlelog: what %s reads: %w", subscription, err)
	}
	if got.GetTopic() != topic {
		return fmt.Errorf("settlelog: %s reads %s, not %s", subscription, got.GetTopic(), topic)
	}
	if ordered && !got.GetEnableMessageOrdering() {
		return fmt.Errorf("settlelog: %s reads %s in no order", subscription, topic)
	}
	return nil
}

// Subscribe opens it. maxOutstanding sets the client library's
// MaxOutstandingMessages, which bounds only delivered, unacknowledged,
// unexpired records inside the client; once maxExtension lapses while retained,
// the client stops counting them even though Subscription and the caller still
// retain them until acknowledged or shutdown (see maxExtension above). A
// negative one is no bound. When Receive ends, the
// records it delivered and was not asked to acknowledge are asked for again
// at once, so another member can get them (assumption A1). One the log sends
// back on this member's closing stream is held until its deadline,
// ackExtension, has passed, and may then be delivered again.
func Subscribe(client *pubsub.Client, subscription string, maxOutstanding int) *Subscription {
	sub := client.Subscriber(subscription)
	sub.ReceiveSettings.MaxOutstandingMessages = maxOutstanding
	sub.ReceiveSettings.MinDurationPerAckExtension = ackExtension
	sub.ReceiveSettings.MaxDurationPerAckExtension = ackExtension
	sub.ReceiveSettings.MaxExtension = maxExtension
	sub.ReceiveSettings.ShutdownOptions = &pubsub.ShutdownOptions{Behavior: pubsub.ShutdownBehaviorNackImmediately,
		Timeout: shutdownTimeout}
	return &Subscription{sub: sub, active: map[string]bool{}, outstanding: map[*pubsub.Message]bool{}}
}

// Delivery is one record as the log delivered it.
type Delivery struct {
	Lease       string
	Data        []byte
	Attrs       map[string]string
	ID          string
	PublishTime time.Time
	// Attempt counts deliveries of this message when the subscription
	// tracks them, else it is nil.
	Attempt *int

	msg *pubsub.Message
	sub *Subscription
}

// Ack acknowledges the record, once what it did is committed (assumption
// A1, design §4.8): a record not acknowledged is delivered again.
func (d *Delivery) Ack() { d.sub.settle(d.msg, true) }

// Nack asks for the record again now.
func (d *Delivery) Nack() { d.sub.settle(d.msg, false) }

// Leave leaves the record to the log, neither acknowledged nor asked for: it
// is delivered again, to any member, once the client library has let go of it
// (maxExtension) or Receive has stopped. It is outstanding until then, so that
// a stop gives it back at once. A record left each time that it comes is kept
// once, and not once for each time.
func (d *Delivery) Leave() {
	s := d.sub
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.outstanding[d.msg] {
		s.left = append(s.left, leftRecord{msg: d.msg, by: time.Now().Add(maxExtension)})
	}
}

// dropLapsed forgets the records left to the log that the client library has
// let go of: the one that comes again now, which the log sends only once it is
// let go, and any whose time is over, which another member may have. s.mu is
// held.
func (s *Subscription) dropLapsed(again string) {
	now := time.Now()
	s.left = slices.DeleteFunc(s.left, func(r leftRecord) bool {
		lapsed := r.msg.ID == again || !now.Before(r.by)
		if lapsed {
			delete(s.outstanding, r.msg)
		}
		return lapsed
	})
}

// settle acknowledges a delivered record, or asks for it again, once. A
// record its member's stop has asked for again already stays so: its
// handler's acknowledgement after the stop does nothing, and the record
// comes back, which A1's redelivery allows.
func (s *Subscription) settle(m *pubsub.Message, ack bool) {
	s.mu.Lock()
	out := s.outstanding[m]
	delete(s.outstanding, m)
	s.mu.Unlock()
	switch {
	case !out:
	case ack:
		m.Ack()
	default:
		m.Nack()
	}
}

// Receive delivers records until ctx ends or the subscription fails: each
// lease's in the order the log stored them, and one at a time, the next
// only once handle has returned for the one before; leases concurrently.
// handle acknowledges a record only by Ack: a record it returns without
// acknowledging stays outstanding, and comes back if the member stops.
//
// The client library keeps one lease's records one at a time only until it
// begins to shut down, when it stops waiting for a handler still running.
// So Receive itself never hands a record over once ctx has ended, nor while
// another of its lease's is being handled: such a record is asked for again,
// and comes back in its order. Nor does the library always let go of a
// record its handler returned without settling, or one whose handler is
// still running when it returns: it can go on extending its deadline, for up
// to maxExtension. Release every such record when cancellation starts or
// Receive returns, whichever happens first. Waiting for Receive first can
// deadlock with the library waiting for its message inventory to drain.
func (s *Subscription) Receive(ctx context.Context, handle func(context.Context, *Delivery)) error {
	// done is set, under s.mu, once Receive has asked again for what it
	// held: a callback the library left running past its return keeps
	// nothing, and asks for its record again too.
	done := false
	release := sync.OnceFunc(func() {
		s.mu.Lock()
		done = true
		left := s.outstanding
		s.outstanding, s.left = map[*pubsub.Message]bool{}, nil
		s.mu.Unlock()
		for m := range left {
			m.Nack()
		}
	})
	stopRelease := context.AfterFunc(ctx, release)
	defer stopRelease()
	err := s.sub.Receive(ctx, func(cctx context.Context, m *pubsub.Message) {
		if beforeKeeping != nil {
			beforeKeeping()
		}
		if m.Attributes[ProbeAttr] != "" {
			m.Ack()
			return
		}
		lease := m.OrderingKey
		s.mu.Lock()
		if done || ctx.Err() != nil || cctx.Err() != nil || s.active[lease] {
			s.mu.Unlock()
			m.Nack()
			return
		}
		s.dropLapsed(m.ID)
		s.active[lease] = true
		s.outstanding[m] = true
		s.mu.Unlock()
		defer func() {
			s.mu.Lock()
			delete(s.active, lease)
			s.mu.Unlock()
		}()
		handle(cctx, &Delivery{Lease: lease, Data: m.Data, Attrs: m.Attributes, ID: m.ID,
			PublishTime: m.PublishTime, Attempt: m.DeliveryAttempt, msg: m, sub: s})
	})
	release()
	return err
}

// RecordSubscription is the record topic's staging consumer's subscription
// (§4.9): unordered, so its messages are handled concurrently, each
// acknowledged by its handler once staged.
type RecordSubscription struct {
	sub *pubsub.Subscriber

	mu          sync.Mutex
	outstanding map[*pubsub.Message]bool
}

// SubscribeRecords opens it. maxOutstanding sets the client library's
// MaxOutstandingMessages, bounding only delivered, unsettled, unexpired
// messages inside the client; messages retained past maxExtension are no longer
// counted against it. A negative one is no bound.
func SubscribeRecords(client *pubsub.Client, subscription string, maxOutstanding int) *RecordSubscription {
	sub := client.Subscriber(subscription)
	sub.ReceiveSettings.MaxOutstandingMessages = maxOutstanding
	sub.ReceiveSettings.MinDurationPerAckExtension = ackExtension
	sub.ReceiveSettings.MaxDurationPerAckExtension = ackExtension
	sub.ReceiveSettings.MaxExtension = maxExtension
	sub.ReceiveSettings.ShutdownOptions = &pubsub.ShutdownOptions{Behavior: pubsub.ShutdownBehaviorNackImmediately,
		Timeout: shutdownTimeout}
	return &RecordSubscription{sub: sub, outstanding: map[*pubsub.Message]bool{}}
}

// RecordDelivery is one message of the record topic as it was delivered:
// its authorization, kind and optional origin, from its attributes.
type RecordDelivery struct {
	Authorization string
	Kind          string
	Origin        string
	Data          []byte
	ID            string
	PublishTime   time.Time

	msg *pubsub.Message
	sub *RecordSubscription
}

// Ack acknowledges the message once it is staged: it is not delivered
// again.
func (d *RecordDelivery) Ack() { d.sub.settle(d.msg, true) }

// Nack asks for the message again.
func (d *RecordDelivery) Nack() { d.sub.settle(d.msg, false) }

// settle acknowledges a delivered message, or asks for it again, once, as
// Subscription's does: one its consumer's stop has asked for again already
// stays so.
func (s *RecordSubscription) settle(m *pubsub.Message, ack bool) {
	s.mu.Lock()
	out := s.outstanding[m]
	delete(s.outstanding, m)
	s.mu.Unlock()
	switch {
	case !out:
	case ack:
		m.Ack()
	default:
		m.Nack()
	}
}

// Receive delivers messages until ctx ends or the subscription fails, many
// at once. handle settles each: Ack once it is staged, Nack to have it
// again. A message whose handler returns without settling it, as the
// service's does for one that comes once it is stopping, or whose handler
// still runs when Receive returns, the client library can go on holding,
// extending its deadline for up to maxExtension, as Subscription's Receive
// says; release each such message when cancellation starts or Receive
// returns, without waiting for the library to drain that same inventory.
func (s *RecordSubscription) Receive(ctx context.Context, handle func(context.Context, *RecordDelivery)) error {
	// done is as Subscription's Receive keeps it: a callback the library
	// left running past Receive's return keeps nothing, and asks for its
	// message again, as one that begins once ctx has ended does.
	done := false
	release := sync.OnceFunc(func() {
		s.mu.Lock()
		done = true
		left := s.outstanding
		s.outstanding = map[*pubsub.Message]bool{}
		s.mu.Unlock()
		for m := range left {
			m.Nack()
		}
	})
	stopRelease := context.AfterFunc(ctx, release)
	defer stopRelease()
	err := s.sub.Receive(ctx, func(cctx context.Context, m *pubsub.Message) {
		if beforeKeeping != nil {
			beforeKeeping()
		}
		if m.Attributes[ProbeAttr] != "" {
			m.Ack()
			return
		}
		s.mu.Lock()
		if done || ctx.Err() != nil || cctx.Err() != nil {
			s.mu.Unlock()
			m.Nack()
			return
		}
		s.outstanding[m] = true
		s.mu.Unlock()
		handle(cctx, &RecordDelivery{Authorization: m.Attributes[AuthorizationAttr], Kind: m.Attributes[KindAttr],
			Origin: m.Attributes[OriginAttr], Data: m.Data, ID: m.ID, PublishTime: m.PublishTime, msg: m, sub: s})
	})
	release()
	return err
}
