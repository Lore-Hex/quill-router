package edge

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/asyncsettle"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
	"github.com/Lore-Hex/quill-router/fastpath/internal/routingsnapshot"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type settleJobKey struct{}

type settleAnswer struct {
	status   int
	encoding string
	body     []byte
	complete bool
	missing  bool
}

type settleJob struct {
	body       []byte
	at         time.Time
	policy     *heldPolicy
	pol        *routingsnapshot.EdgePolicy
	rules      asyncsettle.Rules
	snapshot   *held
	admitter   Admitter
	req        *settleReq
	slot       *settleSlot
	preRead    bool
	settle     *asyncsettle.Settle
	readReason asyncsettle.Reason
	answer     chan settleAnswer

	mu        sync.Mutex
	tap       *settleTap
	abandoned bool
}

func (j *settleJob) deliver(a settleAnswer) {
	select {
	case j.answer <- a:
	default:
	}
}

func (j *settleJob) abandon() {
	j.mu.Lock()
	t := j.tap
	j.abandoned = true
	j.mu.Unlock()
	if t != nil {
		t.drop()
	}
}

// slotAdder is a comparison slot reference that a request body tap increments
// before spawning its comparison goroutine (shared by settleSlot and heartbeatSlot).
type slotAdder interface {
	add()
}

// settleBodyTap copies a streamed request body up to limit while the proxy
// forwards it to Python. When the body completes cleanly, it adds a slot
// reference for the comparison before invoking onBody.
type settleBodyTap struct {
	rc     io.ReadCloser
	limit  int
	length int64
	slot   slotAdder
	onDrop func()
	onBody func([]byte)

	mu        sync.Mutex
	buf       []byte
	over      bool
	failed    bool
	closed    bool
	done      bool
	started   bool
	proxyDone bool
}

func (t *settleBodyTap) Read(p []byte) (int, error) {
	n, err := t.rc.Read(p)
	var (
		start bool
		drop  bool
		body  []byte
	)
	t.mu.Lock()
	if !t.proxyDone && !t.done {
		if n > 0 && !t.over && !t.failed {
			if len(t.buf)+n > t.limit {
				t.over, t.buf = true, nil
				drop = true
			} else {
				t.buf = append(t.buf, p[:n]...)
			}
		}
		switch {
		case err == io.EOF:
			t.done = true
			if !t.over && !t.failed {
				t.started = true
				t.slot.add()
				start = true
				body = t.buf
				t.buf = nil
			}
		case err != nil:
			if !t.closed {
				t.failed, t.buf = true, nil
				drop = true
			}
		case t.length >= 0 && int64(len(t.buf)) == t.length && !t.over && !t.failed:
			t.done = true
			t.started = true
			t.slot.add()
			start = true
			body = t.buf
			t.buf = nil
		}
	}
	t.mu.Unlock()
	if drop && t.onDrop != nil {
		t.onDrop()
	}
	if start && t.onBody != nil {
		t.onBody(body)
	}
	return n, err
}

func (t *settleBodyTap) Close() error {
	t.mu.Lock()
	t.closed = true
	t.mu.Unlock()
	return t.rc.Close()
}

func (t *settleBodyTap) finishProxy() (started, over, failed bool) {
	t.mu.Lock()
	t.proxyDone = true
	started, over, failed = t.started, t.over, t.failed
	t.buf = nil
	t.mu.Unlock()
	return started, over, failed
}

type settleTap struct {
	rc      io.ReadCloser
	limit   int
	length  int64
	onClose func(*settleTap)

	mu     sync.Mutex
	buf    []byte
	over   bool
	failed bool
	eof    bool
	closed bool
}

func (t *settleTap) Read(p []byte) (int, error) {
	n, err := t.rc.Read(p)
	t.mu.Lock()
	if n > 0 && !t.over {
		if len(t.buf)+n > t.limit {
			t.over, t.buf = true, nil
		} else {
			t.buf = append(t.buf, p[:n]...)
		}
	}
	if err == io.EOF {
		t.eof = true
	} else if err != nil {
		t.failed = true
	}
	t.mu.Unlock()
	return n, err
}

