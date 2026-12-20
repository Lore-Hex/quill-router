package auditor

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// CompareKey is the ring key whose owner runs the step 7 record comparer
// (docs/design/fast-admission-terminals.md, section 8, step 7): of the members
// that take leases, the one ring.View.Owner picks for it, as FleetKey does for
// the fleet audit.
const CompareKey = "record-compare"

// CompareSummaryLine is the one line a window writes each time it is read,
// whether it finished or stopped early (a deadline, a failed read, the context,
// or the key's move). Quiet windows write one too.
//
// settles, reaps, refunds and releases are counted from the winner packs
// themselves, never from what was found in tr_lease_record or Python's tables,
// and timed + untimed is settles. When complete is true,
// settles == compared + record_missing + row_missing + short and
// compared == equal + harmless + differing. diff_fields is "none" or a sorted
// list of field=count, each a fixed name, of the settles in differing,
// row_missing and, with work that cannot be read, record_missing; no value is
// ever written. harmless_names names the one harmless
// difference, HarmlessGenerationTime, with its count.
//
// timed counts the settles whose winner states when a front door began to
// publish it, and over_30s (30 seconds or more), over_2m (past two minutes),
// p99_ms and max_ms are of work_done_at less that time, the two counts exactly
// and the two times rounded up: max_ms to a millisecond, p99_ms to its bucket's
// end (timingHist), or to max_ms if that is less. untimed counts those
// that cannot be timed: the owner kept no time (owner.Config.RecordOrigin is
// off), or one after the work was done, or the winner's work cannot be read.
//
// short_timed and short_over_30s are the part of timed and of over_30s that the
// settles in short are. A short record has nothing in it to wait for, so the 30
// seconds that a full record is ready within is measured without them.
//
// short_load is the part of short that the load generator wrote, whose settles
// have no rows of Python's. The rest are Python's: from a service that does not
// send full records (TR_FASTPATH_FULL_RECORD), or of a record that was too large
// to send (fastpath_settle.FULL_RECORD_MAX_BYTES).
//
// untold counts the alerts that maxAlerts held back. What they were of is in
// the other counts all the same.
const CompareSummaryLine = "fastpath record compare: window_start=%s window_end=%s settles=%d compared=%d equal=%d " +
	"differing=%d diff_fields=%s harmless=%d harmless_names=%s record_missing=%d row_missing=%d short=%d " +
	"reaps=%d refunds=%d releases=%d timed=%d untimed=%d over_30s=%d over_2m=%d p99_ms=%d max_ms=%d " +
	"short_timed=%d short_over_30s=%d short_load=%d untold=%d complete=%t"

// CompareShortLine names a settle that the comparer had a short record of
// Python's for, by its lease's id and its row's, up to maxShorts in a window. The
// log of the service that sent one that was too large has the second. It does not
// begin as CompareLine does, which is counted.
const CompareShortLine = "fastpath record compare short: window_start=%s lease_auth=%s authorization_id=%s"

const (
	maxAlertFields = 16
	// maxAlerts is how many alerts the comparer gives in an alertSpan. journald
	// drops every line of a unit past its limit (by default 10,000 in 30
	// seconds) until the 30 seconds are over, every other alert's and the
	// period lines' among them (edge.ProviderChoiceRate), and a fault that all
	// settles have makes an alert or two of each. Two spans can fall in one of
	// journald's, so at most 1,002 of its lines are these.
	maxAlerts = 500
	// maxShorts is how many of a window's short records of Python's are named.
	maxShorts      = 20
	alertSpan      = 30 * time.Second
	maxCompareRate = 1_000_000_000
	lateWarn       = 30 * time.Second
	latePage       = 2 * time.Minute
	// compareTries is how often a window whose read failed is read before the
	// comparer goes on to the next.
	compareTries = 3
	// maxCompareView is how old the node's view of the members may be for the
	// comparer to go by it. One whose reads fail keeps its last view, and
	// another node may have the key by now.
	maxCompareView = time.Minute
)

