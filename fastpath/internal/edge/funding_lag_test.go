package edge

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// creditHistory is a ShadowCreditReader of one workspace's rows as they
// change: a strong read finds them as they stand by the bubble's clock, and a
// read at a timestamp as they stood then, a change at that very instant
// included, as Spanner reads them. Each takes takes.
type creditHistory struct {
	takes   time.Duration
	changes []creditChange

	mu   sync.Mutex
	made []timedRead
}

// creditChange is the rows from the instant at.
type creditChange struct {
	at   time.Time
	rows store.CreditStanding
}

// at is the rows as they stood at an instant.
func (h *creditHistory) at(at time.Time) (rows store.CreditStanding, err error) {
	err = store.ErrCreditRowsIncomplete
	for _, c := range h.changes {
		if !c.at.After(at) {
			rows, err = c.rows, nil
		}
	}
	return rows, err
}

// stood is whether the rows were marked all the time from one instant to
// another.
func (h *creditHistory) stood(from, to time.Time) bool {
	rows, _ := h.at(from)
	return rows.Marked && !slices.ContainsFunc(h.changes, func(c creditChange) bool {
		return c.at.After(from) && !c.at.After(to) && !c.rows.Marked
	})
}

func (h *creditHistory) read(at time.Time) (store.CreditStanding, error) {
	began := time.Now()
	asOf := at
	if at.IsZero() {
		asOf = began
	}
	time.Sleep(h.takes)
	h.mu.Lock()
	defer h.mu.Unlock()
	h.made = append(h.made, timedRead{at: at, began: began, ended: time.Now()})
	return h.at(asOf)
}

func (h *creditHistory) ReadCreditStanding(context.Context, string) (store.CreditStanding, error) {
	return h.read(time.Time{})
}

func (h *creditHistory) ReadCreditStandingAt(_ context.Context, _ string, at time.Time) (store.CreditStanding, error) {
	return h.read(at)
}

// strongs and rereads are the reads made: how many strong ones, and the
// instants of the others.
func (h *creditHistory) strongs() (n int) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, m := range h.made {
		if m.at.IsZero() {
			n++
		}
	}
	return n
}

func (h *creditHistory) rereads() (at []time.Time) {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, m := range h.made {
		if !m.at.IsZero() {
			at = append(at, m.at)
		}
	}
	return at
}

// The rows of a workspace out of credit, before the mark and with it.
var (
	lagShort  = store.CreditStanding{Headroom: []int64{7}}
	lagMarked = store.CreditStanding{Headroom: []int64{-44}, Marked: true}
)

// TestTheIncidentsLagIsCountedNotPaged: the 2026-12-07 01:43Z page, by the
// figures of its line: Python refused a hold of 6 to a workspace of one row,
// -44 and marked when the shadow read it. The row when Go read the facts it
// decided on, unmarked, and that instant are made up. It is funding_lag,
// counted and never paged, its line carrying both reads and the instant of
// the second.
func TestTheIncidentsLagIsCountedNotPaged(t *testing.T) {
	facts := time.Date(2026, 12, 7, 1, 43, 1, 0, time.UTC)
	decided := time.Date(2026, 12, 7, 1, 43, 7, 0, time.UTC)
	credit := &fakeCredit{standing: store.CreditStanding{Headroom: []int64{-44}, Marked: true},
		standingAt: store.CreditStanding{Headroom: []int64{123_456}}}
	sh, alerts, logs := fundingShadow(t, credit, 1e9)
	r := fullResult{class: fundingCandidate}
	// Go's clock reads in a zone of its own; the line is in UTC.
	west := time.FixedZone("UTC-8", -8*60*60)
	settleOn(sh, &Decision{Workspace: "ws-made-up-incident", Reservation: 6}, decided.In(west), facts.In(west), "", &r)
	if r.class != "funding_lag.402.insufficient_credits" || len(alerts.taken()) != 0 {
		t.Errorf("class %s alerts %q", r.class, alerts.taken())
	}
	if at := credit.readsAt(); len(at) != 1 || !at[0].Equal(facts) {
		t.Errorf("re-read at %v, not when Go read its facts", at)
	}
	if want := "fastpath edge decide shadow funding: class=funding_lag.402.insufficient_credits funding=marked hold=6 " +
		"rows=1 sum=-44 most=-44 lag=confirmed lag_at=2026-12-07T01:43:01.000000000Z reread_rows=1 " +
		"reread_sum=123456 reread_most=123456 digest"; !logs.has(want) {
		t.Errorf("no funding line %q: %s", want, logs.all())
	}
}