func (t *settleTap) Close() error {
	err := t.rc.Close()
	t.mu.Lock()
	first := !t.closed
	t.closed = true
	t.mu.Unlock()
	if first && t.onClose != nil {
		t.onClose(t)
	}
	return err
}

func (t *settleTap) drop() {
	t.mu.Lock()
	t.over, t.buf = true, nil
	t.mu.Unlock()
}

func (t *settleTap) bytes() ([]byte, bool) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.over || t.failed || !(t.eof || (t.length >= 0 && int64(len(t.buf)) == t.length)) {
		t.buf = nil
		return nil, false
	}
	out := t.buf
	t.buf = nil
	return out, true
}

func (s *settles) tapResponse(resp *http.Response, job *settleJob) {
	status, encoding := resp.StatusCode, resp.Header.Get("Content-Encoding")
	job.mu.Lock()
	defer job.mu.Unlock()
	if job.abandoned {
		return
	}
	job.tap = &settleTap{
		rc:     resp.Body,
		limit:  maxSettleResponse,
		length: resp.ContentLength,
		over:   resp.ContentLength > maxSettleResponse,
		onClose: func(t *settleTap) {
			raw, complete := t.bytes()
			job.deliver(settleAnswer{
				status:   status,
				encoding: encoding,
				body:     raw,
				complete: complete,
			})
		},
	}
	resp.Body = job.tap
}

func decodeResponseBody(encoding string, raw []byte, limit int) ([]byte, bool) {
	switch strings.ToLower(strings.TrimSpace(encoding)) {
	case "", "identity":
		return raw, true
	case "gzip":
		zr, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			return nil, false
		}
		defer zr.Close()
		out, err := io.ReadAll(io.LimitReader(zr, int64(limit)+1))
		if err != nil || len(out) > limit {
			return nil, false
		}
		return out, true
	default:
		return nil, false
	}
}

func decodeSettleBody(encoding string, raw []byte) ([]byte, bool) {
	return decodeResponseBody(encoding, raw, maxSettleResponse)
}