// CompareStore is the read-only Spanner surface the record comparer uses;
// *store.Store satisfies it. It has no write methods.
type CompareStore interface {
	DonePacks(ctx context.Context, start, end time.Time, after *store.DonePackCursor, limit int) (packs []store.DonePack, more bool, err error)
	ReadLeaseRecords(ctx context.Context, authIDs []string) (map[string]store.LeaseRecord, error)
	ReadCompareAuthorizations(ctx context.Context, ids []string) (map[string]store.CompareAuthRow, error)
	ReadCompareReservations(ctx context.Context, ids []string) (map[string]store.CompareReservationRow, error)
	ReadCompareGenerations(ctx context.Context, ids []string) (map[string]store.CompareGenerationRow, error)
}

// CompareConfig configures a Comparer.
type CompareConfig struct {
	Store   CompareStore
	Members FleetMembers
	// Self is the node's address, as its ring row names it.
	Self string
	// Open opens the envelope a record carries, which its authorization's row
	// must have too, and gives what it was sealed for.
	Open func(sealed string) (SealedHold, bool)
	// Alert is called once for a settle that differs or misses a record or a
	// row, with AlertRecordCompareDiff, and once for one whose work was done
	// more than two minutes after its settle, with AlertRecordCompareLate: that
	// is known once its pack is read, so a window that is read again tells it
	// again. Past maxAlerts in an alertSpan it is called only for the first of
	// a kind that has had none.
	Alert func(subject, what string)
	// Window is the width of each aligned UTC work_done_at window (10 minutes).
	Window time.Duration
	// Delay is how long after a window ends before it is eligible to run
	// (10 minutes), giving Python time to finish writing its rows.
	Delay time.Duration
	// Check is how often Run polls ownership and window readiness.
	Check time.Duration
	// Lookback is how far behind the newest ready window a node reads: where
	// one that takes the key starts, so that the windows its predecessor did
	// not finish are read, and the furthest one that stalled goes back. A
	// window has until it is further behind than that. It is rounded down to a
	// whole number of windows.
	Lookback time.Duration
	// PageSize bounds the packs read per DonePacks call.
	PageSize int
	// BatchSize bounds the keys passed to each batched primary-key read
	// (1 to store.MaxCompareBatch).
	BatchSize int
	// Rate bounds the packs and the settles read a second, together, over
	// every window.
	Rate int
	// Deadline bounds each store call, which the window's own end bounds too.
	Deadline time.Duration
	// Clock reads the current time; nil uses time.Now.
	Clock func() time.Time

	// Test hooks; defaults when nil. since is how long ago the members were
	// read, which is no matter of Clock's.
	since func(read time.Time) time.Duration
	sleep func(ctx context.Context, d time.Duration) error
	logf  func(format string, args ...any)
}

// SealedHold is what a front door sealed an envelope for: the lease's
// authorization and its lease, which tie a record and a row to the winner they
// are compared with, what the lease holds, which can be less than the request's
// own estimate and is never more, whether the request streams, when the hold
// ends, and what the request's row was admitted with (marks.Admission), which only
// one from a workspace whose settles are marked has.
type SealedHold struct {
	Auth      string
	Lease     store.LeaseRef
	Estimate  int64
	Stream    bool
	EndOfLife time.Time
	Admission string
}

// Comparer walks aligned UTC windows of tr_lease_winners.work_done_at in order
// once each ended at least Delay ago, reading finished packs in pages through
// tr_lease_winners_by_work and comparing every settle they say won with
// Python's rows, by batched primary-key reads. It writes nothing anywhere.
//
// What it compares is chosen by the pack and by Python's rows, never by the
// record under test: the record is the one whose SHA-256 the pack states, it
// and its authorization's row must carry the envelope sealed for that winner,
// the reservation is the one the row names, and the generation the one whose id
// the authorization's makes. The lease and the authorization's row have ids of
// their own (docs/design/fast-admission-terminals.md, section 3).
//
// Memory stays bounded by a page and a batch. A window has until it is further
// behind than Lookback, and a Window's time at the least from its first read:
// one that cannot finish by then stops, and one whose read fails is read again
// at the next check, up to compareTries times; either writes complete=false.
//
// Ownership follows CompareKey via ring.View.Owner, asked before each read and
// once the last has answered, with no state shared between nodes. A node that
// takes the key reads the last Lookback again, so around a hand-off a window
// can be reported twice. One further back than that is missed, if no node had
// the key while it was ready or the one that had it was still behind: the
// window_start of the lines that say complete=true says which were read. Only
// Run's goroutine uses the fields below cfg.
type Comparer struct {
	cfg  CompareConfig
	j    *journal
	logf func(format string, args ...any)

	nextStart time.Time
	// tries is how often the window at nextStart has failed, and until when it
	// may be read.
	tries int
	until time.Time
	// nextAllowed is when Rate lets the next read begin.
	nextAllowed time.Time
	// told is how many alerts were given since spanStart, and toldOf of what.
	told      int
	toldOf    map[string]bool
	spanStart time.Time
}