// TestAMarkIsHeldToTheFactsGoDecidedOn: rows marked after Python's refusal
// are re-read as they stood at exactly the instant Go read the facts it
// decided on, not at its decision, Python's answer or the re-read. Unmarked
// then is a lag, counted and never paged, whenever the mark came since and
// whatever came before. Marked then, at that very instant included, the gate
// had it and the refusal pages, though the mark went and came again since.
// Facts older than Go may decide on, read after it decided or of no known
// time page with no re-read.
func TestAMarkIsHeldToTheFactsGoDecidedOn(t *testing.T) {
	const ws, hold, python, never = "ws-made-up-lag", 1000, 300 * time.Millisecond, time.Duration(math.MaxInt64)
	type change struct {
		// at is from Go's decision.
		at   time.Duration
		rows store.CreditStanding
	}
	marked, short := lagMarked, lagShort
	const s = time.Second
	for _, x := range []struct {
		name string
		// facts is how long before Go's decision its facts were read;
		// never, at no known time.
		facts   time.Duration
		changes []change
		lag     string
	}{
		{"marked just after the facts", 4 * s, []change{{-4*s + 1, marked}}, lagConfirmed},
		{"marked at the facts", 4 * s, []change{{-4 * s, marked}}, lagRereadMarked},
		{"marked just before the facts", 4 * s, []change{{-4*s - 1, marked}}, lagRereadMarked},
		{"marked long before", 4 * s, []change{{-time.Hour, marked}}, lagRereadMarked},
		{"marked as Go decides", 4 * s, []change{{0, marked}}, lagConfirmed},
		{"marked before Python's answer", 4 * s, []change{{python / 2, marked}}, lagConfirmed},
		{"marked after Python's answer", 4 * s, []change{{python + 100*time.Millisecond, marked}}, lagConfirmed},
		{"cleared before the facts, set again after", 4 * s, []change{{-9 * s, marked}, {-5 * s, short}, {-s, marked}},
			lagConfirmed},
		{"cleared after the facts, set again", 4 * s, []change{{-9 * s, marked}, {-3 * s, short}, {-s, marked}},
			lagRereadMarked},
		{"one row of several marked since", 4 * s, []change{{-60 * s, store.CreditStanding{Headroom: []int64{5, 2, 0}}},
			{-s, store.CreditStanding{Headroom: []int64{5, -60, 0}, Marked: true}}}, lagConfirmed},
		{"one row of several marked then too", 4 * s,
			[]change{{-60 * s, store.CreditStanding{Headroom: []int64{5, -60, 0}, Marked: true}}}, lagRereadMarked},
		{"the rows split and marked since", 4 * s, []change{{-2 * s, store.CreditStanding{Headroom: []int64{-40, -4},
			Marked: true}}}, lagConfirmed},
		{"the facts as old as they may be, marked just after", factsAge, []change{{-factsAge + 1, marked}}, lagConfirmed},
		{"the facts as old as they may be, marked at them", factsAge, []change{{-factsAge, marked}}, lagRereadMarked},
		{"the facts as old as they may be, marked before", factsAge, []change{{-factsAge - 1, marked}}, lagRereadMarked},
		{"the facts older, marked since", factsAge + 1, []change{{-s, marked}}, lagFactsAged},
		{"the facts older, marked before", factsAge + 1, []change{{-time.Hour, marked}}, lagFactsAged},
		{"facts of no known time", never, []change{{-s, marked}}, lagFactsAged},
		{"the facts of the decision's instant, marked just after", 0, []change{{1, marked}}, lagConfirmed},
		{"the facts of the decision's instant, marked at it", 0, []change{{0, marked}}, lagRereadMarked},
		{"the facts just after the decision, marked since", -1, []change{{2, marked}}, lagFactsAged},
		{"the facts after the decision, marked before", -100 * time.Millisecond, []change{{-s, marked}}, lagFactsAged},
		{"the facts to come, after Python's answer", -time.Minute, []change{{-s, marked}}, lagFactsAged},
	} {
		bubble.Test(t, func(t *testing.T) {
			decided := time.Now()
			credit := &creditHistory{changes: []creditChange{{decided.Add(-24 * time.Hour), short}}}
			for _, c := range x.changes {
				credit.changes = append(credit.changes, creditChange{decided.Add(c.at), c.rows})
			}
			sh, alerts, logs := fundingShadow(t, credit, 5)
			b := newBurst(t, sh)
			time.Sleep(python)
			// The refusal waits 0.2 s for its strong read, and 0.2 s more
			// for the re-read.
			b.tokens(0)
			facts := decided.Add(-x.facts)
			if x.facts == never {
				facts = time.Time{}
			}
			b.refuseOn(ws, hold, "", decided, facts)
			r := b.wait(ws)[0]
			class, page := fundingCandidate, []string{"digest: the edge would have answered an authorize Python refused: " +
				fundingCandidate + " funding=marked lag=" + x.lag}
			if x.lag == lagConfirmed {
				class, page = burstLag, nil
			}
			at := []time.Time{facts}
			if x.lag == lagFactsAged {
				at = nil
			}
			if r.class != class || r.outcome != fundingMarked || r.lag != x.lag || r.race != "" {
				t.Errorf("%s: %+v, want %s lag=%s", x.name, r, class, x.lag)
			}
			if got := credit.rereads(); credit.strongs() != 1 || !slices.EqualFunc(got, at, time.Time.Equal) {
				t.Errorf("%s: %d strong read(s), re-read at %v, want one and %v", x.name, credit.strongs(), got, at)
			}
			if paged := alerts.taken()[AlertWouldAdmit]; !slices.Equal(paged, page) {
				t.Errorf("%s: alerts %q, want %q", x.name, paged, page)
			}
			if line := logs.all(); sh.totals.classes[class] != 1 || len(sh.totals.classes) != 1 ||
				!strings.Contains(line, "shadow funding: class="+class+" funding=marked hold=1000 ") ||
				!strings.Contains(line, " lag="+x.lag+" ") {
				t.Errorf("%s: classes %v, logged %s", x.name, sh.totals.classes, line)
			}
		})
	}
}

