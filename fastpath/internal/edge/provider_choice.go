package edge

import (
	"bytes"
	"encoding/json"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
)

// The provider-choice line (docs/runbooks/provider-choice.md): for a 200
// the decide path answers, one "gateway.provider_choice {...}" line of the
// request's inbound provider controls, projected to known values
// (providerChoice, held to Python's projection by
// testdata/provider_choice.json), with the answer's generation id, the key
// the runbook joins on.
//
// The answer's goroutine only hands the line's event off
// (decider.recordProviderChoice), and never waits: past the node's cap, or
// with the writer's queue full, the event is dropped and counted in the
// decide line (provider_choice_dropped, by ProviderChoiceOverCap and
// ProviderChoiceQueueFull), so a period's lines are a lower bound of its
// answers when that count is not empty. One writer goroutine, started with
// the first event, projects, marshals and logs each event in turn, so
// neither the projection nor a slow log (journald pushing back on the
// process's standard error) holds an answer. WaitDecide writes the events
// still queued and ends the writer, as FlushPasses does the pass lines.

const (
	// ProviderChoiceRate and ProviderChoiceBurst cap the node's
	// provider-choice lines: a token bucket of ProviderChoiceBurst lines,
	// refilled at ProviderChoiceRate a second, admits each line before it
	// is queued. journald drops every line of a unit past its rate limit
	// (by default 10000 in 30 s) until the 30 s are over, the alert lines
	// (service.writeAlertOf) and the period lines of the same journal
	// included. In any 30 s the bucket admits at most ProviderChoiceBurst +
	// 30*ProviderChoiceRate = 620 lines, whatever the node answers. The
	// writer can also write, in the same 30 s, the backlog a stalled log
	// left: at most providerChoiceQueue lines queued and the one it was
	// writing. So at most 661 of the 30 s's 10000, about 6.6%, are these
	// lines, and the rest is left to every other line, even at 1,000
	// answers a second (the rate the front door's P1 load runs reached,
	// docs/runbooks/fastpath-p1.md). The cap is far above the decide path's
	// steady rate, so it drops lines only in a burst or a load run.
	ProviderChoiceRate  = 20
	ProviderChoiceBurst = 20
	// providerChoiceQueue is how many events wait for the writer, slots an
	// offer holds included, before more are dropped: two seconds of lines
	// at the cap. With the cap ahead of it, only a writer held up by its
	// log fills it.
	providerChoiceQueue = 2 * ProviderChoiceRate
)

// Why an answer's provider-choice event was dropped, as the decide line's
// provider_choice_dropped counts it: past the node's cap, or with the
// writer's queue full (or the decide path stopped).
const (
	ProviderChoiceOverCap   = "over_cap"
	ProviderChoiceQueueFull = "queue_full"
)

// The bounds of what the projection reads: a provider object longer than
// providerChoiceMaxRaw projects as projection_unavailable, and a models list
// of more than providerChoiceMaxModels, or with a model longer than
// providerChoiceMaxModel, as unrecorded, each on its size alone.
const (
	providerChoiceMaxRaw    = 8192
	providerChoiceMaxModels = 32
	providerChoiceMaxModel  = 192
)

func choiceWord(v any) string {
	if s, ok := v.(string); ok && len(s) <= 64 {
		return strings.ToLower(strings.TrimSpace(s))
	}
	return ""
}

func choiceEnum(v any, allowed ...string) string {
	if s := choiceWord(v); slices.Contains(allowed, s) {
		return s
	}
	return "unrecorded"
}

func choiceList(v any, known func(string) bool) any {
	var items []any
	switch value := v.(type) {
	case []any:
		items = value
	case string:
		if len(value) > 2048 {
			return "unrecorded"
		}
		for _, item := range strings.Split(value, ",") {
			if strings.TrimSpace(item) != "" {
				items = append(items, item)
			}
		}
	default:
		return "unrecorded"
	}
	if len(items) > 32 {
		return "unrecorded"
	}
	slugs := make([]string, 0, len(items))
	for _, item := range items {
		s := strings.ReplaceAll(strings.ReplaceAll(choiceWord(item), "_", "-"), " ", "-")
		if !known(s) {
			return "unrecorded"
		}
		slugs = append(slugs, s)
	}
	return slugs
}