// NewComparer constructs a Comparer with cfg.
func NewComparer(cfg CompareConfig) (*Comparer, error) {
	if cfg.Store == nil || cfg.Members == nil || cfg.Self == "" || cfg.Open == nil || cfg.Alert == nil ||
		cfg.Window <= 0 || cfg.Delay < 0 || cfg.Check <= 0 || cfg.Lookback < 0 ||
		cfg.PageSize < 1 || cfg.BatchSize < 1 || cfg.BatchSize > store.MaxCompareBatch ||
		cfg.Rate < 1 || cfg.Rate > maxCompareRate || cfg.Deadline <= 0 {
		return nil, errors.New("auditor: the record comparer needs a store, the members, its own address, " +
			"a way to open an envelope, someone to tell, a positive window, check interval and deadline, " +
			"a delay and lookback that are not negative, a page size, a batch size up to store.MaxCompareBatch, " +
			"and a positive rate")
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	if cfg.since == nil {
		cfg.since = time.Since
	}
	if cfg.sleep == nil {
		cfg.sleep = sleep
	}
	j := newJournal(cfg.logf)
	return &Comparer{cfg: cfg, j: j, logf: j.logf}, nil
}

// Run checks ownership and ready windows every Check until ctx ends.
func (c *Comparer) Run(ctx context.Context) error {
	tk := time.NewTicker(c.cfg.Check)
	defer tk.Stop()
	for {
		c.round(ctx)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-tk.C:
		}
	}
}

func (c *Comparer) owns() bool {
	view, read := c.cfg.Members.View()
	if c.cfg.since(read) > maxCompareView {
		return false
	}
	owner, ok := view.Owner(CompareKey)
	return ok && owner.Address == c.cfg.Self
}

// round reads each window that is ready, oldest first.
func (c *Comparer) round(ctx context.Context) {
	for ctx.Err() == nil && c.owns() {
		now := c.cfg.Clock().UTC()
		newest := now.Add(-c.cfg.Delay).Truncate(c.cfg.Window).Add(-c.cfg.Window)
		lookback := c.cfg.Lookback / c.cfg.Window * c.cfg.Window
		if c.tries == 0 {
			if oldest := newest.Add(-lookback); c.nextStart.Before(oldest) {
				c.nextStart = oldest
			}
			// The last moment this window is one of those.
			c.until = c.nextStart.Add(lookback + 2*c.cfg.Window + c.cfg.Delay)
			if least := now.Add(c.cfg.Window); c.until.Before(least) {
				c.until = least
			}
		}
		if c.nextStart.After(newest) {
			return
		}
		w := &compareWindow{c: c, start: c.nextStart, end: c.nextStart.Add(c.cfg.Window),
			deadline: c.until, diffFields: map[string]int{}}
		switch w.run(ctx) {
		case windowFailed:
			if c.tries++; c.tries < compareTries {
				return
			}
		case windowStopped:
			// What another node read since is read again, though the key is back by
			// the next round.
			c.nextStart, c.tries = time.Time{}, 0
			return
		}
		c.nextStart, c.tries = w.end, 0
	}
	if !c.owns() {
		c.nextStart, c.tries = time.Time{}, 0
	}
}

// windowEnd is how the reading of a window ended.
type windowEnd int

const (
	// windowRead: every pack and settle was read.
	windowRead windowEnd = iota
	// windowLate: its time was up first.
	windowLate
	// windowFailed: a read failed, so the window is worth another.
	windowFailed
	// windowStopped: the key moved, or the context ended.
	windowStopped
)