// TestAMarkGoneBeforeTheShadowsReadIsHeldToTheFactsToo: a workspace a little
// in debt for some seconds, marked at the read that Python refused on, and
// unmarked with credit to spare when the shadow reads it. The mark is held to
// the facts Go decided on, by one re-read more, as a mark that still stands
// is: none then is the lag, counted and never paged; one then, facts too old,
// or no re-read of them pages, both reasons in the message. The three reads
// have the two seconds of any refusal's, and no such refusal is a race. The
// line carries Python's read and the rows of the last re-read.
func TestAMarkGoneBeforeTheShadowsReadIsHeldToTheFactsToo(t *testing.T) {
	const (
		ws, hold = "ws-made-up-moment", 1000
		s        = time.Second
		// From Go's decision: Python's read, the instant the mark is gone,
		// and Python's answer. The shadow's own read follows.
		read, gone, answer = 200 * time.Millisecond, 250 * time.Millisecond, 300 * time.Millisecond
	)
	before := store.CreditStanding{Headroom: []int64{39}}
	owes := store.CreditStanding{Headroom: []int64{-7}, Marked: true}
	after := store.CreditStanding{Headroom: []int64{1510}}
	for _, x := range []struct {
		name string
		// facts is how long before Go's decision its facts were read.
		facts time.Duration
		// marked are the instants, from Go's decision, at which the mark came,
		// each but the first after it had gone half a second before.
		marked []time.Duration
		// rows is how long before the decision the rows began (zero: a day).
		rows time.Duration
		// rate is of the bucket, empty as the refusal comes.
		rate float64
		lag  string
	}{
		{"marked just after the facts", 4 * s, []time.Duration{-4*s + 1}, 0, 5, lagConfirmed},
		{"marked at the facts", 4 * s, []time.Duration{-4 * s}, 0, 5, lagRereadMarked},
		{"marked just before the facts", 4 * s, []time.Duration{-4*s - 1}, 0, 5, lagRereadMarked},
		{"marked long before", 4 * s, []time.Duration{-time.Hour}, 0, 5, lagRereadMarked},
		{"marked as Go decides", 4 * s, []time.Duration{0}, 0, 5, lagConfirmed},
		{"marked as Python reads", 4 * s, []time.Duration{read}, 0, 5, lagConfirmed},
		{"marked before the facts, and again since", 4 * s, []time.Duration{-9 * s, -s}, 0, 5, lagRereadMarked},
		{"the facts as old as they may be, marked just after", factsAge, []time.Duration{-factsAge + 1}, 0, 5, lagConfirmed},
		{"the facts as old as they may be, marked at them", factsAge, []time.Duration{-factsAge}, 0, 5, lagRereadMarked},
		{"the facts older, marked since", factsAge + 1, []time.Duration{-s}, 0, 5, lagFactsAged},
		{"the facts read after the decision, marked since", -1, []time.Duration{2}, 0, 5, lagFactsAged},
		{"no rows at the facts", 4 * s, []time.Duration{-s}, 3 * s, 5, lagUnread},
		// Its reads have their tokens after 0.8 s, 1.6 s and 2.4 s.
		{"no token in time for the facts' re-read", 4 * s, []time.Duration{-s}, 0, 1.25, lagLimiter},
	} {
		bubble.Test(t, func(t *testing.T) {
			decided := time.Now()
			began := decided.Add(-24 * time.Hour)
			if x.rows != 0 {
				began = decided.Add(-x.rows)
			}
			credit := &creditHistory{changes: []creditChange{{began, before}}}
			for i, at := range x.marked {
				if i > 0 {
					credit.changes = append(credit.changes, creditChange{decided.Add(at - s/2), before})
				}
				credit.changes = append(credit.changes, creditChange{decided.Add(at), owes})
			}
			credit.changes = append(credit.changes, creditChange{decided.Add(gone), after})
			sh, alerts, logs := fundingShadow(t, credit, x.rate)
			b := newBurst(t, sh)
			time.Sleep(answer)
			b.tokens(0)
			facts, python := decided.Add(-x.facts), decided.Add(read)
			b.refuseOn(ws, hold, "read=remembered read_at="+python.UTC().Format(readAtLayout)+
				" hold=1000 rows=1 sum=-7 most=-7", decided, facts)
			r := b.wait(ws)[0]
			class, pages := fundingCandidate, 1
			at := []time.Time{python, facts}
			// The rows of the last re-read, marked as Python's was but where
			// the facts' were not.
			want := map[string]string{"funding": "covered", "hold": "1000", "rows": "1", "sum": "1510", "most": "1510",
				"race": "reread_marked", "lag": x.lag, "python": "remembered", "python_at": python.UTC().Format(readAtLayout),
				"python_hold": "1000", "python_rows": "1", "python_sum": "-7", "python_most": "-7",
				"lag_at": facts.UTC().Format(readAtLayout), "reread_rows": "1", "reread_sum": "-7", "reread_most": "-7"}
			switch x.lag {
			case lagConfirmed:
				class, pages = burstLag, 0
				want["reread_sum"], want["reread_most"] = "39", "39"
			case lagUnread:
				want["reread_rows"], want["reread_sum"], want["reread_most"] = "", "", ""
			case lagFactsAged, lagLimiter:
				at = at[:1]
				want["lag_at"] = ""
			}
			want["class"] = class
			if r.class != class || r.outcome != fundingCovered || r.race != raceRereadMarked || r.lag != x.lag {
				t.Errorf("%s: %+v, want %s lag=%s", x.name, r, class, x.lag)
			}
			if took := r.done.Sub(r.asked); x.lag == lagLimiter && took != fundingWait {
				t.Errorf("%s: settled after %v, not at the end of its wait", x.name, took)
			}
			if got := credit.rereads(); credit.strongs() != 1 || !slices.EqualFunc(got, at, time.Time.Equal) {
				t.Errorf("%s: %d strong read(s), re-read at %v, want one and %v", x.name, credit.strongs(), got, at)
			}
			paged := alerts.taken()[AlertWouldAdmit]
			if len(paged) != pages {
				t.Errorf("%s: alerts %q, want %d", x.name, paged, pages)
			}
			for _, page := range paged {
				why := map[string]string{"funding": "covered", "race": "reread_marked", "lag": x.lag}
				if !strings.HasPrefix(page, "digest: ") || !slices.Contains(strings.Fields(page), fundingCandidate) || !says(page, why) {
					t.Errorf("%s: the page %q, not its subject, its class and %v", x.name, page, why)
				}
			}
			if lines := logs.with("fastpath edge decide shadow funding: "); len(lines) != 1 || !says(lines[0], want) {
				t.Errorf("%s: logged %q, want the fields %v", x.name, lines, want)
			}
			if sh.totals.classes[class] != 1 || len(sh.totals.classes) != 1 {
				t.Errorf("%s: classes %v", x.name, sh.totals.classes)
			}
			if w := sh.fundingRaces; w.reads != 1 || w.races != 0 {
				t.Errorf("%s: the race watch has %d race(s) of %d read(s), want none of 1", x.name, w.races, w.reads)
			}
		})
	}
}

// says is whether a line or a page has each of the wanted name=value words
// once, in any order and beside any others; a name wanted with no value it
// may not have at all.
func says(line string, want map[string]string) bool {
	has := map[string][]string{}
	for _, word := range strings.Fields(line) {
		if name, value, ok := strings.Cut(word, "="); ok {
			has[name] = append(has[name], value)
		}
	}
	for name, value := range want {
		if got := has[name]; (value == "" && len(got) != 0) || (value != "" && !slices.Equal(got, []string{value})) {
			return false
		}
	}
	return true
}

