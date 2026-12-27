package edge

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/edgeheartbeat"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/heartbeatend"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	heartbeatDisabledMessage    = "Stage D heartbeats are disabled"
	heartbeatOwnerRetryMessage  = "Stage D heartbeat owner unavailable; retry"
	heartbeatBadStartedMessage  = "started_at_ms is invalid"
	heartbeatBadUsageMessage    = "usage is too large"
	heartbeatRejectedType       = "heartbeat_rejected"
	heartbeatServiceUnavailType = "service_unavailable"
	heartbeatBadRequestType     = "bad_request"
)

// Difference classes reported on the heartbeat minute line and diff log lines.
const (
	hbDiffAcceptVsRefuse = "accept_vs_refuse"
	hbDiffRefuseVsAccept = "refuse_vs_accept"
	hbDiffRefusalStatus  = "refusal_status"
	hbDiffRefusalReason  = "refusal_reason"
	hbDiffSeq            = "seq"
	hbDiffCapMicro       = "cap_micro"
	hbDiffRunningMicro   = "running_micro"
	hbDiffClampedRunning = "clamped_running"
	hbDiffAnswerBody     = "answer_body"
	hbDiffOwnerAnswer    = "owner_answer"
	hbDiffOwnerAccepted  = "owner_accepted"
	hbDiffOwnerStale     = "owner_stale"
	hbDiffOwnerRejected  = "owner_rejected"
	hbDiffOwnerInvalid   = "owner_invalid"
)

type heartbeatJobKey struct{}

var errFlightPanic = errors.New("edge: heartbeat row read panicked")

type heartbeatAnswer struct {
	status    int
	encoding  string
	refusalBy string
	body      []byte
	complete  bool
	missing   bool
}

type heartbeatJob struct {
	ctx             context.Context
	cancel          context.CancelFunc
	arrivedAt       time.Time
	edge            *Edge
	method          string
	path            string
	hasBoot         bool
	bootHeaders     []string
	seenPrechecked  bool
	seen            BootSeen
	body            []byte
	preParsed       *edgeheartbeat.Request
	preRowLoaded    bool
	preRow          *edgeheartbeat.Row
	preRawRow       store.SettleRow
	preRowFound     bool
	preRowStatus    edgeheartbeat.RowStatus
	preRowFromCache bool
	preRowErr       error
	preRowCanceled  bool
	policy          *heldPolicy
	pol             *routingsnapshot.EdgePolicy
	snapshot        *held
	traceID         string
	req             *heartbeatReq
	slot            *heartbeatSlot
	answer          chan heartbeatAnswer

	mu        sync.Mutex
	tap       *settleTap
	abandoned bool
}

func (j *heartbeatJob) deliver(a heartbeatAnswer) {
	select {
	case j.answer <- a:
	default:
	}
}

func (j *heartbeatJob) abandon() {
	j.mu.Lock()
	t := j.tap
	j.abandoned = true
	j.mu.Unlock()
	if t != nil {
		t.drop()
	}
}

func (h *heartbeats) tapResponse(resp *http.Response, job *heartbeatJob) {
	status := resp.StatusCode
	encoding := resp.Header.Get("Content-Encoding")
	refusalBy := ""
	if !listedAsHopByHop(resp.Header, heartbeatRefusalByHeader) {
		vals := resp.Header.Values(heartbeatRefusalByHeader)
		switch len(vals) {
		case 0:
		case 1:
			refusalBy = vals[0]
		default:
			refusalBy = "invalid"
		}
	}
	job.mu.Lock()
	defer job.mu.Unlock()
	if job.abandoned {
		return
	}
	job.tap = &settleTap{
		rc:     resp.Body,
		limit:  maxHeartbeatResponse,
		length: resp.ContentLength,
		over:   resp.ContentLength > maxHeartbeatResponse,
		onClose: func(t *settleTap) {
			raw, complete := t.bytes()
			job.deliver(heartbeatAnswer{
				status:    status,
				encoding:  encoding,
				refusalBy: refusalBy,
				body:      raw,
				complete:  complete,
			})
		},
	}
	resp.Body = job.tap
}