func (s *settles) compare(job *settleJob) {
	defer s.inflight.Done()
	defer job.slot.release()
	var (
		authID string
		parsed *asyncsettle.Settle
		marked bool
	)
	note := func() { // once the row was read
		if !marked {
			return
		}
		if parsed.RouteType == "messages" {
			job.req.messages = true
			if !job.pol.AnswersMessagesSettles() {
				job.req.heldBack = false // the edge answers none of these, so it holds none back
			}
		} else if !parsed.Streamed {
			job.req.notStreaming = true
			if !job.pol.AnswersNotStreamingSettles() {
				job.req.heldBack = false // the edge answers none of these, so it holds none back
			}
		}
	}
	defer func() {
		if recover() != nil {
			job.abandon()
			note()
			job.req.finish(authID, "failed.panic")
		}
	}()

	body := job.body
	job.body = nil
	if !job.policy.freshAt(job.at) {
		job.abandon()
		job.req.finish("-", "passed.no_rules")
		return
	}
	var snap *routingsnapshot.Snapshot
	if job.snapshot.freshAt(job.at) {
		snap = job.snapshot.snapshot
	}

	var readReason asyncsettle.Reason
	if job.preRead {
		parsed, readReason = job.settle, job.readReason
	} else {
		parsed, readReason = asyncsettle.Read(body, job.rules, job.at.Unix())
	}
	body = nil

	var (
		ask    *asyncsettle.Ask
		reason string
		failed string
	)
	if readReason != asyncsettle.ReasonNone {
		reason = string(readReason)
	} else {
		authID = parsed.AuthorizationID
		ask, reason, failed = s.prepare(context.Background(), parsed, job.pol, snap, job.admitter, &marked)
		note()
	}

	if failed != "" {
		job.abandon()
		job.req.finish(authID, "failed."+failed)
		return
	}
	if ask == nil && reason == string(asyncsettle.ReasonNotMarked) {
		job.abandon()
		job.req.finish(authID, "passed."+reason)
		return
	}

	a := s.waitAnswer(job)
	var pyBody []byte
	complete := !a.missing && a.complete
	if complete {
		pyBody, complete = decodeSettleBody(a.encoding, a.body)
	}

	if ask == nil {
		if reason == string(asyncsettle.ReasonSettled) && !complete {
			job.req.finish(authID, "unanswered")
			return
		}
		if complete && a.status == http.StatusOK {
			if status, _, pyAuthID, ok := parseAcceptance(pyBody); ok && status == "duplicate" {
				if authID == "" {
					authID = pyAuthID
				}
				job.req.finish(authID, "gap."+reason)
				return
			} else if reason == string(asyncsettle.ReasonSettled) && !(ok && status == "accepted") {
				// Python's 200 is an accepted or a duplicate settle; any other
				// acceptance establishes neither a winner nor a refusal.
				job.req.finish(authID, "unanswered")
				return
			}
		}
		if reason == string(asyncsettle.ReasonSettled) && a.status >= 500 {
			job.req.finish(authID, "unanswered")
			return
		}
		job.req.finish(authID, "passed."+reason)
		return
	}

	if !complete {
		job.req.finish(authID, "unanswered")
		return
	}
	if a.status == http.StatusConflict {
		switch classifyConflict409(pyBody) {
		case "lost":
			job.req.finish(authID, "lost")
		case "charge":
			s.logDiff(authID, "charge", a.status, "-")
			job.req.finish(authID, "differs")
		default:
			s.logDiff(authID, "refused", a.status, "-")
			job.req.finish(authID, "differs")
		}
		return
	}
	if a.status == http.StatusOK {
		accStatus, syncReason, _, ok := parseAcceptance(pyBody)
		if ok && accStatus == "duplicate" {
			if !bytes.Equal(pyBody, ask.Won) {
				s.logDiff(authID, "answer", a.status, diffJSON(ask.Won, pyBody, false))
				job.req.finish(authID, "differs")
				return
			}
			s.compareWinner(job, parsed, a.status, ask)
			return
		}
		if ok && accStatus == "sync_required" {
			switch {
			case syncReason == "admission_stale":
				job.req.finish(authID, "undecided")
			case syncReason == "ticket_expired" && s.clock().Unix() >= parsed.Expires:
				job.req.finish(authID, "expired")
			default:
				s.logDiff(authID, "refused", a.status, "-")
				job.req.finish(authID, "differs")
			}
			return
		}
		s.logDiff(authID, "refused", a.status, "-")
		job.req.finish(authID, "differs")
		return
	}
	if a.status == http.StatusAccepted || (a.status >= 400 && a.status <= 499) {
		s.logDiff(authID, "refused", a.status, "-")
		job.req.finish(authID, "differs")
		return
	}
	job.req.finish(authID, "unanswered")
}

func (s *settles) waitAnswer(job *settleJob) settleAnswer {
	timer := time.NewTimer(s.answerWait)
	defer timer.Stop()
	select {
	case a := <-job.answer:
		return a
	case <-timer.C:
		job.abandon()
		return settleAnswer{missing: true}
	}
}