// TestAMarkGoneBeforeTheReadSharesNoOthersFacts: refusals wait at once for the
// rows at their facts. One whose mark had gone by the shadow's read is held to
// its own facts, whatever the others' were, and shares a re-read only with
// others decided on the very same, wherever Python read. It shares none with
// one whose mark stands, though that was decided on the same, whichever of the
// two is read for first. So a mark that any one's own facts had pages. Facts a
// nanosecond apart are not the same, and they are the rows at the database's
// timestamp of their read, however far off the node's clock is. No two are
// decided at one instant or hold the same. The first to wait is the first read
// for.
func TestAMarkGoneBeforeTheReadSharesNoOthersFacts(t *testing.T) {
	const (
		ws, ms, rate = "ws-made-up-moment", time.Millisecond, 10
		// From the first refusal, by the database's clock: the mark, Python's
		// read for it (a millisecond later for each after it), the mark gone,
		// and, where it comes again, that. Then the instants of two facts, one
		// the last before the mark and one as it comes, and when the first was
		// decided (each after it a nanosecond later, and its hold is one more).
		mark, read, gone, again   = -3700 * ms, -100 * ms, -50 * ms, 3 * ms
		unmarked, marked, decided = mark - 1, mark, -200 * ms
	)
	covers := store.CreditStanding{Headroom: []int64{1510}}
	type refusal struct {
		facts time.Duration
		lag   string
	}
	for _, x := range []struct {
		name string
		// again is whether the mark comes again before the second refusal,
		// whose mark then stands: the others' had gone.
		again    bool
		refusals []refusal
		rereads  int
		// step is how much further behind the database's clock the node's
		// falls from each refusal's facts to the next one's.
		step time.Duration
		// stops is whether the shadow stops after the first read of facts.
		stops bool
	}{
		{"the first's facts marked", false, []refusal{{marked, lagRereadMarked}, {unmarked, lagConfirmed}}, 2, 0, false},
		{"the second's facts marked", false, []refusal{{unmarked, lagConfirmed}, {marked, lagRereadMarked}}, 2, 0, false},
		{"the same facts", false, []refusal{{unmarked, lagConfirmed}, {unmarked, lagConfirmed}}, 1, 0, false},
		{"the same facts, marked", false, []refusal{{marked, lagRereadMarked}, {marked, lagRereadMarked}}, 1, 0, false},
		{"the same facts, others between them", false,
			[]refusal{{marked, lagRereadMarked}, {unmarked, lagConfirmed}, {marked, lagRereadMarked}}, 2, 0, false},
		{"facts of one instant by the node's clock", false,
			[]refusal{{unmarked, lagConfirmed}, {marked, lagRereadMarked}}, 2, 1, false},
		{"one stands, its facts marked", true, []refusal{{unmarked, lagConfirmed}, {marked, lagRereadMarked}}, 2, 0, false},
		{"one stands, the other's facts marked", true, []refusal{{marked, lagRereadMarked}, {unmarked, lagConfirmed}}, 2, 0,
			false},
		{"one stands, the same facts", true, []refusal{{unmarked, lagConfirmed}, {unmarked, lagConfirmed}}, 2, 0, false},
		{"one stands, the same facts, marked", true, []refusal{{marked, lagRereadMarked}, {marked, lagRereadMarked}}, 2, 0,
			false},
		{"a read for one, the earlier facts", false, []refusal{{unmarked, lagConfirmed}, {marked, lagLimiter}}, 1, 0, true},
		{"a read for one, the later facts", false, []refusal{{marked, lagRereadMarked}, {unmarked, lagLimiter}}, 1, 0, true},
	} {
		// How far the node's clock is behind the database's, and how long after
		// one refusal the next comes. Where one stands, the kind whose turn is
		// first depends on whether its strong read begins before Python's read
		// is re-read for the other (10 ms) or after.
		apart := []time.Duration{ms}
		if x.again {
			apart = []time.Duration{5 * ms, 12 * ms}
		}
		for _, slow := range []time.Duration{0, 100 * ms, -100 * ms} {
			for _, apart := range apart {
				name := fmt.Sprintf("%s, %v apart, a clock %v slow", x.name, apart, slow)
				bubble.Test(t, func(t *testing.T) {
					began := time.Now()
					credit := &creditHistory{takes: 10 * ms, changes: []creditChange{{began.Add(-time.Hour), covers},
						{began.Add(mark), lagMarked}, {began.Add(gone), covers}}}
					// Tokens for the reads that come first: the next one, for
					// facts, comes after 100 ms, when all wait for theirs, and
					// one more every 100 ms.
					first := 2 * len(x.refusals)
					if x.again {
						credit.changes = append(credit.changes, creditChange{began.Add(again), lagMarked})
						first--
					}
					sh, alerts, _ := fundingShadow(t, credit, rate)
					b, e := newBurst(t, sh), &Edge{full: sh}
					b.tokens(float64(first))
					var python []time.Time
					for i, r := range x.refusals {
						time.Sleep(time.Until(began.Add(time.Duration(i) * apart)))
						python = append(python, began.Add(read+time.Duration(i)*ms))
						b.slow = slow + time.Duration(i)*x.step
						hold := int64(1000 + i)
						b.refuseOn(ws, hold, "read=remembered read_at="+python[i].UTC().Format(readAtLayout)+" hold="+
							strconv.FormatInt(hold, 10)+" rows=1 sum=-44 most=-44", began.Add(decided+time.Duration(i)-b.slow),
							began.Add(r.facts-b.slow))
					}
					if x.stops {
						time.Sleep(time.Until(began.Add(150 * ms)))
						e.WaitDecideShadow()
					}
					pages := 0
					for i, r := range b.wait(ws) {
						outcome, race := fundingCovered, raceRereadMarked
						if x.again && i == 1 {
							outcome, race = fundingMarked, ""
						}
						class := burstLag
						if x.refusals[i].lag != lagConfirmed {
							class = fundingCandidate
							pages++
						}
						if r.class != class || r.outcome != outcome || r.race != race || r.lag != x.refusals[i].lag {
							t.Errorf("%s: refusal %d is %+v, want %s funding=%s race=%s lag=%s", name, i, r, class, outcome,
								race, x.refusals[i].lag)
						}
					}
					facts := slices.DeleteFunc(credit.rereads(), func(at time.Time) bool {
						return slices.ContainsFunc(python, at.Equal)
					})
					if len(facts) != x.rereads {
						t.Errorf("%s: re-read at the facts %v, want %d time(s)", name, facts, x.rereads)
					}
					if paged := alerts.taken()[AlertWouldAdmit]; len(paged) != pages {
						t.Errorf("%s: alerts %q, want %d", name, paged, pages)
					}
				})
			}
		}
	}
}

// TestMarksThatHadGoneAreSettledInABurst: a dozen refusals at once whose mark
// had gone each need a read at Python's own timestamp, more than the bucket
// has tokens for while they wait. Those read for in time get their facts' read
// too, between the others' reads: of the ten tokens in two seconds one is for
// the strong read, and at least one in three of the rest settles a lag.
func TestMarksThatHadGoneAreSettledInABurst(t *testing.T) {
	const ws, ms, n = "ws-made-up-moment", time.Millisecond, 12
	bubble.Test(t, func(t *testing.T) {
		began := time.Now()
		covers := store.CreditStanding{Headroom: []int64{1510}}
		credit := &creditHistory{takes: 10 * ms, changes: []creditChange{{began.Add(-time.Hour), covers},
			{began.Add(-3 * time.Second), lagMarked}, {began.Add(-50 * ms), covers}}}
		sh, alerts, _ := fundingShadow(t, credit, 5)
		b := newBurst(t, sh)
		b.tokens(0)
		for i := range n {
			b.refuseOn(ws, 1000, "read=remembered read_at="+
				began.Add(-100*ms+time.Duration(i)*ms).UTC().Format(readAtLayout)+" hold=1000 rows=1 sum=-44 most=-44",
				began.Add(-200*ms), began.Add(-4*time.Second))
		}
		lags := 0
		for i, r := range b.wait(ws) {
			switch {
			case r.class == burstLag:
				lags++
			case r.race != raceLimiter && r.lag != lagLimiter:
				t.Errorf("refusal %d is %+v, neither a lag nor without a read", i, r)
			}
		}
		if paged := alerts.taken()[AlertWouldAdmit]; lags < 3 || lags+len(paged) != n {
			t.Errorf("%d lag(s) and %d page(s) of %d, want 3 lags or more", lags, len(paged), n)
		}
	})
}