func bootCheckOf(seen BootSeen) edgeheartbeat.BootCheck {
	var state edgeheartbeat.BootState
	switch seen.Verdict {
	case Verified:
		state = edgeheartbeat.BootVerified
	case Invalid:
		state = edgeheartbeat.BootInvalid
	case Unread:
		state = edgeheartbeat.BootUnread
	case Unchecked:
		state = edgeheartbeat.BootUnchecked
	default:
		state = edgeheartbeat.BootAbsent
	}
	return edgeheartbeat.BootCheck{State: state, Kid: seen.Kid}
}

func (h *heartbeats) runFlight(
	authID string, flight *heartbeatFlight, flightCtx context.Context, wantAnswer func(workspaceID string) bool,
) {
	defer h.readWG.Done()
	defer flight.cancel()
	defer close(flight.done)
	defer func() {
		if recover() != nil {
			flight.err = errFlightPanic
			flight.rowStatus = edgeheartbeat.RowUnreadable
			h.cache.finishFlight(authID, flight, nil, store.SettleRow{}, time.Time{})
		}
	}()

	raw, ok, readErr := h.cfg.Rows.ReadSettleRow(flightCtx, authID)
	if readErr != nil {
		flight.err = readErr
		flight.rowStatus = edgeheartbeat.RowUnreadable
		h.cache.finishFlight(authID, flight, nil, store.SettleRow{}, time.Time{})
		return
	}
	if !ok {
		flight.found = false
		flight.rowStatus = edgeheartbeat.RowOK
		h.cache.finishFlight(authID, flight, nil, store.SettleRow{}, time.Time{})
		return
	}
	var (
		parsed    *edgeheartbeat.Row
		rowStatus edgeheartbeat.RowStatus
	)
	if wantAnswer != nil && !raw.Settled && wantAnswer(raw.WorkspaceID) && !marks.HeldBack(raw.AuthorizationID, marks.StepHeartbeatAnswers) {
		parsed, rowStatus = edgeheartbeat.ParseRowForAnswer(raw)
	} else {
		parsed, rowStatus = edgeheartbeat.ParseRow(raw)
	}
	flight.raw = raw
	flight.found = true
	flight.rowStatus = rowStatus
	if rowStatus != edgeheartbeat.RowOK {
		h.cache.finishFlight(authID, flight, nil, store.SettleRow{}, time.Time{})
		return
	}
	flight.row = parsed
	// Read the clock when the row arrives so an already-expired row is never cached.
	arrivedAt := h.clock()
	h.cache.finishFlight(authID, flight, parsed, raw, arrivedAt)
}

func (h *heartbeats) loadRow(
	ctx context.Context, authID string, wantAnswer func(workspaceID string) bool,
) (row *edgeheartbeat.Row, raw store.SettleRow, found bool, status edgeheartbeat.RowStatus, fromCache bool, err error) {
	if ctx.Err() != nil {
		return nil, store.SettleRow{}, false, edgeheartbeat.RowUnreadable, false, ctx.Err()
	}
	// Read the clock right when looking up the cache so an expired row is never used.
	cached, cachedRaw, hit, flight, flightCtx, owner := h.cache.lookupOrJoin(authID, h.clock(), h.cfg.ReadWithin)
	if hit {
		return cached, cachedRaw, true, edgeheartbeat.RowOK, true, nil
	}
	if owner {
		h.readWG.Add(1)
		go h.runFlight(authID, flight, flightCtx, wantAnswer)
	}
	select {
	case <-flight.done:
		return flight.row, flight.raw, flight.found, flight.rowStatus, !owner, flight.err
	case <-ctx.Done():
		h.cache.leaveFlight(authID, flight)
		return nil, store.SettleRow{}, false, edgeheartbeat.RowUnreadable, false, ctx.Err()
	}
}

func (h *heartbeats) readRowOnce(ctx context.Context, authID string) (raw store.SettleRow, found bool, err error) {
	if ctx.Err() != nil {
		return store.SettleRow{}, false, ctx.Err()
	}
	readCtx, cancel := context.WithTimeout(ctx, h.cfg.ReadWithin)
	defer cancel()
	defer func() {
		if recover() != nil {
			raw, found, err = store.SettleRow{}, false, errFlightPanic
		}
	}()
	return h.cfg.Rows.ReadSettleRow(readCtx, authID)
}

func (h *heartbeats) readRowAtOnce(ctx context.Context, authID string, at time.Time) (raw store.SettleRow, found bool, err error) {
	if ctx.Err() != nil {
		return store.SettleRow{}, false, ctx.Err()
	}
	readCtx, cancel := context.WithTimeout(ctx, h.cfg.ReadWithin)
	defer cancel()
	defer func() {
		if recover() != nil {
			raw, found, err = store.SettleRow{}, false, errFlightPanic
		}
	}()
	return h.cfg.Rows.ReadSettleRowAt(readCtx, authID, at)
}