func providerChoice(raw, top json.RawMessage, known func(string) bool) map[string]any {
	p := map[string]any{}
	switch string(top) {
	case "true":
		p["top_level_allow_fallbacks"] = true
	case "false":
		p["top_level_allow_fallbacks"] = false
	}
	if len(raw) == 0 {
		return p
	}
	var f map[string]any
	if len(raw) > providerChoiceMaxRaw || json.Unmarshal(raw, &f) != nil {
		p["projection_unavailable"] = true
		return p
	}
	for _, k := range []string{"only", "order", "ignore"} {
		if f[k] != nil {
			p[k] = choiceList(f[k], known)
		}
	}
	for _, k := range []string{"allow_fallbacks", "zdr", "require_parameters"} {
		if b, ok := f[k].(bool); ok {
			p[k] = b
		}
	}
	for _, k := range []string{"billing", "usage", "usage_type"} {
		if f[k] != nil {
			p[k] = choiceEnum(f[k], "credits", "credit", "prepaid", "byok", "bring-your-own-key")
		}
	}
	if f["data_collection"] != nil {
		p["data_collection"] = choiceEnum(f["data_collection"], "allow", "deny")
	}
	if f["min_privacy"] != nil {
		p["min_privacy"] = choiceEnum(f["min_privacy"], "open", "standard", "any", "no_store", "no-store", "nostore",
			"zdr", "zero_retention", "zero-retention", "verified", "confidential", "trusted", "e2e", "e2ee", "max", "maximum")
	}
	if v, ok := f["sort"].(map[string]any); ok {
		sort := map[string]string{}
		for _, k := range []string{"by", "sort", "strategy"} {
			if value, exists := v[k]; exists {
				sort[k] = choiceEnum(value, "price", "latency", "throughput")
			}
		}
		if value, exists := v["partition"]; exists {
			sort["partition"] = choiceEnum(value, "model", "none")
		}
		p["sort"] = sort
	} else if f["sort"] != nil {
		p["sort"] = choiceEnum(f["sort"], "price", "latency", "throughput")
	}
	var other []string
	for _, k := range []string{"country", "headquarters_country", "jurisdiction", "max_price", "preferred_max_latency", "preferred_min_throughput", "provider_country"} {
		if f[k] != nil {
			other = append(other, k)
		}
	}
	if len(other) > 0 {
		p["other_filters_present"] = other
	}
	return p
}

// providerChoiceEvent is what the writer reads of an answer, copied when
// the answer hands it off (providerChoiceEventOf), so that it shares no
// buffer with the request: the generation id, the candidates' providers in
// order, the body's provider object and top-level allow_fallbacks as sent,
// its models list, and the snapshot the answer was decided from (built
// once and only read after, shared by every request that holds it).
// modelsUnrecorded is a models list held back for its size, which the line
// records as unrecorded.
type providerChoiceEvent struct {
	generationID             string
	providers                []string
	provider, allowFallbacks json.RawMessage
	models                   []string
	modelsUnrecorded         bool
	snapshot                 *routingsnapshot.Snapshot
}

