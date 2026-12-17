package edge

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwauth"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
)

func TestProviderChoiceSharedContract(t *testing.T) {
	b, err := os.ReadFile("../../testdata/provider_choice.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct{ Raw, Top, Expected json.RawMessage }
	if err := json.Unmarshal(b, &cases); err != nil {
		t.Fatal(err)
	}
	known := func(s string) bool { return s == "venice" || s == "chutes" || s == "google" || s == "vertex-ai" }
	for _, c := range cases {
		b, err := json.Marshal(providerChoice(c.Raw, c.Top, known))
		if err != nil {
			t.Fatal(err)
		}
		var got, want any
		if err := json.Unmarshal(b, &got); err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(c.Expected, &want); err != nil {
			t.Fatal(err)
		}
		if !reflect.DeepEqual(got, want) {
			t.Errorf("got %s, want %s", b, c.Expected)
		}
	}
	if got := providerChoice(json.RawMessage(`{"only":"`+strings.Repeat("a", 8300)+`"}`), nil, known); got["projection_unavailable"] != true {
		t.Fatal("oversize projection indistinguishable from no pin")
	}
}

// heldLog is a log whose every line waits for release: a writer stalled on
// journald. entered is signalled as each line starts to wait. A line
// written is kept, and when out is set also written to out, the log a test
// reads the edge's other lines from, so the two are one sequence.
type heldLog struct {
	gate    chan struct{}
	once    sync.Once
	entered chan struct{}
	out     *logLines
	mu      sync.Mutex
	lines   []string
}

// newHeldLog is a held log, released at the test's end at the latest, ahead
// of the cleanups registered before it (WaitDecide's drain waits for it).
func newHeldLog(t *testing.T) *heldLog {
	l := &heldLog{gate: make(chan struct{}), entered: make(chan struct{}, 1024)}
	t.Cleanup(l.release)
	return l
}

func (l *heldLog) logf(format string, args ...any) {
	select {
	case l.entered <- struct{}{}:
	default:
	}
	<-l.gate
	l.mu.Lock()
	defer l.mu.Unlock()
	l.lines = append(l.lines, fmt.Sprintf(format, args...))
	if l.out != nil {
		l.out.logf(format, args...)
	}
}

func (l *heldLog) release() { l.once.Do(func() { close(l.gate) }) }

func (l *heldLog) all() []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return slices.Clone(l.lines)
}

// awaitEntered waits until a line has started to wait on the log.
func (l *heldLog) awaitEntered(t *testing.T) {
	t.Helper()
	select {
	case <-l.entered:
	case <-time.After(time.Minute):
		t.Fatal("the writer never reached the log")
	}
}

// within runs f, failing the test if it has not returned after d: a call
// that waits on a stalled log fails rather than hangs.
func within(t *testing.T, d time.Duration, what string, f func()) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		defer close(done)
		f()
	}()
	select {
	case <-done:
	case <-time.After(d):
		t.Fatalf("%s: still waiting after %v", what, d)
	}
}

// atNoCost runs f in a bubble and requires that no time passed: code that
// waits first, however briefly, fails. The minute is the limit for a hang.
func atNoCost(t *testing.T, what string, f func()) {
	t.Helper()
	began := time.Now()
	within(t, time.Minute, what, f)
	if took := time.Since(began); took != 0 {
		t.Fatalf("%s took %v", what, took)
	}
}

// stillHeld requires that nothing comes on c in an hour of a bubble's time,
// so a wait that gives up after any lesser time fails.
func stillHeld[T any](t *testing.T, c <-chan T, what string) {
	t.Helper()
	time.Sleep(time.Hour)
	synctest.Wait()
	select {
	case v := <-c:
		t.Fatalf("%s: %v", what, v)
	default:
	}
}

// atOnce receives what c has once the bubble's goroutines are at rest, with
// no time passing.
func atOnce[T any](t *testing.T, c <-chan T, otherwise string) T {
	t.Helper()
	synctest.Wait()
	select {
	case v := <-c:
		return v
	default:
		t.Fatal(otherwise)
	}
	panic("unreachable")
}