func nullStringEqual(a, b spanner.NullString) bool {
	return a.Valid == b.Valid && (!a.Valid || a.StringVal == b.StringVal)
}

func nullInt64Equal(a, b spanner.NullInt64) bool {
	return a.Valid == b.Valid && (!a.Valid || a.Int64 == b.Int64)
}

func nullTimeEqual(a, b spanner.NullTime) bool {
	return a.Valid == b.Valid && (!a.Valid || a.Time.Equal(b.Time))
}

func settleRowsEqual(a, b store.SettleRow) bool {
	return a.AuthorizationID == b.AuthorizationID &&
		a.WorkspaceID == b.WorkspaceID &&
		a.KeyHash == b.KeyHash &&
		nullStringEqual(a.ReservationID, b.ReservationID) &&
		a.ModelID == b.ModelID &&
		a.Provider == b.Provider &&
		a.UsageType == b.UsageType &&
		a.EstimatedMicrodollars == b.EstimatedMicrodollars &&
		a.Settled == b.Settled &&
		a.CreatedAt.Equal(b.CreatedAt) &&
		nullStringEqual(a.Payload, b.Payload) &&
		nullStringEqual(a.IdempotencyFingerprint, b.IdempotencyFingerprint) &&
		nullStringEqual(a.FinalizationOutcome, b.FinalizationOutcome) &&
		nullInt64Equal(a.FinalizedCostMicrodollars, b.FinalizedCostMicrodollars) &&
		nullTimeEqual(a.StartedAt, b.StartedAt) &&
		nullInt64Equal(a.HeartbeatSeq, b.HeartbeatSeq) &&
		nullTimeEqual(a.HeartbeatAt, b.HeartbeatAt) &&
		nullStringEqual(a.HeartbeatHash, b.HeartbeatHash) &&
		nullStringEqual(a.SelectedEndpointID, b.SelectedEndpointID) &&
		nullStringEqual(a.DeliveredUsage, b.DeliveredUsage) &&
		nullStringEqual(a.PricingSnapshot, b.PricingSnapshot) &&
		nullStringEqual(a.StageDBootKid, b.StageDBootKid) &&
		nullStringEqual(a.InvocationNonce, b.InvocationNonce) &&
		nullStringEqual(a.GatewayRequestID, b.GatewayRequestID) &&
		nullTimeEqual(a.ZeroReapAt, b.ZeroReapAt) &&
		nullStringEqual(a.FinalizedGenerationID, b.FinalizedGenerationID) &&
		nullStringEqual(a.LeaseMark, b.LeaseMark) &&
		nullStringEqual(a.LeaseID, b.LeaseID)
}

func (h *heartbeats) forgetRowFromAnswer(a heartbeatAnswer, authID string) {
	if a.missing || !a.complete {
		h.cache.forget(authID)
		return
	}
	pyBody, ok := decodeResponseBody(a.encoding, a.body, maxHeartbeatResponse)
	if !ok {
		h.cache.forget(authID)
		return
	}
	py := parsePythonHeartbeatAnswer(a.status, a.refusalBy, pyBody)
	if shouldForgetRow(a, py) {
		h.cache.forget(authID)
	}
}

// observeAnswerForCache reads Python's answer when the edge ends its own
// verdict early so cache eviction on a finished stream or retry still runs.
func (h *heartbeats) observeAnswerForCache(job *heartbeatJob, authID string) {
	h.forgetRowFromAnswer(h.waitAnswer(job), authID)
}