// TestAMarkIsHeldToTheDatabasesClock: marked rows are re-read at the
// database's own timestamp of Go's read of its facts, so a node's clock a
// second slow or fast neither calls a mark those facts had a lag nor pages one
// they had not. The facts' age is by the node's clock alone, right or wrong.
func TestAMarkIsHeldToTheDatabasesClock(t *testing.T) {
	const ws, s = "ws-made-up-lag", time.Second
	for _, x := range []struct {
		name string
		// slow is how far the node's clock is behind the database's. facts
		// and mark are how long before Go's decision its facts were read
		// and the rows marked.
		slow, facts, mark time.Duration
		lag               string
	}{
		{"slow, marked after the node's instant", s, 4 * s, 5*s - 1, lagRereadMarked},
		{"slow, marked between that and the facts", s, 4 * s, 4*s + s/2, lagRereadMarked},
		{"slow, marked at the facts", s, 4 * s, 4 * s, lagRereadMarked},
		{"slow, marked after the facts", s, 4 * s, 4*s - 1, lagConfirmed},
		{"slow, a mark that stood past the age", s, factsAge - s/4, factsAge + s/4, lagRereadMarked},
		{"slow, the facts at the age", s, factsAge, factsAge - 1, lagConfirmed},
		{"slow, the facts past it", s, factsAge + 1, s, lagFactsAged},
		{"fast, marked at the facts", -s, 4 * s, 4 * s, lagRereadMarked},
		{"fast, marked after the facts", -s, 4 * s, 4*s - 1, lagConfirmed},
		{"fast, marked between them and the node's instant", -s, 4 * s, 3*s + s/2, lagConfirmed},
		{"fast, marked at the node's instant", -s, 4 * s, 3 * s, lagConfirmed},
		{"fast, the facts at the age", -s, factsAge, factsAge - 1, lagConfirmed},
		{"fast, the facts past it", -s, factsAge + 1, s, lagFactsAged},
	} {
		t.Run(x.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				decided := time.Now()
				credit := &creditHistory{changes: []creditChange{{decided.Add(-time.Hour), lagShort},
					{decided.Add(-x.mark), lagMarked}}}
				sh, alerts, _ := fundingShadow(t, credit, 5)
				b := newBurst(t, sh)
				b.slow = x.slow
				node := decided.Add(-x.slow)
				b.refuseOn(ws, 1000, "", node, node.Add(-x.facts))
				r := b.wait(ws)[0]
				if pages := len(alerts.taken()[AlertWouldAdmit]) == 1; r.lag != x.lag ||
					pages != (x.lag != lagConfirmed) || (r.class == burstLag) == pages {
					t.Errorf("%+v, alerts %q; want lag=%s", r, alerts.taken(), x.lag)
				}
			})
		})
	}
}

// lateCredit is a ShadowCreditReader whose strong read finds the rows marked
// and whose read at a timestamp is what reread makes of it.
type lateCredit struct {
	takes  time.Duration
	reread func(ctx context.Context) (store.CreditStanding, error)
}

func (c lateCredit) ReadCreditStanding(context.Context, string) (store.CreditStanding, error) {
	time.Sleep(c.takes)
	return lagMarked, nil
}

func (c lateCredit) ReadCreditStandingAt(ctx context.Context, _ string, _ time.Time) (store.CreditStanding, error) {
	return c.reread(ctx)
}

// TestAMarkWithNoReReadPages: marked rows whose re-read failed, came late or
// panicked page lag=unread, the late one at its timeout; those whose re-read
// was not made, for no token within the wait, for the stop as the refusal
// waits for one, or for the stop as its strong read runs, page lag=limiter,
// at the end of the wait or at the stop. No mark then would have been found:
// a refusal is never called a lag for want of the re-read.
func TestAMarkWithNoReReadPages(t *testing.T) {
	const ws = "ws-made-up-lag"
	unmarked := func(context.Context) (store.CreditStanding, error) { return lagShort, nil }
	for _, x := range []struct {
		name   string
		takes  time.Duration
		reread func(ctx context.Context) (store.CreditStanding, error)
		// dry is a bucket with no token past the strong read's, stop when
		// the shadow stops (zero: it does not), and after when the refusal
		// is settled.
		dry         bool
		stop, after time.Duration
		lag         string
	}{
		{"it failed", 0, func(context.Context) (store.CreditStanding, error) {
			return lagShort, errors.New("synthetic credit re-read failure")
		}, false, 0, 0, lagUnread},
		{"it found no rows", 0, func(context.Context) (store.CreditStanding, error) {
			return store.CreditStanding{}, store.ErrCreditRowsIncomplete
		}, false, 0, 0, lagUnread},
		{"it found no rows and no error", 0, func(context.Context) (store.CreditStanding, error) {
			return store.CreditStanding{}, nil
		}, false, 0, 0, lagUnread},
		{"it came late", 0, func(ctx context.Context) (store.CreditStanding, error) {
			<-ctx.Done()
			return lagShort, ctx.Err()
		}, false, 0, rowReadTimeout, lagUnread},
		{"it panicked", 0, func(context.Context) (store.CreditStanding, error) {
			panic("synthetic credit re-read panic")
		}, false, 0, 0, lagUnread},
		{"no token in time", 0, unmarked, true, 0, fundingWait, lagLimiter},
		{"the strong read outlasted the wait", fundingWait, unmarked, false, 0, fundingWait, lagLimiter},
		{"the stop, as it waits", 0, unmarked, true, time.Second, time.Second, lagLimiter},
		{"the stop, as its strong read runs", 1500 * time.Millisecond, unmarked, false, time.Second,
			1500 * time.Millisecond, lagLimiter},
	} {
		bubble.Test(t, func(t *testing.T) {
			sh, alerts, _ := fundingShadow(t, lateCredit{x.takes, x.reread}, 5)
			b, e := newBurst(t, sh), &Edge{full: sh}
			if x.dry {
				b.tokens(1)
			}
			b.refuse(ws, 1000, "")
			if x.dry {
				// The strong read is over, and the refusal waits for its token.
				synctest.Wait()
				b.tokens(-100)
			}
			if x.stop > 0 {
				time.Sleep(x.stop)
				e.WaitDecideShadow()
			}
			r := b.wait(ws)[0]
			if took := r.done.Sub(r.asked); r.class != fundingCandidate || r.outcome != fundingMarked || r.lag != x.lag ||
				took != x.after {
				t.Errorf("%s: %+v after %v, want lag=%s after %v", x.name, r, took, x.lag, x.after)
			}
			if paged := alerts.taken()[AlertWouldAdmit]; len(paged) != 1 ||
				!strings.HasSuffix(paged[0], " funding=marked lag="+x.lag) {
				t.Errorf("%s: alerts %q", x.name, paged)
			}
		})
	}
}