// choiceDecision is a decision as the provider-choice line reads one: its
// candidates' providers, the body's provider object, top-level
// allow_fallbacks and models list ("" and nil absent), and the snapshot.
func choiceDecision(snap *routingsnapshot.Snapshot, provider, top string, models []string,
	providers ...string) *Decision {
	d := &Decision{Snapshot: snap}
	for _, p := range providers {
		d.Input.Candidates = append(d.Input.Candidates, gwauth.Candidate{Provider: p})
	}
	if provider != "" {
		d.Routing.Provider = json.RawMessage(provider)
	}
	if top != "" {
		d.Routing.AllowFallbacks = json.RawMessage(top)
	}
	d.Routing.Models = models
	return d
}

// goldenSnapshot is the snapshot the decide edge h answers from.
func goldenSnapshot(t *testing.T, h *decideEdge) *routingsnapshot.Snapshot {
	t.Helper()
	held := h.edge.poller.snapshot()
	if held == nil {
		t.Fatal("no snapshot held")
	}
	return held.snapshot
}

// TestTheProviderChoiceLinesAreUnchanged: handed off to the writer, each
// line is byte for byte the line the decide path wrote on the answer's
// goroutine before the hand-off (these lines are that code's, recorded
// over the same decisions), and what docs/runbooks/provider-choice.md
// reads: a provider object past the projection's bound, an allow_fallbacks
// that is neither true nor false, and models lists past their bounds or of
// unknown models read as they did. The writer reads copies: with it
// stalled, every buffer of the decisions is overwritten after the hand-off
// and before their lines are written, and no line changes. An answer with
// no candidates or no snapshot has no line, and is not counted dropped.
func TestTheProviderChoiceLinesAreUnchanged(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, _ := baseDecide(t)
		dp := h.edge.decider
		snap := goldenSnapshot(t, h)
		held := newHeldLog(t)
		dp.choices.logf = held.logf
		// The first line holds the writer, so every decision below is queued
		// before any of them is read.
		within(t, time.Minute, "the first hand-off", func() {
			dp.recordProviderChoice(choiceDecision(snap, "", "", nil, "zai"), "gen-hold")
		})
		decisions := []*Decision{
			choiceDecision(snap, `{"only":["Chutes"],"order":"zai, Together","ignore":[],"allow_fallbacks":false,`+
				`"zdr":true,"sort":{"by":"latency"},"max_price":{"prompt":1},"data_collection":"deny"}`,
				`true`, []string{"z-ai/glm-5.3", "deepseek/deepseek-v4-flash"}, "chutes", "zai", "chutes"),
			choiceDecision(snap, `{"only":"`+strings.Repeat("a", 9000)+`"}`, `"yes"`,
				slices.Repeat([]string{"z-ai/glm-5.3"}, 33), "deepinfra"),
			choiceDecision(snap, "", `false`, nil, "kimi"),
			choiceDecision(snap, `{"only":["not-a-provider"]}`, "", []string{"z-ai/glm-5.3", "unknown/model"}, "zai",
				"tencent"),
			choiceDecision(snap, "", "", []string{strings.Repeat("m", 193)}, "zai"),
			choiceDecision(snap, `{}`, `"false"`, []string{}, "zai"),
			choiceDecision(snap, `{"order":["google","ai-studio"]}`, "", nil, "google-ai-studio"),
		}
		within(t, time.Minute, "hand-offs to a stalled writer", func() {
			for i, d := range decisions {
				dp.recordProviderChoice(d, fmt.Sprintf("gen-%d", i))
			}
			dp.recordProviderChoice(choiceDecision(snap, "", "", nil), "gen-none")
			dp.recordProviderChoice(choiceDecision(nil, "", "", nil, "zai"), "gen-nosnap")
		})
		for _, d := range decisions {
			for _, raw := range []json.RawMessage{d.Routing.Provider, d.Routing.AllowFallbacks} {
				for i := range raw {
					raw[i] = 'x'
				}
			}
			for i := range d.Routing.Models {
				d.Routing.Models[i] = "scribbled/model"
			}
			for i := range d.Input.Candidates {
				d.Input.Candidates[i].Provider = "scribbled"
			}
		}
		held.release()
		dp.choices.pending.Wait()
		want := []string{
			`gateway.provider_choice {"eligible_providers":1,"generation_id":"gen-hold","params":{},"primary":"zai","source":"go","v":1}`,
			`gateway.provider_choice {"eligible_providers":2,"generation_id":"gen-0","params":{"allow_fallbacks":false,"data_collection":"deny","ignore":[],"models":["z-ai/glm-5.3","deepseek/deepseek-v4-flash"],"only":["chutes"],"order":["zai","together"],"other_filters_present":["max_price"],"sort":{"by":"latency"},"top_level_allow_fallbacks":true,"zdr":true},"primary":"chutes","source":"go","v":1}`,
			`gateway.provider_choice {"eligible_providers":1,"generation_id":"gen-1","params":{"models":"unrecorded","projection_unavailable":true},"primary":"deepinfra","source":"go","v":1}`,
			`gateway.provider_choice {"eligible_providers":1,"generation_id":"gen-2","params":{"top_level_allow_fallbacks":false},"primary":"kimi","source":"go","v":1}`,
			`gateway.provider_choice {"eligible_providers":2,"generation_id":"gen-3","params":{"models":"unrecorded","only":"unrecorded"},"primary":"zai","source":"go","v":1}`,
			`gateway.provider_choice {"eligible_providers":1,"generation_id":"gen-4","params":{"models":"unrecorded"},"primary":"zai","source":"go","v":1}`,
			`gateway.provider_choice {"eligible_providers":1,"generation_id":"gen-5","params":{"models":[]},"primary":"zai","source":"go","v":1}`,
			`gateway.provider_choice {"eligible_providers":1,"generation_id":"gen-6","params":{"order":["google","ai-studio"]},"primary":"google-ai-studio","source":"go","v":1}`,
		}
		if got := held.all(); !slices.Equal(got, want) {
			t.Fatalf("the lines:\n%s\nwant:\n%s", strings.Join(got, "\n"), strings.Join(want, "\n"))
		}
		if dropped := h.edge.DecideCounts().ProviderChoiceDropped; len(dropped) != 0 {
			t.Fatalf("dropped %v", dropped)
		}
	})
}

