package settlelog

import (
	"context"
	"fmt"
	"maps"
	"net"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/pubsub/v2"
	"cloud.google.com/go/pubsub/v2/apiv1/pubsubpb"
	"cloud.google.com/go/pubsub/v2/pstest"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

// The tests run on pstest, the client library's own fake server, which
// keeps each ordering key's order for a subscription with ordering on and
// redelivers what is not acknowledged. Real Pub/Sub's timing, quotas and
// regional order are the spike's probes P1-P4 (spike plan §5).

// failing fails a publish request that carries a message with the attribute
// fail: "once" fails it the first time with a code the client does not
// retry, "always" every time with one it does, "held" holds it until the
// gate opens and then fails it, and "slow" holds it until the gate opens.
// Every message the server is sent is counted, in sent.
type failing struct {
	mu     sync.Mutex
	seen   map[string]bool
	sent   []string
	gate   chan struct{}
	sentCh chan struct{}
}

func (f *failing) React(req any) (bool, any, error) {
	r, ok := req.(*pubsubpb.PublishRequest)
	if !ok {
		return false, nil, nil
	}
	f.mu.Lock()
	for _, m := range r.Messages {
		f.sent = append(f.sent, string(m.Data))
	}
	gate := f.gate
	f.mu.Unlock()
	select {
	case f.sentCh <- struct{}{}:
	default:
	}
	for _, m := range r.Messages {
		switch m.Attributes["fail"] {
		case "held":
			if gate != nil {
				<-gate
				return true, nil, status.Error(codes.InvalidArgument, "refused after a wait")
			}
		case "slow":
			if gate != nil {
				<-gate
			}
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, m := range r.Messages {
		switch m.Attributes["fail"] {
		case "once":
			if !f.seen[string(m.Data)] {
				f.seen[string(m.Data)] = true
				return true, nil, status.Error(codes.InvalidArgument, "refused once")
			}
		case "always":
			return true, nil, status.Error(codes.Unavailable, "unavailable")
		}
	}
	return false, nil, nil
}

type fakeLog struct {
	srv     *pstest.Server
	client  *pubsub.Client
	topic   string
	sub     string
	reactor *failing
	events  chan struct{}
}

type eventStream struct {
	grpc.ServerStream
	signal func()
}

func (e *eventStream) SendMsg(m any) error {
	err := e.ServerStream.SendMsg(m)
	e.signal()
	return err
}

func (e *eventStream) RecvMsg(m any) error {
	err := e.ServerStream.RecvMsg(m)
	e.signal()
	return err
}

// newFakeLog serves pstest's GServer over an in-memory bufconn listener so
// callers can run inside a synctest bubble. pstest.NewServerWithAddress briefly
// binds and closes a temporary TCP listener on 127.0.0.1:0 during construction;
// all test RPC traffic goes over bufconn.
func newFakeLog(t *testing.T, ordered bool, opts ...grpc.DialOption) *fakeLog {
	t.Helper()
	ctx := context.Background()
	reactor := &failing{seen: map[string]bool{}, sentCh: make(chan struct{}, 1)}
	srv := pstest.NewServerWithAddress("127.0.0.1:0", pstest.ServerReactorOption{FuncName: "Publish", Reactor: reactor})
	// Stop pstest's TCP listener before creating any subscription; GServer stays usable.
	_ = srv.Close()
	synctest.Wait()
	// pstest orders messages on an ordering key by PublishTime; advance by 1 ns
	// on equal fake-clock reads so publishes at the same instant keep their order.
	var nowMu sync.Mutex
	var lastNow time.Time
	srv.SetTimeNowFunc(func() time.Time {
		nowMu.Lock()
		defer nowMu.Unlock()
		now := time.Now()
		if !now.After(lastNow) {
			now = lastNow.Add(time.Nanosecond)
		}
		lastNow = now
		return now
	})
	events := make(chan struct{}, 1)
	signal := func() {
		select {
		case events <- struct{}{}:
		default:
		}
	}
	lis := bufconn.Listen(1 << 20)
	gsrv := grpc.NewServer(
		grpc.ChainUnaryInterceptor(func(ctx context.Context, req any, _ *grpc.UnaryServerInfo, handler grpc.UnaryHandler) (any, error) {
			resp, err := handler(ctx, req)
			signal()
			return resp, err
		}),
		grpc.ChainStreamInterceptor(func(srv any, ss grpc.ServerStream, _ *grpc.StreamServerInfo, handler grpc.StreamHandler) error {
			return handler(srv, &eventStream{ServerStream: ss, signal: signal})
		}),
	)
	pubsubpb.RegisterPublisherServer(gsrv, &srv.GServer)
	pubsubpb.RegisterSubscriberServer(gsrv, &srv.GServer)
	var serveWG sync.WaitGroup
	serveWG.Add(1)
	go func() {
		defer serveWG.Done()
		_ = gsrv.Serve(lis)
	}()
	t.Cleanup(func() {
		gsrv.Stop()
		_ = lis.Close()
		serveWG.Wait()
		_ = srv.Close()
	})
	baseOpts := []grpc.DialOption{
		grpc.WithTransportCredentials(insecure.NewCredentials()),
		grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) { return lis.DialContext(ctx) }),
	}
	conn, err := grpc.NewClient("passthrough:///bufnet", append(baseOpts, opts...)...)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	client, err := pubsub.NewClient(ctx, "spike", option.WithGRPCConn(conn))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	f := &fakeLog{srv: srv, client: client, topic: "projects/spike/topics/settle-log",
		sub: "projects/spike/subscriptions/auditor", reactor: reactor, events: events}
	if _, err := client.TopicAdminClient.CreateTopic(ctx, &pubsubpb.Topic{Name: f.topic}); err != nil {
		t.Fatal(err)
	}
	if _, err := client.SubscriptionAdminClient.CreateSubscription(ctx, &pubsubpb.Subscription{Name: f.sub, Topic: f.topic,
		EnableMessageOrdering: ordered, AckDeadlineSeconds: 10}); err != nil {
		t.Fatal(err)
	}
	return f
}

func (f *fakeLog) waitMessages(t *testing.T, what string, ok func([]*pstest.Message) bool) {
	t.Helper()
	deadline := time.After(5 * time.Second)
	for {
		synctest.Wait()
		if ok(f.srv.Messages()) {
			return
		}
		select {
		case <-f.events:
		case <-deadline:
			t.Fatal(what)
		}
	}
}

func hasReceipt(m *pstest.Message) bool {
	for _, a := range m.Modacks {
		if a.AckDeadline > 0 {
			return true
		}
	}
	return false
}

var settings = Settings{Deadline: 2 * time.Second}

func (f *fakeLog) log(t *testing.T) *Log {
	t.Helper()
	l, err := OpenLog(f.client, f.topic, settings)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(l.Stop)
	return l
}

func wait(t *testing.T, p *Pending) error {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, err := p.Wait(ctx)
	return err
}

// receive runs the subscription until want records have come, or within,
// acknowledging each unless nack says to ask for it again, and returns each
// lease's records in the order delivered. It fails if one lease's records
// were ever handled two at a time.
func (f *fakeLog) receive(t *testing.T, want int, within time.Duration, nack func(lease, data string) bool) map[string][]string {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), within)
	defer cancel()
	var mu sync.Mutex
	got := map[string][]string{}
	busy := map[string]bool{}
	overlap := ""
	n := 0
	err := Subscribe(f.client, f.sub, -1).Receive(ctx, func(_ context.Context, d *Delivery) {
		mu.Lock()
		if busy[d.Lease] {
			overlap = d.Lease
		}
		busy[d.Lease] = true
		mu.Unlock()
		time.Sleep(200 * time.Microsecond) // fake time inside synctest bubble
		mu.Lock()
		defer mu.Unlock()
		busy[d.Lease] = false
		got[d.Lease] = append(got[d.Lease], string(d.Data))
		if nack != nil && nack(d.Lease, string(d.Data)) {
			d.Nack()
			return
		}
		d.Ack()
		if n++; n == want {
			cancel()
		}
	})
	if err != nil {
		t.Fatal(err)
	}
	if n != want {
		t.Fatalf("%d of %d records delivered: %v", n, want, got)
	}
	if overlap != "" {
		t.Fatalf("two of %s's records were handled at once", overlap)
	}
	return got
}

