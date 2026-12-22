package edge

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math/big"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/edgeheartbeat"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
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
)

type heartbeatJobKey struct{}

type heartbeatAnswer struct {
	status    int
	encoding  string
	refusalBy string
	body      []byte
	complete  bool
	missing   bool
}

type heartbeatJob struct {
	body     []byte
	at       time.Time
	policy   *heldPolicy
	pol      *routingsnapshot.EdgePolicy
	snapshot *held
	seen     BootSeen
	traceID  string
	req      *heartbeatReq
	slot     *heartbeatSlot
	answer   chan heartbeatAnswer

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

func decodeHeartbeatBody(encoding string, raw []byte) ([]byte, bool) {
	switch strings.ToLower(strings.TrimSpace(encoding)) {
	case "", "identity":
		return raw, true
	case "gzip":
		zr, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			return nil, false
		}
		defer zr.Close()
		out, err := io.ReadAll(io.LimitReader(zr, maxHeartbeatResponse+1))
		if err != nil || len(out) > maxHeartbeatResponse {
			return nil, false
		}
		return out, true
	default:
		return nil, false
	}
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

func (h *heartbeats) loadRow(
	ctx context.Context, authID string, at time.Time,
) (row *edgeheartbeat.Row, found, fromCache bool, status edgeheartbeat.RowStatus, err error) {
	if cached, hit := h.cache.get(authID, at); hit {
		return cached, true, true, edgeheartbeat.RowOK, nil
	}
	guard := h.cache.beginRead(authID)
	readCtx, cancel := context.WithTimeout(ctx, h.cfg.ReadWithin)
	raw, ok, readErr := h.cfg.Rows.ReadSettleRow(readCtx, authID)
	cancel()
	if readErr != nil {
		h.cache.finishRead(authID, guard, nil, at)
		return nil, false, false, edgeheartbeat.RowUnreadable, readErr
	}
	if !ok {
		h.cache.finishRead(authID, guard, nil, at)
		return nil, false, false, edgeheartbeat.RowOK, nil
	}
	parsed, rowStatus := edgeheartbeat.ParseRow(raw)
	if rowStatus != edgeheartbeat.RowOK {
		h.cache.finishRead(authID, guard, nil, at)
		return nil, true, false, rowStatus, nil
	}
	h.cache.finishRead(authID, guard, parsed, at)
	return parsed, true, false, edgeheartbeat.RowOK, nil
}

func (h *heartbeats) readRowFresh(ctx context.Context, authID string) (settledOrMissing bool, err error) {
	readCtx, cancel := context.WithTimeout(ctx, h.cfg.ReadWithin)
	raw, found, readErr := h.cfg.Rows.ReadSettleRow(readCtx, authID)
	cancel()
	if readErr != nil {
		return false, readErr
	}
	if !found {
		return true, nil
	}
	return raw.Settled, nil
}

func (h *heartbeats) compare(job *heartbeatJob) {
	defer h.inflight.Done()
	defer job.slot.release()
	authID := "-"
	var seq int64
	defer func() {
		if recover() != nil {
			job.abandon()
			job.req.finish(authID, seq, "failed.panic", "", job.traceID)
		}
	}()

	body := job.body
	job.body = nil

	if !job.policy.freshAt(job.at) || job.pol == nil || job.pol.AsyncSettle == nil {
		job.abandon()
		job.req.finish("-", 0, "passed.no_rules", "", job.traceID)
		return
	}

	parsed, err := edgeheartbeat.ParseRequest(body)
	body = nil
	if err != nil {
		a := h.waitAnswer(job)
		if !a.missing && a.complete {
			if pyBody, ok := decodeHeartbeatBody(a.encoding, a.body); ok {
				if ans := parsePythonHeartbeatAnswer(a.status, a.refusalBy, pyBody); ans.kind == pyHBAccept {
					job.req.finish("-", 0, "gap.body", "", job.traceID)
					return
				}
			}
		}
		job.req.finish("-", 0, "passed.body", "", job.traceID)
		return
	}
	authID = parsed.AuthorizationID
	if parsed.Seq.IsInt64() {
		seq = parsed.Seq.Int64()
	}

	// Step 1: heartbeat switch check runs before reading any row in Python.
	if !job.pol.StageD.HeartbeatEnabled {
		verdict := edgeheartbeat.Verdict{
			Status: http.StatusServiceUnavailable,
			Reason: edgeheartbeat.ReasonHeartbeatsDisabled,
		}
		h.compareVerdict(job, authID, seq, verdict, false)
		return
	}

	var snap *routingsnapshot.Snapshot
	if job.snapshot.freshAt(job.at) {
		snap = job.snapshot.snapshot
	}

	row, found, fromCache, rowStatus, readErr := h.loadRow(context.Background(), authID, job.at)
	if readErr != nil {
		job.abandon()
		job.req.finish(authID, seq, "passed.row_unread", "", job.traceID)
		return
	}
	if found {
		switch rowStatus {
		case edgeheartbeat.RowNotMarked:
			job.abandon()
			job.req.finish(authID, seq, "passed.not_marked", "", job.traceID)
			return
		case edgeheartbeat.RowUnreadable:
			job.abandon()
			job.req.finish(authID, seq, "passed.row_unreadable", "", job.traceID)
			return
		}
		if snap == nil {
			job.abandon()
			job.req.finish(authID, seq, "passed.no_snapshot", "", job.traceID)
			return
		}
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
	verdict, passCause := edgeheartbeat.EvaluatePreOwner(parsed, row, found, bootCheckOf(job.seen), env)
	if passCause != edgeheartbeat.PassNone {
		job.abandon()
		job.req.finish(authID, seq, "passed."+string(passCause), "", job.traceID)
		return
	}

	h.compareVerdict(job, authID, seq, verdict, fromCache)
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
	if py.kind == pyHBOwnerRetry || py.kind == pyHBUnanswered {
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

func (h *heartbeats) compareVerdict(
	job *heartbeatJob, authID string, seq int64, verdict edgeheartbeat.Verdict, fromCache bool,
) {
	a := h.waitAnswer(job)
	if a.missing || !a.complete {
		h.cache.forget(authID)
		job.req.finish(authID, seq, "unanswered", "", job.traceID)
		return
	}
	pyBody, ok := decodeHeartbeatBody(a.encoding, a.body)
	if !ok {
		if a.status >= 500 {
			h.cache.forget(authID)
		}
		job.req.finish(authID, seq, "unanswered", "", job.traceID)
		return
	}
	py := parsePythonHeartbeatAnswer(a.status, a.refusalBy, pyBody)
	if shouldForgetRow(a, py) {
		h.cache.forget(authID)
	}

	// Owner refusals (X-TR-Heartbeat-Refusal-By: owner) and owner retries are
	// counted apart, never compared against the edge's pre-owner verdict.
	switch py.kind {
	case pyHBOwnerRefusal:
		job.req.finish(authID, seq, "owner_refused", "", job.traceID)
		return
	case pyHBOwnerRetry:
		job.req.finish(authID, seq, "owner_retry", "", job.traceID)
		return
	case pyHBUnanswered:
		job.req.finish(authID, seq, "unanswered", "", job.traceID)
		return
	case pyHBMalformed:
		h.logDiff(authID, seq, hbDiffAnswerBody, verdict, py, job.traceID)
		job.req.finish(authID, seq, "differs", hbDiffAnswerBody, job.traceID)
		return
	}

	if verdict.Accepted {
		switch py.kind {
		case pyHBPythonRefusal:
			if fromCache && py.status == http.StatusConflict && py.reason == edgeheartbeat.ReasonAlreadyTerminal {
				settledOrMissing, err := h.readRowFresh(context.Background(), authID)
				if err != nil {
					job.req.finish(authID, seq, "passed.row_unread", "", job.traceID)
					return
				}
				if settledOrMissing {
					job.req.finish(authID, seq, "passed.settled_since_cached", "", job.traceID)
					return
				}
			}
			h.logDiff(authID, seq, hbDiffAcceptVsRefuse, verdict, py, job.traceID)
			job.req.finish(authID, seq, "differs", hbDiffAcceptVsRefuse, job.traceID)
		case pyHBAccept:
			diffClass := compareAccepted(verdict, py)
			if diffClass != "" {
				h.logDiff(authID, seq, diffClass, verdict, py, job.traceID)
				job.req.finish(authID, seq, "differs", diffClass, job.traceID)
				return
			}
			job.req.finish(authID, seq, "same", "", job.traceID)
		}
		return
	}

	// Edge refused before asking the owner.
	switch py.kind {
	case pyHBAccept:
		h.logDiff(authID, seq, hbDiffRefuseVsAccept, verdict, py, job.traceID)
		job.req.finish(authID, seq, "differs", hbDiffRefuseVsAccept, job.traceID)
	case pyHBPythonRefusal:
		if fromCache && py.status == http.StatusConflict && py.reason == edgeheartbeat.ReasonAlreadyTerminal &&
			!(verdict.Status == http.StatusConflict && verdict.Reason == edgeheartbeat.ReasonAlreadyTerminal) {
			settledOrMissing, err := h.readRowFresh(context.Background(), authID)
			if err != nil {
				job.req.finish(authID, seq, "passed.row_unread", "", job.traceID)
				return
			}
			if settledOrMissing {
				job.req.finish(authID, seq, "passed.settled_since_cached", "", job.traceID)
				return
			}
		}
		if py.status != verdict.Status {
			h.logDiff(authID, seq, hbDiffRefusalStatus, verdict, py, job.traceID)
			job.req.finish(authID, seq, "differs", hbDiffRefusalStatus, job.traceID)
			return
		}
		if py.reason != verdict.Reason {
			h.logDiff(authID, seq, hbDiffRefusalReason, verdict, py, job.traceID)
			job.req.finish(authID, seq, "differs", hbDiffRefusalReason, job.traceID)
			return
		}
		job.req.finish(authID, seq, "same", "", job.traceID)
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
	authID string, seq int64, what string, verdict edgeheartbeat.Verdict, py pyHBAnswer, traceID string,
) {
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
	case pyHBMalformed:
		pyReason = "malformed"
	}
	if pyReason == "" {
		pyReason = "-"
	}
	h.logDiffLine(fmt.Sprintf(
		"fastpath.heartbeat_differs authorization_id=%s seq=%d what=%s edge_status=%d edge_reason=%s python_status=%d python_reason=%s trace=%s",
		authID, seq, what, verdict.Status, edgeReason, py.status, pyReason, traceID,
	))
}

func parsePythonHeartbeatAnswer(status int, refusalBy string, body []byte) pyHBAnswer {
	if status == http.StatusOK {
		return parsePythonHeartbeatAccept(body)
	}
	if status >= 500 {
		return parsePythonHeartbeat5xx(status, body)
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

func parsePythonHeartbeat5xx(status int, body []byte) pyHBAnswer {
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
			return pyHBAnswer{
				kind:   pyHBOwnerRetry,
				status: status,
				reason: "owner_retry",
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