func (h *heartbeats) compare(job *heartbeatJob) {
	defer func() {
		if h.compareDone != nil {
			h.compareDone()
		}
		h.inflight.Done()
	}()
	defer func() {
		if h.beforeSlotRelease != nil {
			h.beforeSlotRelease()
		}
		job.slot.release()
	}()
	if job.cancel != nil {
		defer job.cancel()
	}
	authID := "-"
	var seq int64
	defer func() {
		if recover() != nil {
			job.abandon()
			job.req.finish(authID, seq, heartbeatend.FailedPanic, "")
		}
	}()

	jobCtx := job.ctx
	if jobCtx == nil {
		jobCtx = context.Background()
	}
	body := job.body
	job.body = nil

	var (
		parsed *edgeheartbeat.Request
		err    error
	)
	if job.preParsed != nil {
		parsed = job.preParsed
	} else {
		parsed, err = edgeheartbeat.ParseRequest(body)
	}
	if err != nil {
		body = nil
		a := h.waitAnswer(job)
		if !a.missing && a.complete {
			if pyBody, ok := decodeResponseBody(a.encoding, a.body, maxHeartbeatResponse); ok {
				if ans := parsePythonHeartbeatAnswer(a.status, a.refusalBy, pyBody); ans.kind == pyHBAccept {
					job.req.finish("-", 0, heartbeatend.GapBody, "")
					return
				}
			}
		}
		job.req.finish("-", 0, heartbeatend.PassedBody, "")
		return
	}
	authID = parsed.AuthorizationID
	if parsed.Seq.IsInt64() {
		seq = parsed.Seq.Int64()
	}

	if !job.policy.freshAt(h.clock()) || job.pol == nil || job.pol.AsyncSettle == nil {
		body = nil
		h.observeAnswerForCache(job, authID)
		job.req.finish(authID, seq, heartbeatend.PassedNoRules, "")
		return
	}

	// Step 1: heartbeat switch check runs before boot verification or row reads in Python.
	if !job.pol.StageD.HeartbeatEnabled {
		body = nil
		verdict := edgeheartbeat.Verdict{
			Status: http.StatusServiceUnavailable,
			Reason: edgeheartbeat.ReasonHeartbeatsDisabled,
		}
		heldBackWouldPass := false
		if job.req.heldBack && (job.edge == nil || job.preRow == nil ||
			!job.edge.mayAnswerHeartbeat(h.clock(), job.preRow.WorkspaceID, false, job.pol.AsyncSettle.TypedRecords)) {
			heldBackWouldPass = true
		}
		h.compareVerdict(job, parsed, false, store.SettleRow{}, edgeheartbeat.BootCheck{}, edgeheartbeat.Env{}, false, verdict, false, heldBackWouldPass)
		return
	}

	seen := BootSeen{Verdict: Absent}
	if job.seenPrechecked {
		seen = job.seen
	} else if job.hasBoot {
		if printableASCII(job.path) && job.edge != nil {
			seen = job.edge.verdictOf(jobCtx, job.bootHeaders, job.method, job.path, body)
		} else {
			seen = BootSeen{Verdict: Unchecked}
		}
	}
	body = nil

	var (
		row       *edgeheartbeat.Row
		rawRow    store.SettleRow
		found     bool
		rowStatus edgeheartbeat.RowStatus
		readErr   error
	)
	if job.preRowLoaded {
		row, rawRow, found, rowStatus, readErr = job.preRow, job.preRawRow, job.preRowFound, job.preRowStatus, job.preRowErr
	} else {
		row, rawRow, found, rowStatus, _, readErr = h.loadRow(jobCtx, authID, nil)
	}
	if readErr != nil {
		h.observeAnswerForCache(job, authID)
		if errors.Is(readErr, errFlightPanic) {
			job.req.finish(authID, seq, heartbeatend.FailedPanic, "")
		} else if job.preRowCanceled || jobCtx.Err() != nil {
			job.req.finish(authID, seq, heartbeatend.PassedRowCanceled, "")
		} else {
			job.req.finish(authID, seq, heartbeatend.PassedRowUnread, "")
		}
		return
	}
	if found {
		switch rowStatus {
		case edgeheartbeat.RowNotMarked:
			h.observeAnswerForCache(job, authID)
			job.req.finish(authID, seq, heartbeatend.PassedNotMarked, "")
			return
		case edgeheartbeat.RowUnreadable:
			h.observeAnswerForCache(job, authID)
			job.req.finish(authID, seq, heartbeatend.PassedRowUnreadable, "")
			return
		}
	}

	now := h.clock()
	var snap *routingsnapshot.Snapshot
	if job.snapshot.freshAt(now) {
		snap = job.snapshot.snapshot
	}
	if found && snap == nil {
		h.observeAnswerForCache(job, authID)
		job.req.finish(authID, seq, heartbeatend.PassedNoSnapshot, "")
		return
	}

	var lookup edgeheartbeat.EndpointLookup
	if snap != nil {
		lookup = func(endpointID string) (string, string, bool) {
			ep, ok := snap.Endpoint(endpointID)
			if !ok {
				return "", "", false
			}
			return ep.Provider, ep.ModelID, true
		}
	}
	env := edgeheartbeat.Env{
		HeartbeatEnabled: job.pol.StageD.HeartbeatEnabled,
		TypedRecords:     job.pol.AsyncSettle.TypedRecords,
		Lookup:           lookup,
	}
	bootCheck := bootCheckOf(seen)
	verdict, passCause := edgeheartbeat.EvaluatePreOwner(parsed, row, found, bootCheck, env)
	if passCause != edgeheartbeat.PassNone {
		h.observeAnswerForCache(job, authID)
		job.req.finish(authID, seq, heartbeatend.Passed(passCause), "")
		return
	}

	// Track whether an answering edge would have passed this held-back request
	// on instead of answering it, so agreeing comparisons do not inflate
	// held_back.same toward the rollout reference threshold.
	heldBackWouldPass := false
	if job.req.heldBack {
		checkNow := h.clock()
		if (job.hasBoot && seen.Verdict == Invalid && seen.Kid != "" && !seen.Found) ||
			!job.policy.freshAt(now) ||
			(!verdict.Accepted && job.preRowFromCache && verdict.NeedsOpenRow) ||
			job.edge == nil || row == nil ||
			!job.edge.mayAnswerHeartbeat(checkNow, row.WorkspaceID, env.HeartbeatEnabled, env.TypedRecords) {
			heldBackWouldPass = true
		}
	}

	h.compareVerdict(job, parsed, found, rawRow, bootCheck, env, snap != nil, verdict, true, heldBackWouldPass)
}