func records(lease string, from, to int) []string {
	var out []string
	for i := from; i <= to; i++ {
		out = append(out, fmt.Sprintf("%s#%d", lease, i))
	}
	return out
}

func equal(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// TestEachLeaseIsDeliveredInOrder: records handed to a lease's key, among
// other leases', come to the auditor in that order, one at a time per lease.
func TestEachLeaseIsDeliveredInOrder(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFakeLog(t, true)
		l := f.log(t)
		var pending []*Pending
		for i := 1; i <= 30; i++ {
			for _, lease := range []string{"la", "lb", "lc"} {
				pending = append(pending, l.Publish(lease, []byte(fmt.Sprintf("%s#%d", lease, i)), nil))
			}
		}
		for _, p := range pending {
			if err := wait(t, p); err != nil {
				t.Fatal(err)
			}
		}
		got := f.receive(t, 90, 10*time.Second, nil)
		for _, lease := range []string{"la", "lb", "lc"} {
			if !equal(got[lease], records(lease, 1, 30)) {
				t.Fatalf("%s came as %v", lease, got[lease])
			}
		}
		if err := wait(t, l.Publish("", []byte("x"), nil)); err == nil {
			t.Fatal("a record with no lease is published")
		}
	})
}

// TestAFailedPublishPausesOnlyItsLease: a publish that fails pauses its
// lease's key, so nothing after it is stored before it; other leases go on;
// the owner resumes the key and republishes from the first that failed.
func TestAFailedPublishPausesOnlyItsLease(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFakeLog(t, true)
		l := f.log(t)
		if err := wait(t, l.Publish("la", []byte("la#1"), nil)); err != nil {
			t.Fatal(err)
		}
		if err := wait(t, l.Publish("la", []byte("la#2"), map[string]string{"fail": "once"})); err == nil {
			t.Fatal("the refused publish succeeds")
		}
		if err := wait(t, l.Publish("la", []byte("la#3"), nil)); err == nil {
			t.Fatal("a record after a failed one is stored before it")
		}
		if err := wait(t, l.Publish("lb", []byte("lb#1"), nil)); err != nil {
			t.Fatalf("another lease's key is paused too: %v", err)
		}
		l.Resume("la")
		for _, r := range []string{"la#2", "la#3"} {
			if err := wait(t, l.Publish("la", []byte(r), nil)); err != nil {
				t.Fatalf("the republish of %s: %v", r, err)
			}
		}
		got := f.receive(t, 4, 10*time.Second, nil)
		if !equal(got["la"], records("la", 1, 3)) || !equal(got["lb"], records("lb", 1, 1)) {
			t.Fatalf("the log holds %v", got)
		}
	})
}

// TestTheDeadlineCoversTheClientsRetries: a publish the server keeps
// answering with a code the client retries fails once the deadline passes,
// so no owner publish is still being retried after it.
func TestTheDeadlineCoversTheClientsRetries(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFakeLog(t, true)
		l, err := OpenLog(f.client, f.topic, Settings{Deadline: 300 * time.Millisecond})
		if err != nil {
			t.Fatal(err)
		}
		defer l.Stop()
		start := time.Now()
		err = wait(t, l.Publish("la", []byte("la#1"), map[string]string{"fail": "always"}))
		if took := time.Since(start); err == nil || took != 300*time.Millisecond {
			t.Fatalf("a publish retried past its deadline: %v after %v", err, took)
		}
		f.reactor.mu.Lock()
		sent := len(f.reactor.sent)
		f.reactor.mu.Unlock()
		if sent < 2 {
			t.Fatalf("the publish was sent %d times, so never again", sent)
		}
		if _, err := OpenLog(f.client, f.topic, Settings{}); err == nil {
			t.Error("a log opens with no deadline")
		}
	})
}