// compareWindow is one reading of a window, and what it counted.
type compareWindow struct {
	c                    *Comparer
	start, end, deadline time.Time

	settles, reaps, refunds, releases int
	compared, equal, differing        int
	harmless                          int
	recordMissing, rowMissing, short  int
	shortTimed, shortLate, shortLoad  int
	untimed, untold                   int
	diffFields                        map[string]int
	timing                            timingHist
}

// packSettle is a settle the lease says won: what its pack states of it, which
// everything else is held to.
type packSettle struct {
	lease     store.LeaseRef
	leaseAuth string
	// charge is what the lease's books charged.
	charge int64
	// digest is the SHA-256 of the full record that won, nil if the winner's
	// work does not say which did.
	digest []byte
	// estimate is what the winner says the lease held.
	estimate int64
	// origin is the settle's, with when its full record was published, zero if
	// the owner kept none.
	origin record.SettleOrigin
	// misread is whether the work is not as the auditor writes it.
	misread bool
	// timed is whether how long its work took, lag, can be told.
	timed bool
	lag   time.Duration
}

func (w *compareWindow) run(ctx context.Context) windowEnd {
	how := w.read(ctx)
	harmlessNames := "none"
	if w.harmless > 0 {
		harmlessNames = fmt.Sprintf("%s=%d", HarmlessGenerationTime, w.harmless)
	}
	w.c.logf(CompareSummaryLine, w.start.Format(time.RFC3339), w.end.Format(time.RFC3339),
		w.settles, w.compared, w.equal, w.differing, formatCounts(w.diffFields), w.harmless, harmlessNames,
		w.recordMissing, w.rowMissing, w.short, w.reaps, w.refunds, w.releases,
		w.timing.count, w.untimed, w.timing.over30s, w.timing.over2m, w.timing.p99Ms(), w.timing.maxMs(),
		w.shortTimed, w.shortLate, w.shortLoad, w.untold, how == windowRead)
	return how
}

func (w *compareWindow) read(ctx context.Context) windowEnd {
	var after *store.DonePackCursor
	batch := make([]packSettle, 0, w.c.cfg.BatchSize)
	for {
		if how := w.await(ctx); how != windowRead {
			return how
		}
		var more bool
		page, how := compareRead(ctx, w, "reading done packs", func(rctx context.Context) ([]store.DonePack, error) {
			packs, rest, err := w.c.cfg.Store.DonePacks(rctx, w.start, w.end, after, w.c.cfg.PageSize)
			if more = rest; err != nil {
				// What was read before it failed is timed all the same: every
				// read of the window can fail there, and be its last.
				w.settlesOf(packs)
			}
			return packs, err
		})
		if how != windowRead {
			return how
		}
		w.spend(len(page))
		// The whole page is timed first, which needs no other read.
		for _, s := range w.settlesOf(page) {
			if batch = append(batch, s); len(batch) == w.c.cfg.BatchSize {
				if how := w.compare(ctx, batch); how != windowRead {
					return how
				}
				batch = batch[:0]
			}
		}
		if !more || len(page) == 0 {
			break
		}
		last := page[len(page)-1]
		after = &store.DonePackCursor{WorkDoneAt: last.WorkDoneAt, Ref: last.Ref, CommitVersion: last.CommitVersion}
	}
	if len(batch) > 0 {
		if how := w.compare(ctx, batch); how != windowRead {
			return how
		}
	}
	return w.stillOwned()
}

// settlesOf counts a page's winners, and how late each settle's work was done,
// and returns the settles.
func (w *compareWindow) settlesOf(page []store.DonePack) []packSettle {
	var settles []packSettle
	for _, pack := range page {
		for _, winner := range pack.Winners {
			switch winner.Kind {
			case "reap":
				w.reaps++
			case "refund":
				w.refunds++
			case "release":
				w.releases++
			case "settle":
				w.settles++
				// Work that is not as the auditor writes it has no time.
				digest, estimate, origin, err := store.SettleWork(winner.Work)
				s := packSettle{lease: pack.Ref, leaseAuth: clipped(winner.AuthorizationID),
					charge: winner.Charge, digest: digest, estimate: estimate, origin: origin, misread: err != nil}
				s.lag, s.timed = w.time(winner.AuthorizationID, origin.PublishBegan, pack.WorkDoneAt)
				settles = append(settles, s)
			}
		}
	}
	return settles
}