func (h *heartbeats) waitAnswer(job *heartbeatJob) heartbeatAnswer {
	timer := time.NewTimer(h.answerWait)
	defer timer.Stop()
	select {
	case a := <-job.answer:
		return a
	case <-timer.C:
		job.abandon()
		return heartbeatAnswer{missing: true}
	}
}

type pyHBKind int

const (
	pyHBUnanswered pyHBKind = iota
	pyHBAccept
	pyHBPythonRefusal
	pyHBOwnerRefusal
	pyHBOwnerRetry
	pyHBRetry
	pyHBMalformed
)

type pyHBAnswer struct {
	kind         pyHBKind
	status       int
	reason       string
	seq          int64
	capMicro     int64
	runningMicro *big.Int
}

func shouldForgetRow(a heartbeatAnswer, py pyHBAnswer) bool {
	if a.missing || a.status >= 500 {
		return true
	}
	if py.kind == pyHBOwnerRetry || py.kind == pyHBRetry || py.kind == pyHBUnanswered {
		return true
	}
	if py.status == http.StatusNotFound && py.reason == edgeheartbeat.ReasonUnknownAuthorization {
		return true
	}
	if py.status == http.StatusConflict && py.reason == edgeheartbeat.ReasonAlreadyTerminal {
		return true
	}
	return false
}

func compareVerdictWithPython(verdict edgeheartbeat.Verdict, py pyHBAnswer) string {
	if verdict.Accepted {
		switch py.kind {
		case pyHBPythonRefusal:
			return hbDiffAcceptVsRefuse
		case pyHBAccept:
			return compareAccepted(verdict, py)
		}
		return hbDiffAnswerBody
	}
	switch py.kind {
	case pyHBAccept:
		return hbDiffRefuseVsAccept
	case pyHBPythonRefusal:
		if py.status != verdict.Status {
			return hbDiffRefusalStatus
		}
		if py.reason != verdict.Reason {
			return hbDiffRefusalReason
		}
		return ""
	}
	return hbDiffAnswerBody
}