// TestARecordNotAcknowledgedIsDeliveredAgain: assumption A1. A record
// asked for again comes back, and every record after it on its key, in
// order.
func TestARecordNotAcknowledgedIsDeliveredAgain(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFakeLog(t, true)
		l := f.log(t)
		for _, r := range records("la", 1, 4) {
			if err := wait(t, l.Publish("la", []byte(r), nil)); err != nil {
				t.Fatal(err)
			}
		}
		// A nack can reach the server before the client's own receipt of the
		// message extends its deadline, and then the record comes back only once
		// that deadline, ten seconds, has passed: assumption A1 says a record not
		// acknowledged comes back, not when. pstest delivers a key's next record
		// only once the one before is acknowledged, so this shows the nacked
		// record coming back ahead of those after it, not a replay of records
		// already delivered after it, which real Pub/Sub's ordering also does:
		// that is the spike's probe P3.
		nacked := false
		got := f.receive(t, 4, 40*time.Second, func(_, data string) bool {
			if data == "la#2" && !nacked {
				nacked = true
				return true
			}
			return false
		})
		// la#1, then la#2 asked for again, then la#2 to la#4, in order: a record
		// after it may come before the redelivery, but never acknowledged out of
		// order.
		seq := got["la"]
		if len(seq) < 5 || seq[0] != "la#1" || seq[1] != "la#2" {
			t.Fatalf("the deliveries were %v", seq)
		}
		last := seq[len(seq)-3:]
		if !equal(last, records("la", 2, 4)) {
			t.Fatalf("after the redelivery came %v", last)
		}
	})
}

// TestTheRecordTopicIsKeyedByAuthorization: full records and outcomes carry
// their authorization and kind; nothing else goes there.
func TestTheRecordTopicIsKeyedByAuthorization(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFakeLog(t, false)
		r, err := OpenRecords(f.client, f.topic, settings)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Stop()
		for _, kind := range []string{FullRecord, Outcome} {
			if err := wait(t, r.Publish("gwa-1", kind, []byte(kind))); err != nil {
				t.Fatal(err)
			}
		}
		for name, p := range map[string]*Pending{
			"no authorization": r.Publish("", FullRecord, []byte("x")),
			"another kind":     r.Publish("gwa-1", "settle", []byte("x")),
		} {
			if err := wait(t, p); err == nil {
				t.Errorf("a message with %s is published", name)
			}
		}
		msgs := f.srv.Messages()
		if len(msgs) != 2 {
			t.Fatalf("the topic holds %d messages", len(msgs))
		}
		for _, m := range msgs {
			if m.Attributes[AuthorizationAttr] != "gwa-1" || m.Attributes[KindAttr] != string(m.Data) || m.OrderingKey != "" {
				t.Fatalf("a record topic message: %+v", m)
			}
		}
	})
}

// TestAnArchivesBucketFitsCloudStorage: in each region where the control plane
// runs, and in Google's longest region name, with the project's own name.
func TestAnArchivesBucketFitsCloudStorage(t *testing.T) {
	seen := map[string]bool{}
	for _, region := range []string{FirstRegion, "us-east4", "europe-west4", "southamerica-east1", "northamerica-northeast1"} {
		subscription, bucket := Archive(region, "quill-cloud-proxy")
		if len(bucket) > 63 || seen[bucket] || seen[subscription] {
			t.Errorf("%s: subscription %s, bucket %s of %d characters", region, subscription, bucket, len(bucket))
		}
		seen[bucket], seen[subscription] = true, true
	}
}

func TestEndpointIsTheRegions(t *testing.T) {
	if got := Endpoint("us-central1"); got != "us-central1-pubsub.googleapis.com:443" {
		t.Fatal(got)
	}
}

// TestTheRecordTopicIsDeliveredWithItsAttributes: the staging consumer gets
// each message with its authorization and kind, several at once though
// they share no ordering key, and one it asks for again comes back.
func TestTheRecordTopicIsDeliveredWithItsAttributes(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f := newFakeLog(t, false)
		r, err := OpenRecords(f.client, f.topic, settings)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Stop()
		for i := range 4 {
			if err := wait(t, r.Publish(fmt.Sprint("gwa-", i), FullRecord, []byte(fmt.Sprint("record-", i)))); err != nil {
				t.Fatal(err)
			}
		}
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		var mu sync.Mutex
		got := map[string]string{}
		nacked := false
		inside, most := 0, 0
		both := make(chan struct{})
		var twice sync.Once
		err = SubscribeRecords(f.client, f.sub, -1).Receive(ctx, func(_ context.Context, d *RecordDelivery) {
			mu.Lock()
			inside++
			most = max(most, inside)
			if inside == 2 {
				twice.Do(func() { close(both) })
			}
			mu.Unlock()
			select {
			case <-both:
			case <-time.After(5 * time.Second):
			}
			mu.Lock()
			defer mu.Unlock()
			inside--
			if d.Kind != FullRecord || d.ID == "" || d.PublishTime.IsZero() {
				t.Errorf("a delivery %+v", d)
			}
			if d.Authorization == "gwa-0" && !nacked {
				nacked = true
				d.Nack()
				return
			}
			got[d.Authorization] = string(d.Data)
			d.Ack()
			if len(got) == 4 {
				cancel()
			}
		})
		if err != nil {
			t.Fatal(err)
		}
		for i := range 4 {
			if got[fmt.Sprint("gwa-", i)] != fmt.Sprint("record-", i) {
				t.Fatalf("delivered %v", got)
			}
		}
		if most < 2 || !nacked {
			t.Fatalf("at most %d handled at once; asked again %v", most, nacked)
		}
	})
}

// losing is a dial option whose streams lose the first delivery of the
// message with data data, as a stream does that the log sends a message on
// as its member closes it: the log holds the message for that member, and
// the member never receives it. The loss reports it, and keeps each stream
// ack deadline the streams asked for. With updated, only a stream whose
// deadline the client library has updated since the stream opened loses it.
func losing(data string) (grpc.DialOption, *loss) { return losingOn(data, false) }

func losingOn(data string, updated bool) (grpc.DialOption, *loss) {
	l := &loss{data: data, onUpdated: updated, updatedCh: make(chan struct{}), lostCh: make(chan struct{})}
	return grpc.WithChainStreamInterceptor(func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn,
		method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		s, err := streamer(ctx, desc, cc, method, opts...)
		if err != nil || method != "/google.pubsub.v1.Subscriber/StreamingPull" {
			return s, err
		}
		return &losingStream{ClientStream: s, l: l}, nil
	}), l
}