// TestAMarkedBurstOfALagIsSettledNotPaged: a workspace out of credit, the
// usual burst (2026-12-06 22:36Z), is marked as it goes. Each refusal was
// decided on facts read before the mark, each at an instant of its own, as
// Python's refusals evict them. None pages: those read before the mark are
// funding_unchecked, those read after it funding_lag, by re-reads they share.
// The reads stay within the bucket, and each refusal is settled within the
// two reads it needs and the one ahead of them.
func TestAMarkedBurstOfALagIsSettledNotPaged(t *testing.T) {
	const ws, rate, takes = "ws-made-up-burst", 5, 10 * time.Millisecond
	for _, x := range []struct {
		name   string
		n      int
		apart  time.Duration
		mark   time.Duration
		shorts bool
	}{
		{"40 in two seconds", 40, 50 * time.Millisecond, 500 * time.Millisecond, true},
		{"40 in a third of a second", 40, 8 * time.Millisecond, 100 * time.Millisecond, true},
		{"40 at once, marked before", 40, 0, -time.Millisecond, false},
		{"280 in 14 seconds, marked before", 280, 50 * time.Millisecond, -time.Millisecond, false},
		{"2800 in 14 seconds", 2800, 5 * time.Millisecond, 100 * time.Millisecond, true},
	} {
		bubble.Test(t, func(t *testing.T) {
			time.Sleep(time.Hour)
			began := time.Now()
			mark := began.Add(x.mark)
			credit := &creditHistory{takes: takes, changes: []creditChange{{began.Add(-time.Hour), lagShort},
				{mark, lagMarked}}}
			sh, alerts, _ := fundingShadow(t, credit, rate)
			b := newBurst(t, sh)
			for i := range x.n {
				time.Sleep(time.Until(began.Add(time.Duration(i) * x.apart)))
				at := time.Now().Add(-time.Duration(i%7) * 10 * time.Millisecond)
				facts := at.Add(-5 * time.Millisecond)
				if latest := mark.Add(-time.Duration(1+i) * time.Microsecond); latest.Before(facts) {
					facts = latest
				}
				b.refuseOn(ws, 1000, "", at, facts)
			}
			shorts, lags := 0, 0
			for _, r := range b.wait(ws) {
				switch r.class {
				case burstShort:
					shorts++
				case burstLag:
					lags++
				default:
					t.Errorf("%s: %+v", x.name, r)
				}
				if took := r.done.Sub(r.asked); took > 3*time.Second/rate+2*takes+time.Millisecond {
					t.Errorf("%s: a refusal settled after %v", x.name, took)
				}
			}
			if shorts+lags != x.n || lags == 0 || (shorts > 0) != x.shorts {
				t.Errorf("%s: %d short, %d of a lag", x.name, shorts, lags)
			}
			if paged := alerts.taken(); len(paged) != 0 {
				t.Errorf("%s: paged %q", x.name, paged)
			}
			(&timedCredit{made: credit.made}).within(t, rate)
		})
	}
}

// TestMarkedRefusalsShareAReRead: refusals that wait together share one
// re-read, at the earliest of their facts, and each was decided within
// factsAge of it, whatever the node's clock. The rows here are marked until
// 18 s before the instant zero and again from 5 s after it.
func TestMarkedRefusalsShareAReRead(t *testing.T) {
	const ws, s = "ws-made-up-lag", time.Second
	type refusal struct{ decided, facts time.Duration }
	// a was decided on facts without the mark, b on facts of the second one,
	// as was late, a nanosecond too late for a's, and early on facts of the
	// first, before a's were read.
	a, b := refusal{3 * s, 0}, refusal{factsAge, 6 * s}
	late, early := refusal{factsAge + 1, 6 * s}, refusal{-20 * s, -25 * s}
	lag, marked := lagConfirmed, lagRereadMarked
	for _, x := range []struct {
		name     string
		refusals []refusal
		lags     []string
		rereads  []time.Duration
	}{
		{"the gate missed the mark", []refusal{b}, []string{marked}, []time.Duration{6 * s}},
		{"decided within the age of the first's facts", []refusal{a, b}, []string{lag, lag}, []time.Duration{0}},
		{"in the other order", []refusal{b, a}, []string{lag, lag}, []time.Duration{0}},
		{"decided past it", []refusal{a, late}, []string{lag, marked}, []time.Duration{0, 6 * s}},
		{"past it, in the other order", []refusal{late, a}, []string{marked, lag}, []time.Duration{6 * s, 0}},
		{"decided before the first's facts", []refusal{a, early}, []string{lag, marked}, []time.Duration{0, -25 * s}},
		{"all of them", []refusal{a, early, b, late, a}, []string{lag, marked, lag, marked, lag},
			[]time.Duration{0, -25 * s, 6 * s}},
		{"facts apart, the earliest's", []refusal{a, {2 * s, -s}, {s, -2 * s}, {4 * s, -s}}, []string{lag, lag, lag, lag},
			[]time.Duration{-2 * s}},
		{"facts too old for the first, decided since its own", []refusal{a, {s, -13 * s}}, []string{lag, lag},
			[]time.Duration{0, -13 * s}},
		{"in the other order, the second too late for the first's", []refusal{{s, -13 * s}, a}, []string{lag, lag},
			[]time.Duration{-13 * s, 0}},
		{"facts just old enough for the first", []refusal{a, {s, 3*s - factsAge}}, []string{lag, lag},
			[]time.Duration{3*s - factsAge}},
	} {
		for _, slow := range []time.Duration{0, s, -s} {
			bubble.Test(t, func(t *testing.T) {
				time.Sleep(time.Hour)
				zero := time.Now().Add(-20 * s)
				credit := &creditHistory{changes: []creditChange{{zero.Add(-time.Minute), lagMarked},
					{zero.Add(-18 * s), lagShort}, {zero.Add(5 * s), lagMarked}}}
				sh, _, _ := fundingShadow(t, credit, 5)
				b := newBurst(t, sh)
				b.slow = slow
				b.tokens(0)
				for _, r := range x.refusals {
					b.refuseOn(ws, 1000, "", zero.Add(r.decided-slow), zero.Add(r.facts-slow))
				}
				var lags []string
				for _, r := range b.wait(ws) {
					lags = append(lags, r.lag)
				}
				var rereads []time.Duration
				for _, at := range credit.rereads() {
					rereads = append(rereads, at.Sub(zero))
				}
				if !slices.Equal(lags, x.lags) || !slices.Equal(rereads, x.rereads) || credit.strongs() != 1 {
					t.Errorf("%s, %v slow: lag %q of %d read(s) and re-reads at %v; want %q of one and %v", x.name, slow, lags,
						credit.strongs(), rereads, x.lags, x.rereads)
				}
			})
		}
	}
}

