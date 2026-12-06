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
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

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
// journald. entered is signalled as each line starts to wait.
type heldLog struct {
	gate    chan struct{}
	once    sync.Once
	entered chan struct{}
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
	case <-time.After(10 * time.Second):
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
	h, _ := baseDecide(t)
	dp := h.edge.decider
	snap := goldenSnapshot(t, h)
	held := newHeldLog(t)
	dp.choices.logf = held.logf
	// The first line holds the writer, so every decision below is queued
	// before any of them is read.
	within(t, 10*time.Second, "the first hand-off", func() {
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
	within(t, 10*time.Second, "hand-offs to a stalled writer", func() {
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
}

// TestTheProviderChoiceQueueDropsWhenFull: with the writer stalled on its
// log, and the cap out of the way, providerChoiceQueue events wait for it
// and every one past them is dropped at once (queue full), the offer never
// waiting; released, the writer writes the line it held and those queued.
func TestTheProviderChoiceQueueDropsWhenFull(t *testing.T) {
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
	within(t, 10*time.Second, "offers to a stalled writer", func() {
		for range providerChoiceQueue + 5 {
			got[dp.choices.offer(d, "gen")]++
		}
	})
	if !maps.Equal(got, map[string]int{"": providerChoiceQueue, ProviderChoiceQueueFull: 5}) {
		t.Fatalf("offers with the writer stalled: %v", got)
	}
	held.release()
	dp.choices.pending.Wait()
	if n := len(held.all()); n != 1+providerChoiceQueue {
		t.Fatalf("%d lines written, want the held one and the %d queued", n, providerChoiceQueue)
	}
}

// TestAStalledProviderChoiceLogNeverHoldsADecide: with the provider-choice
// writer stalled on its log for good, every request the decide path answers
// is still answered 200, none waiting on the log; the lines past the
// writer's queue are dropped and counted queue_full in the period's decide
// line. At shutdown WaitDecide, once the log moves, writes every line still
// queued before the last decide line, and ends the writer; an answer after
// it is dropped and counted, and starts nothing.
func TestAStalledProviderChoiceLogNeverHoldsADecide(t *testing.T) {
	h, c := baseDecide(t)
	dp := h.edge.decider
	held := newHeldLog(t)
	dp.choices.logf = held.logf
	// The cap out of the way, so every drop is the queue's.
	dp.choices.rate, dp.choices.burst = 1e9, 1e9
	serve := func() int {
		rec := httptest.NewRecorder()
		h.edge.ServeHTTP(rec, request(c, context.Background()))
		return rec.Code
	}
	first := 0
	within(t, 10*time.Second, "the first request", func() { first = serve() })
	if first != http.StatusOK {
		t.Fatalf("the first request: %d", first)
	}
	held.awaitEntered(t)
	const more = 3 * providerChoiceQueue
	codes := map[int]int{}
	within(t, 30*time.Second, "requests with the provider-choice log stalled", func() {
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
	want := fmt.Sprintf(` provider_choice_dropped={"queue_full":%d}`, more-providerChoiceQueue)
	if lines := decideLines(h.logs); len(lines) != 1 || !strings.HasSuffix(lines[0], want) {
		t.Fatalf("the period's lines: %q\nwant one ending %s", lines, want)
	}
	held.release()
	within(t, 30*time.Second, "WaitDecide", h.edge.WaitDecide)
	if n := len(held.all()); n != 1+providerChoiceQueue {
		t.Fatalf("%d lines written at shutdown, want the held one and the %d queued", n, providerChoiceQueue)
	}
	select {
	case <-dp.choices.done:
	default:
		t.Fatal("the writer outlived WaitDecide")
	}
	if code := serve(); code != http.StatusOK {
		t.Fatalf("an answer after WaitDecide: %d", code)
	}
	if got := h.edge.DecideCounts().ProviderChoiceDropped[ProviderChoiceQueueFull]; got != more-providerChoiceQueue+1 {
		t.Fatalf("an answer after WaitDecide counted %d queue_full", got)
	}
}

// TestTheDecideLineCountsProviderChoiceDrops: the period's decide line
// counts the 200s whose provider-choice line the cap dropped, last on the
// line, reads back as DecideCounts names them, and the next period's line
// starts again from none ({}).
func TestTheDecideLineCountsProviderChoiceDrops(t *testing.T) {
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
// starts no writer, and WaitDecide ends it at once.
func TestNoProviderChoiceWriterWithoutAnAnswer(t *testing.T) {
	h, _ := baseDecide(t)
	within(t, 10*time.Second, "WaitDecide", h.edge.WaitDecide)
	if h.edge.decider.choices.started {
		t.Fatal("a writer started with no answer")
	}
}