func (h *heartbeats) compareVerdict(
	job *heartbeatJob,
	parsed *edgeheartbeat.Request,
	origFound bool,
	origRaw store.SettleRow,
	bootCheck edgeheartbeat.BootCheck,
	env edgeheartbeat.Env,
	hasSnap bool,
	verdict edgeheartbeat.Verdict,
	hasRow bool,
	heldBackWouldPass bool,
) {
	authID := parsed.AuthorizationID
	var seq int64
	if parsed.Seq.IsInt64() {
		seq = parsed.Seq.Int64()
	}

	a := h.waitAnswer(job)
	if a.missing || !a.complete {
		h.cache.forget(authID)
		job.req.finish(authID, seq, heartbeatend.Unanswered, "")
		return
	}
	pyBody, ok := decodeResponseBody(a.encoding, a.body, maxHeartbeatResponse)
	if !ok {
		h.cache.forget(authID)
		job.req.finish(authID, seq, heartbeatend.Unanswered, "")
		return
	}
	py := parsePythonHeartbeatAnswer(a.status, a.refusalBy, pyBody)
	if shouldForgetRow(a, py) {
		h.cache.forget(authID)
	}

	// Owner refusals (X-TR-Heartbeat-Refusal-By: owner), retries, and unanswered
	// responses are counted apart, never compared against the edge's pre-owner verdict.
	switch py.kind {
	case pyHBOwnerRefusal:
		job.req.finish(authID, seq, heartbeatend.OwnerRefused, "")
		return
	case pyHBOwnerRetry:
		job.req.finish(authID, seq, heartbeatend.OwnerRetry, "")
		return
	case pyHBRetry:
		job.req.finish(authID, seq, heartbeatend.Retry, "")
		return
	case pyHBUnanswered:
		job.req.finish(authID, seq, heartbeatend.Unanswered, "")
		return
	case pyHBMalformed:
		h.logDiff(authID, seq, hbDiffAnswerBody, verdict, py, job.traceID, false)
		job.req.finish(authID, seq, heartbeatend.Differs, hbDiffAnswerBody)
		return
	}

	diffClass := compareVerdictWithPython(verdict, py)
	if diffClass == "" {
		if heldBackWouldPass {
			job.req.finish(authID, seq, heartbeatend.SameWouldPass, "")
			return
		}
		job.req.finish(authID, seq, heartbeatend.Same, "")
		return
	}

	// Unified reconciliation rule: for any verdict that differs, read the row
	// once more. When Go refused as already_terminal and Python accepted
	// (reverse settlement race), read as of arrival so a terminal committed
	// between arrival and Go's read reconciles cleanly; otherwise read
	// strongly. A failed, stopped, or panicking re-read explains nothing and
	// leaves the difference intact with reread=failed on its error line (and a
	// panic is also counted under reasons.panic).
	rereadFailed := false
	rereadPanicked := false
	if hasRow {
		jobCtx := job.ctx
		if jobCtx == nil {
			jobCtx = context.Background()
		}
		var (
			freshRaw   store.SettleRow
			freshFound bool
			readErr    error
		)
		if !verdict.Accepted && verdict.Reason == edgeheartbeat.ReasonAlreadyTerminal && py.kind == pyHBAccept {
			freshRaw, freshFound, readErr = h.readRowAtOnce(jobCtx, authID, job.arrivedAt)
		} else {
			freshRaw, freshFound, readErr = h.readRowOnce(jobCtx, authID)
		}
		if readErr != nil {
			rereadFailed = true
			rereadPanicked = errors.Is(readErr, errFlightPanic)
		} else if origFound != freshFound || (freshFound && !settleRowsEqual(origRaw, freshRaw)) {
			h.cache.forget(authID)
			var freshRow *edgeheartbeat.Row
			canEval := !freshFound
			if freshFound {
				parsedRow, rowStatus := edgeheartbeat.ParseRow(freshRaw)
				if rowStatus == edgeheartbeat.RowOK && hasSnap {
					freshRow = parsedRow
					canEval = true
				}
			}
			if canEval {
				newVerdict, newPass := edgeheartbeat.EvaluatePreOwner(parsed, freshRow, freshFound, bootCheck, env)
				if newPass == edgeheartbeat.PassNone && compareVerdictWithPython(newVerdict, py) == "" {
					job.req.finish(authID, seq, heartbeatend.RowChanged, "")
					return
				}
			}
		}
	}

	h.logDiff(authID, seq, diffClass, verdict, py, job.traceID, rereadFailed)
	if rereadPanicked {
		job.req.finishWithReason(authID, seq, heartbeatend.Differs, diffClass, "panic")
	} else {
		job.req.finish(authID, seq, heartbeatend.Differs, diffClass)
	}
}