// TestTheProviderChoiceLinesAreCapped: the node's lines are a token bucket
// of ProviderChoiceBurst, refilled at ProviderChoiceRate a second: a burst
// past it at one instant is dropped over the cap, a tenth of a second
// refills two lines, a long quiet refills no more than the burst, and
// neither do refills of a bucket already nearly full. Only the lines let
// through are written.
func TestTheProviderChoiceLinesAreCapped(t *testing.T) {
	if ProviderChoiceRate != 20 || ProviderChoiceBurst != 20 || providerChoiceQueue != 40 {
		t.Fatalf("the cap is %d a second, a burst of %d, a queue of %d: this test and "+
			"docs/runbooks/provider-choice.md were written for 20, 20 and 40", ProviderChoiceRate,
			ProviderChoiceBurst, providerChoiceQueue)
	}
	bubble.Test(t, func(t *testing.T) {
		h, _ := baseDecide(t)
		dp := h.edge.decider
		snap := goldenSnapshot(t, h)
		logs := &logLines{}
		dp.choices.logf = logs.logf
		at := time.Unix(1_700_000_000, 0)
		dp.choices.now = func() time.Time { return at }
		offer := func(n int) map[string]int {
			got := map[string]int{}
			for range n {
				got[dp.choices.offer(choiceDecision(snap, "", "", nil, "zai"), "gen")]++
			}
			dp.choices.pending.Wait()
			return got
		}
		if got := offer(ProviderChoiceBurst + 5); !maps.Equal(got, map[string]int{"": ProviderChoiceBurst,
			ProviderChoiceOverCap: 5}) {
			t.Fatalf("a burst at one instant: %v", got)
		}
		at = at.Add(100 * time.Millisecond)
		if got := offer(3); !maps.Equal(got, map[string]int{"": 2, ProviderChoiceOverCap: 1}) {
			t.Fatalf("a tenth of a second later: %v", got)
		}
		at = at.Add(time.Hour)
		if got := offer(ProviderChoiceBurst + 1); !maps.Equal(got, map[string]int{"": ProviderChoiceBurst,
			ProviderChoiceOverCap: 1}) {
			t.Fatalf("an hour later: %v", got)
		}
		// Refilled while nearly full, the bucket still holds no more than the
		// burst: one line a half second, each refilling ten, leaves the burst
		// less the one just taken.
		at = at.Add(time.Hour)
		for range 3 {
			if got := offer(1); !maps.Equal(got, map[string]int{"": 1}) {
				t.Fatalf("one line with the bucket full: %v", got)
			}
			at = at.Add(500 * time.Millisecond)
		}
		at = at.Add(-500 * time.Millisecond)
		if got := offer(ProviderChoiceBurst + 1); !maps.Equal(got, map[string]int{"": ProviderChoiceBurst - 1,
			ProviderChoiceOverCap: 2}) {
			t.Fatalf("a burst after refills of a full bucket: %v", got)
		}
		if n := strings.Count(logs.all(), "gateway.provider_choice "); n != 3*ProviderChoiceBurst+4 {
			t.Fatalf("%d lines written", n)
		}
	})
}