func (s *settles) compareWinner(job *settleJob, settle *asyncsettle.Settle, pyStatus int, ask *asyncsettle.Ask) {
	authID := settle.AuthorizationID
	dispCtx, cancel := context.WithTimeout(context.Background(), s.dispositionWait)
	disp := job.admitter.Disposition(dispCtx, frontdoor.DispositionOf{
		Envelope: ask.Settle.Envelope,
		Row:      ask.Settle.Row,
		Decided:  true,
	})
	cancel()
	switch {
	case disp.Status != frontdoor.Settled:
		job.req.finish(authID, "no_verdict")
	case disp.Outcome != "settled":
		s.logDiff(authID, "winner", pyStatus, "-")
		job.req.finish(authID, "differs")
	case !disp.CostKnown:
		job.req.finish(authID, "no_verdict")
	case disp.Cost != ask.Settle.Charge:
		s.logDiff(authID, "charge", pyStatus, "-")
		job.req.finish(authID, "differs")
	case len(disp.Digest) == 0:
		job.req.finish(authID, "no_verdict")
	default:
		want := sha256.Sum256(ask.Settle.Full)
		if bytes.Equal(disp.Digest, want[:]) ||
			settle.Activity == nil && bytes.Equal(disp.Digest, otherRequestIDDigest(ask.Settle.Full)) {
			job.req.finish(authID, "same")
			return
		}
		// The line is written first, since it pages, then the end is counted, and
		// only then are the records looked up: a node that stops at any of them
		// has not counted a difference that has no line.
		s.logDiff(authID, "record", pyStatus, "-")
		job.req.finish(authID, "differs")
		s.recordDiffNow(authID, ask.Settle.Envelope, ask.Settle.Row.Lease, ask.Settle.Full, disp.Digest)
	}
}

// otherRequestIDDigest is the digest of the record that is full but for one
// thing: its generation and its activity row name the gateway's request id where
// full's do not, or do not where full's do. An async-v1 settle without an activity
// has no id, so both used to be written without the one that the authorization has.
// Python and the edge do not learn to write it in the same moment, and which of
// the two a record says decides nothing. (Of a settle with an activity there is
// one record alone: who reads that member writes the id.) Nil if the authorization
// has none, or if full's two rows don't both name that one or both name none.
func otherRequestIDDigest(full []byte) []byte {
	tree, err := pyjson.Decode(full)
	top, _ := tree.(pyjson.Object)
	authorization, _ := memberOf(top, "authorization").(pyjson.Object)
	id, _ := memberOf(authorization, "gateway_request_id").(string)
	if err != nil || id == "" {
		return nil
	}
	var has, other any = nil, id
	for i, name := range []string{"generation", "activity"} {
		event, _ := memberOf(top, name).(pyjson.Object)
		text, _ := memberOf(event, "payload").(string)
		tree, err := pyjson.Decode([]byte(text))
		payload, _ := tree.(pyjson.Object)
		at := slices.IndexFunc(payload, func(m pyjson.Member) bool { return m.Key == "gateway_request_id" })
		if err != nil || at < 0 {
			return nil
		}
		if i == 0 && payload[at].Value == other {
			has, other = other, has
		}
		if payload[at].Value != has {
			return nil
		}
		payload[at].Value = other
		written, err := pyjson.Canonical(payload)
		if err != nil {
			return nil
		}
		event[slices.IndexFunc(event, func(m pyjson.Member) bool { return m.Key == "payload" })].Value = string(written)
	}
	written, err := pyjson.Dumps(top, pyjson.Options{EnsureASCII: true})
	if err != nil {
		return nil
	}
	digest := sha256.Sum256(written)
	return digest[:]
}

func (s *settles) logDiff(authID, what string, pyStatus int, members string) {
	s.logDiffLine(fmt.Sprintf("fastpath.settle_differs authorization_id=%s what=%s python=%d members=%s",
		authID, what, pyStatus, members))
}

// logRecordMembers says which members of the two records differ, once the
// other one is read, or "unread". The difference has had its own line.
func (s *settles) logRecordMembers(authID, members string) {
	s.logDiffLine(fmt.Sprintf("fastpath.settle_record_members authorization_id=%s members=%s", authID, members))
}

type pendingRecordDiff struct {
	authID      string
	leaseAuthID string
	ourFull     []byte
	digest      []byte
	tries       int
}

