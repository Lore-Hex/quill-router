package auditor

import (
	"bytes"
	"context"
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math/big"
	"slices"
	"strconv"
	"strings"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// CompareKey is the ring key whose owner runs the step 7 record comparer
// (docs/design/fast-admission-terminals.md, section 8, step 7): of the members
// that take leases, the one ring.View.Owner picks for it, as FleetKey does for
// the fleet audit.
const CompareKey = "record-compare"

// CompareSummaryLine is the single line emitted per node for each compare
// window once it finishes or stops early (for example on deadline, read error,
// cancellation or ownership loss). Quiet windows write a line too.
//
// settles, reaps, refunds and releases are counted directly from the decoded
// winner packs read in the window, never from what was found in tr_lease_record
// or Python's tables. When complete is true,
// settles == compared + record_missing + row_missing + short and
// compared == equal + harmless + differing. diff_fields is "none" or a sorted
// comma-separated list of field=count capped at maxDiffFields distinct names
// (with any overflow folded into other=N); field values are never logged.
// harmless_names is "none" or a sorted comma-separated list of name=count.
// timed counts compared settles whose tr_gateway_authorization.terminal_at was
// non-null; over_30s, over_2m, p99_ms and max_ms summarize
// work_done_at - terminal_at over those timed settles.
const CompareSummaryLine = "fastpath record compare: window_start=%s window_end=%s settles=%d compared=%d equal=%d " +
	"differing=%d diff_fields=%s harmless=%d harmless_names=%s record_missing=%d row_missing=%d short=%d " +
	"reaps=%d refunds=%d releases=%d timed=%d over_30s=%d over_2m=%d p99_ms=%d max_ms=%d complete=%t"

const (
	maxDiffFields  = 64
	maxAlertFields = 16
	maxCompareRate = 1_000_000_000
	lateWarn       = 30 * time.Second
	latePage       = 2 * time.Minute
)

// HarmlessDiff names a fixed difference between a version 1 full record and
// Python's rows that is known to be harmless. It applies only when every field
// in Fields differs and explains finds the cause in the values themselves, so
// the same fields differing for another reason are still reported.
type HarmlessDiff struct {
	Name     string
	Fields   []string
	explains func(rec *fullRecordV1, auth store.CompareAuthRow, gen store.CompareGenerationRow) bool
}

// harmlessDiffs lists only differences proven from Python's code to be
// harmless.
//
// generation_created_at: Python's Generation.from_settle_body
// (src/trusted_router/storage_models.py) gives a generation its
// authorization's created_at, and generation_insert_statement
// (src/trusted_router/storage_gcp_generation_records.py) writes it to
// tr_generation.created_at and to the payload's created_at. The full record
// has the settle's finished_at in both (full_record_v1 in
// src/trusted_router/services/fastpath_settle.py): the same created_at plus
// the settle's elapsed time. It is no part of the charge, the usage or
// retention (terminal_at).
var harmlessDiffs = []HarmlessDiff{
	{
		Name:     "generation_created_at",
		Fields:   []string{"generation.created_at", "generation.payload.created_at"},
		explains: createdAtIsTheAuthorizations,
	},
}

// createdAtIsTheAuthorizations reports whether the generation's row has its
// authorization's created_at, in its column and in its payload, and the record
// its own finished_at in both.
func createdAtIsTheAuthorizations(rec *fullRecordV1, auth store.CompareAuthRow, gen store.CompareGenerationRow) bool {
	if rec.Generation == nil || rec.Generation.CreatedAt == nil || rec.Generation.Payload == nil {
		return false
	}
	created, ok := payloadTime(auth.Payload.StringVal, "created_at")
	if !ok || !gen.CreatedAt.Equal(created) {
		return false
	}
	if at, ok := payloadTime(gen.Payload, "created_at"); !ok || !at.Equal(created) {
		return false
	}
	finished, err := time.Parse(time.RFC3339Nano, rec.FinishedAt)
	if err != nil {
		return false
	}
	column, err := time.Parse(time.RFC3339Nano, *rec.Generation.CreatedAt)
	if err != nil || !column.Equal(finished) {
		return false
	}
	at, ok := payloadTime(*rec.Generation.Payload, "created_at")
	return ok && at.Equal(finished)
}

// payloadTime is the time a payload's field holds.
func payloadTime(payload, field string) (time.Time, bool) {
	obj, ok := decodeJSONObject(payload)
	if !ok {
		return time.Time{}, false
	}
	text, ok := obj[field].(string)
	if !ok {
		return time.Time{}, false
	}
	at, err := time.Parse(time.RFC3339Nano, text)
	return at, err == nil
}

// heartbeatFields are the members of an authorization's payload that Python's
// settled UPDATE copies from the row's own live columns as it commits
// (_AUTHORIZATION_HEARTBEAT_FIELDS and _SETTLED_PAYLOAD_SQL in
// src/trusted_router/storage_gcp_request_records.py). The settle does not know
// them and its record never carries them, so there is nothing to compare: the
// row's are passed over, and one in a record is a difference.
var heartbeatFields = []string{
	"heartbeat_seq", "heartbeat_at", "heartbeat_hash", "started_at", "selected_endpoint_id", "delivered_usage",
}

// leasedActualMicro is what Python writes to a leased settle's reservation,
// which holds no credit (typed_finalize_leased_result in
// src/trusted_router/storage_gcp.py). The charge is in the lease's consumed,
// and the credit reconciliation adds the two, so the charge here would count
// it twice.
const leasedActualMicro = 0

// CompareStore is the read-only Spanner surface the record comparer uses;
// *store.Store satisfies it. It has no write methods.
type CompareStore interface {
	DonePacks(ctx context.Context, start, end time.Time, after *store.DonePackCursor, limit int) ([]store.DonePack, error)
	ReadLeaseRecords(ctx context.Context, authIDs []string) (map[string][]byte, error)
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
	// Alert is called once per differing, malformed or missing settle with
	// AlertRecordCompareDiff, and once per compared settle with
	// work_done_at - terminal_at > 2m with AlertRecordCompareLate.
	Alert func(subject, what string)
	// Window is the width of each aligned UTC work_done_at window (10 minutes).
	Window time.Duration
	// Delay is how long after a window ends before it is eligible to run
	// (10 minutes), giving Python time to finish writing its rows.
	Delay time.Duration
	// Check is how often Run polls ownership and window readiness.
	Check time.Duration
	// Lookback bounds how far behind the newest ready window a node will catch
	// up after a stall or failure within a single tenure (for example one
	// hour), rounded down to a whole multiple of Window so it never exceeds
	// Lookback. A node newly taking the key starts at the newest ready window.
	Lookback time.Duration
	// PageSize bounds the packs read per DonePacks call.
	PageSize int
	// BatchSize bounds the keys passed to each batched primary-key read
	// (1 to store.MaxCompareBatch).
	BatchSize int
	// Rate bounds the settles processed per second across batches in a window.
	Rate int
	// Deadline bounds each individual store call.
	Deadline time.Duration
	// Clock reads the current time; nil uses time.Now.
	Clock func() time.Time

	// Test hooks; defaults when nil.
	sleep func(ctx context.Context, d time.Duration) error
	logf  func(format string, args ...any)
}

// Comparer walks aligned UTC windows of tr_lease_winners.work_done_at in order
// once each window ended at least Delay ago, reading finished packs in pages
// through tr_lease_winners_by_work and comparing every settle winner's
// tr_lease_record (kind "generation") against tr_gateway_authorization,
// tr_reservation and tr_generation using batched primary-key reads. Because
// the lease and the authorization row use different authorization ids
// (docs/design/fast-admission-terminals.md, section 3), tr_lease_record is
// read by the pack winner's authorization id and tr_gateway_authorization is
// read by the authorization_id carried inside the version 1 record. It writes
// nothing anywhere.
//
// Memory stays bounded by a single page and batch rather than a window:
// differing field names are capped at maxDiffFields (with overflow folded into
// "other"), harmless counts are bounded by harmlessDiffs, and latency
// percentiles use a fixed-size histogram. A window that cannot finish before
// the next window is due stops and logs complete=false.
//
// Ownership follows CompareKey via ring.View.Owner, with no state shared
// between nodes. A node that takes ownership starts at the newest window that
// is ready, and during a tenure looks back no further than Lookback behind the
// newest ready window; losing ownership clears its cursor. Around a hand-off,
// a window may therefore be reported twice or not at all; window_start on each
// summary line lets a reader see which windows were covered. Only Run's
// goroutine reads and writes nextStart.
type Comparer struct {
	cfg       CompareConfig
	j         *journal
	logf      func(format string, args ...any)
	nextStart time.Time
}

// NewComparer constructs a Comparer with cfg.
func NewComparer(cfg CompareConfig) (*Comparer, error) {
	if cfg.Store == nil || cfg.Members == nil || cfg.Self == "" || cfg.Alert == nil ||
		cfg.Window <= 0 || cfg.Delay < 0 || cfg.Check <= 0 || cfg.Lookback < 0 ||
		cfg.PageSize < 1 || cfg.BatchSize < 1 || cfg.BatchSize > store.MaxCompareBatch ||
		cfg.Rate < 1 || cfg.Rate > maxCompareRate || cfg.Deadline <= 0 {
		return nil, errors.New("auditor: the record comparer needs a store, the members, its own address, " +
			"someone to tell, a positive window, check interval and deadline, non-negative delay and lookback, " +
			"a page size, a batch size up to store.MaxCompareBatch, and a positive rate")
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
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
	view, _ := c.cfg.Members.View()
	owner, ok := view.Owner(CompareKey)
	return ok && owner.Address == c.cfg.Self
}

func (c *Comparer) round(ctx context.Context) {
	if !c.owns() {
		c.nextStart = time.Time{}
		return
	}
	for ctx.Err() == nil && c.owns() {
		newest := c.cfg.Clock().UTC().Add(-c.cfg.Delay).Truncate(c.cfg.Window).Add(-c.cfg.Window)
		if c.nextStart.IsZero() {
			c.nextStart = newest
		} else {
			oldest := newest.Add(-time.Duration(c.cfg.Lookback/c.cfg.Window) * c.cfg.Window)
			if c.nextStart.Before(oldest) {
				c.nextStart = oldest
			} else if c.nextStart.After(newest.Add(c.cfg.Window)) {
				c.nextStart = newest
			}
		}
		if c.nextStart.After(newest) {
			return
		}
		start := c.nextStart
		end := start.Add(c.cfg.Window)
		// Next upcoming window [newest+Window, newest+2*Window) becomes due at
		// newest + 2*Window + Delay. On schedule (start == newest) this is when
		// [end, end+Window) is due; when catching up it avoids starving behind
		// an already-past due time while still stopping before the next window.
		deadline := newest.Add(2*c.cfg.Window + c.cfg.Delay)
		moved := c.runWindow(ctx, start, end, deadline)
		if moved {
			c.nextStart = time.Time{}
			return
		}
		if ctx.Err() != nil {
			return
		}
		c.nextStart = end
	}
	if !c.owns() {
		c.nextStart = time.Time{}
	}
}

type packSettle struct {
	leaseAuth string
	// charge is what the lease's books charged for the settle.
	charge     int64
	workDoneAt time.Time
}

type windowStats struct {
	settles         int
	compared        int
	equal           int
	differing       int
	diffFields      map[string]int
	diffFieldsOther int
	harmless        int
	harmlessNames   map[string]int
	recordMissing   int
	rowMissing      int
	short           int
	reaps           int
	refunds         int
	releases        int
	timing          timingHist
}

func (s *windowStats) recordDiff(field string) {
	if _, ok := s.diffFields[field]; ok {
		s.diffFields[field]++
		return
	}
	if len(s.diffFields) < maxDiffFields {
		s.diffFields[field] = 1
		return
	}
	s.diffFieldsOther++
}

func (c *Comparer) runWindow(ctx context.Context, start, end, deadline time.Time) (moved bool) {
	stats := windowStats{
		diffFields:    map[string]int{},
		harmlessNames: map[string]int{},
	}
	complete := false
	defer func() {
		c.logf(CompareSummaryLine,
			start.UTC().Format(time.RFC3339),
			end.UTC().Format(time.RFC3339),
			stats.settles, stats.compared, stats.equal,
			stats.differing, formatCounts(stats.diffFields, stats.diffFieldsOther),
			stats.harmless, formatCounts(stats.harmlessNames, 0),
			stats.recordMissing, stats.rowMissing, stats.short,
			stats.reaps, stats.refunds, stats.releases,
			stats.timing.count, stats.timing.over30s, stats.timing.over2m,
			stats.timing.p99Ms(), stats.timing.maxMs(), complete)
	}()

	var after *store.DonePackCursor
	var nextAllowed time.Time
	batch := make([]packSettle, 0, c.cfg.BatchSize)
	for {
		if ctx.Err() != nil || !c.cfg.Clock().UTC().Before(deadline) {
			return false
		}
		if !c.owns() {
			return true
		}
		page, ok := compareRead(c, ctx, "reading done packs", func(rctx context.Context) ([]store.DonePack, error) {
			return c.cfg.Store.DonePacks(rctx, start, end, after, c.cfg.PageSize)
		})
		if !ok {
			return false
		}
		for _, pack := range page {
			for _, w := range pack.Winners {
				switch w.Kind {
				case "settle":
					stats.settles++
				case "reap":
					stats.reaps++
				case "refund":
					stats.refunds++
				case "release":
					stats.releases++
				}
			}
		}
		batch = batch[:0]
		for _, pack := range page {
			for _, w := range pack.Winners {
				if w.Kind != "settle" {
					continue
				}
				batch = append(batch, packSettle{leaseAuth: w.AuthorizationID, charge: w.Charge, workDoneAt: pack.WorkDoneAt})
				if len(batch) == c.cfg.BatchSize {
					batchOK, lost := c.processBatch(ctx, batch, deadline, &nextAllowed, &stats)
					batch = batch[:0]
					if !batchOK {
						return lost
					}
				}
			}
		}
		if len(batch) > 0 {
			batchOK, lost := c.processBatch(ctx, batch, deadline, &nextAllowed, &stats)
			batch = batch[:0]
			if !batchOK {
				return lost
			}
		}
		if len(page) < c.cfg.PageSize {
			complete = true
			return !c.owns()
		}
		last := page[len(page)-1]
		after = &store.DonePackCursor{
			WorkDoneAt:    last.WorkDoneAt,
			Ref:           last.Ref,
			CommitVersion: last.CommitVersion,
		}
	}
}

func compareRead[T any](c *Comparer, ctx context.Context, op string, f func(context.Context) (T, error)) (T, bool) {
	rctx, cancel := context.WithTimeout(ctx, c.cfg.Deadline)
	defer cancel()
	v, err := f(rctx)
	if err != nil {
		if ctx.Err() == nil {
			c.j.printf("compare "+op, "auditor: record compare: %s failed: %s", op, errorClass(err))
		}
		return v, false
	}
	return v, true
}

type recordStatus int

const (
	statusRecordMissing recordStatus = iota
	statusShort
	statusMalformed
	statusV1
)

type fullRecordV1 struct {
	V               int             `json:"v"`
	Kind            string          `json:"kind"`
	AuthorizationID string          `json:"authorization_id"`
	ReservationID   *string         `json:"reservation_id"`
	Charge          *int64          `json:"charge"`
	UsageType       *string         `json:"usage_type"`
	FinishedAt      string          `json:"finished_at"`
	Authorization   *fullRecordAuth `json:"authorization"`
	Generation      *fullRecordGen  `json:"generation"`
}

type fullRecordAuth struct {
	AuthorizationID           string  `json:"authorization_id"`
	Payload                   *string `json:"payload"`
	FinalizationOutcome       *string `json:"finalization_outcome"`
	FinalizedCostMicrodollars *int64  `json:"finalized_cost_microdollars"`
	GatewayRequestID          *string `json:"gateway_request_id"`
}

type fullRecordGen struct {
	GenerationID string  `json:"generation_id"`
	WorkspaceID  *string `json:"workspace_id"`
	KeyHash      *string `json:"key_hash"`
	CreatedAt    *string `json:"created_at"`
	Payload      *string `json:"payload"`
}

type parsedSettle struct {
	packSettle
	status         recordStatus
	malformedField string
	rec            fullRecordV1
}

func (c *Comparer) processBatch(ctx context.Context, batch []packSettle, deadline time.Time,
	nextAllowed *time.Time, stats *windowStats) (ok, moved bool) {
	if !nextAllowed.IsZero() {
		now := c.cfg.Clock().UTC()
		if wait := nextAllowed.Sub(now); wait > 0 {
			if !now.Add(wait).Before(deadline) {
				return false, false
			}
			if c.cfg.sleep(ctx, wait) != nil {
				return false, false
			}
		}
	}
	now := c.cfg.Clock().UTC()
	if ctx.Err() != nil || !now.Before(deadline) {
		return false, false
	}
	if !c.owns() {
		return false, true
	}
	*nextAllowed = now.Add(time.Duration(len(batch)) * time.Second / time.Duration(c.cfg.Rate))

	leaseIDs := make([]string, len(batch))
	for i, s := range batch {
		leaseIDs[i] = s.leaseAuth
	}
	recs, ok := compareRead(c, ctx, "reading lease records", func(rctx context.Context) (map[string][]byte, error) {
		return c.cfg.Store.ReadLeaseRecords(rctx, leaseIDs)
	})
	if !ok {
		return false, false
	}

	parsed := make([]parsedSettle, len(batch))
	var rowAuthIDs []string
	seenAuth := make(map[string]bool, len(batch))
	for i, s := range batch {
		ps := parsedSettle{packSettle: s}
		body, found := recs[s.leaseAuth]
		if !found {
			ps.status = statusRecordMissing
			parsed[i] = ps
			continue
		}
		var raw map[string]json.RawMessage
		if json.Unmarshal(body, &raw) != nil || raw == nil {
			ps.status, ps.malformedField = statusMalformed, "record.body"
			parsed[i] = ps
			continue
		}
		vRaw, hasV := raw["v"]
		if !hasV {
			ps.status = statusShort
			parsed[i] = ps
			continue
		}
		var version int
		if bytes.Equal(bytes.TrimSpace(vRaw), []byte("null")) || json.Unmarshal(vRaw, &version) != nil {
			ps.status, ps.malformedField = statusMalformed, "record.v"
			parsed[i] = ps
			continue
		}
		if version != 1 {
			ps.status = statusShort
			parsed[i] = ps
			continue
		}
		if json.Unmarshal(body, &ps.rec) != nil {
			ps.status, ps.malformedField = statusMalformed, "record.body"
			parsed[i] = ps
			continue
		}
		switch {
		case ps.rec.Kind != "settle":
			ps.status, ps.malformedField = statusMalformed, "record.kind"
		case ps.rec.Authorization == nil || ps.rec.AuthorizationID == "":
			ps.status, ps.malformedField = statusMalformed, "record.authorization"
		case ps.rec.Generation != nil && ps.rec.Generation.GenerationID == "":
			ps.status, ps.malformedField = statusMalformed, "record.generation"
		default:
			ps.status = statusV1
			if !seenAuth[ps.rec.AuthorizationID] {
				seenAuth[ps.rec.AuthorizationID] = true
				rowAuthIDs = append(rowAuthIDs, ps.rec.AuthorizationID)
			}
		}
		parsed[i] = ps
	}

	var auths map[string]store.CompareAuthRow
	if len(rowAuthIDs) > 0 {
		// Read authorizations first so subsequent strong reads of reservations
		// and generations observe timestamps at or after any settled auth row
		// from Python's single finalize commit.
		auths, ok = compareRead(c, ctx, "reading authorizations", func(rctx context.Context) (map[string]store.CompareAuthRow, error) {
			return c.cfg.Store.ReadCompareAuthorizations(rctx, rowAuthIDs)
		})
		if !ok {
			return false, false
		}
	}

	var resIDs, genIDs []string
	seenRes := make(map[string]bool, len(rowAuthIDs))
	seenGen := make(map[string]bool, len(rowAuthIDs))
	for i := range parsed {
		ps := &parsed[i]
		if ps.status != statusV1 {
			continue
		}
		auth, found := auths[ps.rec.AuthorizationID]
		if !found || !auth.Settled {
			continue
		}
		if ps.rec.ReservationID != nil && *ps.rec.ReservationID != "" && !seenRes[*ps.rec.ReservationID] {
			seenRes[*ps.rec.ReservationID] = true
			resIDs = append(resIDs, *ps.rec.ReservationID)
		}
		genID := generationIDForAuthorization(ps.rec.AuthorizationID)
		if ps.rec.Generation != nil {
			genID = ps.rec.Generation.GenerationID
		}
		if !seenGen[genID] {
			seenGen[genID] = true
			genIDs = append(genIDs, genID)
		}
	}

	var reservations map[string]store.CompareReservationRow
	if len(resIDs) > 0 {
		reservations, ok = compareRead(c, ctx, "reading reservations", func(rctx context.Context) (map[string]store.CompareReservationRow, error) {
			return c.cfg.Store.ReadCompareReservations(rctx, resIDs)
		})
		if !ok {
			return false, false
		}
	}
	var generations map[string]store.CompareGenerationRow
	if len(genIDs) > 0 {
		generations, ok = compareRead(c, ctx, "reading generations", func(rctx context.Context) (map[string]store.CompareGenerationRow, error) {
			return c.cfg.Store.ReadCompareGenerations(rctx, genIDs)
		})
		if !ok {
			return false, false
		}
	}

	for i := range parsed {
		ps := &parsed[i]
		switch ps.status {
		case statusRecordMissing:
			stats.recordMissing++
			c.cfg.Alert(compareSubject("", ps.leaseAuth, "record_missing"), AlertRecordCompareDiff)
		case statusShort:
			stats.short++
		case statusMalformed:
			stats.compared++
			stats.differing++
			stats.recordDiff(ps.malformedField)
			c.cfg.Alert(compareSubject(ps.rec.AuthorizationID, ps.leaseAuth, "diff="+ps.malformedField), AlertRecordCompareDiff)
		case statusV1:
			rec := &ps.rec
			auth, found := auths[rec.AuthorizationID]
			if !found {
				stats.rowMissing++
				c.cfg.Alert(compareSubject(rec.AuthorizationID, ps.leaseAuth, "row_missing=authorization"), AlertRecordCompareDiff)
				continue
			}
			if !auth.Settled {
				stats.rowMissing++
				c.cfg.Alert(compareSubject(rec.AuthorizationID, ps.leaseAuth, "row_missing=authorization_unsettled"), AlertRecordCompareDiff)
				continue
			}
			var missing []string
			var res store.CompareReservationRow
			hasRes := rec.ReservationID != nil && *rec.ReservationID != ""
			if hasRes {
				var resOK bool
				res, resOK = reservations[*rec.ReservationID]
				if !resOK {
					missing = append(missing, "reservation")
				} else if !res.Settled {
					missing = append(missing, "reservation_unsettled")
				}
			}
			var gen store.CompareGenerationRow
			if rec.Generation != nil {
				var genOK bool
				gen, genOK = generations[rec.Generation.GenerationID]
				if !genOK {
					missing = append(missing, "generation")
				}
			}
			if len(missing) > 0 {
				stats.rowMissing++
				c.cfg.Alert(compareSubject(rec.AuthorizationID, ps.leaseAuth, "row_missing="+strings.Join(missing, ",")),
					AlertRecordCompareDiff)
				continue
			}

			stats.compared++
			if auth.TerminalAt.Valid {
				lag := ps.workDoneAt.Sub(auth.TerminalAt.Time)
				stats.timing.add(lag)
				if lag > latePage {
					c.cfg.Alert(compareSubject(rec.AuthorizationID, ps.leaseAuth, fmt.Sprintf("lag_ms=%d", lag.Milliseconds())),
						AlertRecordCompareLate)
				}
			}

			var diffs []string
			// The money is held to the lease's books, not only to the other
			// side: the record and the row can agree on a charge the books do
			// not have.
			if rec.Charge == nil || *rec.Charge != ps.charge {
				diffs = append(diffs, "record.charge")
			}
			if auth.AuthorizationID != rec.Authorization.AuthorizationID {
				diffs = append(diffs, "authorization.authorization_id")
			}
			if !nullStringEqual(auth.FinalizationOutcome, rec.Authorization.FinalizationOutcome) {
				diffs = append(diffs, "authorization.finalization_outcome")
			}
			if !nullInt64Equal(auth.FinalizedCostMicrodollars, rec.Authorization.FinalizedCostMicrodollars) ||
				!nullInt64Equal(auth.FinalizedCostMicrodollars, &ps.charge) {
				diffs = append(diffs, "authorization.finalized_cost_microdollars")
			}
			if !nullStringEqual(auth.GatewayRequestID, rec.Authorization.GatewayRequestID) {
				diffs = append(diffs, "authorization.gateway_request_id")
			}
			if !auth.Payload.Valid || rec.Authorization.Payload == nil {
				diffs = append(diffs, "authorization.payload")
			} else {
				diffJSONObjects("authorization.payload", auth.Payload.StringVal, *rec.Authorization.Payload, heartbeatFields, &diffs)
			}
			if hasRes {
				if !res.ActualMicro.Valid || res.ActualMicro.Int64 != leasedActualMicro {
					diffs = append(diffs, "reservation.actual_micro")
				}
				if !nullStringEqual(res.SettledUsageType, rec.UsageType) {
					diffs = append(diffs, "reservation.settled_usage_type")
				}
			}
			if rec.Generation == nil {
				if _, exists := generations[generationIDForAuthorization(rec.AuthorizationID)]; exists {
					diffs = append(diffs, "generation")
				}
			} else {
				rg := rec.Generation
				if gen.GenerationID != rg.GenerationID {
					diffs = append(diffs, "generation.generation_id")
				}
				if rg.WorkspaceID == nil || gen.WorkspaceID != *rg.WorkspaceID {
					diffs = append(diffs, "generation.workspace_id")
				}
				if rg.KeyHash == nil || gen.KeyHash != *rg.KeyHash {
					diffs = append(diffs, "generation.key_hash")
				}
				if rg.CreatedAt == nil {
					diffs = append(diffs, "generation.created_at")
				} else if wantCreated, err := time.Parse(time.RFC3339Nano, *rg.CreatedAt); err != nil || !gen.CreatedAt.Equal(wantCreated) {
					diffs = append(diffs, "generation.created_at")
				}
				if rg.Payload == nil {
					diffs = append(diffs, "generation.payload")
				} else {
					diffJSONObjects("generation.payload", gen.Payload, *rg.Payload, nil, &diffs)
				}
			}

			if len(diffs) == 0 {
				stats.equal++
				continue
			}
			covered := make([]bool, len(diffs))
			var matched []string
			for _, rule := range harmlessDiffs {
				if len(rule.Fields) == 0 {
					continue
				}
				idxs := make([]int, 0, len(rule.Fields))
				all := true
				for _, f := range rule.Fields {
					idx := slices.Index(diffs, f)
					if idx < 0 {
						all = false
						break
					}
					idxs = append(idxs, idx)
				}
				if !all || !rule.explains(rec, auth, gen) {
					continue
				}
				matched = append(matched, rule.Name)
				for _, idx := range idxs {
					covered[idx] = true
				}
			}
			var unexplained []string
			for j, f := range diffs {
				if !covered[j] {
					unexplained = append(unexplained, f)
				}
			}
			if len(unexplained) == 0 {
				stats.harmless++
				for _, name := range matched {
					stats.harmlessNames[name]++
				}
				continue
			}
			stats.differing++
			for _, f := range unexplained {
				stats.recordDiff(f)
			}
			shown := unexplained
			suffix := ""
			if len(shown) > maxAlertFields {
				suffix = fmt.Sprintf(",+%d", len(shown)-maxAlertFields)
				shown = shown[:maxAlertFields]
			}
			c.cfg.Alert(compareSubject(rec.AuthorizationID, ps.leaseAuth, "diff="+strings.Join(shown, ",")+suffix),
				AlertRecordCompareDiff)
		}
	}
	return true, false
}

func compareSubject(rowAuth, leaseAuth, detail string) string {
	if rowAuth == "" || rowAuth == leaseAuth {
		return leaseAuth + " " + detail
	}
	return rowAuth + " lease_auth=" + leaseAuth + " " + detail
}

func nullStringEqual(col spanner.NullString, rec *string) bool {
	if rec == nil {
		return !col.Valid
	}
	return col.Valid && col.StringVal == *rec
}

func nullInt64Equal(col spanner.NullInt64, rec *int64) bool {
	if rec == nil {
		return !col.Valid
	}
	return col.Valid && col.Int64 == *rec
}

func decodeJSONObject(s string) (map[string]any, bool) {
	dec := json.NewDecoder(strings.NewReader(s))
	dec.UseNumber()
	var obj map[string]any
	if err := dec.Decode(&obj); err != nil || obj == nil {
		return nil, false
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return nil, false
	}
	return obj, true
}

// diffJSONObjects adds the name of each member that differs. A member of the
// row named in rowOnly is passed over when the record has none.
func diffJSONObjects(prefix, rowJSON, recJSON string, rowOnly []string, diffs *[]string) {
	rowObj, okRow := decodeJSONObject(rowJSON)
	recObj, okRec := decodeJSONObject(recJSON)
	if !okRow || !okRec {
		*diffs = append(*diffs, prefix)
		return
	}
	keys := make([]string, 0, len(rowObj)+len(recObj))
	for k := range rowObj {
		keys = append(keys, k)
	}
	for k := range recObj {
		if _, ok := rowObj[k]; !ok {
			keys = append(keys, k)
		}
	}
	slices.Sort(keys)
	for _, k := range keys {
		rv, rok := rowObj[k]
		ev, eok := recObj[k]
		if !eok && slices.Contains(rowOnly, k) {
			continue
		}
		if rok == eok && jsonEqual(rv, ev) {
			continue
		}
		clean := strings.Map(func(r rune) rune {
			if r > ' ' && r < 0x7f && r != ',' && r != '=' && r != '"' && r != '\\' {
				return r
			}
			return '?'
		}, k)
		if clean == "" {
			clean = "?"
		}
		name := prefix + "." + clean
		if !slices.Contains(*diffs, name) {
			*diffs = append(*diffs, name)
		}
	}
}

func safeRatExponent(s string) bool {
	i := strings.IndexAny(s, "eE")
	if i < 0 {
		return true
	}
	exp, err := strconv.Atoi(s[i+1:])
	return err == nil && exp >= -10000 && exp <= 10000
}

func jsonEqual(a, b any) bool {
	switch av := a.(type) {
	case nil:
		return b == nil
	case bool:
		bv, ok := b.(bool)
		return ok && av == bv
	case string:
		bv, ok := b.(string)
		return ok && av == bv
	case json.Number:
		bv, ok := b.(json.Number)
		if !ok {
			return false
		}
		if av == bv {
			return true
		}
		sa, sb := string(av), string(bv)
		if !safeRatExponent(sa) || !safeRatExponent(sb) {
			return false
		}
		ra, okA := new(big.Rat).SetString(sa)
		rb, okB := new(big.Rat).SetString(sb)
		return okA && okB && ra.Cmp(rb) == 0
	case []any:
		bv, ok := b.([]any)
		if !ok || len(av) != len(bv) {
			return false
		}
		for i := range av {
			if !jsonEqual(av[i], bv[i]) {
				return false
			}
		}
		return true
	case map[string]any:
		bv, ok := b.(map[string]any)
		if !ok || len(av) != len(bv) {
			return false
		}
		for k, v := range av {
			ov, exists := bv[k]
			if !exists || !jsonEqual(v, ov) {
				return false
			}
		}
		return true
	default:
		return false
	}
}

// namespaceURL is RFC 4122 NameSpace_URL (6ba7b811-9dad-11d1-80b4-00c04fd430c8),
// matching uuid.NAMESPACE_URL in Python's generation_id_for_authorization
// (src/trusted_router/storage_models.py:1919).
var namespaceURL = [16]byte{0x6b, 0xa7, 0xb8, 0x11, 0x9d, 0xad, 0x11, 0xd1, 0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30, 0xc8}

func generationIDForAuthorization(authorizationID string) string {
	h := sha1.New()
	h.Write(namespaceURL[:])
	h.Write([]byte("trustedrouter:"))
	h.Write([]byte(authorizationID))
	sum := h.Sum(nil)[:16]
	sum[6] = (sum[6] & 0x0f) | 0x50
	sum[8] = (sum[8] & 0x3f) | 0x80
	return "gen-" + hex.EncodeToString(sum)
}

func formatCounts(m map[string]int, other int) string {
	if len(m) == 0 && other == 0 {
		return "none"
	}
	parts := make([]string, 0, len(m)+1)
	for _, k := range slices.Sorted(maps.Keys(m)) {
		parts = append(parts, fmt.Sprintf("%s=%d", k, m[k]))
	}
	if other > 0 {
		parts = append(parts, fmt.Sprintf("other=%d", other))
	}
	return strings.Join(parts, ",")
}

// timingHist tracks exact count, over-30s, over-2m, max and a conservative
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
	if lag > lateWarn {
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
		ms := int64((lag + time.Millisecond - 1) / time.Millisecond)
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
	return h.maxLag.Milliseconds()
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