// TestTheProviderChoiceQueueDropsWhenFull: with the writer stalled on its
// log, and the cap out of the way, providerChoiceQueue events wait for it
// and every one past them is dropped at once (queue full), the offer never
// waiting; with the cap back, the offers past it are counted over the cap,
// not as the stall's; released, the writer writes the line it held and
// those queued.
func TestTheProviderChoiceQueueDropsWhenFull(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, _ := baseDecide(t)
		dp := h.edge.decider
		snap := goldenSnapshot(t, h)
		held := newHeldLog(t)
		dp.choices.logf = held.logf
		dp.choices.rate, dp.choices.burst = 1e9, 1e9
		d := choiceDecision(snap, "", "", nil, "zai")
		if got := dp.choices.offer(d, "gen"); got != "" {
			t.Fatalf("the first offer: %q", got)
		}
		held.awaitEntered(t)
		got := map[string]int{}
		within(t, time.Minute, "offers to a stalled writer", func() {
			for range providerChoiceQueue + 5 {
				got[dp.choices.offer(d, "gen")]++
			}
		})
		if !maps.Equal(got, map[string]int{"": providerChoiceQueue, ProviderChoiceQueueFull: 5}) {
			t.Fatalf("offers with the writer stalled: %v", got)
		}
		// With the cap back, the queue still full: an offer takes its token
		// before it looks for a slot, so only the burst counts as the stall's
		// loss (queue_full) and the rest is counted over the cap.
		dp.choices.rate, dp.choices.burst = ProviderChoiceRate, ProviderChoiceBurst
		at := time.Now().Add(time.Hour)
		dp.choices.now = func() time.Time { return at }
		got = map[string]int{}
		within(t, time.Minute, "capped offers to a stalled writer", func() {
			for range ProviderChoiceBurst + 5 {
				got[dp.choices.offer(d, "gen")]++
			}
		})
		if !maps.Equal(got, map[string]int{ProviderChoiceQueueFull: ProviderChoiceBurst, ProviderChoiceOverCap: 5}) {
			t.Fatalf("capped offers with the writer stalled: %v", got)
		}
		held.release()
		dp.choices.pending.Wait()
		if n := len(held.all()); n != 1+providerChoiceQueue {
			t.Fatalf("%d lines written, want the held one and the %d queued", n, providerChoiceQueue)
		}
	})
}

