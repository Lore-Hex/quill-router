package edge

import (
	"context"
	"errors"
	"fmt"
	"math"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// The decide shadow's reading of Python's credit refusal (its 402
// insufficient_credits) to a request Go would have answered.
//
// Go's decision carries no verdict on the workspace's balance: what the edge
// answers is held by the front door's reservation under a lease (decision 14
// of docs/design/fast-admission-e2-decide.md), and with no lease room the
// owner is Busy and the request passes to Python, which answers this 402. So
// the refusal of a workspace whose credit no longer covers the request's hold
// is not one Go would have missed. Python answers a workspace marked in debt
// with the same 402, though, and that one Go's workspace.in_debt gate should
// have stopped within the facts' age (decision 17): a would-admit. The body
// cannot tell the two apart, so the shadow reads the workspace's credit rows
// once more, after Python's answer (fundingQueue: within its limiter, one
// read for the refusals of a burst that came before it began), and settles
// it as an operator would by hand (docs/runbooks/fastpath-alerts.md):
//
//   - no row marked, and neither a row's headroom nor their sum at or above
//     the hold: the balance ran out, funding_unchecked, counted and never
//     paged;
//   - a row marked now, or at the read Python's refusal names (below), and
//     none when Go read the facts it decided on, within factsAge of the
//     decision: funding_lag, counted and never paged;
//   - a row marked then too, a row or the sum covering the hold, or no read:
//     it stays the would-admit and pages, with the reason beside it.
//
// The read is strong and comes after Python's refusal, by as long as it
// waits for the limiter (at most fundingWait), so what changes between the
// two is read as it stands afterwards:
//
//   - credit freed or added (a hold released, a top-up) reads as covering,
//     which the read Python's refusal names settles as a race or leaves
//     paging (below), and a mark set since reads as one Go could not have
//     seen, which it is;
//   - a mark cleared since, with what is left still short of the hold,
//     reads as the balance and is not paged. Python itself clears a stale
//     mark (rows marked whose signed sum is no longer negative) inside the
//     refusing request, before it answers, so that workspace is read
//     unmarked every time; its refusal is then for the balance. A mark
//     that stands (a negative sum) is still there at the read, on this
//     refusal and the workspace's next. A read that waits misses such a mark
//     only when it is cleared within fundingWait.
//
// A mark is one Go's gate missed only if it was there when Go read the facts
// it decided on. So marked rows are re-read at that strong read's own
// timestamp (store.CreditState.Snapshot), which is neither Python's refusal
// nor the re-read's time, both later (fundingRefusal.marked): they are the
// rows the gate had. With no mark then, it had none to stop at. A mark then
// pages. So do facts older than factsAge when Go decided: the gate judges
// their age at the request's arrival, and its body may come slowly. So a mark
// that stood for the whole factsAge before a decision always pages: a gate
// that misses marks passes as a lag for a mark's first factsAge at most, and
// the workspace's refusals after that page.
//
// The facts' age is by the node's clock alone, from when their read began
// (gwstate.Read.CreditReadAt), and the re-read by Spanner's alone. Neither is
// held to the other, so a node's clock may be off by any amount.
//
// Python's first refusal of a workspace with several rows proves the rows
// spent by their signed sum alone, so it can refuse while one row still
// covers the hold beside one that owes: that reads as covering and pages.
//
// Rows that cover are most often a hold released, by the workspace's other
// requests' settles, between Python's read and the shadow's: a workspace
// near the end of its credit and busy swings by tens of thousands of
// microdollars a second. So Python's 402 names the read its refusal stands
// on (CreditRefusalReadHeader), and rows that cover are settled by it
// (fundingRefusal.covered): Python's own read short of the hold and, when it
// was a snapshot, the same rows re-read at its exact read timestamp short and
// unmarked too, is ClassFundingRace, counted and never paged. A mark at that
// timestamp, gone by the shadow's read, is held to the facts Go decided on as
// one that stands is. Anything else still pages, the reason beside it.

// ShadowCreditReader reads a workspace's credit rows
// (store.Store.ReadCreditStanding) for the shadow's settling of a credit
// refusal, and the same rows as they stood at an earlier instant
// (store.Store.ReadCreditStandingAt): Python's read timestamp for its
// confirmation of a race, Go's own read of its facts for that of a lag.
type ShadowCreditReader interface {
	ReadCreditStanding(ctx context.Context, workspace string) (store.CreditStanding, error)
	ReadCreditStandingAt(ctx context.Context, workspace string, at time.Time) (store.CreditStanding, error)
}

// ClassFundingUnchecked: Python refused the request for credit (402
// insufficient_credits), Go would have answered, and the workspace's rows,
// read after the refusal, carry no debt mark and cannot take the request's
// hold: the balance ran out, which no gate of Go's checks (the lease does).
// Neither an agreement nor a would-admit: counted, never paged.
const ClassFundingUnchecked = "funding_unchecked"

// ClassFundingRace: Python refused the request for credit, Go would have
// answered, the workspace's rows read after the refusal carry no debt mark
// and could take the hold, and the read Python's refusal stands on
// (CreditRefusalReadHeader) could not: Python held it to the same hold, and
// neither a row nor the sum reached it; for a snapshot, the rows re-read at
// its exact read timestamp, unmarked, did not reach it either. A hold was
// released, or credit added, between Python's read and the shadow's.
// Neither an agreement nor a would-admit: counted, never paged.
const ClassFundingRace = "funding_race"

// ClassFundingLag: Python refused the request for credit, Go would have
// answered, and the workspace's rows carry a debt mark, read after the
// refusal or, where they cover the hold by then, at the read it stands on,
// which they did not carry when Go read the facts it decided on (or, sharing
// a burst's re-read, at an instant of the factsAge before its decision): the
// 15 s lag decision 17 allows. Neither an agreement nor a would-admit:
// counted, never paged.
const ClassFundingLag = "funding_lag"

// factsAge is how old the facts Go's workspace.in_debt gate decides on may
// be: the cache's own bound (service.go takes its default).
const factsAge = gwstate.DefaultMaxAge

// creditRefusal is the error type of Python's 402 for credit (gateway.py,
// ErrorType.INSUFFICIENT_CREDITS).
const creditRefusal = "insufficient_credits"

// CreditRefusalReadHeader is the header of Python's internal authorize 402
// insufficient_credits that names the read of the workspace's credit rows
// its refusal stands on (trusted_router/credit_refusal_read.py): which read,
// its read timestamp when it was a snapshot (RFC 3339 UTC, nine fractional
// digits, as WindowReadTimestampHeader), the hold it was held to, and the
// rows' count, signed sum and largest row. Python sends it on no other
// answer, and the enclave keeps only an error's status, body and
// Retry-After, so it reaches no customer.
const CreditRefusalReadHeader = "X-TR-Credit-Refusal-Read"

// readAtLayout is the form Python writes a read timestamp in (readAtForm):
// UTC, exactly nine fractional digits, a Z.
const readAtLayout = "2006-01-02T15:04:05.000000000Z07:00"

// creditReadForm is the one form Python writes CreditRefusalReadHeader in:
// its fields in a fixed order, read_at only for a snapshot.
var creditReadForm = regexp.MustCompile(`^read=([a-z_]{1,32})(?: read_at=(\S+))? hold=(-?\d{1,19}) ` +
	`rows=(\d{1,9}) sum=(-?\d{1,19}) most=(-?\d{1,19})$`)

// creditReads are the reads Python's 402 can name (credit_refusal_read.py),
// each true for a snapshot, which Python names only with its read timestamp,
// and false for the rebalance's locked read, which has none. A read of any
// other name is not one the shadow knows how to settle.
var creditReads = map[string]bool{"remembered": true, "heal": true, "headroom": true, "rebalance": false}

// creditRefusalRead is CreditRefusalReadHeader read: which read, its read
// timestamp (zero for a read inside a read-write transaction, which has
// none), the hold Python held it to, and the rows' count, signed sum and
// largest row.
type creditRefusalRead struct {
	read            string
	at              time.Time
	hold, sum, most int64
	rows            int
}

// parseCreditRefusalRead reads Python's CreditRefusalReadHeader: the read,
// or why there is none (raceNone when absent; raceMalformed for anything but
// exactly the form Python writes, a read of a name it does not write, a
// locked read with a read timestamp, a figure past int64 or no rows;
// raceReadAtNone for a snapshot named without its read timestamp, which the
// shadow cannot re-read).
func parseCreditRefusalRead(h string) (*creditRefusalRead, string) {
	if h == "" {
		return nil, raceNone
	}
	m := creditReadForm.FindStringSubmatch(h)
	if m == nil {
		return nil, raceMalformed
	}
	snapshot, known := creditReads[m[1]]
	switch {
	case !known || (!snapshot && m[2] != ""):
		return nil, raceMalformed
	case snapshot && m[2] == "":
		return nil, raceReadAtNone
	}
	c := &creditRefusalRead{read: m[1]}
	if m[2] != "" {
		at, why := pythonReadAt(m[2])
		if why != "" {
			return nil, raceMalformed
		}
		c.at = at
	}
	var err [4]error
	var rows int64
	c.hold, err[0] = strconv.ParseInt(m[3], 10, 64)
	rows, err[1] = strconv.ParseInt(m[4], 10, 64)
	c.sum, err[2] = strconv.ParseInt(m[5], 10, 64)
	c.most, err[3] = strconv.ParseInt(m[6], 10, 64)
	if errors.Join(err[:]...) != nil || rows < 1 {
		return nil, raceMalformed
	}
	c.rows = int(rows)
	return c, ""
}

// Why a credit refusal whose rows covered the hold is or is not a race
// (fundingRead.race): confirmed, or the reason it still pages.
const (
	raceConfirmed = "confirmed"
	// raceNone: Python's 402 named no read (a Python without the header, or
	// a refusal no read followed); raceMalformed: one not in Python's form.
	raceNone      = "none"
	raceMalformed = "malformed"
	// raceReadAtNone: a snapshot named with no read timestamp to re-read at.
	raceReadAtNone = "read_at_none"
	// raceRows: Python's read counted other rows than the shadow's reads
	// found (a cached shard count behind the rows, rows left past it), so
	// its figures are not of the rows the shadow read.
	raceRows = "rows"
	// raceHold: Python held its read to another hold than Go's decision.
	raceHold = "hold"
	// racePythonCovers: Python's own read reached the hold, a row or the
	// sum, and it refused all the same.
	racePythonCovers = "python_covers"
	// raceLimiter, raceUnread: no re-read at Python's read timestamp (no
	// token of the funding limiter in time, or the shadow stopping; a failed
	// or late read, a timestamp past the version retention).
	raceLimiter = "limiter"
	raceUnread  = "unread"
	// raceRereadMarked: the rows re-read at Python's read timestamp carried a
	// debt mark, gone by the shadow's own read: no race, and settled as a lag
	// is (fundingRead.lag). raceRereadCovers: they reached the hold, and are
	// not the rows Python's figures say it read.
	raceRereadMarked = "reread_marked"
	raceRereadCovers = "reread_covers"
)

// Why a credit refusal of marked rows is or is not a lag (fundingRead.lag):
// confirmed, or the reason it still pages.
const (
	lagConfirmed = "confirmed"
	// lagFactsAged: the facts Go decided on were read more than factsAge
	// before it decided, after it, or at no timestamp the cache names.
	lagFactsAged = "facts_aged"
	// lagRereadMarked: the rows re-read carried a mark too, one Go's gate
	// should have seen.
	lagRereadMarked = "reread_marked"
	// lagLimiter, lagUnread: no re-read (no token of the funding limiter in
	// time, or the shadow stopping; a failed or late read).
	lagLimiter = "limiter"
	lagUnread  = "unread"
)

// fundingCandidate is the class confirmFunding settles: Python's credit
// refusal, read through, of a request Go would have answered.
var fundingCandidate = ClassWouldAdmit + "." + strconv.Itoa(402) + "." + creditRefusal

// What the credit read found, a fundingRead's outcome. Only fundingShort
// settles the refusal by itself; fundingMarked and fundingCovered may by one
// more read (lag, race), and each other one leaves it the would-admit.
const (
	fundingShort    = "short"
	fundingMarked   = "marked"
	fundingCovered  = "covered"
	fundingUnread   = "unread"
	fundingLimiter  = "limiter"
	fundingNoReader = "no_reader"
)

// fundingRead is one credit refusal's read: its outcome, the hold Go's
// decision takes, and of the rows read their count, their sum and the
// largest row (zero with no read, or a sum past int64). For rows that
// covered the hold, race is why the refusal is or is not a race
// (fundingRefusal.covered), and python the read Python's refusal named. For
// marked rows, lag is why it is or is not a lag (fundingRefusal.marked), and
// lagAt the instant they were re-read at. reread is the rows re-read, at
// Python's read timestamp or at lagAt (nil for none).
type fundingRead struct {
	outcome         string
	hold, sum, most int64
	rows            int
	race            string
	python          *creditRefusalRead
	lag             string
	lagAt           time.Time
	reread          *creditTotals
}

// creditTotals are rows read: their count, sum and largest row.
type creditTotals struct {
	rows      int
	sum, most int64
}

// note is what a critical line adds for the read, "" for none.
func (f *fundingRead) note() string {
	if f == nil {
		return ""
	}
	note := " funding=" + f.outcome
	if f.race != "" {
		note += " race=" + f.race
	}
	if f.lag != "" {
		note += " lag=" + f.lag
	}
	return note
}

// line is the read's trace line, after its class: amounts, a read's name
// and an instant, never an identifier.
func (f *fundingRead) line() string {
	line := fmt.Sprintf("funding=%s hold=%d rows=%d sum=%d most=%d", f.outcome, f.hold, f.rows, f.sum, f.most)
	if f.race != "" {
		line += " race=" + f.race
	}
	if f.lag != "" {
		line += " lag=" + f.lag
	}
	if !f.lagAt.IsZero() {
		line += " lag_at=" + f.lagAt.UTC().Format(readAtLayout)
	}
	if p := f.python; p != nil {
		line += " python=" + p.read
		if !p.at.IsZero() {
			line += " python_at=" + p.at.Format(readAtLayout)
		}
		line += fmt.Sprintf(" python_hold=%d python_rows=%d python_sum=%d python_most=%d", p.hold, p.rows, p.sum,
			p.most)
	}
	if g := f.reread; g != nil {
		line += fmt.Sprintf(" reread_rows=%d reread_sum=%d reread_most=%d", g.rows, g.sum, g.most)
	}
	return line
}

// creditCovers is whether unmarked rows could take the hold as Python's
// authorize reads them (storage_gcp_authorize.py: one row's headroom at or
// above it, or their sum), with the sum and the largest row. A sum past
// int64 either way is taken as covering, with a zero sum: the rows are then
// not ones the shadow can call short.
func creditCovers(headroom []int64, hold int64) (covers bool, sum, most int64) {
	if len(headroom) == 0 {
		return true, 0, 0
	}
	most = headroom[0]
	for _, h := range headroom {
		most = max(most, h)
		if (h > 0 && sum > math.MaxInt64-h) || (h < 0 && sum < math.MinInt64-h) {
			return true, 0, most
		}
		sum += h
	}
	return most >= hold || sum >= hold, sum, most
}

// fundingRefusal is one credit refusal being settled: its comparison (r,
// whose funding is what its reads find) and the digest it is counted under,
// when Go's read of the facts it decided on began (facts) and when it decided,
// by the node's clock, that read's timestamp by Spanner's (snapshot), the
// lane of its workspace (nil for one not queued), the read Python's 402 names
// (python, or why there is none), the read it waits for (needs), and when its
// wait for a token ends (until). It keeps nothing of the request's or the
// answer's bytes.
type fundingRefusal struct {
	digest         string
	r              fullResult
	facts, decided time.Time
	snapshot       time.Time
	lane           *fundingLane
	python         *creditRefusalRead
	why            string
	needs          fundingNeed
	until          time.Time
}

// confirmFunding takes over Python's credit refusal of a request Go would
// have answered (fundingCandidate), to be counted once it is settled, and is
// nil for any other comparison, which its caller counts. It is settled by one
// strong read of the workspace's credit rows, begun after the refusal, within
// the funding limiter (fundingQueue) and rowReadTimeout: no row marked and
// the rows short of the hold Go's decision takes (Decision.Reservation, the
// hold Python refused) is ClassFundingUnchecked; rows unmarked that cover the
// hold are settled by the read Python's refusal names (readHeader, its
// CreditRefusalReadHeader; fundingRefusal.covered), and marked rows by those
// Go read the facts of its decision from (read, when it had decided by the
// instant decided; fundingRefusal.marked); anything else, no reader and no
// read among them, leaves the would-admit, which pages. It waits for nothing.
func (sh *fullShadow) confirmFunding(digest string, dec *Decision, decided time.Time, read gwstate.Read,
	readHeader string, r fullResult) *fundingRefusal {
	if r.class != fundingCandidate || dec == nil {
		return nil
	}
	p := &fundingRefusal{digest: digest, r: r, facts: read.CreditReadAt, decided: decided,
		snapshot: read.CreditState.Snapshot}
	p.r.funding = &fundingRead{hold: dec.Reservation}
	if sh.cfg.Credit == nil || dec.Workspace == "" {
		p.r.funding.outcome = fundingNoReader
		sh.record(digest, p.r)
		return p
	}
	p.python, p.why = parseCreditRefusalRead(readHeader)
	sh.funding.add(dec.Workspace, p)
	return p
}

// read settles the refusal by the workspace's credit rows as the strong read
// after it found them; false when it needs them as they stood at an earlier
// instant (needs): covering the hold, at Python's read timestamp (reread), or
// marked, at Go's read of its facts (rereadFacts).
func (p *fundingRefusal) read(standing store.CreditStanding, err error) bool {
	f := p.r.funding
	if err != nil {
		f.outcome = fundingUnread
		return true
	}
	var covers bool
	covers, f.sum, f.most = creditCovers(standing.Headroom, f.hold)
	f.rows = len(standing.Headroom)
	switch {
	case standing.Marked:
		f.outcome = fundingMarked
		return p.marked()
	case covers:
		f.outcome = fundingCovered
		return p.covered()
	default:
		f.outcome = fundingShort
		p.r.class = ClassFundingUnchecked + "." + strconv.Itoa(402) + "." + creditRefusal
	}
	return true
}

// covered settles a credit refusal whose rows, read after it, were unmarked
// and covered the hold, by the read Python's refusal names: the race is
// confirmed when Python's read counted the rows the shadow's read found,
// Python held it to Go's hold and neither a row nor the sum Python read
// reached it, and, when the read was a snapshot, the same rows re-read at its
// exact read timestamp (reread: false here) are as many, unmarked and short
// of the hold too. The rebalance's locked read (no read timestamp, inside a
// read-write transaction) is confirmed on Python's figures alone; it does not
// read the debt mark, which the shadow's own read found unset. Anything else
// leaves the would-admit, with the reason in race. A read of fewer rows than
// there are is how a cached shard count behind the rows shows: Python's
// headroom and rebalance reads cover rows 0 to n-1 of the count it holds.
func (p *fundingRefusal) covered() bool {
	f, py := p.r.funding, p.python
	f.python = py
	switch {
	case p.why != "":
		p.race(p.why)
	case py.rows != f.rows:
		p.race(raceRows)
	case py.hold != f.hold:
		p.race(raceHold)
	case py.most >= f.hold || py.sum >= f.hold:
		p.race(racePythonCovers)
	case py.at.IsZero():
		p.race(raceConfirmed)
	default:
		p.needs = needsPython
		return false
	}
	return true
}

// reread settles a covered refusal by the workspace's rows as they stood at
// the read timestamp Python's 402 names.
//
// Rows marked then, and no more when the shadow read them, are no race. That
// mark is held to the facts Go decided on, as one that stands is (marked:
// false when it needs those).
func (p *fundingRefusal) reread(standing store.CreditStanding, err error) bool {
	if err != nil {
		p.race(raceUnread)
		return true
	}
	f := p.r.funding
	covers, sum, most := creditCovers(standing.Headroom, f.hold)
	f.reread = &creditTotals{rows: len(standing.Headroom), sum: sum, most: most}
	switch {
	case len(standing.Headroom) != p.python.rows:
		p.race(raceRows)
	case standing.Marked:
		p.race(raceRereadMarked)
		return p.marked()
	case covers:
		p.race(raceRereadCovers)
	default:
		p.race(raceConfirmed)
	}
	return true
}

// race is why a covered refusal is or is not a race.
func (p *fundingRefusal) race(why string) {
	p.r.funding.race = why
	if why == raceConfirmed {
		p.r.class = ClassFundingRace + "." + strconv.Itoa(402) + "." + creditRefusal
	}
}

// marked settles a credit refusal whose rows were marked, read after it or
// re-read at Python's read: not by them (false), but by the same rows as Go
// read the facts it decided on (rereadFacts), or, when those were not read in
// the factsAge before it decided, as the would-admit.
func (p *fundingRefusal) marked() bool {
	if p.snapshot.IsZero() || p.facts.IsZero() || p.facts.After(p.decided) || p.decided.Sub(p.facts) > factsAge {
		p.lag(lagFactsAged)
		return true
	}
	if p.needs = needsFacts; p.r.funding.race != "" {
		p.needs = needsOwnFacts
	}
	return false
}

// rereadFacts settles a marked refusal by the workspace's rows as they stood
// at the instant at, the snapshot of the facts Go decided on or of others read
// in the factsAge before its decision (fundingLane.turn): no mark then is a
// lag, a mark or no read leaves the would-admit. The line's rows re-read are
// these from here on, and none when this read failed.
func (p *fundingRefusal) rereadFacts(at time.Time, standing store.CreditStanding, err error) {
	f := p.r.funding
	f.lagAt, f.reread = at, nil
	if err != nil || len(standing.Headroom) == 0 {
		p.lag(lagUnread)
		return
	}
	_, sum, most := creditCovers(standing.Headroom, f.hold)
	f.reread = &creditTotals{rows: len(standing.Headroom), sum: sum, most: most}
	if standing.Marked {
		p.lag(lagRereadMarked)
	} else {
		p.lag(lagConfirmed)
	}
}

// lag is why a refusal of marked rows is or is not a lag.
func (p *fundingRefusal) lag(why string) {
	p.r.funding.lag = why
	if why == lagConfirmed {
		p.r.class = ClassFundingLag + "." + strconv.Itoa(402) + "." + creditRefusal
	}
}

// limited settles a refusal the read it needs was not made for.
func (p *fundingRefusal) limited() {
	switch p.needs {
	case needsPython:
		p.race(raceLimiter)
	case needsFacts, needsOwnFacts:
		p.lag(lagLimiter)
	default:
		p.r.funding.outcome = fundingLimiter
	}
}

// fundingNeed is the read a credit refusal waits for.
type fundingNeed int

const (
	// needsStrong: the rows as they stand.
	needsStrong fundingNeed = iota
	// needsFacts: marked rows as they stood when Go read its facts.
	needsFacts
	// needsPython: rows that cover as they stood at the read timestamp
	// Python's 402 names.
	needsPython
	// needsOwnFacts: rows marked at that read timestamp and no more at the
	// shadow's own read, as they stood at the refusal's own facts.
	needsOwnFacts
	fundingNeeds
)

// fundingWait bounds how long a credit refusal waits, in all, for the tokens
// of the reads that settle it: past it no read is begun for the refusal, and
// it pages (fundingLimiter, raceLimiter, lagLimiter).
const fundingWait = 2 * time.Second

// fundingHeld bounds the credit refusals not yet settled, and
// fundingHeldEach one workspace's: past them a refusal is not queued, and
// pages (fundingLimiter). Each holds about a kilobyte, so all of them about
// four megabytes, and none a job of the shadow's or any of its byte budget.
// What waits is one workspace's refusals between its shared reads, so at a
// fifth of a second apart (the only workspace refused, its rows short, its
// reads quick) it reaches its bound at some 2,500 refusals a second. Marked
// rows, whose refusals wait for two shared reads, reach it at some 850, and
// covered refusals, which each wait for a re-read of their own (and, where
// that finds a mark, for one more at their facts), at some 250, where nearly
// all of them page for want of a token.
const (
	fundingHeld     = 4096
	fundingHeldEach = 512
)

// fundingQueue settles the credit refusals the shadow follows, with at most
// ReadsPerSecond credit reads a second (a bucket of that many tokens refilled
// at that rate, apart from the row read-backs' and the window reads'). A
// refusal is queued in its workspace's lane and its job ends; the queue makes
// the reads, each from a token taken as the read begins, the lanes in turn.
//
// A lane's turn is one read: a strong read for every refusal that waits for
// one, all of which came before the read began, so it sees all that Python
// refused on: a burst of one workspace is settled by the bucket's reads, each
// refusal by a read begun after it. Or a re-read for the marked refusals
// (fundingLane.turn). Or one at the read timestamp one covered refusal's 402
// names, which no other can use. Or one at the facts of the refusals whose
// mark had gone, for those decided on the very same facts alone. A lane that
// has several kinds to make takes them in turn. So a lane waits for at most one read of each other lane at
// each of its turns, and no workspace's burst starves another's.
//
// A refusal still waiting at its until, at the shadow's stop, or past
// fundingHeld or fundingHeldEach is settled without a read and pages. Before
// the queue a refusal that found no token paged at once, as a burst of one
// workspace out of credit did on 2026-12-06 at 22:36Z.
type fundingQueue struct {
	credit ShadowCreditReader
	rate   float64
	// count counts a settled refusal's comparison (fullShadow.record).
	count func(digest string, r fullResult)
	// unsettled are the refusals queued and not yet counted.
	unsettled sync.WaitGroup

	mu sync.Mutex
	// bucket is taken from under mu alone (takeAt), not under its own lock.
	bucket readLimiter
	// lanes are the workspaces with an unsettled refusal, held how many
	// refusals those are; turns are the lanes with one that waits for a
	// token, each once, the next to read first.
	lanes map[string]*fundingLane
	turns []*fundingLane
	held  int
	// timer is set while a refusal waits: for the next token, or the first
	// until if that is sooner.
	timer   *time.Timer
	stopped bool
}

// fundingLane is one workspace's unsettled refusals: how many (held), those
// that wait for each kind of read, and the kind the lane's next turn is for
// (next; the one after it, when none waits for it).
type fundingLane struct {
	workspace string
	held      int
	waiting   [fundingNeeds][]*fundingRefusal
	next      fundingNeed
}

func (l *fundingLane) waits() bool {
	return slices.ContainsFunc(l.waiting[:], func(ps []*fundingRefusal) bool { return len(ps) > 0 })
}

// turn takes out the refusals the lane's next read settles, with the instant
// it reads the rows at (zero: as they stand); some refusal waits.
//
// Marked refusals share a re-read: of the earliest of the facts read within
// factsAge of the first refusal's decision, for every refusal whose own facts
// are no earlier and which was decided within factsAge of them, all by the
// node's clock. In a burst that is all of them. It is at those facts'
// snapshot. They were a strong read begun in the factsAge before each one's
// decision, so a mark that stood for the whole of that is in the rows, and
// the refusal pages. And one of them was decided on these very rows, so a
// gate that works pages none. A refusal whose own facts, read later, had a
// mark the earliest had not is a lag here; alone, or decided factsAge after
// the mark, it pages.
//
// Refusals whose mark had gone (needsOwnFacts) share a re-read only at the
// same snapshot, and none with those: so each is held to the facts it was
// decided on, and what the others share is theirs alone.
func (l *fundingLane) turn() (need fundingNeed, at time.Time, ps []*fundingRefusal) {
	for need = l.next; len(l.waiting[need]) == 0; {
		need = (need + 1) % fundingNeeds
	}
	l.next = (need + 1) % fundingNeeds
	waiting := l.waiting[need]
	first := waiting[0]
	switch need {
	case needsPython:
		waiting[0], l.waiting[need] = nil, waiting[1:]
		return need, first.python.at, []*fundingRefusal{first}
	case needsFacts:
		earliest := first
		for _, p := range waiting {
			if p.facts.Before(earliest.facts) && first.decided.Sub(p.facts) <= factsAge {
				earliest = p
			}
		}
		var others []*fundingRefusal
		for _, p := range waiting {
			if p.facts.Before(earliest.facts) || p.decided.Sub(earliest.facts) > factsAge {
				others = append(others, p)
			} else {
				ps = append(ps, p)
			}
		}
		l.waiting[need] = others
		return need, earliest.snapshot, ps
	case needsOwnFacts:
		var others []*fundingRefusal
		for _, p := range waiting {
			if p.snapshot.Equal(first.snapshot) {
				ps = append(ps, p)
			} else {
				others = append(others, p)
			}
		}
		l.waiting[need] = others
		return need, first.snapshot, ps
	}
	l.waiting[need] = nil
	return need, at, waiting
}

func newFundingQueue(credit ShadowCreditReader, rate float64, count func(string, fullResult)) *fundingQueue {
	q := &fundingQueue{credit: credit, rate: rate, count: count, lanes: map[string]*fundingLane{}}
	q.bucket.tokens = rate
	return q
}

// add queues a refusal of the workspace, or settles it without a read when
// no more may be queued.
func (q *fundingQueue) add(workspace string, p *fundingRefusal) {
	q.mu.Lock()
	l := q.lanes[workspace]
	if q.stopped || q.held >= fundingHeld || (l != nil && l.held >= fundingHeldEach) {
		q.mu.Unlock()
		p.limited()
		q.count(p.digest, p.r)
		return
	}
	if l == nil {
		l = &fundingLane{workspace: workspace}
		q.lanes[workspace] = l
	}
	q.unsettled.Add(1)
	q.held++
	l.held++
	p.lane, p.until = l, time.Now().Add(fundingWait)
	q.wait(l, p)
	// With the timer set there is no token, and none of those that wait, nor
	// this one after them, ends its wait before it goes off.
	var late []*fundingRefusal
	if q.timer == nil {
		late = q.dispatch()
	}
	q.mu.Unlock()
	q.settle(late...)
}

// wait puts refusals among those of their lane that wait for the read each
// needs, and the lane, if none did, in turn; mu is held.
func (q *fundingQueue) wait(l *fundingLane, ps ...*fundingRefusal) {
	if !l.waits() {
		q.turns = append(q.turns, l)
	}
	for _, p := range ps {
		l.waiting[p.needs] = append(l.waiting[p.needs], p)
	}
}

// end ends the wait of the refusals that ended says, settled without a read,
// and gives them for settle; mu is held.
func (q *fundingQueue) end(ended func(p *fundingRefusal) bool) (out []*fundingRefusal) {
	limited := func(p *fundingRefusal) bool {
		if !ended(p) {
			return false
		}
		p.limited()
		out = append(out, p)
		return true
	}
	q.turns = slices.DeleteFunc(q.turns, func(l *fundingLane) bool {
		for need := range l.waiting {
			l.waiting[need] = slices.DeleteFunc(l.waiting[need], limited)
		}
		return !l.waits()
	})
	return out
}

// dispatch ends the waits that are over, gives their refusals for settle,
// begins the reads the bucket has tokens for, one a lane's turn, and sets the
// timer for the refusals that still wait, all as of one instant; mu is held.
// A timer that goes off late finds a full bucket at most.
func (q *fundingQueue) dispatch() (late []*fundingRefusal) {
	if q.timer != nil {
		q.timer.Stop()
		q.timer = nil
	}
	now := time.Now()
	late = q.end(func(p *fundingRefusal) bool { return !now.Before(p.until) })
	for len(q.turns) > 0 && q.bucket.takeAt(q.rate, now) {
		l := q.turns[0]
		q.turns[0], q.turns = nil, q.turns[1:]
		need, at, ps := l.turn()
		go q.read(l, need, at, ps)
		if l.waits() {
			q.turns = append(q.turns, l)
		}
	}
	if len(q.turns) == 0 {
		return late
	}
	next := fundingWait
	for _, l := range q.turns {
		for _, waiting := range l.waiting {
			for _, p := range waiting {
				next = min(next, p.until.Sub(now))
			}
		}
	}
	if token := (1 - q.bucket.tokens) / q.rate * float64(time.Second); token < float64(next) {
		next = time.Duration(math.Ceil(token))
	}
	q.timer = time.AfterFunc(next, q.wake)
	return late
}

// wake is the timer's.
func (q *fundingQueue) wake() {
	q.mu.Lock()
	late := q.dispatch()
	q.mu.Unlock()
	q.settle(late...)
}

// read makes the read of a lane's turn (fundingLane.turn) and settles its
// refusals by it, or queues them for the read they need next.
func (q *fundingQueue) read(l *fundingLane, need fundingNeed, at time.Time, ps []*fundingRefusal) {
	standing, err := creditRead(func(ctx context.Context) (store.CreditStanding, error) {
		if need == needsStrong {
			return q.credit.ReadCreditStanding(ctx, l.workspace)
		}
		return q.credit.ReadCreditStandingAt(ctx, l.workspace, at)
	})
	var settled, again []*fundingRefusal
	for _, p := range ps {
		done := true
		switch need {
		case needsPython:
			done = p.reread(standing, err)
		case needsFacts, needsOwnFacts:
			p.rereadFacts(at, standing, err)
		default:
			done = p.read(standing, err)
		}
		if done {
			settled = append(settled, p)
		} else {
			again = append(again, p)
		}
	}
	if len(again) > 0 {
		q.mu.Lock()
		if q.stopped {
			for _, p := range again {
				p.limited()
			}
			settled = append(settled, again...)
		} else {
			q.wait(l, again...)
			settled = append(settled, q.dispatch()...)
		}
		q.mu.Unlock()
	}
	q.settle(settled...)
}

// creditRead is one credit read, within rowReadTimeout; one that panics has
// failed.
func creditRead(read func(context.Context) (store.CreditStanding, error)) (standing store.CreditStanding, err error) {
	defer func() {
		if recover() != nil {
			standing, err = store.CreditStanding{}, errors.New("edge: the credit read panicked")
		}
	}()
	ctx, cancel := context.WithTimeout(context.Background(), rowReadTimeout)
	defer cancel()
	return read(ctx)
}

// settle counts settled refusals, each once, and takes them out of their
// lanes.
func (q *fundingQueue) settle(ps ...*fundingRefusal) {
	for _, p := range ps {
		q.count(p.digest, p.r)
		q.mu.Lock()
		q.held--
		if p.lane.held--; p.lane.held == 0 {
			delete(q.lanes, p.lane.workspace)
		}
		q.mu.Unlock()
		q.unsettled.Done()
	}
}

// stop settles without a read every refusal that waits or comes later, and
// waits for the reads that have begun; none begins after it.
func (q *fundingQueue) stop() {
	q.mu.Lock()
	q.stopped = true
	late := q.end(func(*fundingRefusal) bool { return true })
	if q.timer != nil {
		q.timer.Stop()
	}
	q.mu.Unlock()
	q.settle(late...)
	q.unsettled.Wait()
}

// AlertFundingRace is the alert kind of funding races past what a race
// explains: over the last hour, confirmed races (ClassFundingRace) above
// FundingRaceShare of the credit refusals whose rows the shadow read (at
// least FundingRaceMin races). Not the critical page each would-admit is:
// each race was confirmed by the read Python's refusal names. It is the
// backstop for a defect that passes the race test every time, such as a read
// of Go's that sees credit Python's does not, which would otherwise turn
// every credit refusal of a workspace into a quiet race.
const AlertFundingRace = "edge_funding_race"

// The rolling hour of AlertFundingRace (raceWindow).
const (
	FundingRaceShare = 0.05
	FundingRaceMin   = 5
)

// fundingWatch is the rolling hour AlertFundingRace reads: each past
// period's credit refusals whose rows were read and its confirmed races,
// this period's, and whether the hour's condition held at the previous
// close. Held under the shadow's mu.
type fundingWatch struct {
	periods      []racePeriod
	reads, races int
	alerting     bool
}

// count adds a comparison: a credit refusal whose rows were read (short,
// marked or covering), a confirmed race.
func (w *fundingWatch) count(r fullResult) {
	f := r.funding
	if f == nil {
		return
	}
	switch f.outcome {
	case fundingShort, fundingMarked, fundingCovered:
		w.reads++
	}
	if strings.HasPrefix(r.class, ClassFundingRace+".") {
		w.races++
	}
}

// fundingRaceAlerts closes the period at now and raises AlertFundingRace for
// the hour to now when the hour's condition holds and either it did not hold
// at the previous close or this period added a race.
func (sh *fullShadow) fundingRaceAlerts(now time.Time) {
	w := &sh.fundingRaces
	added := w.races
	w.periods = append(w.periods, racePeriod{now, w.reads, w.races})
	w.reads, w.races = 0, 0
	since := now.Add(-raceWindow)
	for len(w.periods) > 0 && !w.periods[0].at.After(since) {
		w.periods = w.periods[1:]
	}
	reads, races, withRaces := 0, 0, 0
	for _, p := range w.periods {
		reads, races = reads+p.reads, races+p.races
		if p.races > 0 {
			withRaces++
		}
	}
	holds := races >= FundingRaceMin && float64(races) > FundingRaceShare*float64(reads)
	was := w.alerting
	w.alerting = holds
	if !holds || (was && added == 0) {
		return
	}
	message := fmt.Sprintf("the edge's decide shadow confirmed %d funding races of %d credit refusals whose rows it "+
		"read in the last hour, above %.0f%% (races in %s)", races, reads, FundingRaceShare*100, periodCount(withRaces))
	if sh.cfg.Alert != nil {
		sh.cfg.Alert(AlertFundingRace, "edge decide shadow", message)
		return
	}
	sh.logf("fastpath edge decide shadow ALERT %s: %s", AlertFundingRace, message)
}