func (s *settles) recordDiffNow(authID string, sealedEnvelope, leaseID string,
	ourFull, digest []byte) {
	leaseAuthID, ok := envelopeAuthID(sealedEnvelope, leaseID)
	if !ok {
		s.logRecordMembers(authID, "unread")
		return
	}
	if other, found, _ := s.readOtherRecord(context.Background(), leaseAuthID, digest); found {
		s.logRecordMembers(authID, diffJSON(ourFull, other, true))
		return
	}
	s.mu.Lock()
	if len(s.pending)+s.retrying >= maxPendingRecordDiffs {
		s.mu.Unlock()
		s.logRecordMembers(authID, "unread")
		return
	}
	s.pending = append(s.pending, pendingRecordDiff{
		authID:      authID,
		leaseAuthID: leaseAuthID,
		ourFull:     slices.Clone(ourFull),
		digest:      slices.Clone(digest),
		tries:       1,
	})
	s.mu.Unlock()
}

func (s *settles) retryPendingDiffs(ctx context.Context, final bool) {
	s.mu.Lock()
	items := s.pending
	s.pending = nil
	s.retrying += len(items)
	s.mu.Unlock()
	if len(items) == 0 {
		return
	}
	var remaining []pendingRecordDiff
	for _, item := range items {
		if ctx.Err() != nil {
			if final {
				s.logRecordMembers(item.authID, "unread")
			} else {
				remaining = append(remaining, item)
			}
			continue
		}
		other, found, interrupted := s.readOtherRecord(ctx, item.leaseAuthID, item.digest)
		if found {
			s.logRecordMembers(item.authID, diffJSON(item.ourFull, other, true))
			continue
		}
		// A lookup that ctx cut short is not a try; one that completed with a
		// miss is, even if ctx ended after it.
		if interrupted && !final {
			remaining = append(remaining, item)
			continue
		}
		item.tries++
		if final || item.tries >= maxRecordDiffTries {
			s.logRecordMembers(item.authID, "unread")
			continue
		}
		remaining = append(remaining, item)
	}
	s.mu.Lock()
	s.retrying -= len(items)
	if len(remaining) > 0 {
		s.pending = append(remaining, s.pending...)
	}
	s.mu.Unlock()
}

// isContextError reports whether err is a context cancellation or deadline
// error, either via context or as a gRPC status.
func isContextError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		return true
	}
	if st, ok := status.FromError(err); ok && st != nil {
		return st.Code() == codes.Canceled || st.Code() == codes.DeadlineExceeded
	}
	return false
}

// readOtherRecord looks for the record whose digest is the one given. interrupted
// is true when ctx ended before the lookup completed, so that it said nothing.
func (s *settles) readOtherRecord(ctx context.Context, leaseAuthID string,
	digest []byte) (body []byte, found, interrupted bool) {
	defer func() {
		if recover() != nil {
			body, found, interrupted = nil, false, false
		}
	}()
	if ctx.Err() != nil {
		return nil, false, true
	}
	stagedCtx, cancelStaged := context.WithTimeout(ctx, s.cfg.ReadWithin)
	staged, ok, err := s.cfg.Records.ReadStaged(stagedCtx, leaseAuthID, digest)
	cancelStaged()
	if err != nil {
		return nil, false, ctx.Err() != nil && isContextError(err)
	}
	if ok {
		sum := sha256.Sum256(staged.Body)
		if len(staged.Body) > 0 && bytes.Equal(sum[:], digest) {
			return staged.Body, true, false
		}
		return nil, false, false
	}
	if ctx.Err() != nil {
		return nil, false, true
	}
	recCtx, cancelRec := context.WithTimeout(ctx, s.cfg.ReadWithin)
	recs, err := s.cfg.Records.ReadLeaseRecords(recCtx, []string{leaseAuthID})
	cancelRec()
	if err != nil {
		return nil, false, ctx.Err() != nil && isContextError(err)
	}
	rec, ok := recs[leaseAuthID]
	if !ok || len(rec.Body) == 0 {
		return nil, false, false
	}
	sum := sha256.Sum256(rec.Body)
	if !bytes.Equal(sum[:], digest) {
		return nil, false, false
	}
	return rec.Body, true, false
}