// TestNoMarkThatStoodIsALag: of made-up workspaces whose mark comes and goes
// at random, and refusals decided at random on facts up to factsAge old,
// answered up to twenty seconds later, by a node's clock up to two seconds
// slow or fast: a mark that stood for the whole of the factsAge before a
// decision always pages, never a lag; a lag was confirmed at an instant of
// those without a mark, no later than the refusal's own facts; and of refusals
// of a gate that works (its facts had no mark) none pages.
func TestNoMarkThatStoodIsALag(t *testing.T) {
	const ws = "ws-made-up-lag"
	lags, stood, missed := 0, 0, 0
	for seed := range uint64(300) {
		bubble.Test(t, func(t *testing.T) {
			random := rand.New(rand.NewPCG(seed, 1))
			upTo := func(d time.Duration) time.Duration { return time.Duration(random.Int64N(int64(d) + 1)) }
			time.Sleep(time.Hour)
			works, from := seed%2 == 0, time.Now()
			credit := &creditHistory{takes: upTo(50 * time.Millisecond),
				changes: []creditChange{{from.Add(-time.Hour), lagShort}}}
			for at, mark := from.Add(-time.Minute), true; at.Before(from.Add(20 * time.Second)); mark = !mark {
				rows := lagShort
				if mark {
					rows = lagMarked
				}
				credit.changes = append(credit.changes, creditChange{at, rows})
				at = at.Add(time.Millisecond + upTo(40*time.Second))
			}
			sh, alerts, _ := fundingShadow(t, credit, 5)
			b := newBurst(t, sh)
			b.slow = upTo(4*time.Second) - 2*time.Second
			for range 40 {
				time.Sleep(upTo(time.Second))
				decided := time.Now().Add(-upTo(20 * time.Second))
				facts := decided.Add(-upTo(factsAge))
				if rows, _ := credit.at(facts); !works || !rows.Marked {
					b.refuseOn(ws, 1000, "", decided.Add(-b.slow), facts.Add(-b.slow))
				}
			}
			for _, r := range b.wait(ws) {
				decided, facts := r.p.decided.Add(b.slow), r.p.facts.Add(b.slow)
				whole := credit.stood(decided.Add(-factsAge), decided)
				switch {
				case r.class == burstLag:
					at := r.p.r.funding.lagAt
					if rows, _ := credit.at(at); whole || rows.Marked || at.After(facts) || decided.Sub(at) > factsAge {
						t.Errorf("seed %d: decided at %v on facts of %v, a lag at %v: %+v", seed, decided, facts, at, rows)
					}
					lags++
				case r.lag == lagRereadMarked:
					missed++
				case r.class != burstShort:
					t.Errorf("seed %d: %+v", seed, r)
				}
				if whole && r.outcome == fundingMarked {
					stood++
				}
			}
			if paged := alerts.taken(); works && len(paged) != 0 {
				t.Errorf("seed %d: paged %q", seed, paged)
			}
		})
	}
	// Each of those is tried many times over.
	if lags < 100 || stood < 100 || missed < 100 {
		t.Errorf("%d lag(s), %d mark(s) that stood, %d missed", lags, stood, missed)
	}
}

// TestAWorkspacesThreeReadsTakeTurns: a workspace's covered refusals wait
// each for its own re-read, more of them than the bucket reaches, as it is
// marked. Its marked refusals, which keep coming, are read and share a
// re-read in their turn, none waiting for the covered ones', nor those for
// them: a strong read, a marked re-read and a covered one, over and over.
func TestAWorkspacesThreeReadsTakeTurns(t *testing.T) {
	const ws, hold = "ws-made-up-burst", 1000
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{standing: map[string]store.CreditStanding{ws: {Headroom: []int64{hold, 0}}},
			standingAt: map[string]store.CreditStanding{ws: {Headroom: []int64{7, 0}}}}
		sh, _, _ := fundingShadow(t, credit, 5)
		b, began := newBurst(t, sh), time.Now()
		b.tokens(0)
		for i := range 20 {
			b.refuse(ws, hold, pythonReadOf(i, hold))
		}
		// They are read at 0.2 s, and the first re-read at 0.4 s.
		time.Sleep(500 * time.Millisecond)
		credit.set(ws, store.CreditStanding{Headroom: []int64{-44, 0}, Marked: true})
		for range 40 {
			b.refuse(ws, hold, "")
			time.Sleep(37 * time.Millisecond)
		}
		races, lags := 0, 0
		for _, r := range b.wait(ws) {
			switch {
			case r.class == burstRace:
				races++
			case r.class == burstLag && r.done.Sub(r.asked) <= time.Second:
				lags++
			case r.race != raceLimiter:
				t.Errorf("a refusal settled after %v: %+v", r.done.Sub(r.asked), r)
			}
		}
		kinds := ""
		for _, m := range credit.reads() {
			switch {
			case m.began.Sub(began) > fundingWait:
				// The covered refusals' wait is over.
			case m.at.IsZero():
				kinds += "s"
			case m.at.Year() == 2026:
				kinds += "p"
			default:
				kinds += "f"
			}
		}
		if want := "spsfpsfpsf"; kinds != want || races != 3 || lags != 40 {
			t.Errorf("reads %s, want %s; %d race(s) and %d lag(s)", kinds, want, races, lags)
		}
		credit.within(t, 5)
	})
}

// TestARefusalDecidedAtNoInstantPages: a decision with no instant to hold its
// facts to pages, with no re-read, whatever the facts' own, and so do facts
// of no known instant whose snapshot the database named.
func TestARefusalDecidedAtNoInstantPages(t *testing.T) {
	for _, read := range []gwstate.Read{factsRead(time.Time{}, 0), factsRead(time.Now(), 0),
		{CreditState: store.CreditState{Snapshot: time.Now()}}} {
		credit := &fakeCredit{standing: lagMarked, standingAt: lagShort}
		sh, alerts, _ := fundingShadow(t, credit, 1e9)
		r := fullResult{class: fundingCandidate}
		settleRead(sh, &Decision{Workspace: "ws-made-up-lag", Reservation: 1000}, time.Time{}, read, "", &r)
		if r.class != fundingCandidate || r.funding.lag != lagFactsAged || len(credit.readsAt()) != 0 ||
			len(alerts.taken()[AlertWouldAdmit]) != 1 {
			t.Errorf("facts %+v: class %s %+v, re-reads %v", read, r.class, r.funding, credit.readsAt())
		}
	}
}

// factsCache is a real cache filled for the case's key, which it read at the
// case's instant, and for its workspace's credit, which it read old before
// that (or after, when old is negative), at the database's snapshot.
func factsCache(t *testing.T, c authorizeCase, old time.Duration, snapshot time.Time) *gwstate.Cache {
	t.Helper()
	// The cache reads a key's credit after the key, and each read's instant
	// is one reading of its clock.
	var reads atomic.Int64
	cache, err := gwstate.NewCache(gwstate.CacheConfig{Reader: &fakeWorld{c: c, snapshot: snapshot}, Clock: func() time.Time {
		if reads.Add(1) == 1 {
			return c.at()
		}
		return c.at().Add(-old)
	}})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(cache.Close)
	for range 2 {
		if r := cache.LookupWithin(lookupHashOf(c.body()), c.at(), time.Minute); r.Key != gwstate.Cold && r.Credit != gwstate.Cold {
			return cache
		}
	}
	t.Fatalf("the cache did not fill: %+v", cache.Lookup(lookupHashOf(c.body()), c.at()))
	return nil
}