// alert tells of a settle, unless maxAlerts were told in this alertSpan and one of
// them of the same thing: a fault that differs everywhere hides no settle that was
// late.
func (w *compareWindow) alert(subject, what string) {
	c := w.c
	if now := c.cfg.Clock(); now.Sub(c.spanStart) >= alertSpan {
		c.spanStart, c.told, c.toldOf = now, 0, map[string]bool{}
	}
	if c.told >= maxAlerts && c.toldOf[what] {
		w.untold++
		return
	}
	c.told++
	c.toldOf[what] = true
	c.cfg.Alert(subject, what)
}

// time counts how long after its settle began a winner's work was done, and
// returns it, false if that cannot be told.
func (w *compareWindow) time(leaseAuth string, began, done time.Time) (time.Duration, bool) {
	if began.IsZero() || began.After(done) {
		w.untimed++
		return 0, false
	}
	lag := done.Sub(began)
	w.timing.add(lag)
	if lag > latePage {
		w.alert(fmt.Sprintf("%s lag_ms=%d", leaseAuth, roundedUpMs(lag)), AlertRecordCompareLate)
	}
	return lag, true
}

// await waits for Rate to let the next read begin, and reports whether it may.
func (w *compareWindow) await(ctx context.Context) windowEnd {
	c := w.c
	if wait := c.nextAllowed.Sub(c.cfg.Clock()); wait > 0 {
		if !c.nextAllowed.Before(w.deadline) {
			return windowLate
		}
		if c.cfg.sleep(ctx, wait) != nil {
			return windowStopped
		}
	}
	switch {
	case ctx.Err() != nil:
		return windowStopped
	case !c.cfg.Clock().Before(w.deadline):
		return windowLate
	}
	return windowRead
}

// stillOwned is how a window whose last read has answered ended: it is whole
// only if the node had the key throughout.
func (w *compareWindow) stillOwned() windowEnd {
	if !w.c.owns() {
		return windowStopped
	}
	return windowRead
}

// spend counts n packs or settles against Rate.
func (w *compareWindow) spend(n int) {
	w.c.nextAllowed = w.c.cfg.Clock().Add(time.Duration(max(n, 1)) * time.Second / time.Duration(w.c.cfg.Rate))
}

// compareRead is one read, which has until its own limit or the window's end. A
// node that no longer has the key begins none.
func compareRead[T any](ctx context.Context, w *compareWindow, op string, f func(context.Context) (T, error)) (T, windowEnd) {
	var none T
	if !w.c.owns() {
		return none, windowStopped
	}
	limit := min(w.c.cfg.Deadline, w.deadline.Sub(w.c.cfg.Clock()))
	if limit <= 0 {
		return none, windowLate
	}
	rctx, cancel := context.WithTimeout(ctx, limit)
	defer cancel()
	v, err := f(rctx)
	if err == nil {
		return v, windowRead
	}
	if ctx.Err() != nil || !w.c.owns() {
		return none, windowStopped
	}
	w.c.j.printf("compare "+op, "auditor: record compare: %s failed: %s", op, errorClass(err))
	return none, windowFailed
}

// compareRows are Python's rows for a batch, each by its primary key.
type compareRows struct {
	auths        map[string]store.CompareAuthRow
	reservations map[string]store.CompareReservationRow
	generations  map[string]store.CompareGenerationRow
}