type loss struct {
	data      string
	onUpdated bool
	lost      atomic.Bool
	lostCh    chan struct{}
	updatedCh chan struct{}
	mu        sync.Mutex
	// asked are the stream ack deadlines, in seconds, the requests on the
	// streams asked for: each stream's first, and any the client library
	// sent it later; updates counts those later ones.
	asked   []int32
	updates int
}

func (l *loss) deadlines() []int32 {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]int32(nil), l.asked...)
}

type losingStream struct {
	grpc.ClientStream
	l *loss
	// opened is set by the stream's first deadline, and updated by one
	// after it; both under l.mu.
	opened, updated bool
}

// RecvMsg passes on each response but the lost message; a response that
// held only that one is not passed on at all.
func (s *losingStream) RecvMsg(m any) error {
	for {
		if err := s.ClientStream.RecvMsg(m); err != nil {
			return err
		}
		resp := m.(*pubsubpb.StreamingPullResponse)
		var kept []*pubsubpb.ReceivedMessage
		s.l.mu.Lock()
		eligible := !s.l.onUpdated || s.updated
		s.l.mu.Unlock()
		for _, rm := range resp.ReceivedMessages {
			if eligible && string(rm.GetMessage().GetData()) == s.l.data && s.l.lost.CompareAndSwap(false, true) {
				close(s.l.lostCh)
				continue
			}
			kept = append(kept, rm)
		}
		if len(kept) > 0 || len(resp.ReceivedMessages) == 0 {
			resp.ReceivedMessages = kept
			return nil
		}
	}
}

// SendMsg keeps the stream ack deadline a request asks for, and tells the
// stream's opening deadline from an update of it.
func (s *losingStream) SendMsg(m any) error {
	err := s.ClientStream.SendMsg(m)
	if r, ok := m.(*pubsubpb.StreamingPullRequest); ok && r.GetStreamAckDeadlineSeconds() > 0 {
		s.l.mu.Lock()
		s.l.asked = append(s.l.asked, r.GetStreamAckDeadlineSeconds())
		if s.opened && err == nil {
			s.updated = true
			if s.l.updates == 0 {
				close(s.l.updatedCh)
			}
			s.l.updates++
		}
		s.opened = true
		s.l.mu.Unlock()
	}
	return err
}

// afterAPing: a member of a subscription with exactly-once delivery gets a
// first message, and runs on until the client library has told its stream,
// after the stream opened, the ack deadline it wants for such a
// subscription, which it does at its first ping, half a minute in; a
// reconnection's opening deadline is no such update. The log's delivery of
// a second message on a stream so updated is lost, and the member stops; a
// second member must get the second message within three times
// ackExtension, and no stream may have asked for a longer deadline.
// publish publishes a message, and receive runs a member until ctx ends,
// handing it each message it gets, settled.
func afterAPing(t *testing.T, ordered bool, publish func(f *fakeLog, data string),
	receive func(ctx context.Context, f *fakeLog, sub string, got func(data string)) error) {
	t.Helper()
	opt, l := losingOn("second", true)
	f := newFakeLog(t, ordered, opt)
	sub := f.sub + "-once"
	if _, err := f.client.SubscriptionAdminClient.CreateSubscription(context.Background(), &pubsubpb.Subscription{
		Name: sub, Topic: f.topic, EnableMessageOrdering: ordered, EnableExactlyOnceDelivery: true,
		AckDeadlineSeconds: 10}); err != nil {
		t.Fatal(err)
	}
	publish(f, "first")
	ctx, stop := context.WithCancel(context.Background())
	first := make(chan string, 4)
	done := make(chan error, 1)
	doneDone := make(chan struct{})
	go func() {
		defer close(doneDone)
		done <- receive(ctx, f, sub, func(data string) { first <- data })
	}()
	defer func() { <-doneDone }()
	defer stop()
	select {
	case data := <-first:
		if data != "first" {
			t.Fatalf("the first member got %q", data)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the first message was never delivered")
	}
	select {
	case <-l.updatedCh:
	case <-time.After(time.Minute):
		t.Fatalf("the stream was never told a new deadline: %v", l.deadlines())
	}
	synctest.Wait() // The server has the new deadline too.
	publish(f, "second")
	select {
	case <-l.lostCh:
	case <-time.After(10 * time.Second):
		t.Fatal("the second message was never sent on the stream")
	}
	began := time.Now()
	stop()
	synctest.Wait()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	default:
		t.Fatal("the first member did not stop")
	}
	if took := time.Since(began); took != 0 {
		t.Fatalf("the first member stopped after %v, want 0", took)
	}
	ctx2, cancel := context.WithTimeout(context.Background(), 3*ackExtension)
	defer cancel()
	var mu sync.Mutex
	var got []string
	if err := receive(ctx2, f, sub, func(data string) {
		mu.Lock()
		defer mu.Unlock()
		if got = append(got, data); data == "second" {
			cancel()
		}
	}); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	defer mu.Unlock()
	if !slices.Equal(got, []string{"second"}) {
		t.Fatalf("the second member got %v; the deadlines asked %v", got, l.deadlines())
	}
	for _, d := range l.deadlines() {
		if time.Duration(d)*time.Second > ackExtension {
			t.Fatalf("a stream asked for a deadline of %ds: %v", d, l.deadlines())
		}
	}
}