// TestAStalledProviderChoiceLogNeverHoldsADecide: with the provider-choice
// writer stalled on its log for good, every request the decide path answers
// is still answered 200, none waiting on the log; the lines past the
// writer's queue are dropped and counted queue_full in the period's decide
// line. At shutdown WaitDecide waits while the log is held; once it moves,
// every line still queued is written, all of them after the period's line
// and before the last decide line (one sequence, the edge's log), then the
// writer has ended; an answer after it is dropped and counted.
func TestAStalledProviderChoiceLogNeverHoldsADecide(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		dp := h.edge.decider
		held := newHeldLog(t)
		held.out = h.logs
		dp.choices.logf = held.logf
		// The cap out of the way, so every drop is the queue's.
		dp.choices.rate, dp.choices.burst = 1e9, 1e9
		serve := func() int {
			rec := httptest.NewRecorder()
			h.edge.ServeHTTP(rec, request(c, context.Background()))
			return rec.Code
		}
		first := 0
		atNoCost(t, "the first request", func() { first = serve() })
		if first != http.StatusOK {
			t.Fatalf("the first request: %d", first)
		}
		held.awaitEntered(t)
		const more = 3 * providerChoiceQueue
		codes := map[int]int{}
		atNoCost(t, "requests with the provider-choice log stalled", func() {
			for range more {
				codes[serve()]++
			}
		})
		if !maps.Equal(codes, map[int]int{http.StatusOK: more}) {
			t.Fatalf("the answers with the log stalled: %v", codes)
		}
		counts := h.edge.DecideCounts()
		if counts.Answered != 1+more ||
			!maps.Equal(counts.ProviderChoiceDropped, map[string]int64{ProviderChoiceQueueFull: more - providerChoiceQueue}) {
			t.Fatalf("answered %d, provider-choice lines dropped %v", counts.Answered, counts.ProviderChoiceDropped)
		}
		if n := len(held.all()); n != 0 {
			t.Fatalf("%d lines written through a stalled log", n)
		}
		dp.flush()
		stopped := make(chan struct{})
		go func() {
			h.edge.WaitDecide()
			close(stopped)
		}()
		stillHeld(t, stopped, "WaitDecide returned with the writer held and lines queued")
		held.release()
		atOnce(t, stopped, "WaitDecide did not return once the log moved")
		select {
		case <-dp.choices.done:
		default:
			t.Fatal("the writer outlived WaitDecide")
		}
		// The edge's log, in order: the period's decide line, the held line and
		// the queued ones, then WaitDecide's last decide line.
		var kinds []string
		for _, l := range strings.Split(h.logs.all(), "\n") {
			switch {
			case strings.HasPrefix(l, "gateway.provider_choice "):
				kinds = append(kinds, "choice")
			case strings.HasPrefix(l, "fastpath edge decide: "):
				kinds = append(kinds, l)
			}
		}
		periodLine := fmt.Sprintf(` provider_choice_dropped={"queue_full":%d}`, more-providerChoiceQueue)
		if len(kinds) != providerChoiceQueue+3 || !strings.HasSuffix(kinds[0], periodLine) ||
			slices.ContainsFunc(kinds[1:len(kinds)-1], func(k string) bool { return k != "choice" }) ||
			!strings.HasSuffix(kinds[len(kinds)-1], ` provider_choice_dropped={}`) {
			t.Fatalf("the edge's log: %q\nwant the period's line ending%s, %d provider-choice lines, then the last "+
				"decide line", kinds, periodLine, providerChoiceQueue+1)
		}
		if code := serve(); code != http.StatusOK {
			t.Fatalf("an answer after WaitDecide: %d", code)
		}
		if got := h.edge.DecideCounts().ProviderChoiceDropped[ProviderChoiceQueueFull]; got != more-providerChoiceQueue+1 {
			t.Fatalf("an answer after WaitDecide counted %d queue_full", got)
		}
	})
}

// TestEveryProviderChoiceStopWaitsForTheDrain: two WaitDecides at once,
// with the writer held and lines queued: neither returns while the log is
// held, and each returns only once every queued line is written.
func TestEveryProviderChoiceStopWaitsForTheDrain(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		dp := h.edge.decider
		snap := goldenSnapshot(t, h)
		held := newHeldLog(t)
		dp.choices.logf = held.logf
		d := choiceDecision(snap, "", "", nil, "zai")
		for range 5 {
			if got := dp.choices.offer(d, "gen"); got != "" {
				t.Fatalf("offer: %q", got)
			}
		}
		held.awaitEntered(t)
		written := make(chan int, 2)
		wait := func() {
			h.edge.WaitDecide()
			written <- len(held.all())
		}
		go wait()
		// The second starts once the first has begun the stop.
		synctest.Wait()
		dp.choices.mu.Lock()
		stopping := dp.choices.stopped
		dp.choices.mu.Unlock()
		if !stopping {
			t.Fatal("the first WaitDecide never began the stop")
		}
		go wait()
		stillHeld(t, written, "a WaitDecide returned with the writer held, so many lines written")
		held.release()
		for range 2 {
			if n := atOnce(t, written, "a WaitDecide did not return once the log moved"); n != 5 {
				t.Fatalf("a WaitDecide returned with %d of the 5 lines written", n)
			}
		}
	})
}

