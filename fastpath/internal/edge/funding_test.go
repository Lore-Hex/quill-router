package edge

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// fakeCredit is a ShadowCreditReader: what its strong read answers, what
// its read at a timestamp answers (standingAt, errAt), the workspaces it was
// asked for, and the timestamps it was asked at.
type fakeCredit struct {
	mu         sync.Mutex
	standing   store.CreditStanding
	err        error
	standingAt store.CreditStanding
	errAt      error
	asked      []string
	askedAt    []time.Time
	// onRead, when set, runs at each strong read.
	onRead func()
}

func (f *fakeCredit) ReadCreditStanding(ctx context.Context, workspace string) (store.CreditStanding, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.asked = append(f.asked, workspace)
	if f.onRead != nil {
		f.onRead()
	}
	if _, bounded := ctx.Deadline(); !bounded {
		return store.CreditStanding{}, errors.New("the credit read has no deadline")
	}
	return f.standing, f.err
}

func (f *fakeCredit) ReadCreditStandingAt(ctx context.Context, workspace string, at time.Time) (store.CreditStanding,
	error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.asked = append(f.asked, workspace)
	f.askedAt = append(f.askedAt, at)
	if _, bounded := ctx.Deadline(); !bounded {
		return store.CreditStanding{}, errors.New("the credit read has no deadline")
	}
	return f.standingAt, f.errAt
}

func (f *fakeCredit) reads() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]string(nil), f.asked...)
}

func (f *fakeCredit) readsAt() []time.Time {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]time.Time(nil), f.askedAt...)
}

// TestCreditCoversIsPythonsReadingOfUnmarkedRows: the rows can take a hold
// when one row's headroom, or their sum, is at or above it, as Python's
// authorize reads unmarked rows; the sum and the largest row come with it.
// A sum past int64, either way, and no rows at all are taken as covering,
// so the shadow never calls such rows short.
func TestCreditCoversIsPythonsReadingOfUnmarkedRows(t *testing.T) {
	for _, x := range []struct {
		name      string
		rows      []int64
		hold      int64
		covers    bool
		sum, most int64
	}{
		{"one row below the hold", []int64{99}, 100, false, 99, 99},
		{"one row at the hold", []int64{100}, 100, true, 100, 100},
		{"no row at the hold, their sum one below", []int64{40, 0, 59}, 100, false, 99, 59},
		{"no row at the hold, their sum at it", []int64{40, 0, 60}, 100, true, 100, 60},
		{"a row at the hold beside one that owes", []int64{100, -70}, 100, true, 30, 100},
		{"rows that owe", []int64{-5, -7}, 1, false, -12, -5},
		{"empty rows against a hold of nothing", []int64{0, 0}, 0, true, 0, 0},
		{"a sum past the top of int64", []int64{math.MaxInt64, 1}, math.MaxInt64, true, 0, math.MaxInt64},
		{"a sum past the bottom of int64", []int64{math.MinInt64, -1}, 100, true, 0, -1},
		{"no rows", nil, 100, true, 0, 0},
	} {
		covers, sum, most := creditCovers(x.rows, x.hold)
		if covers != x.covers || sum != x.sum || most != x.most {
			t.Errorf("%s: covers %v sum %d most %d; want %v %d %d", x.name, covers, sum, most, x.covers, x.sum, x.most)
		}
	}
}