// TestAStoppedRecordConsumerLetsGoOfItsMessages: once the record topic's
// consumer's Receive returns, it holds none of the messages its handlers had
// and did not settle. The consumer has one place: the first message's
// handler takes it, runs past the stop and returns without settling, while
// the second waits for the place, so the client library's stream is not
// what the stop ends, and its renewals would go on. The first message is
// not extended after the stop, and the next consumer gets it.
func TestAStoppedRecordConsumerLetsGoOfItsMessages(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		was := shutdownTimeout
		shutdownTimeout = 200 * time.Millisecond
		defer func() { shutdownTimeout = was }()
		f := newFakeLog(t, false)
		r, err := OpenRecords(f.client, f.topic, settings)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Stop()
		for i := range 2 {
			if err := wait(t, r.Publish(fmt.Sprint("gwa-", i), FullRecord, []byte(fmt.Sprint("record-", i)))); err != nil {
				t.Fatal(err)
			}
		}
		ctx, cancel := context.WithCancel(context.Background())
		release := make(chan struct{})
		openRelease := sync.OnceFunc(func() { close(release) })
		held := make(chan string, 2)
		var hmu sync.Mutex
		var hclosed bool
		var handlers sync.WaitGroup
		waitHandlers := sync.OnceFunc(func() {
			openRelease()
			hmu.Lock()
			hclosed = true
			hmu.Unlock()
			handlers.Wait()
		})
		received := make(chan error, 1)
		receivedDone := make(chan struct{})
		go func() {
			defer close(receivedDone)
			received <- SubscribeRecords(f.client, f.sub, 1).Receive(ctx, func(_ context.Context, d *RecordDelivery) {
				hmu.Lock()
				if hclosed {
					hmu.Unlock()
					return
				}
				handlers.Add(1)
				hmu.Unlock()
				defer handlers.Done()
				held <- string(d.Data)
				<-release
			})
		}()
		defer waitHandlers()
		defer func() { <-receivedDone }()
		defer openRelease()
		defer cancel()
		var first string
		select {
		case first = <-held:
		case <-time.After(10 * time.Second):
			t.Fatal("no handler ran")
		}
		receivedBoth(t, f)
		began := time.Now()
		cancel()
		select {
		case err := <-received:
			if err != nil {
				t.Fatal(err)
			}
			if took := time.Since(began); took != shutdownTimeout {
				t.Fatalf("Receive returned %v after cancellation, want %v", took, shutdownTimeout)
			}
		case <-time.After(time.Second):
			t.Fatal("Receive did not stop after cancellation")
		}
		stopped := time.Now()
		waitHandlers()
		time.Sleep(6 * time.Second) // fake time: the library extends a held message's deadline every few seconds
		for _, m := range f.srv.Messages() {
			for _, a := range m.Modacks {
				if a.AckDeadline > 0 && a.ReceivedAt.After(stopped) {
					t.Fatalf("%s's deadline was extended %v after the consumer stopped", m.Data, a.ReceivedAt.Sub(stopped))
				}
			}
		}
		ctx2, cancel2 := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel2()
		got := false
		err = SubscribeRecords(f.client, f.sub, -1).Receive(ctx2, func(_ context.Context, d *RecordDelivery) {
			d.Ack()
			if string(d.Data) == first {
				got = true
				cancel2()
			}
		})
		if err != nil || !got {
			t.Fatalf("the next consumer did not get %s: %v", first, err)
		}
	})
}

// receivedBoth waits until the client has received both of the topic's
// messages, as its receipt's deadline change shows each: the second waits
// for the consumer's one place, and the library's stream, not blocked
// receiving, is not what a stop ends.
func receivedBoth(t *testing.T, f *fakeLog) {
	t.Helper()
	// Messages gives the server's own messages, Modacks copied under its
	// lock: only that field is read, not the message whole.
	f.waitMessages(t, "the consumer did not receive both messages", func(m []*pstest.Message) bool {
		return len(m) == 2 && hasReceipt(m[0]) && hasReceipt(m[1])
	})
}

// TestALateCallbackKeepsNothing: a callback the client library stopped
// waiting for as the record topic's consumer stopped, and which begins only
// once Receive has returned, keeps nothing: it asks for its message again,
// the message is not extended after the stop, and the next consumer gets it.
// The consumer has one place, which the paused callback's message takes,
// while the other message waits for it.
func TestALateCallbackKeepsNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		was := shutdownTimeout
		shutdownTimeout = 200 * time.Millisecond
		paused, release := make(chan struct{}), make(chan struct{})
		openRelease := sync.OnceFunc(func() { close(release) })
		pausedDone := make(chan struct{})
		var once sync.Once
		var pmu sync.Mutex
		var pclosed bool
		var pwg sync.WaitGroup
		beforeKeeping = func() {
			once.Do(func() {
				pmu.Lock()
				if pclosed {
					pmu.Unlock()
					return
				}
				pwg.Add(1)
				pmu.Unlock()
				defer pwg.Done()
				defer close(pausedDone)
				close(paused)
				<-release
			})
		}
		defer func() { shutdownTimeout, beforeKeeping = was, nil }()
		f := newFakeLog(t, false)
		r, err := OpenRecords(f.client, f.topic, settings)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Stop()
		for i := range 2 {
			if err := wait(t, r.Publish(fmt.Sprint("gwa-", i), FullRecord, []byte(fmt.Sprint("record-", i)))); err != nil {
				t.Fatal(err)
			}
		}
		ctx, cancel := context.WithCancel(context.Background())
		var mu sync.Mutex
		var handled []string
		received := make(chan error, 1)
		receivedDone := make(chan struct{})
		go func() {
			defer close(receivedDone)
			received <- SubscribeRecords(f.client, f.sub, 1).Receive(ctx, func(_ context.Context, d *RecordDelivery) {
				mu.Lock()
				defer mu.Unlock()
				handled = append(handled, string(d.Data)) // returns, settling nothing
			})
		}()
		defer func() {
			openRelease()
			pmu.Lock()
			pclosed = true
			pmu.Unlock()
			pwg.Wait()
		}()
		defer func() { <-receivedDone }()
		defer openRelease()
		defer cancel()
		select {
		case <-paused:
		case <-time.After(10 * time.Second):
			t.Fatal("no callback ran")
		}
		receivedBoth(t, f)
		began := time.Now()
		cancel()
		select {
		case err := <-received:
			if err != nil {
				t.Fatal(err)
			}
			if took := time.Since(began); took != shutdownTimeout {
				t.Fatalf("Receive returned %v after cancellation, want %v", took, shutdownTimeout)
			}
		case <-time.After(time.Second):
			t.Fatal("Receive did not stop after cancellation")
		}
		stopped := time.Now()
		openRelease()
		<-pausedDone
		time.Sleep(6 * time.Second) // fake time: the library extends a held message's deadline every few seconds
		for _, m := range f.srv.Messages() {
			for _, a := range m.Modacks {
				if a.AckDeadline > 0 && a.ReceivedAt.After(stopped) {
					t.Fatalf("%s's deadline was extended %v after the consumer stopped", m.Data, a.ReceivedAt.Sub(stopped))
				}
			}
		}
		mu.Lock()
		gotHandled := slices.Clone(handled)
		mu.Unlock()
		if len(gotHandled) != 0 {
			t.Fatalf("handled after the consumer stopped: %v", gotHandled)
		}
		// The next consumer handles its messages concurrently, as the record
		// topic's consumer does, so what its handlers share is guarded. Each
		// handler waits until both messages have reached it before it records
		// its own, so the two always overlap: an unguarded write is a race the
		// race detector reports on every run, not only when the client library
		// happens to start the handlers together.
		ctx2, cancel2 := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel2()
		arrive := map[string]func(){}
		var arrived []chan struct{}
		for i := range 2 {
			c := make(chan struct{})
			arrive[fmt.Sprint("record-", i)] = sync.OnceFunc(func() { close(c) })
			arrived = append(arrived, c)
		}
		got := map[string]bool{}
		err = SubscribeRecords(f.client, f.sub, -1).Receive(ctx2, func(cctx context.Context, d *RecordDelivery) {
			arrive[string(d.Data)]()
			for _, c := range arrived {
				select {
				case <-c:
				case <-cctx.Done():
					return
				}
			}
			d.Ack()
			mu.Lock()
			got[string(d.Data)] = true
			n := len(got)
			mu.Unlock()
			if n == 2 {
				cancel2()
			}
		})
		mu.Lock()
		defer mu.Unlock()
		if err != nil || len(got) != 2 {
			t.Fatalf("the next consumer got %v: %v", got, err)
		}
	})
}