// TestADroppedProviderChoiceIsNeverCopied: an event is copied only once the
// cap and the queue have both taken it, and never under the hand-off's
// lock: a drop over the cap, or with every slot taken behind a stalled
// writer, copies nothing.
func TestADroppedProviderChoiceIsNeverCopied(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, _ := baseDecide(t)
		dp := h.edge.decider
		snap := goldenSnapshot(t, h)
		held := newHeldLog(t)
		dp.choices.logf = held.logf
		copies := 0
		dp.choices.eventOf = func(d *Decision, generationID string) providerChoiceEvent {
			copies++
			if !dp.choices.mu.TryLock() {
				t.Error("the event is copied under the hand-off's lock")
			} else {
				dp.choices.mu.Unlock()
			}
			return providerChoiceEventOf(d, generationID)
		}
		d := choiceDecision(snap, `{"only":["chutes"]}`, `true`, []string{"z-ai/glm-5.3"}, "zai", "chutes")
		at := time.Unix(1_700_000_000, 0)
		dp.choices.now = func() time.Time { return at }
		got := map[string]int{}
		for range ProviderChoiceBurst + 3 {
			got[dp.choices.offer(d, "gen")]++
		}
		if !maps.Equal(got, map[string]int{"": ProviderChoiceBurst, ProviderChoiceOverCap: 3}) || copies != ProviderChoiceBurst {
			t.Fatalf("over the cap: %v, %d copies", got, copies)
		}
		held.awaitEntered(t)
		// The cap out of the way: the queue's slots fill behind the held writer.
		dp.choices.rate, dp.choices.burst = 1e9, 1e9
		at = at.Add(time.Hour)
		got = map[string]int{}
		for range providerChoiceQueue {
			got[dp.choices.offer(d, "gen")]++
		}
		// The writer holds one line; the queue held the burst's others.
		room := providerChoiceQueue - (ProviderChoiceBurst - 1)
		if !maps.Equal(got, map[string]int{"": room, ProviderChoiceQueueFull: providerChoiceQueue - room}) ||
			copies != ProviderChoiceBurst+room {
			t.Fatalf("with the queue filling: %v, %d copies", got, copies)
		}
		held.release()
		dp.choices.pending.Wait()
		if n := len(held.all()); n != copies {
			t.Fatalf("%d lines written of %d copied", n, copies)
		}
	})
}

// TestAnOfferCopyingAtTheStopIsStillWritten: an offer that has its slot
// and is still copying its event when the stop begins is waited for: the
// stop does not close the queue under it, and its line is written before
// the stop returns.
func TestAnOfferCopyingAtTheStopIsStillWritten(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		dp := h.edge.decider
		snap := goldenSnapshot(t, h)
		logs := &logLines{}
		dp.choices.logf = logs.logf
		copying, resume := make(chan struct{}), make(chan struct{})
		// Released at the test's end at the latest, ahead of WaitDecide's
		// cleanup, which waits for the offer.
		resumed := sync.OnceFunc(func() { close(resume) })
		t.Cleanup(resumed)
		dp.choices.eventOf = func(d *Decision, generationID string) providerChoiceEvent {
			close(copying)
			<-resume
			return providerChoiceEventOf(d, generationID)
		}
		offered := make(chan string, 1)
		go func() { offered <- dp.choices.offer(choiceDecision(snap, "", "", nil, "zai"), "gen") }()
		select {
		case <-copying:
		case <-time.After(time.Minute):
			t.Fatal("the offer never copied")
		}
		stopped := make(chan struct{})
		go func() {
			dp.choices.stop()
			close(stopped)
		}()
		stillHeld(t, stopped, "the stop returned with an offer still copying into its slot")
		resumed()
		select {
		case got := <-offered:
			if got != "" {
				t.Fatalf("the offer: %q", got)
			}
		case <-time.After(time.Minute):
			t.Fatal("the offer never returned")
		}
		select {
		case <-stopped:
		case <-time.After(time.Minute):
			t.Fatal("the stop never returned")
		}
		if n := strings.Count(logs.all(), "gateway.provider_choice "); n != 1 {
			t.Fatalf("%d lines written", n)
		}
	})
}