// envelopeAuthID reads the lease's authorization id from a sealed envelope's
// payload after FrontDoor.Disposition has already verified the seal and row
// binding with the fleet's keys (frontdoor/envelope.go).
func envelopeAuthID(sealed, wantLease string) (string, bool) {
	parts := strings.Split(sealed, ".")
	if len(parts) != 3 || parts[0] != "v1" {
		return "", false
	}
	payload, err := base64.RawURLEncoding.DecodeString(parts[1])
	if err != nil || base64.RawURLEncoding.EncodeToString(payload) != parts[1] {
		return "", false
	}
	var env frontdoor.Envelope
	if err := json.Unmarshal(payload, &env); err != nil || env.Auth == "" || env.Lease != wantLease {
		return "", false
	}
	env.EndOfLife = env.EndOfLife.UTC()
	if again, err := json.Marshal(env); err != nil || !bytes.Equal(again, payload) {
		return "", false
	}
	return env.Auth, true
}

const (
	conflictCompetingTerminal = "Settlement intent already exists with a different payload"
	conflictAmountMismatch    = "Async settlement amount mismatch"
)

// classifyConflict409 distinguishes Python's competing-terminal 409 from an
// amount-mismatch 409 and any other 409 by the fixed fields of errors.error_body.
func classifyConflict409(body []byte) string {
	tree, err := pyjson.Decode(body)
	if err != nil {
		return "other"
	}
	top, ok := tree.(pyjson.Object)
	if !ok || len(top) != 1 {
		return "other"
	}
	errObj, ok := memberOf(top, "error").(pyjson.Object)
	if !ok {
		return "other"
	}
	code, ok := memberOf(errObj, "code").(json.Number)
	if !ok || code.String() != "409" {
		return "other"
	}
	errType, _ := memberOf(errObj, "type").(string)
	source, _ := memberOf(errObj, "source").(string)
	message, _ := memberOf(errObj, "message").(string)
	if errType != "conflict" || source != "router" {
		return "other"
	}
	if message == conflictCompetingTerminal && len(errObj) == 4 {
		return "lost"
	}
	if message == conflictAmountMismatch && len(errObj) == 6 {
		_, hasExp := memberOf(errObj, "expected_cost_microdollars").(json.Number)
		_, hasClaim := memberOf(errObj, "claimed_cost_microdollars").(json.Number)
		if hasExp && hasClaim {
			return "charge"
		}
	}
	return "other"
}

// validAuthID checks that an authorization id matches the native identity form
// (1 to 64 ASCII identity characters, never the absent marker "-").
func validAuthID(s string) bool {
	if len(s) == 0 || len(s) > 64 || s == "-" {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
			c == '_' || c == '.' || c == '/' || c == ':' || c == '@' || c == '+' || c == '-') {
			return false
		}
	}
	return true
}

// parseAcceptance reads data.acceptance.status, data.reason, and, when well
// formed, the authorization id from data.trusted_router_settlement.settlement_id.
func parseAcceptance(body []byte) (status, reason, authID string, ok bool) {
	tree, err := pyjson.Decode(body)
	if err != nil {
		return "", "", "", false
	}
	top, isObj := tree.(pyjson.Object)
	if !isObj {
		return "", "", "", false
	}
	data, isData := memberOf(top, "data").(pyjson.Object)
	if !isData {
		return "", "", "", false
	}
	acc, isAcc := memberOf(data, "acceptance").(pyjson.Object)
	if !isAcc {
		return "", "", "", false
	}
	status, isStr := memberOf(acc, "status").(string)
	if !isStr {
		return "", "", "", false
	}
	reason, _ = memberOf(data, "reason").(string)
	if trs, isTrs := memberOf(data, "trusted_router_settlement").(pyjson.Object); isTrs {
		if sid, isSid := memberOf(trs, "settlement_id").(string); isSid {
			if id, cut := strings.CutSuffix(sid, ".settle"); cut && validAuthID(id) {
				authID = id
			}
		}
	}
	return status, reason, authID, true
}