// TestARecordMessageNeverReceivedAfterAPingComesBackSoon is afterAPing for
// the record topic's consumer.
func TestARecordMessageNeverReceivedAfterAPingComesBackSoon(t *testing.T) {
	t.Parallel()
	bubble.Test(t, func(t *testing.T) {
		var r *Records
		t.Cleanup(func() {
			if r != nil {
				r.Stop()
			}
		})
		afterAPing(t, false, func(f *fakeLog, data string) {
			if r == nil {
				var err error
				if r, err = OpenRecords(f.client, f.topic, settings); err != nil {
					t.Fatal(err)
				}
			}
			if err := wait(t, r.Publish("gwa-"+data, FullRecord, []byte(data))); err != nil {
				t.Fatal(err)
			}
		}, func(ctx context.Context, f *fakeLog, sub string, got func(string)) error {
			return SubscribeRecords(f.client, sub, -1).Receive(ctx, func(_ context.Context, d *RecordDelivery) {
				d.Ack()
				got(string(d.Data))
			})
		})
	})
}

// TestARecordMessageNeverReceivedComesBackSoon: a message of the record
// topic the log sent on the staging consumer's stream, and the consumer
// never received, is held for no longer than ackExtension, and then comes
// back, not after the client library's default minute.
func TestARecordMessageNeverReceivedComesBackSoon(t *testing.T) {
	t.Parallel()
	bubble.Test(t, func(t *testing.T) {
		opt, lost := losing("record-0")
		f := newFakeLog(t, false, opt)
		r, err := OpenRecords(f.client, f.topic, settings)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Stop()
		if err := wait(t, r.Publish("gwa-0", FullRecord, []byte("record-0"))); err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 3*ackExtension)
		defer cancel()
		var got bool
		err = SubscribeRecords(f.client, f.sub, -1).Receive(ctx, func(_ context.Context, d *RecordDelivery) {
			got = true
			d.Ack()
			cancel()
		})
		if err != nil {
			t.Fatal(err)
		}
		if !lost.lost.Load() || !got {
			t.Fatalf("lost %v; delivered %v", lost.lost.Load(), got)
		}
	})
}

// TestARecordHeldPastMaxExtensionComesBack: a record a member holds and
// never acknowledges, as a member whose commits are wedged holds every
// record of its leases, is let go once maxExtension has passed, and the
// log delivers it again, not after the client library's default hour. The
// test shortens maxExtension; the record comes back once the deadline the
// library last asked for, ackExtension, has run out after it.
func TestARecordHeldPastMaxExtensionComesBack(t *testing.T) {
	if maxExtension > 5*time.Minute {
		t.Fatalf("maxExtension is %v: a wedged member holds its leases' keys that long", maxExtension)
	}
	bubble.Test(t, func(t *testing.T) {
		defer func(was time.Duration) { maxExtension = was }(maxExtension)
		maxExtension = 2 * time.Second
		f := newFakeLog(t, true)
		l := f.log(t)
		if err := wait(t, l.Publish("la", []byte("la#1"), nil)); err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), maxExtension+3*ackExtension)
		defer cancel()
		var deliveries atomic.Int32
		err := Subscribe(f.client, f.sub, -1).Receive(ctx, func(_ context.Context, d *Delivery) {
			if deliveries.Add(1) == 1 {
				return // held, as by a wedged commit loop
			}
			d.Ack()
			cancel()
		})
		if err != nil {
			t.Fatal(err)
		}
		if n := deliveries.Load(); n != 2 {
			t.Fatalf("a record held past maxExtension was delivered %d times", n)
		}
	})
}

// TestOnlyTheRecordThatComesAgainIsForgotten: and not another that was left of
// the same lease, which a stop has to give back.
func TestOnlyTheRecordThatComesAgainIsForgotten(t *testing.T) {
	first, second := &pubsub.Message{ID: "1", OrderingKey: "la"}, &pubsub.Message{ID: "2", OrderingKey: "la"}
	s := &Subscription{outstanding: map[*pubsub.Message]bool{first: true, second: true}}
	for _, m := range []*pubsub.Message{first, second} {
		s.left = append(s.left, leftRecord{msg: m, by: time.Now().Add(24 * time.Hour)})
	}
	s.dropLapsed("1")
	if !maps.Equal(s.outstanding, map[*pubsub.Message]bool{second: true}) || len(s.left) != 1 || s.left[0].msg != second {
		t.Fatalf("outstanding %v, left %v; want the second alone", s.outstanding, s.left)
	}
}