// providerChoiceEventOf copies an answer's event. A queued event holds no
// more than the projection reads: the provider object is cut one byte past
// providerChoiceMaxRaw and allow_fallbacks one past "false" (heldPrefix),
// and a models list past the projection's bounds is not copied at all.
func providerChoiceEventOf(d *Decision, generationID string) providerChoiceEvent {
	ev := providerChoiceEvent{generationID: generationID, snapshot: d.Snapshot,
		providers:      make([]string, len(d.Input.Candidates)),
		provider:       heldPrefix(d.Routing.Provider, providerChoiceMaxRaw),
		allowFallbacks: heldPrefix(d.Routing.AllowFallbacks, len("false"))}
	for i, candidate := range d.Input.Candidates {
		ev.providers[i] = candidate.Provider
	}
	if models := d.Routing.Models; models != nil {
		if len(models) <= providerChoiceMaxModels && !slices.ContainsFunc(models, func(m string) bool {
			return len(m) > providerChoiceMaxModel
		}) {
			ev.models = slices.Clone(models)
		} else {
			ev.modelsUnrecorded = true
		}
	}
	return ev
}

// heldPrefix is a copy of raw, cut one byte past n: a projection that reads
// a raw longer than n by its length alone (providerChoice's bound, or
// allow_fallbacks, recorded only when exactly true or false) reads the cut
// as it would the whole. nil stays nil.
func heldPrefix(raw json.RawMessage, n int) json.RawMessage {
	return bytes.Clone(raw[:min(len(raw), n+1)])
}

// line is the event's line after "gateway.provider_choice ": the JSON
// object docs/runbooks/provider-choice.md reads.
func (ev providerChoiceEvent) line() ([]byte, error) {
	eligible := make(map[string]struct{}, len(ev.providers))
	for _, provider := range ev.providers {
		eligible[provider] = struct{}{}
	}
	params := providerChoice(ev.provider, ev.allowFallbacks, ev.snapshot.KnownProviderFilter)
	if ev.models != nil || ev.modelsUnrecorded {
		params["models"] = "unrecorded"
		if !ev.modelsUnrecorded && !slices.ContainsFunc(ev.models, func(m string) bool {
			return !ev.snapshot.KnownCatalogModel(m)
		}) {
			params["models"] = ev.models
		}
	}
	return json.Marshal(map[string]any{"v": 1, "source": "go", "generation_id": ev.generationID,
		"primary": ev.providers[0], "eligible_providers": len(eligible), "params": params})
}

// providerChoices hands the decide path's provider-choice events to their
// writer: the cap's token bucket, the writer's queue, and its state.
type providerChoices struct {
	logf func(string, ...any)
	// rate and burst are ProviderChoiceRate and ProviderChoiceBurst, and
	// now is time.Now (the bucket refills on elapsed time, the monotonic
	// clock's); eventOf is providerChoiceEventOf. A test changes them
	// before the first event.
	rate, burst float64
	now         func() time.Time
	eventOf     func(d *Decision, generationID string) providerChoiceEvent

	// mu holds the bucket, the slots and the state. A slot is a place in
	// the queue an offer has taken (reserved counts them until each offer
	// frees its own): an offer takes its token and its slot under mu,
	// copies its event outside it, then sends into its slot, so the send
	// never waits and a dropped event is never copied. len(queue) plus the
	// offers not yet sent never passes the queue's capacity. An offer frees
	// its slot only after its send, counted in both len(queue) and reserved
	// until then, so len(queue)+reserved, which the slot check reads, can
	// pass the capacity for a moment but never under-counts: a conservative
	// bound. filling counts the offers holding a slot, which stop waits for
	// before it closes the queue.
	mu     sync.Mutex
	tokens float64
	// refill is the bucket's last refill; primed is set by the first offer,
	// which fills it (whatever the clock reads, a zero time included).
	refill   time.Time
	primed   bool
	reserved int
	filling  sync.WaitGroup
	started  bool
	stopped  bool
	queue    chan providerChoiceEvent
	// pending counts the events queued and not yet written, which a test
	// waits for; done is closed once the writer has ended.
	pending sync.WaitGroup
	done    chan struct{}
}

func newProviderChoices(logf func(string, ...any)) *providerChoices {
	return &providerChoices{logf: logf, rate: ProviderChoiceRate, burst: ProviderChoiceBurst, now: time.Now,
		eventOf: providerChoiceEventOf, queue: make(chan providerChoiceEvent, providerChoiceQueue),
		done: make(chan struct{})}
}