// fundingShadow is a bare shadow whose credit reader is credit (nil for
// none), with its alerts and log lines taken.
func fundingShadow(t *testing.T, credit ShadowCreditReader, readsPerSecond float64) (*fullShadow, *alerts, *logLines) {
	t.Helper()
	a, logs := &alerts{}, &logLines{}
	cfg := DecideShadowConfig{Cache: &recordingCache{}, Decides: &fakeDecides{},
		Rows: &fakeRows{by: map[string]store.AuthorizationForCompare{}}, ReadsPerSecond: readsPerSecond, Alert: a.raise}
	if credit != nil {
		cfg.Credit = credit
	}
	sh, err := newFullShadow(cfg, logs.logf, time.Now, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	return sh, a, logs
}

// factsRead is the cache's read of credit facts begun at the instant at, by
// a node's clock that is slow behind the database's, which names the instant
// too; zero, at no known instant.
func factsRead(at time.Time, slow time.Duration) gwstate.Read {
	if at.IsZero() {
		return gwstate.Read{}
	}
	return gwstate.Read{CreditReadAt: at, CreditState: store.CreditState{Snapshot: at.Add(slow)}}
}

// settle settles and counts a comparison as follow does, of a request decided
// just now on facts a second old, and waits for it.
func settle(sh *fullShadow, dec *Decision, header string, r *fullResult) {
	now := time.Now()
	settleOn(sh, dec, now, now.Add(-time.Second), header, r)
}

// settleOn is settle of a request decided at the instant at, on facts the
// cache read at the instant facts.
func settleOn(sh *fullShadow, dec *Decision, at, facts time.Time, header string, r *fullResult) {
	settleRead(sh, dec, at, factsRead(facts, 0), header, r)
}

// settleRead is settleOn of facts the cache read as read says.
func settleRead(sh *fullShadow, dec *Decision, at time.Time, read gwstate.Read, header string, r *fullResult) {
	p := sh.confirmFunding("digest", dec, at, read, header, *r)
	if p == nil {
		sh.record("digest", *r)
		return
	}
	sh.funding.unsettled.Wait()
	*r = p.r
}

// TestACreditRefusalIsSettledByTheWorkspacesRows: Python's 402
// insufficient_credits to a request Go would have answered is the
// would-admit until the workspace's credit rows, read once after the
// refusal, show no debt mark and neither a row nor their sum at the hold
// Go's decision takes: then it is funding_unchecked, counted and not paged,
// since Go checks no balance (the lease does). A row marked, and marked when
// Go read its facts, is the refusal Go's in-debt gate should have made, so it
// pages whatever the amounts; rows that cover the hold, a failed read, the
// limiter and no reader leave it the would-admit too, each named in the
// alert. Each read is of the decision's workspace, against the decision's own
// hold, with a deadline.
func TestACreditRefusalIsSettledByTheWorkspacesRows(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	in, _ := caseInputs(t, f, c)
	d := Decide(in)
	dec := d.ForShadow()
	if dec == nil || dec.Reservation < 2 || dec.Workspace != c.Facts.Key.WorkspaceID {
		t.Fatalf("the decision: %q %+v", d.Pass, dec)
	}
	hold := dec.Reservation
	refusal := pyAnswer{status: 402, body: errorBody(402, creditRefusal, "Insufficient credits")}
	wouldAdmit := ClassWouldAdmit + ".402." + creditRefusal
	settled := ClassFundingUnchecked + ".402." + creditRefusal
	failed := errors.New("synthetic credit read failure")
	for _, x := range []struct {
		name     string
		rows     []int64
		marked   bool
		err      error
		noReader bool
		noToken  bool
		class    string
		outcome  string
		reads    int
	}{
		{"unmarked, one row one below the hold", []int64{hold - 1}, false, nil, false, false, settled, fundingShort, 1},
		{"unmarked, no credit at all", []int64{0, 0, 0}, false, nil, false, false, settled, fundingShort, 1},
		{"unmarked, the sum one below the hold", []int64{hold - 2, 0, 1}, false, nil, false, false, settled,
			fundingShort, 1},
		{"unmarked, one row at the hold", []int64{0, hold}, false, nil, false, false, wouldAdmit, fundingCovered, 1},
		{"unmarked, the sum at the hold", []int64{hold - 1, 1}, false, nil, false, false, wouldAdmit, fundingCovered, 1},
		{"marked, the rows owing", []int64{-5, -9}, true, nil, false, false, wouldAdmit, fundingMarked, 2},
		{"marked, the rows short of the hold", []int64{hold - 1}, true, nil, false, false, wouldAdmit, fundingMarked, 2},
		{"marked, the rows covering the hold", []int64{hold}, true, nil, false, false, wouldAdmit, fundingMarked, 2},
		{"the read failed", nil, false, failed, false, false, wouldAdmit, fundingUnread, 1},
		{"the limiter refused the read", []int64{0}, false, nil, false, true, wouldAdmit, fundingLimiter, 0},
		{"no reader", []int64{0}, false, nil, true, false, wouldAdmit, fundingNoReader, 0},
	} {
		bubble.Test(t, func(t *testing.T) {
			rows := store.CreditStanding{Headroom: x.rows, Marked: x.marked}
			credit := &fakeCredit{standing: rows, standingAt: rows, err: x.err}
			var reader ShadowCreditReader
			if !x.noReader {
				reader = credit
			}
			rate := 1e9
			if x.noToken {
				rate = 1e-9
			}
			sh, alerts, logs := fundingShadow(t, reader, rate)
			r := compareFull(d, refusal)
			if r.class != wouldAdmit || r.funding != nil {
				t.Fatalf("%s: before the read: %+v", x.name, r)
			}
			settle(sh, dec, "", &r)
			reads := credit.reads()
			if r.class != x.class || r.funding == nil || r.funding.outcome != x.outcome || r.funding.hold != hold ||
				len(reads) != x.reads || slices.ContainsFunc(reads, func(ws string) bool { return ws != dec.Workspace }) {
				t.Errorf("%s: class %s funding %+v reads %q; want %s %s and %d read(s) of the workspace", x.name, r.class,
					r.funding, reads, x.class, x.outcome, x.reads)
				return
			}
			paged := alerts.taken()[AlertWouldAdmit]
			want := "digest: the edge would have answered an authorize Python refused: " + wouldAdmit + " funding=" + x.outcome
			if x.outcome == fundingCovered {
				// Rows that cover are settled by the read Python's refusal
				// names, and this one names none.
				want += " race=" + raceNone
			}
			if x.outcome == fundingMarked {
				// Marked rows are re-read as Go's facts read them, and these
				// were marked then too.
				want += " lag=" + lagRereadMarked
			}
			if x.class == settled && len(paged) != 0 {
				t.Errorf("%s: a settled refusal paged: %q", x.name, paged)
			}
			if x.class == wouldAdmit && (len(paged) != 1 || paged[0] != want) {
				t.Errorf("%s: alerts %q, want %q", x.name, paged, want)
			}
			if !logs.has("fastpath edge decide shadow funding: class=" + x.class + " funding=" + x.outcome + " hold=") {
				t.Errorf("%s: no funding line: %s", x.name, logs.all())
			}
			if n := sh.totals.classes[x.class]; n != 1 {
				t.Errorf("%s: classes %v", x.name, sh.totals.classes)
			}
		})
	}
}

// TestTheHoldComparedIsTheReservation: the rows are held to the credit hold
// Python refused, the decision's reservation, not to its estimate, which is
// the larger when the output budget passes the hold's bound. Rows one below
// the reservation are short; rows at the reservation, far below the
// estimate, cover it.
func TestTheHoldComparedIsTheReservation(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:estimate:hold_cap:deepseek/deepseek-v4-flash:1000+131072")
	in, _ := caseInputs(t, f, c)
	d := Decide(in)
	dec := d.ForShadow()
	if dec == nil || dec.Reservation < 2 || dec.Estimate < dec.Reservation+2 {
		t.Fatalf("the decision: %q %+v", d.Pass, dec)
	}
	refusal := pyAnswer{status: 402, body: errorBody(402, creditRefusal, "Insufficient credits")}
	for _, x := range []struct {
		name    string
		row     int64
		outcome string
	}{
		{"one below the reservation", dec.Reservation - 1, fundingShort},
		{"at the reservation", dec.Reservation, fundingCovered},
		{"between the reservation and the estimate", dec.Reservation + 1, fundingCovered},
		{"at the estimate", dec.Estimate, fundingCovered},
	} {
		credit := &fakeCredit{standing: store.CreditStanding{Headroom: []int64{x.row}}}
		sh, _, _ := fundingShadow(t, credit, 1e9)
		r := compareFull(d, refusal)
		settle(sh, dec, "", &r)
		if r.funding == nil || r.funding.outcome != x.outcome || r.funding.hold != dec.Reservation {
			t.Errorf("%s: %+v, want %s against a hold of %d", x.name, r.funding, x.outcome, dec.Reservation)
		}
	}
}

// TestTheFundingLinesAreBoundedByThePeriod: a period logs at most
// maxDifferLogs funding lines however many credit refusals it settles, each
// still counted, and the next period logs again.
func TestTheFundingLinesAreBoundedByThePeriod(t *testing.T) {
	sh, _, logs := fundingShadow(t, &fakeCredit{}, 1e9)
	settled := fullResult{class: ClassFundingUnchecked + ".402." + creditRefusal,
		funding: &fundingRead{outcome: fundingShort, hold: 5}}
	lines := func() int { return strings.Count(logs.all(), "fastpath edge decide shadow funding: ") }
	for i := 0; i < maxDifferLogs+7; i++ {
		sh.record("digest", settled)
	}
	if lines() != maxDifferLogs || sh.totals.classes[settled.class] != maxDifferLogs+7 {
		t.Fatalf("%d funding lines for %d refusals", lines(), sh.totals.classes[settled.class])
	}
	sh.flush()
	sh.record("digest", settled)
	if lines() != maxDifferLogs+1 {
		t.Fatalf("%d funding lines after the period's line", lines())
	}
}

// TestOnlyACreditRefusalReadThroughIsSettled: the credit read is made for
// Python's 402 insufficient_credits alone, read through, of a request Go
// would have answered. A 402 of another type, a 402 whose body was not
// read, any other refusal, Python's 200 and a request Go passed each keep
// their class with no read, whatever the rows would have said.
func TestOnlyACreditRefusalReadThroughIsSettled(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	in, _ := caseInputs(t, f, c)
	d := Decide(in)
	if d.ForShadow() == nil {
		t.Fatalf("the decision: %q", d.Pass)
	}
	passed := Decided{Pass: "decide.off"}
	for _, x := range []struct {
		name string
		d    Decided
		a    pyAnswer
		want string
	}{
		{"a 402 of another type", d, pyAnswer{status: 402, body: errorBody(402, "credits_not_on_this_plane", "no")},
			ClassWouldAdmit + ".402.credits_not_on_this_plane"},
		{"a 402 not read through", d, pyAnswer{status: 402, why: "bound"}, ClassWouldAdmit + ".402.unread"},
		{"a 403", d, pyAnswer{status: 403, body: errorBody(403, "forbidden", "billing_paused")},
			ClassWouldAdmit + ".403.forbidden"},
		{"a 429 named as the credit refusal", d, pyAnswer{status: 429, body: errorBody(429, creditRefusal, "no")},
			ClassWouldAdmit + ".429." + creditRefusal},
		{"a credit refusal of a request Go passed", passed,
			pyAnswer{status: 402, body: errorBody(402, creditRefusal, "no")}, ClassGoPassed + ".decide.off"},
	} {
		credit := &fakeCredit{standing: store.CreditStanding{Headroom: []int64{0}}}
		sh, _, logs := fundingShadow(t, credit, 1e9)
		r := compareFull(x.d, x.a)
		settle(sh, x.d.ForShadow(), "", &r)
		if r.class != x.want || r.funding != nil || len(credit.reads()) != 0 {
			t.Errorf("%s: class %s funding %+v reads %q; want %s and no read", x.name, r.class, r.funding,
				credit.reads(), x.want)
		}
		if strings.Contains(logs.all(), "shadow funding:") {
			t.Errorf("%s: a funding line: %s", x.name, logs.all())
		}
	}
}

// TestTheFollowedCreditRefusalIsSettledBeforeItPages: through the edge, a
// request Python refuses for credit is followed to the credit read. Rows
// that are unmarked and short of the hold count it funding_unchecked with
// no alert and no CRITICAL line, and so do rows marked since Go read its
// facts, funding_lag; rows marked then too page it as the would-admit, the
// reason in the alert. Either way the key and its workspace are evicted, as
// after any refusal of Python's.
func TestTheFollowedCreditRefusalIsSettledBeforeItPages(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	wouldAdmit := ClassWouldAdmit + ".402." + creditRefusal
	settled := ClassFundingUnchecked + ".402." + creditRefusal
	bubble.Test(t, func(t *testing.T) {
		for _, x := range []struct {
			name        string
			marked, was bool
			class       string
			alerts      int
			reads       int
		}{
			{"the balance ran out", false, false, settled, 0, 1},
			{"the workspace was marked in debt since", true, false, burstLag, 0, 2},
			{"the workspace is marked in debt", true, true, wouldAdmit, 1, 2},
		} {
			credit := &fakeCredit{standing: store.CreditStanding{Headroom: []int64{0, 0}, Marked: x.marked},
				standingAt: store.CreditStanding{Headroom: []int64{0, 0}, Marked: x.was}}
			taken := &alerts{}
			h := newFullEdge(t, f, c, nil, func(cfg *DecideShadowConfig) {
				cfg.Credit = credit
				cfg.Alert = taken.raise
			})
			// The eviction does not wait on the credit read: the key and its
			// workspace are out of the cache by the time the rows are read.
			evictedAtRead := -1
			credit.onRead = func() {
				h.cache.mu.Lock()
				evictedAtRead = len(h.cache.evicted)
				h.cache.mu.Unlock()
			}
			h.answer(answerWith(402, errorBody(402, creditRefusal, "Insufficient credits")))
			h.send(t, c)
			got := h.edge.DecideShadowCounts()
			paged := taken.taken()[AlertWouldAdmit]
			reads := credit.reads()
			if got.Classes[x.class] != 1 || len(got.Classes) != 1 || len(paged) != x.alerts || len(reads) != x.reads ||
				slices.ContainsFunc(reads, func(ws string) bool { return ws != c.Facts.Key.WorkspaceID }) {
				t.Errorf("%s: classes %v alerts %q reads %q", x.name, got.Classes, paged, reads)
			}
			if x.alerts == 1 && !strings.HasSuffix(paged[0], wouldAdmit+" funding="+fundingMarked+" lag="+lagRereadMarked) {
				t.Errorf("%s: the alert %q", x.name, paged[0])
			}
			if strings.Contains(h.logs.all(), "CRITICAL") {
				t.Errorf("%s: a CRITICAL line beside the alert path: %s", x.name, h.logs.all())
			}
			// The period's line counts a settled refusal in its classes and
			// not among the would-admits.
			h.edge.full.flush()
			if want := "would_admit_python_refused=" + strconv.Itoa(x.alerts) + " "; !strings.Contains(h.logs.all(), want) ||
				!strings.Contains(h.logs.all(), `"`+x.class+`":1`) {
				t.Errorf("%s: the period's line: %s", x.name, h.logs.all())
			}
			h.cache.mu.Lock()
			evicted, workspaces := h.cache.evicted, h.cache.workspaces
			h.cache.mu.Unlock()
			if len(evicted) != 1 || len(workspaces) != 1 || workspaces[0] != c.Facts.Key.WorkspaceID {
				t.Errorf("%s: evicted %v and %v", x.name, evicted, workspaces)
			}
			if evictedAtRead != 1 {
				t.Errorf("%s: %d eviction(s) before the credit read", x.name, evictedAtRead)
			}
		}
	})
}

// incidentHold is the hold of the 2026-11-18 07:42:14Z page (tr-fastpath-16):
// a workspace of 32 credit rows nearly out of credit while bursting holds of
// about $0.08, whose rows, read by the shadow after Python's refusal, covered
// the hold by their sum (87,331), a hold released since Python's read.
const incidentHold = 82_074

// incidentRows are 32 rows of headroom whose sum is sum and largest most.
func incidentRows(sum, most int64) []int64 {
	rows := make([]int64, 32)
	rows[0] = most
	for i, left := 1, sum-most; left > 0; i++ {
		rows[i] = min(most, left)
		left -= rows[i]
	}
	return rows
}

// TestTheIncidentsRaceIsCountedNotPaged: the 2026-11-18 07:42:14Z page, by
// its own figures. Python refused a hold of 82,074 to a workspace of 32
// rows; the shadow's read after it covered the hold by the sum (87,331, the
// largest row 40,896). Python's read, named on its 402 and re-read by the
// shadow at exactly its timestamp, did not (75,869, the sum the shadow read
// on a refusal two seconds before): a hold released between the two reads,
// funding_race, counted and never paged, its line carrying all three reads.
// The same refusal from a Python that names no read pages as it did.
func TestTheIncidentsRaceIsCountedNotPaged(t *testing.T) {
	pythonAt := time.Date(2026, 11, 18, 7, 42, 14, 889_123_456, time.UTC)
	named := "read=remembered read_at=2026-11-18T07:42:14.889123456Z hold=82074 rows=32 sum=75869 most=40896"
	dec := &Decision{Workspace: "ws-made-up-incident", Reservation: incidentHold}
	race := ClassFundingRace + ".402." + creditRefusal
	for _, x := range []struct {
		name, header, class, line string
		alerts, rereads           int
	}{
		{"Python names its read", named, race, "class=" + race + " funding=covered hold=82074 rows=32 sum=87331 " +
			"most=40896 race=confirmed python=remembered python_at=2026-11-18T07:42:14.889123456Z python_hold=82074 " +
			"python_rows=32 python_sum=75869 python_most=40896 reread_rows=32 reread_sum=75869 reread_most=40896 digest",
			0, 1},
		{"Python names none", "", fundingCandidate, "class=" + fundingCandidate + " funding=covered hold=82074 " +
			"rows=32 sum=87331 most=40896 race=none digest", 1, 0},
	} {
		credit := &fakeCredit{standing: store.CreditStanding{Headroom: incidentRows(87_331, 40_896)},
			standingAt: store.CreditStanding{Headroom: incidentRows(75_869, 40_896)}}
		sh, alerts, logs := fundingShadow(t, credit, 1e9)
		r := fullResult{class: fundingCandidate}
		settle(sh, dec, x.header, &r)
		paged := alerts.taken()[AlertWouldAdmit]
		rereads := credit.readsAt()
		if r.class != x.class || len(paged) != x.alerts || len(rereads) != x.rereads {
			t.Errorf("%s: class %s alerts %q re-reads %v", x.name, r.class, paged, rereads)
			continue
		}
		if x.rereads == 1 && !rereads[0].Equal(pythonAt) {
			t.Errorf("%s: re-read at %v, not Python's read timestamp", x.name, rereads)
		}
		if x.alerts == 1 && paged[0] != "digest: the edge would have answered an authorize Python refused: "+
			fundingCandidate+" funding=covered race=none" {
			t.Errorf("%s: the alert %q", x.name, paged[0])
		}
		if !logs.has("fastpath edge decide shadow funding: " + x.line) {
			t.Errorf("%s: no funding line %q: %s", x.name, x.line, logs.all())
		}
	}
}

// TestACoveredCreditRefusalIsSettledByPythonsRead: rows that cover the hold,
// unmarked, after Python's credit refusal are a race (funding_race, counted,
// never paged) only when the read Python's 402 names (its
// X-TR-Credit-Refusal-Read) was held to the same hold, neither a row nor the
// sum it read reached it, and, for a snapshot, the same rows re-read at its
// exact read timestamp, unmarked, did not either. A locked read (no read
// timestamp) is taken on Python's figures, with no re-read. Everything else
// pages as before, the reason in the alert: no read named, one not in
// Python's form, another hold, Python's own read reaching the hold, no
// re-read (the limiter, a failure), or re-read rows that reach the hold, or
// are marked, as they were when Go read its facts too
// (TestAMarkGoneBeforeTheShadowsReadIsHeldToTheFactsToo).
func TestACoveredCreditRefusalIsSettledByPythonsRead(t *testing.T) {
	const hold = 1_000
	pythonAt := time.Date(2026, 11, 18, 7, 42, 14, 7, time.UTC)
	snapshot := func(hold, rows, sum, most int64) string {
		return "read=remembered read_at=2026-11-18T07:42:14.000000007Z hold=" + strconv.FormatInt(hold, 10) +
			" rows=" + strconv.FormatInt(rows, 10) + " sum=" + strconv.FormatInt(sum, 10) + " most=" +
			strconv.FormatInt(most, 10)
	}
	locked := func(hold, rows, sum, most int64) string {
		return "read=rebalance hold=" + strconv.FormatInt(hold, 10) + " rows=" + strconv.FormatInt(rows, 10) +
			" sum=" + strconv.FormatInt(sum, 10) + " most=" + strconv.FormatInt(most, 10)
	}
	short := store.CreditStanding{Headroom: []int64{600, 300}}
	failed := errors.New("synthetic credit read failure")
	race := ClassFundingRace + ".402." + creditRefusal
	for _, x := range []struct {
		name    string
		header  string
		at      store.CreditStanding
		errAt   error
		rate    float64
		class   string
		race    string
		rereads int
	}{
		{"a snapshot short, its rows re-read short", snapshot(hold, 2, 900, 600), short, nil, 1e9, race,
			raceConfirmed, 1},
		{"a snapshot short by its sum beside a row that owes, re-read so", snapshot(hold, 2, -5, 999),
			store.CreditStanding{Headroom: []int64{999, -1004}}, nil, 1e9, race, raceConfirmed, 1},
		{"a snapshot short, its rows re-read reaching the hold by a row", snapshot(hold, 2, 900, 600),
			store.CreditStanding{Headroom: []int64{1000, -100}}, nil, 1e9, fundingCandidate, raceRereadCovers, 1},
		{"a snapshot short, its rows re-read reaching the hold by the sum", snapshot(hold, 2, 900, 600),
			store.CreditStanding{Headroom: []int64{600, 400}}, nil, 1e9, fundingCandidate, raceRereadCovers, 1},
		{"a snapshot short, its rows re-read marked", snapshot(hold, 2, 900, 600),
			store.CreditStanding{Headroom: []int64{600, 300}, Marked: true}, nil, 1e9, fundingCandidate,
			// And marked at Go's facts too, by a second re-read.
			raceRereadMarked, 2},
		{"a snapshot short, its re-read failed", snapshot(hold, 2, 900, 600), short, failed, 1e9, fundingCandidate,
			raceUnread, 1},
		{"a snapshot short, no token for its re-read", snapshot(hold, 2, 900, 600), short, nil, 1e-9, fundingCandidate,
			raceLimiter, 0},
		{"a locked read short", locked(hold, 2, 999, 999), short, nil, 1e9, race, raceConfirmed, 0},
		{"a locked read short by its sum beside a row that owes", locked(hold, 2, -5, 999), short, nil, 1e9, race,
			raceConfirmed, 0},
		{"Python's snapshot at the hold by its sum", snapshot(hold, 2, 1000, 600), short, nil, 1e9,
			fundingCandidate, racePythonCovers, 0},
		{"Python's locked read at the hold by a row", locked(hold, 2, 900, 1000), short, nil, 1e9, fundingCandidate,
			racePythonCovers, 0},
		{"Python held its read to another hold", snapshot(hold+1, 2, 900, 600), short, nil, 1e9, fundingCandidate,
			raceHold, 0},
		{"Python held its locked read to another hold", locked(hold-1, 2, 900, 600), short, nil, 1e9,
			fundingCandidate, raceHold, 0},
		{"no read named", "", short, nil, 1e9, fundingCandidate, raceNone, 0},
		{"a read timestamp of seven digits",
			"read=remembered read_at=2026-11-18T07:42:14.0000007Z hold=1000 rows=2 sum=900 most=600", short, nil,
			1e9, fundingCandidate, raceMalformed, 0},
		{"a read timestamp with an offset",
			"read=remembered read_at=2026-11-18T07:42:14.000000007+00:00 hold=1000 rows=2 sum=900 most=600", short,
			nil, 1e9, fundingCandidate, raceMalformed, 0},
		{"an empty read timestamp", "read=remembered read_at= hold=1000 rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceMalformed, 0},
		{"a read named in capitals", "read=Rebalance hold=1000 rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceMalformed, 0},
		{"the fields out of order", "hold=1000 read=rebalance rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceMalformed, 0},
		{"a field more", "read=rebalance hold=1000 rows=2 sum=900 most=600 marked=false", short, nil, 1e9,
			fundingCandidate, raceMalformed, 0},
		{"no rows", "read=rebalance hold=1000 rows=0 sum=0 most=0", short, nil, 1e9, fundingCandidate,
			raceMalformed, 0},
		{"a hold past int64", "read=rebalance hold=9223372036854775808 rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceMalformed, 0},
		{"a snapshot of fewer rows than the shadow's read", snapshot(hold, 1, 900, 900), short, nil, 1e9,
			fundingCandidate, raceRows, 0},
		{"a snapshot of more rows than the shadow's read", snapshot(hold, 3, 900, 600), short, nil, 1e9,
			fundingCandidate, raceRows, 0},
		{"a locked read of fewer rows than the shadow's read", locked(hold, 1, 900, 900), short, nil, 1e9,
			fundingCandidate, raceRows, 0},
		{"a snapshot whose rows re-read at its timestamp are more", snapshot(hold, 2, 900, 600),
			store.CreditStanding{Headroom: []int64{600, 300, 0}}, nil, 1e9, fundingCandidate, raceRows, 1},
		{"a remembered read with no read timestamp", "read=remembered hold=1000 rows=2 sum=900 most=600", short, nil,
			1e9, fundingCandidate, raceReadAtNone, 0},
		{"a heal read with no read timestamp", "read=heal hold=1000 rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceReadAtNone, 0},
		{"a headroom read with no read timestamp", "read=headroom hold=1000 rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceReadAtNone, 0},
		{"a locked read with a read timestamp",
			"read=rebalance read_at=2026-11-18T07:42:14.000000007Z hold=1000 rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceMalformed, 0},
		{"a read of a name Python does not write", "read=lease hold=1000 rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceMalformed, 0},
		{"a read of a name Python does not write, with a read timestamp",
			"read=lease read_at=2026-11-18T07:42:14.000000007Z hold=1000 rows=2 sum=900 most=600", short, nil, 1e9,
			fundingCandidate, raceMalformed, 0},
	} {
		bubble.Test(t, func(t *testing.T) {
			credit := &fakeCredit{standing: store.CreditStanding{Headroom: []int64{1000, 500}}, standingAt: x.at,
				errAt: x.errAt}
			sh, alerts, logs := fundingShadow(t, credit, x.rate)
			// Where the rate makes no token within the wait, the one there is:
			// the first read's.
			sh.funding.bucket.tokens = max(1, x.rate)
			r := fullResult{class: fundingCandidate}
			settle(sh, &Decision{Workspace: "ws-made-up", Reservation: hold}, x.header, &r)
			rereads := credit.readsAt()
			lag := ""
			if x.race == raceRereadMarked {
				lag = lagRereadMarked
			}
			if r.class != x.class || r.funding == nil || r.funding.outcome != fundingCovered || r.funding.race != x.race ||
				r.funding.lag != lag || len(rereads) != x.rereads || (x.rereads >= 1 && !rereads[0].Equal(pythonAt)) {
				t.Errorf("%s: class %s funding %+v re-reads %v; want %s race=%s and %d re-read(s)", x.name, r.class,
					r.funding, rereads, x.class, x.race, x.rereads)
				return
			}
			paged := alerts.taken()[AlertWouldAdmit]
			why := map[string]string{"funding": "covered", "race": x.race, "lag": lag}
			if x.class == race && len(paged) != 0 {
				t.Errorf("%s: a race paged: %q", x.name, paged)
			}
			if x.class == fundingCandidate && (len(paged) != 1 || !strings.Contains(paged[0],
				"the edge would have answered an authorize Python refused: "+fundingCandidate+" ") || !says(paged[0], why)) {
				t.Errorf("%s: alerts %q, want one with %v", x.name, paged, why)
			}
			for name, value := range map[string]string{"class": x.class, "hold": "1000", "rows": "2", "sum": "1500",
				"most": "1000"} {
				why[name] = value
			}
			if lines := logs.with("fastpath edge decide shadow funding: "); len(lines) != 1 || !says(lines[0], why) {
				t.Errorf("%s: funding lines %q, want one with %v", x.name, lines, why)
			}
			if n := sh.totals.classes[x.class]; n != 1 {
				t.Errorf("%s: classes %v", x.name, sh.totals.classes)
			}
		})
	}
}

// TestOnlyCoveringRowsConsultPythonsRead: the read Python's 402 names
// settles nothing but rows that cover the hold: rows short of it are the
// balance (funding_unchecked), with no re-read, and rows marked when Go read
// its facts page, by one re-read that is not at Python's timestamp, whatever
// Python's read says.
func TestOnlyCoveringRowsConsultPythonsRead(t *testing.T) {
	pythonAt := time.Date(2026, 11, 18, 7, 42, 14, 7, time.UTC)
	header := "read=remembered read_at=" + pythonAt.Format(readAtLayout) + " hold=1000 rows=2 sum=1500 most=1000"
	for _, x := range []struct {
		name     string
		standing store.CreditStanding
		class    string
		outcome  string
		rereads  int
	}{
		{"rows short of the hold", store.CreditStanding{Headroom: []int64{600, 300}},
			ClassFundingUnchecked + ".402." + creditRefusal, fundingShort, 0},
		{"marked rows that cover", store.CreditStanding{Headroom: []int64{1000, 500}, Marked: true},
			fundingCandidate, fundingMarked, 1},
	} {
		credit := &fakeCredit{standing: x.standing,
			standingAt: store.CreditStanding{Headroom: []int64{1}, Marked: x.standing.Marked}}
		sh, _, _ := fundingShadow(t, credit, 1e9)
		r := fullResult{class: fundingCandidate}
		settle(sh, &Decision{Workspace: "ws-made-up", Reservation: 1000}, header, &r)
		if r.class != x.class || r.funding.outcome != x.outcome || r.funding.race != "" || r.funding.python != nil ||
			len(credit.readsAt()) != x.rereads || slices.ContainsFunc(credit.readsAt(), pythonAt.Equal) {
			t.Errorf("%s: class %s funding %+v re-reads %v", x.name, r.class, r.funding, credit.readsAt())
		}
	}
}

// TestTheFollowedRefusalCarriesPythonsReadToTheShadow: through the edge, the
// read Python's 402 names rides on its answer's header to the shadow, which
// re-reads the rows at its timestamp: rows short there, covering after, are
// counted as the race, with no alert.
func TestTheFollowedRefusalCarriesPythonsReadToTheShadow(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	in, _ := caseInputs(t, f, c)
	dec := Decide(in).ForShadow()
	if dec == nil || dec.Reservation < 2 {
		t.Fatalf("the decision: %+v", dec)
	}
	hold := dec.Reservation
	pythonAt := time.Date(2026, 11, 18, 7, 42, 14, 889_123_456, time.UTC)
	header := "read=heal read_at=" + pythonAt.Format(readAtLayout) + " hold=" + strconv.FormatInt(hold, 10) +
		" rows=2 sum=" + strconv.FormatInt(hold-1, 10) + " most=" + strconv.FormatInt(hold-1, 10)
	bubble.Test(t, func(t *testing.T) {
		credit := &fakeCredit{standing: store.CreditStanding{Headroom: []int64{hold, 0}},
			standingAt: store.CreditStanding{Headroom: []int64{hold - 1, 0}}}
		taken := &alerts{}
		h := newFullEdge(t, f, c, nil, func(cfg *DecideShadowConfig) {
			cfg.Credit = credit
			cfg.Alert = taken.raise
		})
		h.answer(answerWith(402, errorBody(402, creditRefusal, "Insufficient credits"), CreditRefusalReadHeader, header))
		h.send(t, c)
		race := ClassFundingRace + ".402." + creditRefusal
		got := h.edge.DecideShadowCounts()
		rereads := credit.readsAt()
		if got.Classes[race] != 1 || len(got.Classes) != 1 || len(taken.taken()[AlertWouldAdmit]) != 0 ||
			len(rereads) != 1 || !rereads[0].Equal(pythonAt) {
			t.Errorf("classes %v alerts %v re-reads %v", got.Classes, taken.taken(), rereads)
		}
	})
}

// TestPythonsCreditRefusalReadVectorsParse: every header Python writes
// (fastpath/testdata/credit_refusal_read_vectors_v1.json, written from
// trusted_router.credit_refusal_read and held to it by
// tests/test_credit_refusal_read.py) reads back as the read it names: the
// header's name, the read, its timestamp to the nanosecond (none for a
// locked read), the hold and the rows' figures, int64's bounds included.
func TestPythonsCreditRefusalReadVectorsParse(t *testing.T) {
	text, err := os.ReadFile(filepath.Join("..", "..", "testdata", "credit_refusal_read_vectors_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var v struct {
		Header string `json:"header"`
		Cases  []struct {
			Read            string `json:"read"`
			ReadTimestampNs *int64 `json:"read_timestamp_ns"`
			Hold            int64  `json:"hold"`
			Rows            int    `json:"rows"`
			Sum             int64  `json:"sum"`
			Most            int64  `json:"most"`
			Header          string `json:"header"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(text, &v); err != nil {
		t.Fatal(err)
	}
	if v.Header != CreditRefusalReadHeader || len(v.Cases) < 7 {
		t.Fatalf("the vectors name %q with %d case(s)", v.Header, len(v.Cases))
	}
	for _, c := range v.Cases {
		got, why := parseCreditRefusalRead(c.Header)
		if why != "" || got == nil {
			t.Errorf("%q: %s", c.Header, why)
			continue
		}
		wantAt := time.Time{}
		if c.ReadTimestampNs != nil {
			wantAt = time.Unix(0, *c.ReadTimestampNs).UTC()
		}
		if got.read != c.Read || !got.at.Equal(wantAt) || got.at.IsZero() != wantAt.IsZero() || got.hold != c.Hold ||
			got.rows != c.Rows || got.sum != c.Sum || got.most != c.Most {
			t.Errorf("%q read as %+v", c.Header, *got)
		}
	}
}

// TestALockedReadOfFewerRowsPages is the review's probe: Python's rebalance
// read rows 0 to 15 of a count it held while the workspace has 32 rows, and
// the 16 it read are short of the hold while the 32 the shadow read cover
// it. Python's figures are not of the rows there are, so nothing is
// confirmed: it pages race=rows. The same read of all 32 rows is the race.
func TestALockedReadOfFewerRowsPages(t *testing.T) {
	covering := make([]int64, 32)
	for i := range covering {
		covering[i] = 40
	}
	for _, x := range []struct {
		name, header, class, race string
		alerts                    int
	}{
		{"16 of 32 rows", "read=rebalance hold=1000 rows=16 sum=640 most=40", fundingCandidate, raceRows, 1},
		{"all 32 rows", "read=rebalance hold=1000 rows=32 sum=640 most=40", ClassFundingRace + ".402." + creditRefusal,
			raceConfirmed, 0},
	} {
		credit := &fakeCredit{standing: store.CreditStanding{Headroom: covering}}
		sh, alerts, _ := fundingShadow(t, credit, 1e9)
		r := fullResult{class: fundingCandidate}
		settle(sh, &Decision{Workspace: "ws-made-up", Reservation: 1000}, x.header, &r)
		if r.class != x.class || r.funding.race != x.race || len(alerts.taken()[AlertWouldAdmit]) != x.alerts {
			t.Errorf("%s: class %s race %s alerts %v", x.name, r.class, r.funding.race, alerts.taken())
		}
	}
}

// TestTheFundingRaceRateIsWatched: confirmed races past FundingRaceShare of
// the hour's credit refusals whose rows were read, and at least
// FundingRaceMin of them, raise AlertFundingRace; a share at or under it, too
// few races, or races older than the hour raise nothing. Refusals with no
// read (the limiter, no reader) are not in the share.
func TestTheFundingRaceRateIsWatched(t *testing.T) {
	race := fullResult{class: ClassFundingRace + ".402." + creditRefusal,
		funding: &fundingRead{outcome: fundingCovered, race: raceConfirmed}}
	short := fullResult{class: ClassFundingUnchecked + ".402." + creditRefusal, funding: &fundingRead{outcome: fundingShort}}
	unread := fullResult{class: fundingCandidate, funding: &fundingRead{outcome: fundingLimiter}}
	t0 := time.Date(2026, 11, 18, 8, 0, 0, 0, time.UTC)
	for _, x := range []struct {
		name                  string
		races, shorts, unread int
		alerts                int
	}{
		{"6 races of 100 reads", 6, 94, 0, 1},
		{"5 races of 100 reads, at the share", 5, 95, 0, 0},
		{"4 races of 4 reads, too few", 4, 0, 0, 0},
		{"5 races of 5 reads beside refusals with no read", 5, 0, 500, 1},
	} {
		sh, alerts, _ := fundingShadow(t, &fakeCredit{}, 1e9)
		for i := 0; i < x.races; i++ {
			sh.record("digest", race)
		}
		for i := 0; i < x.shorts; i++ {
			sh.record("digest", short)
		}
		for i := 0; i < x.unread; i++ {
			sh.record("digest", unread)
		}
		sh.mu.Lock()
		sh.fundingRaceAlerts(t0)
		sh.mu.Unlock()
		got := alerts.taken()[AlertFundingRace]
		if len(got) != x.alerts {
			t.Errorf("%s: alerts %q", x.name, got)
		}
		if x.alerts == 1 && !strings.Contains(got[0], "confirmed "+strconv.Itoa(x.races)+" funding races of "+
			strconv.Itoa(x.races+x.shorts)+" credit refusals") {
			t.Errorf("%s: the alert %q", x.name, got[0])
		}
		// An hour on, with nothing new, the races have left the window.
		sh.mu.Lock()
		sh.fundingRaceAlerts(t0.Add(raceWindow + time.Minute))
		sh.mu.Unlock()
		if again := alerts.taken()[AlertFundingRace]; len(again) != 0 {
			t.Errorf("%s: alerts once the hour passed: %q", x.name, again)
		}
	}
	// The period's flush closes the period and raises it the same way.
	sh, alerts, _ := fundingShadow(t, &fakeCredit{}, 1e9)
	for i := 0; i < FundingRaceMin; i++ {
		sh.record("digest", race)
	}
	sh.flush()
	if got := alerts.taken()[AlertFundingRace]; len(got) != 1 {
		t.Errorf("the flush raised %q", got)
	}
}

// TestFundingRaceAlertsOnlyWhenTheHourChanges: AlertFundingRace fires when
// the rolling hour's condition newly holds or when the closing period added
// a race, not on every quiet minute while the hour still holds.
func TestFundingRaceAlertsOnlyWhenTheHourChanges(t *testing.T) {
	race := fullResult{class: ClassFundingRace + ".402." + creditRefusal,
		funding: &fundingRead{outcome: fundingCovered, race: raceConfirmed}}
	short := fullResult{class: ClassFundingUnchecked + ".402." + creditRefusal, funding: &fundingRead{outcome: fundingShort}}
	t0 := time.Date(2026, 12, 13, 0, 55, 0, 0, time.UTC)
	closePeriod := func(sh *fullShadow, a *alerts, at time.Time) []string {
		sh.mu.Lock()
		sh.fundingRaceAlerts(at)
		sh.mu.Unlock()
		return a.taken()[AlertFundingRace]
	}

	t.Run("burst_then_quiet_hour", func(t *testing.T) {
		sh, a, _ := fundingShadow(t, &fakeCredit{}, 1e9)
		for range 5 {
			sh.record("digest", race)
		}
		for range 56 {
			sh.record("digest", short)
		}
		got := closePeriod(sh, a, t0)
		if len(got) != 1 || !strings.Contains(got[0], "confirmed 5 funding races of 61 credit refusals") ||
			!strings.Contains(got[0], "(races in 1 period)") {
			t.Fatalf("burst period: %q", got)
		}
		for m := 1; m <= 59; m++ {
			if again := closePeriod(sh, a, t0.Add(time.Duration(m)*time.Minute)); len(again) != 0 {
				t.Fatalf("quiet minute %d raised %q", m, again)
			}
		}
		if after := closePeriod(sh, a, t0.Add(raceWindow)); len(after) != 0 {
			t.Fatalf("after hour passed: %q", after)
		}
	})

	t.Run("later_period_adds_a_race", func(t *testing.T) {
		sh, a, _ := fundingShadow(t, &fakeCredit{}, 1e9)
		for range 5 {
			sh.record("digest", race)
		}
		for range 56 {
			sh.record("digest", short)
		}
		if got := closePeriod(sh, a, t0); len(got) != 1 || !strings.Contains(got[0], "(races in 1 period)") {
			t.Fatalf("first period: %q", got)
		}
		for m := 1; m <= 9; m++ {
			if again := closePeriod(sh, a, t0.Add(time.Duration(m)*time.Minute)); len(again) != 0 {
				t.Fatalf("quiet minute %d raised %q", m, again)
			}
		}
		sh.record("digest", race)
		got := closePeriod(sh, a, t0.Add(10*time.Minute))
		if len(got) != 1 || !strings.Contains(got[0], "confirmed 6 funding races of 62 credit refusals") ||
			!strings.Contains(got[0], "(races in 2 periods)") {
			t.Fatalf("period adding one race: %q", got)
		}
		if again := closePeriod(sh, a, t0.Add(11*time.Minute)); len(again) != 0 {
			t.Fatalf("quiet minute after second race: %q", again)
		}
	})

	t.Run("lapses_and_holds_again", func(t *testing.T) {
		sh, a, _ := fundingShadow(t, &fakeCredit{}, 1e9)
		for range 5 {
			sh.record("digest", race)
		}
		for range 56 {
			sh.record("digest", short)
		}
		if got := closePeriod(sh, a, t0); len(got) != 1 || !strings.Contains(got[0], "(races in 1 period)") {
			t.Fatalf("first burst: %q", got)
		}
		if again := closePeriod(sh, a, t0.Add(time.Minute)); len(again) != 0 {
			t.Fatalf("quiet minute while holding: %q", again)
		}
		// Races age out; condition lapses.
		if lapsed := closePeriod(sh, a, t0.Add(raceWindow)); len(lapsed) != 0 {
			t.Fatalf("at lapse: %q", lapsed)
		}
		// Condition holds again in a fresh period.
		for range 5 {
			sh.record("digest", race)
		}
		for range 56 {
			sh.record("digest", short)
		}
		if got := closePeriod(sh, a, t0.Add(raceWindow+time.Minute)); len(got) != 1 ||
			!strings.Contains(got[0], "(races in 1 period)") {
			t.Fatalf("second burst after lapse: %q", got)
		}
		if again := closePeriod(sh, a, t0.Add(raceWindow+2*time.Minute)); len(again) != 0 {
			t.Fatalf("quiet minute after second burst: %q", again)
		}
	})

	t.Run("older_reads_age_out", func(t *testing.T) {
		sh, a, _ := fundingShadow(t, &fakeCredit{}, 1e9)
		for range 100 {
			sh.record("digest", short)
		}
		if got := closePeriod(sh, a, t0); len(got) != 0 {
			t.Fatalf("initial non-race reads: %q", got)
		}
		for range 5 {
			sh.record("digest", race)
		}
		// 5 of 105 is under 5%.
		if got := closePeriod(sh, a, t0.Add(5*time.Minute)); len(got) != 0 {
			t.Fatalf("below share: %q", got)
		}
		for m := 6; m <= 59; m++ {
			if got := closePeriod(sh, a, t0.Add(time.Duration(m)*time.Minute)); len(got) != 0 {
				t.Fatalf("minute %d before old reads age out: %q", m, got)
			}
		}
		// At +60m the 100 reads from t0 age out, leaving 5 races of 5 reads with no new race.
		got := closePeriod(sh, a, t0.Add(raceWindow))
		if len(got) != 1 || !strings.Contains(got[0], "confirmed 5 funding races of 5 credit refusals") ||
			!strings.Contains(got[0], "(races in 1 period)") {
			t.Fatalf("when older reads age out: %q", got)
		}
		for m := 61; m <= 64; m++ {
			if again := closePeriod(sh, a, t0.Add(time.Duration(m)*time.Minute)); len(again) != 0 {
				t.Fatalf("quiet minute %d after aged-out alert: %q", m, again)
			}
		}
		if after := closePeriod(sh, a, t0.Add(65*time.Minute)); len(after) != 0 {
			t.Fatalf("after races age out: %q", after)
		}
	})
}

// timedCredit is a ShadowCreditReader for a burst: each read takes a while
// (a workspace's strong reads slow's, if it names one) and answers the
// workspace's rows as they stood when it began, as a Spanner read does, the
// strong reads standing's and the reads at a timestamp standingAt's. It notes
// every read, in the order they began.
type timedCredit struct {
	takes time.Duration
	slow  map[string]time.Duration

	mu                   sync.Mutex
	standing, standingAt map[string]store.CreditStanding
	err                  error
	made                 []timedRead
}

type timedRead struct {
	workspace    string
	at           time.Time
	began, ended time.Time
}

func (c *timedCredit) read(workspace string, at time.Time) (store.CreditStanding, error) {
	c.mu.Lock()
	rows, err, i, takes := c.standing[workspace], c.err, len(c.made), c.takes
	if slow, ok := c.slow[workspace]; ok && at.IsZero() {
		takes = slow
	}
	if !at.IsZero() {
		rows = c.standingAt[workspace]
	}
	c.made = append(c.made, timedRead{workspace: workspace, at: at, began: time.Now()})
	c.mu.Unlock()
	time.Sleep(takes)
	c.mu.Lock()
	c.made[i].ended = time.Now()
	c.mu.Unlock()
	return rows, err
}

func (c *timedCredit) ReadCreditStanding(_ context.Context, workspace string) (store.CreditStanding, error) {
	return c.read(workspace, time.Time{})
}

func (c *timedCredit) ReadCreditStandingAt(_ context.Context, workspace string, at time.Time) (store.CreditStanding,
	error) {
	return c.read(workspace, at)
}

// set changes the rows the workspace's strong reads find from now on.
func (c *timedCredit) set(workspace string, rows store.CreditStanding) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.standing[workspace] = rows
}

func (c *timedCredit) reads() []timedRead {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]timedRead(nil), c.made...)
}

// within holds the reads made to the bucket of rate tokens refilled at rate
// a second: between any two of them, no more than the bucket and what it
// took in meanwhile.
func (c *timedCredit) within(t *testing.T, rate float64) {
	t.Helper()
	made := c.reads()
	for i := range made {
		for j := i; j < len(made); j++ {
			apart := made[j].began.Sub(made[i].began).Seconds()
			if n := float64(j - i + 1); n > rate+rate*apart+1e-6 {
				t.Fatalf("%v reads in %v s, at %v a second", n, apart, rate)
			}
		}
	}
}

// burst sends credit refusals to a shadow, as follow does, and notes when
// each is counted.
type burst struct {
	t        *testing.T
	sh       *fullShadow
	refusals []*burstRefusal
	// slow is how far the node's clock, which the refusals' instants are by,
	// is behind the database's, the bubble's.
	slow time.Duration

	mu      sync.Mutex
	counted map[*fundingRead]time.Time
}

// burstRefusal is one refusal of a burst: its workspace, when Python's
// answer was in and when it was settled, and what it was settled as.
type burstRefusal struct {
	p                  *fundingRefusal
	workspace          string
	asked, done        time.Time
	class              string
	outcome, race, lag string
}

func newBurst(t *testing.T, sh *fullShadow) *burst {
	b := &burst{t: t, sh: sh, counted: map[*fundingRead]time.Time{}}
	count := sh.funding.count
	sh.funding.count = func(digest string, r fullResult) {
		count(digest, r)
		b.mu.Lock()
		defer b.mu.Unlock()
		if _, twice := b.counted[r.funding]; twice {
			t.Errorf("a refusal is counted twice: %s %+v", r.class, *r.funding)
		}
		b.counted[r.funding] = time.Now()
	}
	return b
}

// refuse sends one, of a request decided just now on facts a second old.
func (b *burst) refuse(workspace string, hold int64, header string) {
	now := time.Now()
	b.refuseOn(workspace, hold, header, now, now.Add(-time.Second))
}

// refuseOn sends one, of a request decided at the instant at, on facts the
// cache read at the instant facts.
func (b *burst) refuseOn(workspace string, hold int64, header string, at, facts time.Time) {
	r := &burstRefusal{workspace: workspace, asked: time.Now()}
	r.p = b.sh.confirmFunding("digest", &Decision{Workspace: workspace, Reservation: hold}, at,
		factsRead(facts, b.slow), header, fullResult{class: fundingCandidate})
	b.refusals = append(b.refusals, r)
}

// wait waits for the refusals sent, each counted once and nothing of any
// kept, and is the workspace's among them.
func (b *burst) wait(workspace string) (out []*burstRefusal) {
	b.t.Helper()
	q := b.sh.funding
	q.unsettled.Wait()
	q.mu.Lock()
	if q.held != 0 || len(q.lanes) != 0 || len(q.turns) != 0 {
		b.t.Errorf("%d refusal(s) and %d workspace(s) still held, %d in turn", q.held, len(q.lanes), len(q.turns))
	}
	q.mu.Unlock()
	b.mu.Lock()
	defer b.mu.Unlock()
	if len(b.counted) != len(b.refusals) {
		b.t.Errorf("%d of %d refusals counted", len(b.counted), len(b.refusals))
	}
	for _, r := range b.refusals {
		if r.workspace != workspace {
			continue
		}
		f := r.p.r.funding
		r.done, r.class, r.outcome, r.race, r.lag = b.counted[f], r.p.r.class, f.outcome, f.race, f.lag
		out = append(out, r)
	}
	return out
}

// tokens sets how many tokens the bucket holds now.
func (b *burst) tokens(n float64) {
	q := b.sh.funding
	q.mu.Lock()
	defer q.mu.Unlock()
	q.bucket.tokens, q.bucket.at = n, time.Now()
}

const (
	burstShort = ClassFundingUnchecked + ".402." + creditRefusal
	burstRace  = ClassFundingRace + ".402." + creditRefusal
	burstLag   = ClassFundingLag + ".402." + creditRefusal
)

// pythonReadOf is the header of Python's 402 whose snapshot, at read_at i
// nanoseconds past an instant, read two rows short of the hold.
func pythonReadOf(i int, hold int64) string {
	at := time.Date(2026, 12, 6, 0, 0, 0, i, time.UTC)
	return "read=remembered read_at=" + at.Format(readAtLayout) + " hold=" + strconv.FormatInt(hold, 10) +
		" rows=2 sum=7 most=7"
}

// TestABurstOfCreditRefusalsIsSettledNotPaged: the 2026-12-06 22:36Z page.
// A workspace out of credit, its one row far below the hold, sent a burst;
// Python refused each request, and those that found the shadow's limiter
// empty each paged. Forty refusals spread over two seconds, over a third of a
// second or all at once, and 600 over half a minute: every one is settled
// funding_unchecked and none pages; the reads stay within the bucket; and
// each refusal is settled, within a token's time and the read's, by a read
// begun after Python's answer.
func TestABurstOfCreditRefusalsIsSettledNotPaged(t *testing.T) {
	const ws, rate, takes = "ws-made-up-burst", 5, 10 * time.Millisecond
	for _, x := range []struct {
		name  string
		n     int
		apart time.Duration
	}{
		{"40 in two seconds", 40, 50 * time.Millisecond},
		{"40 in a third of a second", 40, 8 * time.Millisecond},
		{"40 at once", 40, 0},
		{"600 in half a minute", 600, 50 * time.Millisecond},
	} {
		bubble.Test(t, func(t *testing.T) {
			credit := &timedCredit{takes: takes,
				standing: map[string]store.CreditStanding{ws: {Headroom: []int64{7}}}}
			sh, alerts, _ := fundingShadow(t, credit, rate)
			// A minute before, one refusal: the bucket fills no further.
			b := newBurst(t, sh)
			b.refuse(ws, 1000, "")
			time.Sleep(time.Minute)
			began := time.Now()
			for i := range x.n {
				time.Sleep(time.Until(began.Add(time.Duration(i) * x.apart)))
				b.refuse(ws, 1000, "")
			}
			got := b.wait(ws)
			if paged := alerts.taken(); len(paged) != 0 {
				t.Errorf("%s: paged %d times: %q", x.name, len(paged[AlertWouldAdmit]), paged)
			}
			if n := sh.totals.classes[burstShort]; n != 1+x.n || len(sh.totals.classes) != 1 {
				t.Errorf("%s: classes %v", x.name, sh.totals.classes)
			}
			// The bucket, and what it took in by the last refusal's read.
			made := credit.reads()
			most := rate + int(math.Ceil(rate*(time.Duration(x.n-1)*x.apart+time.Second/rate).Seconds()))
			if len(made)-1 > most {
				t.Errorf("%s: %d reads of the burst, more than %d", x.name, len(made)-1, most)
			}
			credit.within(t, rate)
			for _, r := range got {
				if took := r.done.Sub(r.asked); took > time.Second/rate+takes+time.Millisecond {
					t.Errorf("%s: a refusal settled after %v", x.name, took)
				}
				if !slices.ContainsFunc(made, func(m timedRead) bool {
					return !m.began.Before(r.asked) && !m.ended.After(r.done)
				}) {
					t.Errorf("%s: no read between the refusal at %v and its settling at %v: %v", x.name, r.asked, r.done,
						made)
				}
			}
		})
	}
}

// TestABurstTheRowsDoNotExplainPages: a burst settles nothing one refusal
// does not. Rows marked now and when Go read its facts, rows that cover the
// hold with no read of Python's to make them a race, and a read that fails
// leave every refusal of the burst the would-admit, counted each, the page of
// each naming why, however many share the read.
func TestABurstTheRowsDoNotExplainPages(t *testing.T) {
	const ws, n = "ws-made-up-burst", 40
	for _, x := range []struct {
		name string
		rows store.CreditStanding
		err  error
		note string
	}{
		{"marked rows", store.CreditStanding{Headroom: []int64{7}, Marked: true}, nil,
			"funding=marked lag=reread_marked"},
		{"rows that cover", store.CreditStanding{Headroom: []int64{1000}}, nil, "funding=covered race=none"},
		{"a failed read", store.CreditStanding{}, errors.New("synthetic credit read failure"), "funding=unread"},
	} {
		bubble.Test(t, func(t *testing.T) {
			credit := &timedCredit{takes: 10 * time.Millisecond, err: x.err,
				standing: map[string]store.CreditStanding{ws: x.rows}, standingAt: map[string]store.CreditStanding{ws: x.rows}}
			sh, alerts, _ := fundingShadow(t, credit, 5)
			b := newBurst(t, sh)
			for range n {
				b.refuse(ws, 1000, "")
				time.Sleep(7 * time.Millisecond)
			}
			b.wait(ws)
			if sh.totals.classes[fundingCandidate] != n || len(sh.totals.classes) != 1 {
				t.Errorf("%s: classes %v", x.name, sh.totals.classes)
			}
			paged := alerts.taken()[AlertWouldAdmit]
			if len(paged) != maxCriticalLogs || slices.ContainsFunc(paged, func(p string) bool {
				return !strings.HasSuffix(p, " "+x.note)
			}) {
				t.Errorf("%s: alerts %q, want %d ending %s", x.name, paged, maxCriticalLogs, x.note)
			}
			if made := len(credit.reads()); made >= n/2 {
				t.Errorf("%s: %d reads for %d refusals: none was shared", x.name, made, n)
			}
		})
	}
}

// TestASharedReadHoldsEachRefusalToItsOwnHold: refusals of several holds
// that share one read are each settled against their own: the rows are short
// of one hold and cover another.
func TestASharedReadHoldsEachRefusalToItsOwnHold(t *testing.T) {
	const ws = "ws-made-up-burst"
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{standing: map[string]store.CreditStanding{ws: {Headroom: []int64{60, 40}}}}
		sh, _, _ := fundingShadow(t, credit, 5)
		b := newBurst(t, sh)
		b.tokens(0)
		for i := range 10 {
			b.refuse(ws, 100+int64(i%2), "")
		}
		for i, r := range b.wait(ws) {
			if want := []string{fundingCovered, fundingShort}[i%2]; r.outcome != want {
				t.Errorf("refusal %d: %+v, want %s", i, r, want)
			}
		}
		if got := sh.totals.classes; got[burstShort] != 5 || got[fundingCandidate] != 5 || len(credit.reads()) != 1 {
			t.Errorf("classes %v of %d read(s)", got, len(credit.reads()))
		}
	})
}

// TestARefusalSharesNoReadBegunBeforeIt: a refusal is settled by a read that
// waits for its token, never by one that has begun, which may miss what
// Python refused on. Here the rows are marked while the first read runs; the
// refusal that comes then is settled by a read of its own, finds the mark,
// which Go's facts had too, and pages, while the two the first read was made
// for find none.
func TestARefusalSharesNoReadBegunBeforeIt(t *testing.T) {
	const ws = "ws-made-up-burst"
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{takes: 100 * time.Millisecond,
			standing:   map[string]store.CreditStanding{ws: {Headroom: []int64{7}}},
			standingAt: map[string]store.CreditStanding{ws: {Headroom: []int64{7}, Marked: true}}}
		sh, alerts, _ := fundingShadow(t, credit, 5)
		b, began := newBurst(t, sh), time.Now()
		b.tokens(0)
		b.refuse(ws, 1000, "") // waits for the token of 0.2 s
		time.Sleep(100 * time.Millisecond)
		b.refuse(ws, 1000, "") // shares its read
		time.Sleep(150 * time.Millisecond)
		// At 0.25 s the read, begun at 0.2 s, runs until 0.3 s.
		credit.set(ws, store.CreditStanding{Headroom: []int64{7}, Marked: true})
		b.refuse(ws, 1000, "")
		got := b.wait(ws)
		made := credit.reads()
		if len(made) != 3 || made[0].began.Sub(began).Round(time.Millisecond) != 200*time.Millisecond ||
			made[1].began.Sub(began).Round(time.Millisecond) != 400*time.Millisecond ||
			!made[0].at.IsZero() || !made[1].at.IsZero() || made[2].at.IsZero() {
			t.Fatalf("the reads: %v", made)
		}
		for i, want := range []string{fundingShort, fundingShort, fundingMarked} {
			if got[i].outcome != want {
				t.Errorf("refusal %d: %+v, want %s", i, got[i], want)
			}
		}
		if paged := alerts.taken()[AlertWouldAdmit]; len(paged) != 1 ||
			!strings.HasSuffix(paged[0], "funding=marked lag=reread_marked") {
			t.Errorf("alerts %q", paged)
		}
	})
}

// TestNoWorkspacesBurstStarvesAnothers: while one workspace's refusals, or
// two's, come 128 at once and then a hundred a second each, another's, one
// each second and a half, are settled by its own rows, each read within the
// one token of each bursting workspace ahead and its own. The bursting rows
// are marked, as they were when Go read its facts, and each refusal pages; or
// cover the hold, each refusal naming
// a read of Python's to be re-read, far more of them than the bucket reaches.
// The other's rows are short; or cover the hold too, its race confirmed. The
// other never pages, and the reads stay within the bucket.
func TestNoWorkspacesBurstStarvesAnothers(t *testing.T) {
	const other, atOnce, n = "ws-made-up-other", 128, 450
	const hold, rate, takes = 1000, 5, 10 * time.Millisecond
	short := store.CreditStanding{Headroom: []int64{7, 0}}
	marked := store.CreditStanding{Headroom: []int64{7, 0}, Marked: true}
	covers := store.CreditStanding{Headroom: []int64{hold, 0}}
	one, two := []string{"ws-made-up-hot"}, []string{"ws-made-up-hot", "ws-made-up-hotter"}
	for _, x := range []struct {
		name          string
		hots          []string
		hotRows, rows store.CreditStanding
		class         string
		reads         int
	}{
		{"a marked burst beside short rows", one, marked, short, burstShort, 1},
		{"a covered burst beside short rows", one, covers, short, burstShort, 1},
		{"a covered burst beside rows that cover", one, covers, covers, burstRace, 2},
		{"two marked bursts beside short rows", two, marked, short, burstShort, 1},
		{"two covered bursts beside short rows", two, covers, short, burstShort, 1},
		{"two covered bursts beside rows that cover", two, covers, covers, burstRace, 2},
	} {
		bubble.Test(t, func(t *testing.T) {
			credit := &timedCredit{takes: takes, standing: map[string]store.CreditStanding{other: x.rows},
				standingAt: map[string]store.CreditStanding{other: short}}
			for _, hot := range x.hots {
				credit.standing[hot], credit.standingAt[hot] = x.hotRows, short
				if x.hotRows.Marked {
					credit.standingAt[hot] = marked
				}
			}
			sh, _, _ := fundingShadow(t, credit, rate)
			b, at := newBurst(t, sh), 0
			refuse := func(workspace string) {
				at++
				b.refuse(workspace, hold, pythonReadOf(at, hold))
			}
			for range atOnce {
				for _, hot := range x.hots {
					refuse(hot)
				}
			}
			for i := range n {
				for _, hot := range x.hots {
					refuse(hot)
				}
				if i%150 == 10 {
					refuse(other)
				}
				time.Sleep(10 * time.Millisecond)
			}
			others := b.wait(other)
			if len(others) != 3 {
				t.Fatalf("%s: %d of the other's refusals settled", x.name, len(others))
			}
			most := time.Duration(x.reads)*(time.Duration(len(x.hots)+1)*time.Second/rate+takes) + time.Millisecond
			for _, r := range others {
				if took := r.done.Sub(r.asked); r.class != x.class || took > most {
					t.Errorf("%s: the other's refusal %+v after %v, want %s within %v", x.name, r, took, x.class, most)
				}
			}
			for _, hot := range x.hots {
				paging, races := 0, 0
				for _, r := range b.wait(hot) {
					switch r.class {
					case fundingCandidate:
						paging++
					case burstRace:
						races++
					}
				}
				// The covered refusals whose re-read the bucket does not
				// reach page, the rest are races.
				if paging+races != atOnce+n || paging == 0 || (races == 0) != x.hotRows.Marked {
					t.Errorf("%s: %d of a burst's refusals page, %d are races", x.name, paging, races)
				}
			}
			credit.within(t, rate)
		})
	}
}

// TestACoveredRefusalsReReadWaitsItsTurn: refusals whose rows cover the
// hold each need a re-read at their own read of Python's, which no other can
// use. With the bucket empty, five at once wait for theirs, one a token,
// behind the read they share, and all are confirmed races; of thirty, those
// whose re-read does not come within the wait page race=limiter, at its end
// and no later.
func TestACoveredRefusalsReReadWaitsItsTurn(t *testing.T) {
	const ws, hold = "ws-made-up-burst", 1000
	for _, x := range []struct{ n, races int }{
		{5, 5},
		// Tokens each 0.2 s, the shared read's 0.15 s after the refusals
		// and the last within their 2 s at 1.95 s: nine re-reads.
		{30, 9},
	} {
		bubble.Test(t, func(t *testing.T) {
			credit := &timedCredit{standing: map[string]store.CreditStanding{ws: {Headroom: []int64{hold, 0}}},
				standingAt: map[string]store.CreditStanding{ws: {Headroom: []int64{7, 0}}}}
			sh, alerts, _ := fundingShadow(t, credit, 5)
			b := newBurst(t, sh)
			b.tokens(0)
			time.Sleep(50 * time.Millisecond)
			for i := range x.n {
				b.refuse(ws, hold, pythonReadOf(i, hold))
			}
			races, at := 0, map[time.Time]bool{}
			for _, r := range b.wait(ws) {
				took := r.done.Sub(r.asked)
				switch {
				case r.class == burstRace && r.race == raceConfirmed && took < fundingWait:
					races++
				case r.class != fundingCandidate || r.race != raceLimiter || took != fundingWait:
					t.Errorf("%d at once: %+v after %v", x.n, r, took)
				}
			}
			for _, m := range credit.reads() {
				at[m.at] = true
			}
			if races != x.races || len(credit.reads()) != 1+x.races || len(at) != 1+x.races {
				t.Errorf("%d at once: %d races by %d reads at %d instants", x.n, races, len(credit.reads()), len(at))
			}
			if paged := alerts.taken()[AlertWouldAdmit]; len(paged) != min(x.n-x.races, maxCriticalLogs) {
				t.Errorf("%d at once: alerts %q", x.n, paged)
			}
			credit.within(t, 5)
		})
	}
}

// TestAWorkspacesReadsAlternate: while one workspace's covered refusals come
// at twenty a second, its strong reads and its re-reads take the tokens by
// turns: the refusals that come do not keep it from confirming a race, nor
// its re-reads, more than the bucket reaches, the next refusals from their
// strong read.
func TestAWorkspacesReadsAlternate(t *testing.T) {
	const ws, hold, n = "ws-made-up-burst", 1000, 200
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{takes: 10 * time.Millisecond,
			standing:   map[string]store.CreditStanding{ws: {Headroom: []int64{hold, 0}}},
			standingAt: map[string]store.CreditStanding{ws: {Headroom: []int64{7, 0}}}}
		sh, _, _ := fundingShadow(t, credit, 5)
		b := newBurst(t, sh)
		for i := range n {
			b.refuse(ws, hold, pythonReadOf(i, hold))
			time.Sleep(50 * time.Millisecond)
		}
		last := time.Now()
		for i, r := range b.wait(ws) {
			if r.outcome != fundingCovered {
				t.Errorf("refusal %d: %+v", i, r)
			}
		}
		made := credit.reads()
		for i, m := range made {
			if m.began.Before(last) && m.at.IsZero() != (i%2 == 0) {
				t.Errorf("read %d of %d: %+v, as the one before it", i, len(made), m)
			}
		}
		credit.within(t, 5)
	})
}

// TestARefusalWhoseReadDoesNotComeInTimePages: with more workspaces refused
// at once than the bucket reads within fundingWait, the refusals whose turn
// does not come say limiter and page, at the end of their wait; the others
// are settled before it.
func TestARefusalWhoseReadDoesNotComeInTimePages(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{standing: map[string]store.CreditStanding{}}
		sh, alerts, _ := fundingShadow(t, credit, 5)
		b, names := newBurst(t, sh), []string{}
		b.tokens(0)
		time.Sleep(100 * time.Millisecond)
		for i := range 13 {
			names = append(names, "ws-made-up-"+strconv.Itoa(i))
			credit.set(names[i], store.CreditStanding{Headroom: []int64{7}})
			b.refuse(names[i], 1000, "")
		}
		// The bucket's tokens come 0.1 s, 0.3 s and so on to 1.9 s after.
		for i, name := range names {
			r := b.wait(name)[0]
			took, want, wanted := r.done.Sub(r.asked), fundingShort, time.Duration(2*i+1)*100*time.Millisecond
			if i >= 10 {
				want, wanted = fundingLimiter, fundingWait
			}
			if r.outcome != want || took.Round(time.Millisecond) != wanted {
				t.Errorf("workspace %d: %+v after %v, want %s after %v", i, r, took, want, wanted)
			}
		}
		paged := alerts.taken()[AlertWouldAdmit]
		if len(credit.reads()) != 10 || len(paged) != 3 || slices.ContainsFunc(paged, func(p string) bool {
			return !strings.HasSuffix(p, " funding=limiter")
		}) {
			t.Errorf("%d reads, alerts %q", len(credit.reads()), paged)
		}
	})
}

// TestASlowSharedReadHoldsNobodyUp: a shared read that takes nearly its
// whole timeout, its rows covering the hold. The refusals it was made for
// whose wait it outlasts page race=limiter as it ends, with no re-read,
// though there are tokens; one that came later, and so has wait left, is
// re-read. Meanwhile neither the workspace's next refusal nor another
// workspace's waits for it.
func TestASlowSharedReadHoldsNobodyUp(t *testing.T) {
	const slow, other, hold = "ws-made-up-slow", "ws-made-up-other", 1000
	const takes, slowly = 10 * time.Millisecond, 1950 * time.Millisecond
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{takes: takes, slow: map[string]time.Duration{slow: slowly},
			standing:   map[string]store.CreditStanding{slow: {Headroom: []int64{hold, 0}}, other: {Headroom: []int64{7}}},
			standingAt: map[string]store.CreditStanding{slow: {Headroom: []int64{7, 0}}}}
		sh, _, _ := fundingShadow(t, credit, 5)
		b := newBurst(t, sh)
		b.tokens(0.5)
		for i := range 20 {
			b.refuse(slow, hold, pythonReadOf(i, hold))
		}
		// Their read begins at 0.1 s and ends at 2.05 s.
		time.Sleep(500 * time.Millisecond)
		b.refuse(slow, hold, pythonReadOf(20, hold))
		b.refuse(other, hold, "")
		for i, r := range b.wait(slow) {
			took, race, wanted := r.done.Sub(r.asked), raceLimiter, 100*time.Millisecond+slowly
			if i == 20 {
				race, wanted = raceConfirmed, slowly+takes
			}
			if r.outcome != fundingCovered || r.race != race || took.Round(time.Millisecond) != wanted {
				t.Errorf("refusal %d: %+v after %v, want %s after %v", i, r, took, race, wanted)
			}
		}
		if r := b.wait(other)[0]; r.outcome != fundingShort || r.done.Sub(r.asked) != takes {
			t.Errorf("the other's: %+v", r)
		}
		rereads := 0
		for _, m := range credit.reads() {
			if !m.at.IsZero() {
				rereads++
			}
		}
		if len(credit.reads()) != 4 || rereads != 1 {
			t.Errorf("%d reads, %d of them re-reads", len(credit.reads()), rereads)
		}
	})
}

// TestALateTimerReadsNoMoreThanTheBucketHolds: the reads take their tokens
// as they begin, so a timer that goes off a second and a half late, seven
// tokens after the empty bucket's, finds the five the bucket holds; the
// other reads wait for the next.
func TestALateTimerReadsNoMoreThanTheBucketHolds(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{standing: map[string]store.CreditStanding{}}
		sh, _, _ := fundingShadow(t, credit, 5)
		b, q := newBurst(t, sh), sh.funding
		b.tokens(0)
		for i := range 7 {
			name := "ws-made-up-" + strconv.Itoa(i)
			credit.set(name, store.CreditStanding{Headroom: []int64{7}})
			b.refuse(name, 1000, "")
		}
		q.mu.Lock()
		q.timer.Stop()
		q.mu.Unlock()
		time.Sleep(1500 * time.Millisecond)
		if n := len(credit.reads()); n != 0 {
			t.Fatalf("%d reads with the timer late", n)
		}
		q.wake()
		synctest.Wait()
		if n := len(credit.reads()); n != 5 {
			t.Errorf("%d reads as the late timer went off", n)
		}
		b.wait("")
		if sh.totals.classes[burstShort] != 7 {
			t.Errorf("classes %v", sh.totals.classes)
		}
		credit.within(t, 5)
	})
}

// TestTheRefusalsHeldAreBounded: past fundingHeldEach unsettled refusals of
// one workspace, or fundingHeld in all, the next says limiter at once, and
// pages; those held are settled, a workspace's by one read.
func TestTheRefusalsHeldAreBounded(t *testing.T) {
	for _, x := range []struct {
		name             string
		workspaces, each int
		held             int
	}{
		{"one workspace's", 1, fundingHeldEach + 3, fundingHeldEach},
		{"nine workspaces'", 9, fundingHeldEach, fundingHeld},
	} {
		bubble.Test(t, func(t *testing.T) {
			credit := &timedCredit{standing: map[string]store.CreditStanding{}}
			sh, _, _ := fundingShadow(t, credit, 5)
			b, names := newBurst(t, sh), []string{}
			b.tokens(0)
			for i := range x.workspaces {
				names = append(names, "ws-made-up-"+strconv.Itoa(i))
				credit.set(names[i], store.CreditStanding{Headroom: []int64{7}})
				for range x.each {
					b.refuse(names[i], 1000, "")
				}
			}
			settled, limited := 0, 0
			for _, name := range names {
				for _, r := range b.wait(name) {
					switch {
					case r.outcome == fundingShort:
						settled++
					case r.outcome == fundingLimiter && r.done.Equal(r.asked):
						limited++
					default:
						t.Errorf("%s: %+v", x.name, r)
					}
				}
			}
			if settled != x.held || limited != x.workspaces*x.each-x.held ||
				len(credit.reads()) != x.held/fundingHeldEach || sh.totals.classes[fundingCandidate] != limited {
				t.Errorf("%s: %d settled by %d reads, %d not: %v", x.name, settled, len(credit.reads()), limited,
					sh.totals.classes)
			}
		})
	}
}

// TestTheShadowsStopEndsTheWaits: WaitDecideShadow, at the node's stop, does
// not wait for a token. The refusals that wait for a read or a re-read end at
// once, unread, and page; a read that has begun is waited for and settles its
// refusal; and none begins afterwards.
func TestTheShadowsStopEndsTheWaits(t *testing.T) {
	const covered, waiting, hold = "ws-made-up-covered", "ws-made-up-waiting", 1000
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{takes: 100 * time.Millisecond,
			standing:   map[string]store.CreditStanding{covered: {Headroom: []int64{hold, 0}}},
			standingAt: map[string]store.CreditStanding{covered: {Headroom: []int64{7, 0}}}}
		sh, alerts, _ := fundingShadow(t, credit, 5)
		b, edge := newBurst(t, sh), &Edge{full: sh}
		b.tokens(0)
		for i := range 3 {
			b.refuse(covered, hold, pythonReadOf(i, hold))
		}
		// Their read is made from 0.2 s to 0.3 s; the first's re-read begins
		// at 0.4 s, and the other two wait for theirs.
		time.Sleep(450 * time.Millisecond)
		b.refuse(waiting, hold, "")
		b.refuse(waiting, hold, "")
		synctest.Wait()
		stopped := time.Now()
		edge.WaitDecideShadow()
		if took := time.Since(stopped).Round(time.Millisecond); took != 50*time.Millisecond {
			t.Errorf("the stop took %v, not the time the read under way did", took)
		}
		time.Sleep(time.Minute)
		if made := credit.reads(); len(made) != 2 {
			t.Errorf("the reads: %v", made)
		}
		for i, r := range b.wait(covered) {
			if i == 0 && r.class == burstRace {
				continue
			}
			if i == 0 || r.race != raceLimiter || !r.done.Equal(stopped) {
				t.Errorf("covered refusal %d: %+v", i, r)
			}
		}
		for _, r := range b.wait(waiting) {
			if r.outcome != fundingLimiter || !r.done.Equal(stopped) {
				t.Errorf("a refusal that waited for a read: %+v", r)
			}
		}
		if paged := alerts.taken()[AlertWouldAdmit]; len(paged) != 4 {
			t.Errorf("alerts %q", paged)
		}
	})
}

// TestTheStoppedShadowBeginsNoReadWithTokens: the same stop with tokens in
// the bucket. Two refusals' strong reads are under way, one each, and end
// with rows that cover the hold: neither refusal is re-read. A refusal that
// comes afterwards is not read. Each says limiter, and pages.
func TestTheStoppedShadowBeginsNoReadWithTokens(t *testing.T) {
	const ws, hold = "ws-made-up-covered", 1000
	bubble.Test(t, func(t *testing.T) {
		credit := &timedCredit{takes: 1500 * time.Millisecond,
			standing:   map[string]store.CreditStanding{ws: {Headroom: []int64{hold, 0}}},
			standingAt: map[string]store.CreditStanding{ws: {Headroom: []int64{7, 0}}}}
		sh, alerts, _ := fundingShadow(t, credit, 5)
		b, edge := newBurst(t, sh), &Edge{full: sh}
		b.refuse(ws, hold, pythonReadOf(0, hold))
		b.refuse(ws, hold, pythonReadOf(1, hold))
		synctest.Wait()
		edge.WaitDecideShadow()
		b.refuse(ws, hold, pythonReadOf(2, hold))
		time.Sleep(time.Minute)
		if sh.funding.bucket.tokens < 1 || len(credit.reads()) != 2 {
			t.Errorf("%v tokens, reads %v", sh.funding.bucket.tokens, credit.reads())
		}
		for i, r := range b.wait(ws) {
			outcome, race := fundingCovered, raceLimiter
			if i == 2 {
				outcome, race = fundingLimiter, ""
			}
			if r.class != fundingCandidate || r.outcome != outcome || r.race != race {
				t.Errorf("refusal %d: %+v", i, r)
			}
		}
		if paged := alerts.taken()[AlertWouldAdmit]; len(paged) != 3 {
			t.Errorf("alerts %q", paged)
		}
	})
}

// keptCache is a KeyCache no eviction empties, as a refused workspace's is
// once its facts are read again.
type keptCache struct{ KeyCache }

func (keptCache) Evict(string)          {}
func (keptCache) EvictKey(string)       {}
func (keptCache) EvictWorkspace(string) {}

// panickingCredit is a ShadowCreditReader whose reads panic: the strong read,
// or, past a strong read of rows that cover any hold, or are marked, the
// re-read.
type panickingCredit struct{ rereadOnly, marked bool }

func (c panickingCredit) ReadCreditStanding(context.Context, string) (store.CreditStanding, error) {
	if c.rereadOnly {
		return store.CreditStanding{Headroom: []int64{math.MaxInt64, 0}, Marked: c.marked}, nil
	}
	panic("synthetic credit read panic")
}

func (panickingCredit) ReadCreditStandingAt(context.Context, string, time.Time) (store.CreditStanding, error) {
	panic("synthetic credit re-read panic")
}

// TestACreditReadThatPanicsPages: through the edge, a credit read that
// panics, the strong one or either re-read, is one that failed: its refusal
// is counted and pages funding=unread, race=unread or lag=unread, the edge
// serves on, and the next is settled the same way.
func TestACreditReadThatPanicsPages(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	in, _ := caseInputs(t, f, c)
	dec := Decide(in).ForShadow()
	if dec == nil || dec.Reservation <= 7 {
		t.Fatalf("the decision: %+v", dec)
	}
	bubble.Test(t, func(t *testing.T) {
		for _, x := range []struct {
			credit panickingCredit
			note   string
		}{
			{panickingCredit{}, " funding=unread"},
			{panickingCredit{rereadOnly: true}, " funding=covered race=unread"},
			{panickingCredit{rereadOnly: true, marked: true}, " funding=marked lag=unread"},
		} {
			taken := &alerts{}
			h := newFullEdge(t, f, c, nil, func(cfg *DecideShadowConfig) {
				cfg.Cache, cfg.Credit, cfg.Alert = keptCache{cfg.Cache}, x.credit, taken.raise
			})
			h.answer(answerWith(402, errorBody(402, creditRefusal, "Insufficient credits"), CreditRefusalReadHeader,
				pythonReadOf(0, dec.Reservation)))
			for n := 1; n <= 2; n++ {
				if rec := h.send(t, c); rec.Code != 402 {
					t.Errorf("%s: the enclave got %d", x.note, rec.Code)
				}
				got, paged := h.edge.DecideShadowCounts().Classes, taken.taken()[AlertWouldAdmit]
				if got[fundingCandidate] != n || len(got) != 1 || len(paged) != 1 || !strings.HasSuffix(paged[0], x.note) {
					t.Errorf("%s: classes %v alerts %q", x.note, got, paged)
				}
				if q := h.edge.full.funding; q.held != 0 || len(q.lanes) != 0 {
					t.Errorf("%s: %d refusal(s) still held", x.note, q.held)
				}
			}
		}
	})
}

// TestAFollowedBurstIsSettledNotPaged: through the edge, at the default five
// reads a second, thirty requests that Python refuses for credit, all at one
// instant of the bubble's clock, with the rows short, are each followed to a
// read, shared or their own, and counted funding_unchecked; none pages.
func TestAFollowedBurstIsSettledNotPaged(t *testing.T) {
	const n = 30
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		credit := &fakeCredit{standing: store.CreditStanding{Headroom: []int64{0, 0}}}
		taken := &alerts{}
		h := newFullEdge(t, f, c, nil, func(cfg *DecideShadowConfig) {
			cfg.Cache, cfg.Credit, cfg.Alert, cfg.ReadsPerSecond = keptCache{cfg.Cache}, credit, taken.raise, 0
		})
		h.answer(answerWith(402, errorBody(402, creditRefusal, "Insufficient credits")))
		for range n {
			req := httptest.NewRequest(http.MethodPost, c.Request.Path, bytes.NewReader(c.body()))
			req.Header = c.header()
			h.edge.ServeHTTP(httptest.NewRecorder(), req)
		}
		h.compared()
		if got := h.edge.DecideShadowCounts(); got.Classes[burstShort] != n || len(got.Classes) != 1 {
			t.Errorf("classes %v", got.Classes)
		}
		if paged := taken.taken(); len(paged) != 0 {
			t.Errorf("paged %q", paged)
		}
		if reads := len(credit.reads()); reads >= n {
			t.Errorf("%d reads for %d refusals", reads, n)
		}
	})
}

// TestAWaitingRefusalHoldsNoJobAndNoBytes: through the edge, refusals that
// wait for a read that does not come leave the shadow every job and every
// byte of its budget: with one job, the next request is followed all the
// same, and none is dropped. The stop then settles them all, and they page.
// In the bubble nothing sleeps, so no wait runs out, however slow the machine.
func TestAWaitingRefusalHoldsNoJobAndNoBytes(t *testing.T) {
	const n = 10
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		taken := &alerts{}
		h := newFullEdge(t, f, c, nil, func(cfg *DecideShadowConfig) {
			cfg.Cache, cfg.Credit, cfg.Alert, cfg.ReadsPerSecond, cfg.Jobs = keptCache{cfg.Cache}, &fakeCredit{}, taken.raise,
				1e-9, 1
		})
		h.answer(answerWith(402, errorBody(402, creditRefusal, "Insufficient credits")))
		sh := h.edge.full
		for i := range n {
			req := httptest.NewRequest(http.MethodPost, c.Request.Path, bytes.NewReader(c.body()))
			req.Header = c.header()
			h.edge.ServeHTTP(httptest.NewRecorder(), req)
			sh.wg.Wait()
			sh.funding.mu.Lock()
			held := sh.funding.held
			sh.funding.mu.Unlock()
			if held != i+1 || len(sh.jobs) != 0 || sh.bytes.Load() != 0 {
				t.Fatalf("request %d: %d refusal(s) wait, holding %d job(s) and %d byte(s)", i, held, len(sh.jobs),
					sh.bytes.Load())
			}
		}
		if got := h.edge.DecideShadowCounts(); got.Dropped != 0 || len(got.Classes) != 0 {
			t.Fatalf("before the stop: %+v", got)
		}
		h.edge.WaitDecideShadow()
		if got := h.edge.DecideShadowCounts().Classes; got[fundingCandidate] != n || len(got) != 1 {
			t.Errorf("classes %v", got)
		}
		paged := taken.taken()[AlertWouldAdmit]
		if len(paged) != n || slices.ContainsFunc(paged, func(p string) bool { return !strings.HasSuffix(p, " funding=limiter") }) {
			t.Errorf("alerts %q", paged)
		}
	})
}

// heldCache is a KeyCache whose evictions wait for let.
type heldCache struct {
	KeyCache
	let chan struct{}
}

func (c heldCache) Evict(string)          { <-c.let }
func (c heldCache) EvictKey(string)       { <-c.let }
func (c heldCache) EvictWorkspace(string) { <-c.let }

// TestTheStopReadsTheRefusalsStillCompared: the stop waits for the requests
// still being compared before it ends the waits: Python's credit refusal of
// one, with a token for its read, is read and settled, and does not page.
func TestTheStopReadsTheRefusalsStillCompared(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		let, taken := make(chan struct{}), &alerts{}
		h := newFullEdge(t, f, c, nil, func(cfg *DecideShadowConfig) {
			cfg.Cache, cfg.Alert = heldCache{cfg.Cache, let}, taken.raise
			cfg.Credit = &fakeCredit{standing: store.CreditStanding{Headroom: []int64{0, 0}}}
		})
		h.answer(answerWith(402, errorBody(402, creditRefusal, "Insufficient credits")))
		req := httptest.NewRequest(http.MethodPost, c.Request.Path, bytes.NewReader(c.body()))
		req.Header = c.header()
		h.edge.ServeHTTP(httptest.NewRecorder(), req)
		var stopped sync.WaitGroup
		stopped.Go(h.edge.WaitDecideShadow)
		// The comparison waits in its eviction, and the stop, as far as it goes
		// without it, for the comparison.
		synctest.Wait()
		if got := h.edge.DecideShadowCounts().Classes; len(got) != 0 {
			t.Fatalf("the comparison did not wait: %v", got)
		}
		close(let)
		stopped.Wait()
		if got := h.edge.DecideShadowCounts().Classes; got[burstShort] != 1 || len(got) != 1 {
			t.Errorf("classes %v", got)
		}
		if paged := taken.taken(); len(paged) != 0 {
			t.Errorf("paged %q", paged)
		}
	})
}