// TestARecordLeftToTheLogIsKeptOnce: a member that leaves a record each time
// that it comes keeps it until maxExtension has passed since, or until it
// comes again if that is sooner, as after a slow handler. It stops at once, and
// the next member gets the record. A minute of simulated time is never reached.
func TestARecordLeftToTheLogIsKeptOnce(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		defer func(was time.Duration) { maxExtension = was }(maxExtension)
		maxExtension = 2 * time.Second
		f := newFakeLog(t, true)
		l := f.log(t)
		publish := func(lease, data string) {
			if err := wait(t, l.Publish(lease, []byte(data), nil)); err != nil {
				t.Error(err)
			}
		}
		publish("la", "la#1")
		ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
		defer cancel()
		go func() {
			time.Sleep(2500 * time.Millisecond) // la#1 was left at 1 s, and is let go by 3 s
			publish("lb", "lb#1")
			time.Sleep(1500 * time.Millisecond)
			publish("lb", "lb#2")
		}()
		s := Subscribe(f.client, f.sub, -1)
		// The library waits for no handler, so what comes back at once is ours to
		// give back.
		s.sub.ReceiveSettings.ShutdownOptions.Timeout = -1
		handlers := []time.Duration{time.Second, 12 * time.Second, 0} // of la#1, each time
		var got []string
		var stopped time.Time
		err := s.Receive(ctx, func(_ context.Context, d *Delivery) {
			s.mu.Lock()
			got = append(got, fmt.Sprintf("%s %d %d", d.Data, len(s.outstanding), len(s.left)))
			s.mu.Unlock()
			if d.Lease != "la" {
				d.Ack()
				return
			}
			took := handlers[0]
			handlers = handlers[1:]
			time.Sleep(took)
			d.Leave()
			if len(handlers) == 0 {
				stopped = time.Now()
				cancel()
			}
		})
		// Each with how many are outstanding, itself among them, and how many left.
		if want := []string{"la#1 1 0", "lb#1 2 1", "lb#2 1 0", "la#1 1 0", "la#1 1 0"}; err != nil || !slices.Equal(got, want) {
			t.Fatalf("Receive: %v; got %q, want %q", err, got, want)
		}
		if took := time.Since(stopped); took != 0 || len(s.outstanding) != 0 || len(s.left) != 0 {
			t.Fatalf("stopped after %v, holding %d records, %d of them left to the log", took, len(s.outstanding), len(s.left))
		}
		if got := f.receive(t, 1, 40*time.Second, nil); !equal(got["la"], []string{"la#1"}) {
			t.Fatalf("the next member got %v", got)
		}
	})
}