// offer hands an answer's event to the writer, starting it with the first,
// and returns "" or why the event was dropped: ProviderChoiceOverCap with
// the bucket empty, ProviderChoiceQueueFull with every slot of the queue
// taken (the writer held up by its log) or once stop has begun. It never
// waits. Only an event the cap and the queue both take is copied, and it
// is copied outside mu, so a copy holds up no other answer.
func (pc *providerChoices) offer(d *Decision, generationID string) string {
	now := pc.now()
	pc.mu.Lock()
	if dropped := pc.admitLocked(now); dropped != "" {
		pc.mu.Unlock()
		return dropped
	}
	pc.reserved++
	pc.filling.Add(1)
	defer pc.filling.Done()
	pc.pending.Add(1)
	if !pc.started {
		pc.started = true
		go pc.write()
	}
	pc.mu.Unlock()
	ev := pc.eventOf(d, generationID)
	dropped := ""
	select {
	case pc.queue <- ev:
	default:
		// Never taken while the offer holds its slot; were it, the line
		// would be dropped rather than the answer held.
		pc.pending.Done()
		dropped = ProviderChoiceQueueFull
	}
	pc.mu.Lock()
	pc.reserved--
	pc.mu.Unlock()
	return dropped
}

// admitLocked takes an offer's token and its slot, or returns why it
// cannot: ProviderChoiceQueueFull once stop has begun or with every slot
// taken, ProviderChoiceOverCap with the bucket empty. The token is taken
// before the slot is looked for, so while a stalled log holds the queue
// full the answers past the cap are still counted over it, and queue_full
// counts only the lines the stall itself cost. The first offer finds the
// bucket full, whatever the clock reads. mu is held.
func (pc *providerChoices) admitLocked(now time.Time) string {
	if pc.stopped {
		return ProviderChoiceQueueFull
	}
	switch {
	case !pc.primed:
		pc.tokens, pc.refill, pc.primed = pc.burst, now, true
	case now.After(pc.refill):
		pc.tokens = min(pc.burst, pc.tokens+now.Sub(pc.refill).Seconds()*pc.rate)
		pc.refill = now
	}
	if pc.tokens < 1 {
		return ProviderChoiceOverCap
	}
	pc.tokens--
	if len(pc.queue)+pc.reserved >= cap(pc.queue) {
		return ProviderChoiceQueueFull
	}
	return ""
}

// write is the writer: it projects, marshals and logs each event queued,
// in turn, until stop closes the queue.
func (pc *providerChoices) write() {
	defer close(pc.done)
	for ev := range pc.queue {
		if line, err := ev.line(); err == nil {
			pc.logf("gateway.provider_choice %s", line)
		}
		pc.pending.Done()
	}
}

// stop ends the lines at shutdown, once the edge's handlers have returned
// (WaitDecide): the offers holding a slot send into it, the events queued
// are written, and the writer ends; every call, the first or one beside
// it, returns only then. An offer after it begins is dropped
// (ProviderChoiceQueueFull).
func (pc *providerChoices) stop() {
	pc.mu.Lock()
	first := !pc.stopped
	pc.stopped = true
	// No writer starts once stopped is set: started is final here.
	started := pc.started
	pc.mu.Unlock()
	if first {
		pc.filling.Wait()
		close(pc.queue)
	}
	if started {
		<-pc.done
	}
}

// recordProviderChoice hands a 200's provider-choice event off, after its
// answer is written, counting it dropped (provider_choice_dropped) when the
// cap or the writer's queue turns it away. An answer with no candidates or
// no snapshot has no line.
func (dp *decider) recordProviderChoice(d *Decision, generationID string) {
	if len(d.Input.Candidates) == 0 || d.Snapshot == nil {
		return
	}
	if dropped := dp.choices.offer(d, generationID); dropped != "" {
		dp.count(func(t *decideTally) { t.choiceDropped[dropped]++ })
	}
}