// TestTheFollowedMarkIsHeldToTheCachesRead: through the edge and the real
// cache, the rows of a request Python refuses for credit, marked since, are
// re-read at the database's timestamp of the cache's read of the facts Go's
// gate decided on, neither the request's instant nor the cache's own. Go's
// gate needs no timestamp: with none it would answer, and the refusal pages.
// Facts factsAge old are the oldest it decides on: of credit facts a
// nanosecond older, the key's fresh, Go passes, and nothing is read.
func TestTheFollowedMarkIsHeldToTheCachesRead(t *testing.T) {
	const s = time.Second
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		for _, x := range []struct {
			old      time.Duration
			snapshot time.Time
			class    string
		}{
			{0, c.at().Add(s), burstLag},
			{4 * s, c.at().Add(-3 * s), burstLag},
			{4 * s, c.at().Add(-5 * s), burstLag},
			{factsAge, c.at().Add(-factsAge), burstLag},
			{factsAge + 1, c.at(), ClassStale + ".workspace"},
			{4 * s, time.Time{}, fundingCandidate},
		} {
			credit, taken := &fakeCredit{standing: lagMarked, standingAt: lagShort}, &alerts{}
			h := newFullEdge(t, f, c, nil, func(cfg *DecideShadowConfig) {
				cfg.Cache, cfg.Credit, cfg.Alert = factsCache(t, c, x.old, x.snapshot), credit, taken.raise
			})
			h.answer(answerWith(402, errorBody(402, creditRefusal, "Insufficient credits")))
			h.send(t, c)
			strongs, rereads, page := 0, []time.Time(nil), []string(nil)
			switch x.class {
			case burstLag:
				strongs, rereads = 1, []time.Time{x.snapshot}
			case fundingCandidate:
				strongs, page = 1, []string{" funding=marked lag=" + lagFactsAged}
			}
			got, reads, at := h.edge.DecideShadowCounts().Classes, credit.reads(), credit.readsAt()
			if paged := taken.taken()[AlertWouldAdmit]; got[x.class] != 1 || len(got) != 1 ||
				!slices.EqualFunc(paged, page, strings.HasSuffix) {
				t.Errorf("facts %v old: classes %v alerts %q, want %s", x.old, got, taken.taken(), x.class)
			}
			if len(reads) != strongs+len(rereads) || !slices.EqualFunc(at, rereads, time.Time.Equal) {
				t.Errorf("facts %v old: %d read(s), re-read at %v, want %v", x.old, len(reads), at, rereads)
			}
		}
	})
}

// lateBody is a request body whose first read moves a clock on by takes: it
// comes that long after the request's head.
type lateBody struct {
	io.Reader
	late  *atomic.Int64
	takes time.Duration
}

func (b *lateBody) Read(p []byte) (int, error) {
	b.late.Store(int64(b.takes))
	return b.Reader.Read(p)
}

// TestASlowBodysFactsAreHeldToItsDecision: the gate judges its facts' age at
// the request's arrival, before its body, which may come much later. The
// shadow judges it when Go has decided, a minute before Python answers here:
// facts read before the request came, or while its body did, and then more
// than factsAge old page, with no re-read, as the mark since may have stood
// that long.
func TestASlowBodysFactsAreHeldToItsDecision(t *testing.T) {
	const s = time.Second
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		for _, x := range []struct {
			name       string
			old, takes time.Duration
			lag        string
		}{
			{"read before the request, decided as they reach the age", 14 * s, s, lagConfirmed},
			{"read before the request, decided past it", 14 * s, s + 1, lagFactsAged},
			{"read before the request, decided long past it", 14 * s, 3 * s, lagFactsAged},
			{"read as the body came, decided as they reach the age", -s, 16 * s, lagConfirmed},
			{"read as the body came, decided past it", -s, 16*s + 1, lagFactsAged},
			{"read as the body came, decided long past it", -s, 20 * s, lagFactsAged},
		} {
			credit, taken, late := &fakeCredit{standing: lagMarked, standingAt: lagShort}, &alerts{}, &atomic.Int64{}
			h := newFullEdge(t, f, c, nil, func(cfg *DecideShadowConfig) {
				cfg.Cache, cfg.Credit, cfg.Alert = factsCache(t, c, x.old, c.at().Add(-x.old)), credit, taken.raise
			})
			clock := func() time.Time { return c.at().Add(time.Duration(late.Load())) }
			decided := make(chan struct{})
			read := sync.OnceFunc(func() { close(decided) })
			h.edge.cfg.Clock, h.edge.full.clock = clock, func() time.Time {
				defer read()
				return clock()
			}
			h.answer(func(w http.ResponseWriter) {
				select {
				case <-decided:
				case <-time.After(time.Minute):
					t.Errorf("%s: the shadow took no instant of its decision before Python's answer", x.name)
				}
				late.Add(int64(time.Minute))
				answerWith(402, errorBody(402, creditRefusal, "Insufficient credits"))(w)
			})
			req := httptest.NewRequest(http.MethodPost, c.Request.Path,
				&lateBody{Reader: bytes.NewReader(c.body()), late: late, takes: x.takes})
			req.Header, req.ContentLength = c.header(), int64(len(c.body()))
			h.edge.ServeHTTP(httptest.NewRecorder(), req)
			h.compared()
			class, rereads, page := burstLag, []time.Time{c.at().Add(-x.old)}, []string(nil)
			if x.lag != lagConfirmed {
				class, rereads = fundingCandidate, nil
				page = []string{"funding=marked lag=" + x.lag}
			}
			got, paged := h.edge.DecideShadowCounts().Classes, taken.taken()[AlertWouldAdmit]
			if got[class] != 1 || len(got) != 1 || !slices.EqualFunc(credit.readsAt(), rereads, time.Time.Equal) ||
				!slices.EqualFunc(paged, page, strings.HasSuffix) {
				t.Errorf("%s: classes %v alerts %q re-reads %v", x.name, got, paged, credit.readsAt())
			}
		}
	})
}

// TestTheRaceWatchCountsALagsRead: a lag's rows were read, so it is one of
// the credit refusals the races' share is of, and it is no race.
func TestTheRaceWatchCountsALagsRead(t *testing.T) {
	credit := &fakeCredit{standing: lagMarked, standingAt: lagShort}
	sh, _, _ := fundingShadow(t, credit, 1e9)
	r := fullResult{class: fundingCandidate}
	settle(sh, &Decision{Workspace: "ws-made-up", Reservation: 1000}, "", &r)
	if w := sh.fundingRaces; r.class != burstLag || w.reads != 1 || w.races != 0 {
		t.Errorf("class %s, counted %d read(s) and %d race(s)", r.class, w.reads, w.races)
	}
}