func compareAccepted(verdict edgeheartbeat.Verdict, py pyHBAnswer) string {
	if py.seq != verdict.Seq {
		return hbDiffSeq
	}
	if py.capMicro != verdict.CapMicro {
		return hbDiffCapMicro
	}
	if verdict.RunningMicro == nil || py.runningMicro == nil || py.runningMicro.Cmp(verdict.RunningMicro) != 0 {
		return hbDiffRunningMicro
	}
	pyClamped := edgeheartbeat.ClampedRunningMicro(py.runningMicro, py.capMicro)
	if pyClamped != verdict.ClampedRunning {
		return hbDiffClampedRunning
	}
	return ""
}

func (h *heartbeats) logDiff(
	authID string, seq int64, what string, verdict edgeheartbeat.Verdict, py pyHBAnswer, traceID string, rereadFailed bool,
) {
	if traceID == "" {
		traceID = "-"
	}
	edgeReason := verdict.Reason
	if verdict.Accepted {
		edgeReason = "accepted"
	}
	if edgeReason == "" {
		edgeReason = "-"
	}
	pyReason := py.reason
	switch py.kind {
	case pyHBAccept:
		pyReason = "accepted"
	case pyHBOwnerRefusal:
		pyReason = "owner." + cleanReasonToken(py.reason)
	case pyHBOwnerRetry:
		pyReason = "owner_retry"
	case pyHBRetry:
		pyReason = "retry"
	case pyHBMalformed:
		pyReason = "malformed"
	}
	if pyReason == "" {
		pyReason = "-"
	}
	line := fmt.Sprintf(
		"fastpath.heartbeat_differs authorization_id=%s seq=%d what=%s edge_status=%d edge_reason=%s python_status=%d python_reason=%s trace=%s",
		authID, seq, what, verdict.Status, edgeReason, py.status, pyReason, traceID,
	)
	if rereadFailed {
		line += " reread=failed"
	}
	h.writeDiffLine(line)
}

func (h *heartbeats) logOwnerDiff(
	authID string, seq int64, verdict edgeheartbeat.Verdict, ans frontdoor.HeartbeatAnswer, traceID string,
) {
	if traceID == "" {
		traceID = "-"
	}
	ownerStatus := cleanReasonToken(string(ans.Status))
	if ownerStatus == "" {
		ownerStatus = "unknown"
	}
	ownerBefore := "unsaid"
	ownerRule := "-"
	if ans.Hold != nil {
		ownerBefore = strconv.FormatInt(ans.Hold.Before, 10)
		if ans.Hold.Rule != "" {
			ownerRule = cleanReasonToken(ans.Hold.Rule)
		}
	}
	line := fmt.Sprintf(
		"fastpath.heartbeat_differs authorization_id=%s seq=%d what=%s edge_status=%d edge_reason=accepted python_status=0 python_reason=owner.%s trace=%s owner_before=%s owner_rule=%s",
		authID, seq, hbDiffOwnerAnswer, verdict.Status, ownerStatus, traceID, ownerBefore, ownerRule,
	)
	h.writeDiffLine(line)
}

func parsePythonHeartbeatAnswer(status int, refusalBy string, body []byte) pyHBAnswer {
	if status == http.StatusOK {
		return parsePythonHeartbeatAccept(body)
	}
	if status >= 500 {
		return parsePythonHeartbeat5xx(status, refusalBy, body)
	}
	if status >= 400 && status <= 499 {
		return parsePythonHeartbeat4xx(status, refusalBy, body)
	}
	return pyHBAnswer{kind: pyHBMalformed, status: status}
}

func parsePythonHeartbeatAccept(body []byte) pyHBAnswer {
	tree, err := pyjson.Decode(body)
	if err != nil {
		return pyHBAnswer{kind: pyHBMalformed, status: http.StatusOK}
	}
	top, ok := tree.(pyjson.Object)
	if !ok {
		return pyHBAnswer{kind: pyHBMalformed, status: http.StatusOK}
	}
	accepted, hasAccepted := memberOf(top, "accepted").(bool)
	seqVal, hasSeq := parseAnswerInt64(memberOf(top, "seq"))
	_, hasExpires := parseAnswerInt64(memberOf(top, "expires_at_ms"))
	capVal, hasCap := parseAnswerInt64(memberOf(top, "cap_micro"))
	runningVal, hasRunning := parseAnswerBigInt(memberOf(top, "running_micro"))
	if !hasAccepted || !accepted || !hasSeq || !hasExpires || !hasCap || !hasRunning || runningVal.Sign() < 0 {
		return pyHBAnswer{kind: pyHBMalformed, status: http.StatusOK}
	}
	return pyHBAnswer{
		kind:         pyHBAccept,
		status:       http.StatusOK,
		seq:          seqVal,
		capMicro:     capVal,
		runningMicro: runningVal,
	}
}