// TestAProviderChoiceOfferNeverStrandsAnEventAtTheStop: offers racing the
// stop and a second stop beside it, over many rounds: no panic (no send on
// the closed queue), no stop left waiting, and every offer ends written or
// dropped, never both or neither. Each round first meets its drop, on the
// test's goroutine, so neither depends on how the race is scheduled: a
// capped round (a burst of 2 on a clock held still) drops its third offer
// over the cap, then refills its burst as the race starts; an uncapped round
// fills the queue behind a held writer and drops the offer past it with the
// queue full, then lets the writer go as the race starts. The race's offers
// then meet the cap or the queue, a slot, or the stop.
func TestAProviderChoiceOfferNeverStrandsAnEventAtTheStop(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, _ := baseDecide(t)
		snap := goldenSnapshot(t, h)
		d := choiceDecision(snap, `{"order":["zai"]}`, "", nil, "zai")
		const rounds, senders, each = 300, 8, 20
		for round := range rounds {
			capped := round%2 == 1
			var logged, dropped atomic.Int64
			var clock atomic.Int64
			gate, entered := make(chan struct{}), make(chan struct{}, 1)
			pc := newProviderChoices(func(string, ...any) {
				select {
				case entered <- struct{}{}:
				default:
				}
				<-gate
				logged.Add(1)
				runtime.Gosched()
			})
			pc.now = func() time.Time { return time.Unix(1_700_000_000, clock.Load()) }
			offers := 0
			offer := func() string {
				offers++
				got := pc.offer(d, "gen")
				if got != "" {
					dropped.Add(1)
				}
				return got
			}
			prelude := map[string]int{}
			if capped {
				pc.burst = 2
				for range 3 {
					prelude[offer()]++
				}
			} else {
				pc.rate, pc.burst = 1e9, 1e9
				prelude[offer()]++
				select {
				case <-entered:
				case <-time.After(time.Minute):
					t.Fatalf("round %d: the writer never reached the log", round)
				}
				for range providerChoiceQueue + 1 {
					prelude[offer()]++
				}
			}
			want := map[string]int{"": providerChoiceQueue + 1, ProviderChoiceQueueFull: 1}
			if capped {
				want = map[string]int{"": 2, ProviderChoiceOverCap: 1}
			}
			if !maps.Equal(prelude, want) {
				close(gate)
				pc.stop()
				t.Fatalf("round %d (capped %t): the prelude's offers %v, want %v", round, capped, prelude, want)
			}
			start := make(chan struct{})
			var wg sync.WaitGroup
			for range senders {
				wg.Add(1)
				go func() {
					defer wg.Done()
					<-start
					for range each {
						switch got := pc.offer(d, "gen"); got {
						case "":
						case ProviderChoiceOverCap, ProviderChoiceQueueFull:
							dropped.Add(1)
						default:
							t.Errorf("offer: %q", got)
						}
					}
				}()
			}
			for range 2 {
				wg.Add(1)
				go func() {
					defer wg.Done()
					<-start
					pc.stop()
				}()
			}
			done := make(chan struct{})
			go func() {
				// A second later the capped round's bucket holds its burst
				// again; the held writer goes.
				clock.Add(int64(time.Second))
				close(gate)
				close(start)
				wg.Wait()
				pc.stop()
				close(done)
			}()
			select {
			case <-done:
			case <-time.After(time.Minute):
				t.Fatalf("round %d: a stop or an offer still waits", round)
			}
			if total := int64(offers + senders*each); logged.Load()+dropped.Load() != total {
				t.Fatalf("round %d: %d written and %d dropped of %d", round, logged.Load(), dropped.Load(), total)
			}
		}
	})
}