// compare reads the records and the rows of a batch, and compares each settle.
// Nothing is counted unless every read answered.
func (w *compareWindow) compare(ctx context.Context, batch []packSettle) windowEnd {
	if how := w.await(ctx); how != windowRead {
		return how
	}
	w.spend(len(batch))
	st := w.c.cfg.Store
	var leases keys
	for _, s := range batch {
		leases.add(s.leaseAuth)
	}
	records, how := compareRead(ctx, w, "reading lease records", func(rctx context.Context) (map[string]store.LeaseRecord, error) {
		return st.ReadLeaseRecords(rctx, leases.ids)
	})
	if how != windowRead {
		return how
	}
	read := make([]readRecord, len(batch))
	var auths, reservations, generations keys
	for i, s := range batch {
		record, found := records[s.leaseAuth]
		if read[i] = readFullRecord(record, found, s); read[i].full != nil {
			auths.add(read[i].full.ids...)
		}
	}
	// The authorizations first: Python settles the three in one commit, so a
	// strong read after one that found a settled row finds the others.
	var rows compareRows
	if rows.auths, how = readRows(ctx, w, "reading authorizations", auths, st.ReadCompareAuthorizations); how != windowRead {
		return how
	}
	compares := make([]*settleCompare, len(batch))
	for i, s := range batch {
		if read[i].full == nil {
			continue
		}
		c := &settleCompare{s: s, rec: read[i].full, rows: &rows, open: w.c.cfg.Open, diffs: read[i].diffs}
		compares[i], c.id = c, c.authorizationOf()
		generations.add(generationIDForAuthorization(c.id))
		if row, found := rows.auths[c.id]; found {
			payload, _ := decodePayload(row.Payload.StringVal)
			reservations.add(reservationsNamed(row, payload)...)
		}
	}
	if rows.reservations, how = readRows(ctx, w, "reading reservations", reservations, st.ReadCompareReservations); how != windowRead {
		return how
	}
	if rows.generations, how = readRows(ctx, w, "reading generations", generations, st.ReadCompareGenerations); how != windowRead {
		return how
	}
	for i := range batch {
		w.count(batch[i], read[i], compares[i])
	}
	return windowRead
}

// readRows reads the rows of some primary keys, a batch at a time: a record that
// states two authorizations, or a row that names two reservations, can make them
// more than one.
func readRows[T any](ctx context.Context, w *compareWindow, op string, of keys,
	read func(context.Context, []string) (map[string]T, error)) (map[string]T, windowEnd) {
	rows := map[string]T{}
	for ids := range slices.Chunk(of.ids, w.c.cfg.BatchSize) {
		some, how := compareRead(ctx, w, op, func(rctx context.Context) (map[string]T, error) { return read(rctx, ids) })
		if how != windowRead {
			return nil, how
		}
		maps.Copy(rows, some)
	}
	return rows, windowRead
}

// keys are primary keys to read, each once.
type keys struct {
	ids  []string
	seen map[string]bool
}

// clipped is a winner's id, or the beginning of one that is too long for any row.
func clipped(id string) string {
	if utf8.RuneCountInString(id) <= maxKeyLength {
		return id
	}
	return string([]rune(id)[:maxKeyLength]) + "..."
}

// maxKeyLength is the longest id that a lease record's row, an authorization's or
// a reservation's has (STRING(64) in fastpath.sql). A generation's id is made
// here, and shorter.
const maxKeyLength = 64

// add adds ids to look up, but for one that is too long to be any row's: its row
// is missing, with nothing read.
func (k *keys) add(ids ...string) {
	if k.seen == nil {
		k.seen = map[string]bool{}
	}
	for _, id := range ids {
		if !k.seen[id] && utf8.RuneCountInString(id) <= maxKeyLength {
			k.seen[id] = true
			k.ids = append(k.ids, id)
		}
	}
}

// count compares one settle, counts what it was, and tells of a difference.
// The subject is the lease's id for it, which the pack states; the row's id is
// added only once a row has it, and everything else is a fixed name.
func (w *compareWindow) count(s packSettle, read readRecord, c *settleCompare) {
	subject := s.leaseAuth
	var missing []string
	diffs := read.diffs
	switch {
	case read.missing:
		w.recordMissing++
		subject += " record_missing"
	case read.short:
		w.short++
		if read.load {
			w.shortLoad++
		} else if w.short-w.shortLoad <= maxShorts {
			w.c.logf(CompareShortLine, w.start.Format(time.RFC3339), s.leaseAuth, authorizationForm.FindString(read.shortID))
		}
		if s.timed {
			w.shortTimed++
			if s.lag >= lateWarn {
				w.shortLate++
			}
		}
		return
	case c == nil:
		w.compared++
	default:
		if _, found := c.rows.auths[c.id]; found && c.id != s.leaseAuth {
			subject = c.id + " lease_auth=" + s.leaseAuth
		}
		c.compare()
		missing, diffs = c.missing.list, c.diffs
		switch {
		case len(missing) > 0:
			w.rowMissing++
			subject += " row_missing=" + strings.Join(missing, ",")
		case len(diffs.list) > 0:
			w.compared++
		case c.harmless:
			w.compared++
			w.harmless++
			return
		default:
			w.compared++
			w.equal++
			return
		}
	}
	if len(missing) == 0 && !read.missing {
		w.differing++
	}
	for _, name := range diffs.list {
		w.diffFields[name]++
	}
	w.alert(subject+shownDiffs(diffs.list), AlertRecordCompareDiff)
}