func parsePythonHeartbeat5xx(status int, refusalBy string, body []byte) pyHBAnswer {
	if status != http.StatusServiceUnavailable {
		return pyHBAnswer{kind: pyHBUnanswered, status: status}
	}
	errObj, ok := parseRouterErrorObject(body, status)
	if !ok {
		return pyHBAnswer{kind: pyHBUnanswered, status: status}
	}
	errType, _ := memberOf(errObj, "type").(string)
	message, _ := memberOf(errObj, "message").(string)
	if errType == heartbeatServiceUnavailType {
		switch message {
		case heartbeatDisabledMessage:
			return pyHBAnswer{
				kind:   pyHBPythonRefusal,
				status: status,
				reason: edgeheartbeat.ReasonHeartbeatsDisabled,
			}
		case heartbeatOwnerRetryMessage:
			if refusalBy == "owner" {
				return pyHBAnswer{
					kind:   pyHBOwnerRetry,
					status: status,
					reason: "owner_retry",
				}
			}
			return pyHBAnswer{
				kind:   pyHBRetry,
				status: status,
				reason: "retry",
			}
		}
	}
	return pyHBAnswer{kind: pyHBUnanswered, status: status}
}

func parsePythonHeartbeat4xx(status int, refusalBy string, body []byte) pyHBAnswer {
	if refusalBy != "" && refusalBy != "python" && refusalBy != "owner" {
		return pyHBAnswer{kind: pyHBMalformed, status: status}
	}
	errObj, ok := parseRouterErrorObject(body, status)
	if !ok {
		return pyHBAnswer{kind: pyHBMalformed, status: status}
	}
	errType, _ := memberOf(errObj, "type").(string)
	message, _ := memberOf(errObj, "message").(string)
	reason, hasReason := memberOf(errObj, "reason").(string)

	switch {
	case errType == heartbeatRejectedType && hasReason && reason != "":
		if refusalBy == "owner" {
			return pyHBAnswer{kind: pyHBOwnerRefusal, status: status, reason: reason}
		}
		return pyHBAnswer{kind: pyHBPythonRefusal, status: status, reason: reason}
	case status == http.StatusBadRequest && errType == heartbeatBadRequestType:
		if refusalBy == "owner" {
			return pyHBAnswer{kind: pyHBMalformed, status: status}
		}
		mapped := "bad_request"
		switch message {
		case heartbeatBadStartedMessage:
			mapped = edgeheartbeat.ReasonBadStartedAt
		case heartbeatBadUsageMessage:
			mapped = edgeheartbeat.ReasonBadUsage
		}
		return pyHBAnswer{kind: pyHBPythonRefusal, status: status, reason: mapped}
	default:
		if refusalBy == "owner" {
			return pyHBAnswer{kind: pyHBOwnerRefusal, status: status, reason: cleanReasonToken(errType)}
		}
		return pyHBAnswer{kind: pyHBPythonRefusal, status: status, reason: cleanReasonToken(errType)}
	}
}

func parseRouterErrorObject(body []byte, wantStatus int) (pyjson.Object, bool) {
	tree, err := pyjson.Decode(body)
	if err != nil {
		return nil, false
	}
	top, ok := tree.(pyjson.Object)
	if !ok || len(top) != 1 {
		return nil, false
	}
	errObj, ok := memberOf(top, "error").(pyjson.Object)
	if !ok {
		return nil, false
	}
	code, hasCode := parseAnswerInt64(memberOf(errObj, "code"))
	source, _ := memberOf(errObj, "source").(string)
	if !hasCode || code != int64(wantStatus) || source != "router" {
		return nil, false
	}
	return errObj, true
}

func parseAnswerBigInt(v any) (*big.Int, bool) {
	n, ok := v.(json.Number)
	if !ok {
		return nil, false
	}
	raw := n.String()
	if strings.ContainsAny(raw, ".eE") {
		return nil, false
	}
	out, ok := new(big.Int).SetString(raw, 10)
	return out, ok
}

func parseAnswerInt64(v any) (int64, bool) {
	bi, ok := parseAnswerBigInt(v)
	if !ok || !bi.IsInt64() {
		return 0, false
	}
	return bi.Int64(), true
}