// TestTheProviderChoiceBucketStartsFull: the first offer finds the bucket
// full whatever the clock reads, a zero time included, and with no refill
// at all (a rate of 0) the burst is still let through once.
func TestTheProviderChoiceBucketStartsFull(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, _ := baseDecide(t)
		snap := goldenSnapshot(t, h)
		d := choiceDecision(snap, "", "", nil, "zai")
		for name, configure := range map[string]func(pc *providerChoices){
			"a zero-time clock": func(pc *providerChoices) { pc.now = func() time.Time { return time.Time{} } },
			"a rate of 0": func(pc *providerChoices) {
				pc.rate, pc.now = 0, func() time.Time { return time.Unix(1, 0) }
			},
		} {
			logs := &logLines{}
			pc := newProviderChoices(logs.logf)
			configure(pc)
			got := map[string]int{}
			for range ProviderChoiceBurst + 1 {
				got[pc.offer(d, "gen")]++
			}
			pc.stop()
			if !maps.Equal(got, map[string]int{"": ProviderChoiceBurst, ProviderChoiceOverCap: 1}) ||
				strings.Count(logs.all(), "gateway.provider_choice ") != ProviderChoiceBurst {
				t.Errorf("%s: %v, lines %q", name, got, logs.all())
			}
		}
	})
}

// TestTheDecideLineCountsProviderChoiceDrops: the period's decide line
// counts the 200s whose provider-choice line the cap dropped, last on the
// line, reads back as DecideCounts names them, and the next period's line
// starts again from none ({}).
func TestTheDecideLineCountsProviderChoiceDrops(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		dp := h.edge.decider
		dp.choices.now = func() time.Time { return time.Unix(1_700_000_000, 0) }
		dp.choices.burst = 1
		for range 3 {
			if rec := h.send(t, c); rec.Code != http.StatusOK {
				t.Fatalf("answered %d", rec.Code)
			}
		}
		dp.flush()
		dp.flush()
		lines := decideLines(h.logs)
		if n := strings.Count(h.logs.all(), "gateway.provider_choice "); n != 1 || len(lines) != 2 ||
			!strings.HasSuffix(lines[0], ` caps={} provider_choice_dropped={"over_cap":2}`) ||
			!strings.HasSuffix(lines[1], ` caps={} provider_choice_dropped={}`) {
			t.Fatalf("%d provider-choice lines; the decide lines: %q", n, lines)
		}
		parsed := parsedLines(t, h.logs)
		want := map[string]int64{ProviderChoiceOverCap: 2}
		if len(parsed) != 2 || !maps.Equal(parsed[0].ByName["provider_choice_dropped"], want) ||
			len(parsed[1].ByName["provider_choice_dropped"]) != 0 ||
			!maps.Equal(h.edge.DecideCounts().ProviderChoiceDropped, want) {
			t.Fatalf("read back %+v, counted %v", parsed, h.edge.DecideCounts().ProviderChoiceDropped)
		}
	})
}

// decideLines are the decide path's period lines in logs.
func decideLines(logs *logLines) []string {
	var lines []string
	for _, l := range strings.Split(logs.all(), "\n") {
		if strings.Contains(l, "fastpath edge decide: ") {
			lines = append(lines, l)
		}
	}
	return lines
}

// TestNoProviderChoiceWriterWithoutAnAnswer: an edge that answers nothing
// starts no writer, and WaitDecide returns at once; an answer after it is
// dropped and counted, writes no line and starts no writer either.
func TestNoProviderChoiceWriterWithoutAnAnswer(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		h, c := baseDecide(t)
		within(t, time.Minute, "WaitDecide", h.edge.WaitDecide)
		if h.edge.decider.choices.started {
			t.Fatal("a writer started with no answer")
		}
		if rec := h.send(t, c); rec.Code != http.StatusOK {
			t.Fatalf("an answer after WaitDecide: %d", rec.Code)
		}
		dp := h.edge.decider
		dp.choices.mu.Lock()
		started := dp.choices.started
		dp.choices.mu.Unlock()
		if started || strings.Contains(h.logs.all(), "gateway.provider_choice ") ||
			!maps.Equal(h.edge.DecideCounts().ProviderChoiceDropped, map[string]int64{ProviderChoiceQueueFull: 1}) {
			t.Fatalf("after WaitDecide: started %t, dropped %v, lines %q", started,
				h.edge.DecideCounts().ProviderChoiceDropped, h.logs.all())
		}
	})
}