// TestALapsedOrderedDeliveryRedeliversAndIgnoresLateAck holds an ordered
// delivery d1 unacked past maxExtension until redelivered as d2, calls late
// d1.Ack() after lapse, and then calls d2.Ack(). It verifies that ordered
// redelivery succeeds (later records on the same key stay behind d1 until
// acknowledged), that late d1.Ack() does not panic, block, or drop d2, and
// that a second Subscription member can claim the lapsed ordered key cleanly.
func TestALapsedOrderedDeliveryRedeliversAndIgnoresLateAck(t *testing.T) {
	if maxExtension > 5*time.Minute {
		t.Fatalf("maxExtension is %v: expected at most 5m", maxExtension)
	}
	defer func(was time.Duration) { maxExtension = was }(maxExtension)
	maxExtension = 2 * time.Second

	t.Run("same_member_late_ack_and_order", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			f := newFakeLog(t, true)
			l := f.log(t)
			if err := wait(t, l.Publish("la", []byte("la#1"), nil)); err != nil {
				t.Fatal(err)
			}
			if err := wait(t, l.Publish("la", []byte("la#2"), nil)); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), maxExtension+3*ackExtension)
			defer cancel()
			var (
				mu    sync.Mutex
				order []string
				d1    *Delivery
				d2    *Delivery
			)
			err := Subscribe(f.client, f.sub, -1).Receive(ctx, func(_ context.Context, d *Delivery) {
				mu.Lock()
				order = append(order, string(d.Data))
				switch len(order) {
				case 1:
					d1 = d
					mu.Unlock()
					return // held unacked past maxExtension
				case 2:
					d2 = d
					prev := d1
					mu.Unlock()
					// Late acknowledgement of the lapsed delivery after d2 arrived
					// must not panic, block, or prevent d2 from being handled/acked.
					prev.Ack()
					prev.Ack()
					d.Ack()
					return
				case 3:
					mu.Unlock()
					d.Ack()
					cancel()
					return
				default:
					mu.Unlock()
					d.Ack()
				}
			})
			if err != nil {
				t.Fatal(err)
			}
			mu.Lock()
			defer mu.Unlock()
			want := []string{"la#1", "la#1", "la#2"}
			if !slices.Equal(order, want) {
				t.Fatalf("delivery order = %v, want %v", order, want)
			}
			if d1 == nil || d2 == nil || d1 == d2 {
				t.Fatalf("expected distinct d1 and d2 deliveries, got d1=%p d2=%p", d1, d2)
			}
			if d1.ID != d2.ID {
				t.Fatalf("redelivered ID = %q, want %q", d2.ID, d1.ID)
			}
			if m := f.srv.Message(d1.ID); m == nil || m.Deliveries < 2 || m.Acks != 1 {
				t.Fatalf("la#1 server state = %+v, want deliveries>=2 acks=1", m)
			}
		})
	})

	t.Run("second_member_claims_lapsed_key", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var pulls atomic.Int32
			twoPulls := make(chan struct{})
			var twoOnce sync.Once
			opt := grpc.WithChainStreamInterceptor(func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn,
				method string, streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
				cs, err := streamer(ctx, desc, cc, method, opts...)
				if err == nil && strings.HasSuffix(method, "/StreamingPull") {
					if pulls.Add(1) >= 2 {
						twoOnce.Do(func() { close(twoPulls) })
					}
				}
				return cs, err
			})
			f := newFakeLog(t, true, opt)
			l := f.log(t)
			if err := wait(t, l.Publish("lb", []byte("lb#1"), nil)); err != nil {
				t.Fatal(err)
			}

			sub1 := Subscribe(f.client, f.sub, -1)
			sub1.sub.ReceiveSettings.NumGoroutines = 1
			ctx1, cancel1 := context.WithTimeout(context.Background(), maxExtension+4*ackExtension)
			gotD1 := make(chan *Delivery, 1)
			var sub1Count atomic.Int32
			err1 := make(chan error, 1)
			err1Done := make(chan struct{})
			go func() {
				defer close(err1Done)
				err1 <- sub1.Receive(ctx1, func(_ context.Context, d *Delivery) {
					if sub1Count.Add(1) == 1 {
						gotD1 <- d
						return // hold unacked past maxExtension while staying connected
					}
					d.Ack()
				})
			}()
			defer func() { <-err1Done }()
			defer cancel1()

			var d1 *Delivery
			select {
			case d1 = <-gotD1:
			case <-time.After(5 * time.Second):
				t.Fatal("first member did not receive lb#1")
			}
			if string(d1.Data) != "lb#1" {
				t.Fatalf("first member got %q, want lb#1", d1.Data)
			}

			// Join a second Subscription member before d1's ack deadline lapses.
			// Because pstest sets streamIndex to the stream after sub1's single
			// stream, the lapsed message routes to sub2 while sub1 still holds d1.
			sub2 := Subscribe(f.client, f.sub, -1)
			sub2.sub.ReceiveSettings.NumGoroutines = 1
			ctx2, cancel2 := context.WithTimeout(context.Background(), maxExtension+4*ackExtension)
			gotD2 := make(chan *Delivery, 1)
			gotNext := make(chan *Delivery, 1)
			err2 := make(chan error, 1)
			err2Done := make(chan struct{})
			go func() {
				defer close(err2Done)
				err2 <- sub2.Receive(ctx2, func(_ context.Context, d *Delivery) {
					switch string(d.Data) {
					case "lb#1":
						select {
						case gotD2 <- d:
						default:
							d.Ack()
						}
					case "lb#2":
						gotNext <- d
						d.Ack()
						cancel2()
					default:
						d.Ack()
					}
				})
			}()
			defer func() { <-err2Done }()
			defer cancel2()

			select {
			case <-twoPulls:
			case <-time.After(5 * time.Second):
				t.Fatal("second member did not open StreamingPull")
			}

			var d2 *Delivery
			select {
			case d2 = <-gotD2:
			case <-time.After(maxExtension + 3*ackExtension):
				t.Fatalf("second member did not claim lapsed lb#1 (sub1 count=%d)", sub1Count.Load())
			}
			if d2.ID != d1.ID {
				t.Fatalf("second member ID = %q, want %q", d2.ID, d1.ID)
			}
			// Late d1.Ack() on sub1's lapsed delivery while sub1 is still running,
			// followed by d2.Ack() on sub2.
			d1.Ack()
			d2.Ack()
			began1 := time.Now()
			cancel1()
			synctest.Wait()
			select {
			case err := <-err1:
				if err != nil {
					t.Fatalf("first member Receive: %v", err)
				}
			default:
				t.Fatal("first member Receive did not stop")
			}
			if took := time.Since(began1); took != 0 {
				t.Fatalf("first member Receive stopped after %v, want 0", took)
			}
			if sub1Count.Load() != 1 {
				t.Fatalf("first member received %d deliveries, want 1", sub1Count.Load())
			}
			if err := wait(t, l.Publish("lb", []byte("lb#2"), nil)); err != nil {
				t.Fatal(err)
			}
			select {
			case dNext := <-gotNext:
				if string(dNext.Data) != "lb#2" {
					t.Fatalf("next delivery = %q, want lb#2", dNext.Data)
				}
			case <-time.After(10 * time.Second):
				t.Fatal("second member did not receive lb#2 after claiming key")
			}
			began2 := time.Now()
			synctest.Wait()
			select {
			case err := <-err2:
				if err != nil {
					t.Fatalf("second member Receive: %v", err)
				}
			default:
				t.Fatal("second member Receive did not stop")
			}
			if took := time.Since(began2); took != 0 {
				t.Fatalf("second member Receive stopped after %v, want 0", took)
			}
			if m := f.srv.Message(d1.ID); m == nil || m.Deliveries != 2 || m.Acks != 1 {
				t.Fatalf("lb#1 server state = %+v, want deliveries=2 acks=1", m)
			}
		})
	})
}

// TestPublishAndReceiveOverTCP keeps one end-to-end gRPC and Pub/Sub transport
// check over a real TCP loopback socket outside synctest.
func TestPublishAndReceiveOverTCP(t *testing.T) {
	// Each call below has a minute, which a passing test never nears. A call
	// that holds on past its context is ended here.
	guard := time.AfterFunc(2*time.Minute, func() { panic(t.Name() + " is not over after two minutes") })
	t.Cleanup(func() { guard.Stop() })
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	srv := pstest.NewServerWithAddress("127.0.0.1:0")
	t.Cleanup(func() { _ = srv.Close() })
	conn, err := grpc.NewClient(srv.Addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	client, err := pubsub.NewClient(ctx, "spike", option.WithGRPCConn(conn))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	const (
		topic = "projects/spike/topics/settle-log-tcp"
		sub   = "projects/spike/subscriptions/auditor-tcp"
	)
	if _, err := client.TopicAdminClient.CreateTopic(ctx, &pubsubpb.Topic{Name: topic}); err != nil {
		t.Fatal(err)
	}
	if _, err := client.SubscriptionAdminClient.CreateSubscription(ctx, &pubsubpb.Subscription{
		Name: sub, Topic: topic, EnableMessageOrdering: true, AckDeadlineSeconds: 10,
	}); err != nil {
		t.Fatal(err)
	}
	l, err := OpenLog(client, topic, Settings{Deadline: time.Minute})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(l.Stop)
	if _, err := l.Publish("la", []byte("la#1"), nil).Wait(ctx); err != nil {
		t.Fatal(err)
	}
	var (
		mu   sync.Mutex
		got  string
		once sync.Once
	)
	err = Subscribe(client, sub, -1).Receive(ctx, func(_ context.Context, d *Delivery) {
		once.Do(func() {
			mu.Lock()
			got = string(d.Data)
			mu.Unlock()
			d.Ack()
			cancel()
		})
	})
	mu.Lock()
	defer mu.Unlock()
	if err != nil || got != "la#1" {
		t.Fatalf("tcp receive: got %q, err %v", got, err)
	}
}