// shownDiffs are the names that an alert's subject gives of what differs, at
// most maxAlertFields of them and how many more there are.
func shownDiffs(names []string) string {
	if len(names) == 0 {
		return ""
	}
	suffix := ""
	if len(names) > maxAlertFields {
		names, suffix = names[:maxAlertFields], fmt.Sprintf(",+%d", len(names)-maxAlertFields)
	}
	return " diff=" + strings.Join(names, ",") + suffix
}

func formatCounts(m map[string]int) string {
	if len(m) == 0 {
		return "none"
	}
	parts := make([]string, 0, len(m))
	for _, k := range slices.Sorted(maps.Keys(m)) {
		parts = append(parts, fmt.Sprintf("%s=%d", k, m[k]))
	}
	return strings.Join(parts, ",")
}

// timingHist tracks exact count, 30-seconds-or-more, over-2m, max and a conservative
// upper-bound nearest-rank p99 in fixed O(1) memory (704 buckets):
//   - 0:        <= 0 ms
//   - 1..100:   1..1000 ms in 10 ms steps
//   - 101..190: 1001..10000 ms in 100 ms steps
//   - 191..360: 10001..180000 ms in 1000 ms steps
//   - 361..702: 180001..3600000 ms in 10000 ms steps
//   - 703:      > 3600000 ms (p99 reports max)
type timingHist struct {
	count   int64
	over30s int64
	over2m  int64
	maxLag  time.Duration
	buckets [704]int64
}

func (h *timingHist) add(lag time.Duration) {
	if h.count == 0 || lag > h.maxLag {
		h.maxLag = lag
	}
	h.count++
	if lag >= lateWarn {
		h.over30s++
	}
	if lag > latePage {
		h.over2m++
	}
	var idx int
	switch {
	case lag <= 0:
		idx = 0
	case lag > 3600*time.Second:
		idx = 703
	default:
		ms := roundedUpMs(lag)
		switch {
		case ms <= 1000:
			idx = int((ms-1)/10) + 1
		case ms <= 10000:
			idx = int((ms-1001)/100) + 101
		case ms <= 180000:
			idx = int((ms-10001)/1000) + 191
		default:
			idx = int((ms-180001)/10000) + 361
		}
	}
	h.buckets[idx]++
}

func (h *timingHist) maxMs() int64 {
	if h.count == 0 {
		return 0
	}
	return roundedUpMs(h.maxLag)
}

// roundedUpMs is a time in whole milliseconds, never less than it was.
func roundedUpMs(d time.Duration) int64 {
	ms := d.Milliseconds()
	if d > time.Duration(ms)*time.Millisecond {
		ms++
	}
	return ms
}

func (h *timingHist) p99Ms() int64 {
	if h.count == 0 {
		return 0
	}
	target := (h.count*99 + 99) / 100
	var seen int64
	maxV := h.maxMs()
	for i, n := range h.buckets {
		seen += n
		if seen < target {
			continue
		}
		var upper int64
		switch {
		case i == 0:
			upper = 0
		case i <= 100:
			upper = int64(i) * 10
		case i <= 190:
			upper = 1000 + int64(i-100)*100
		case i <= 360:
			upper = 10000 + int64(i-190)*1000
		case i <= 702:
			upper = 180000 + int64(i-360)*10000
		default:
			return maxV
		}
		return min(upper, maxV)
	}
	return maxV
}