// diffJSON returns up to maxDiffMembers sorted JSON paths on which ours and
// theirs differ, names only. When unwrapPayloads is true, the JSON object
// strings held in a full record's row payloads are walked too, stopping at
// customer-chosen tags keys.
func diffJSON(ours, theirs []byte, unwrapPayloads bool) string {
	a, errA := pyjson.Decode(ours)
	b, errB := pyjson.Decode(theirs)
	if errA != nil || errB != nil {
		return "body"
	}
	var paths []string
	walkJSONDiff(a, b, "", unwrapPayloads, false, &paths)
	if len(paths) == 0 {
		if !bytes.Equal(ours, theirs) {
			return "bytes"
		}
		return "-"
	}
	slices.Sort(paths)
	paths = slices.Compact(paths)
	if len(paths) > maxDiffMembers {
		paths = paths[:maxDiffMembers]
	}
	return strings.Join(paths, ",")
}

func isRowPayloadPath(path string) bool {
	return path == "authorization.payload" || path == "generation.payload" ||
		path == "activity.payload" || path == "benchmark.payload"
}

func safePathSegment(k string) string {
	if k == "" {
		return "other"
	}
	for i := 0; i < len(k); i++ {
		c := k[i]
		if !((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
			c == '_' || c == '-' || c == '.') {
			return "other"
		}
	}
	return k
}

func walkJSONDiff(a, b any, path string, unwrapPayloads, stopAtTags bool, out *[]string) {
	ao, aIsObj := a.(pyjson.Object)
	bo, bIsObj := b.(pyjson.Object)
	if !aIsObj || !bIsObj {
		if !jsonEqual(a, b) {
			if path == "" {
				*out = append(*out, "body")
			} else {
				*out = append(*out, path)
			}
		}
		return
	}
	am := make(map[string]any, len(ao))
	for _, m := range ao {
		am[m.Key] = m.Value
	}
	bm := make(map[string]any, len(bo))
	for _, m := range bo {
		bm[m.Key] = m.Value
	}
	keys := make([]string, 0, len(am)+len(bm))
	for k := range am {
		keys = append(keys, k)
	}
	for k := range bm {
		if _, ok := am[k]; !ok {
			keys = append(keys, k)
		}
	}
	slices.Sort(keys)
	for _, k := range keys {
		seg := safePathSegment(k)
		child := seg
		if path != "" {
			child = path + "." + seg
		}
		av, aok := am[k]
		bv, bok := bm[k]
		if aok != bok {
			*out = append(*out, child)
			continue
		}
		if unwrapPayloads && isRowPayloadPath(child) {
			as, aStr := av.(string)
			bs, bStr := bv.(string)
			if aStr && bStr {
				if as == bs {
					continue
				}
				at, errA := pyjson.Decode([]byte(as))
				bt, errB := pyjson.Decode([]byte(bs))
				if errA == nil && errB == nil {
					_, aSubObj := at.(pyjson.Object)
					_, bSubObj := bt.(pyjson.Object)
					if aSubObj && bSubObj {
						before := len(*out)
						walkJSONDiff(at, bt, child, false, true, out)
						if len(*out) == before {
							*out = append(*out, child)
						}
						continue
					}
				}
			}
		}
		if stopAtTags && k == "tags" {
			if !jsonEqual(av, bv) {
				*out = append(*out, child)
			}
			continue
		}
		walkJSONDiff(av, bv, child, unwrapPayloads, stopAtTags, out)
	}
}

func jsonEqual(a, b any) bool {
	if a == nil || b == nil {
		return a == nil && b == nil
	}
	switch av := a.(type) {
	case bool:
		bv, ok := b.(bool)
		return ok && av == bv
	case string:
		bv, ok := b.(string)
		return ok && av == bv
	case json.Number:
		bv, ok := b.(json.Number)
		return ok && av == bv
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
	case pyjson.Object:
		bv, ok := b.(pyjson.Object)
		if !ok || len(av) != len(bv) {
			return false
		}
		bm := make(map[string]any, len(bv))
		for _, m := range bv {
			bm[m.Key] = m.Value
		}
		for _, m := range av {
			v, exists := bm[m.Key]
			if !exists || !jsonEqual(m.Value, v) {
				return false
			}
		}
		return true
	default:
		return false
	}
}
