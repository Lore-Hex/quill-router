package gwauth

import (
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/pyjson"
)

// Staged is everything but the front door's envelope, built before the
// admit so that nothing after Admitted but the payload's encoding can
// refuse.
type Staged struct {
	in           ComposeInput
	generationID string
	payload      pyjson.Object // without the two front-door keys
	inserted     []byte
	readBack     []byte
	async        Async
	// pricing is the frozen pricing snapshot (StageDOK stream, step 17
	// non-streaming, or step 15 messages), "" for any other request.
	pricing            string
	leasedSnapshotStep int
}

// Stage builds the rows' fields and encodes the 200 body but its timing.
// An error passes the request to Python (it happens before the admit, so
// nothing needs refunding).
func Stage(in ComposeInput) (Staged, error) {
	if !authorizationIDForm.MatchString(in.AuthorizationID) {
		return Staged{}, composeErr("authorization id %q is not gwa- and a uuid4's 32 lowercase hex digits", in.AuthorizationID)
	}
	if !reservationIDForm.MatchString(in.ReservationID) {
		return Staged{}, composeErr("reservation id %q is not a hyphenated uuid4", in.ReservationID)
	}
	if len(in.Candidates) == 0 {
		return Staged{}, composeErr("no route candidates")
	}
	if in.At.IsZero() {
		return Staged{}, composeErr("no clock reading")
	}
	// One clock reading (decision 15), as a Python datetime holds it: UTC,
	// to the microsecond. The authorization's created_at, the payload's
	// created_at and expires_at all derive from it; the reservation's
	// created_at is the commit's timestamp (ReservationRow).
	in.At = in.At.UTC().Truncate(time.Microsecond)
	in.Candidates = slices.Clone(in.Candidates)
	in.Regions = slices.Clone(in.Regions)

	if in.LeasedSnapshotReason != "" && !LeasedSnapshot(in.LeasedSnapshotReason) {
		return Staged{}, composeErr("unknown leased snapshot reason %q", in.LeasedSnapshotReason)
	}
	if in.Async != nil {
		a := *in.Async
		a.Request.RequestedParameters = slices.Clone(a.Request.RequestedParameters)
		in.Async = &a
	}
	// The async-v1 additions, priced at the same instant as the estimate:
	// the evaluator's price epoch is chosen by the instant's unix seconds.
	async, err := asyncAdditions(in.Async, in.Candidates, in.At.Unix(), in.LeasedSnapshotReason == StageDLeasedMessages)
	if err != nil {
		return Staged{}, err
	}

	// A stream Stage D lets in, a non-streaming request covered at step 17, or
	// a messages request covered at step 15: freeze prices at the estimate's
	// epoch. Steps 15 and 17 leave stream nil so responseData stays as today's
	// answer (with step 15's ticket when asked).
	var stream *streamPricing
	var frozenSnapshot string
	rowStageDReason := in.StageDReason
	leasedSnapshotStep := 0
	if in.StageDReason == StageDOK {
		canonical, candidates, err := pricingSnapshot(in.Candidates, in.At.Unix())
		if err != nil {
			return Staged{}, err
		}
		stream = &streamPricing{snapshot: canonical, candidates: candidates}
		frozenSnapshot = canonical
	} else if LeasedSnapshot(in.LeasedSnapshotReason) {
		canonical, _, err := pricingSnapshot(in.Candidates, in.At.Unix())
		if err != nil {
			return Staged{}, err
		}
		frozenSnapshot = canonical
		rowStageDReason = in.LeasedSnapshotReason
		if in.LeasedSnapshotReason == StageDLeasedMessages {
			leasedSnapshotStep = marks.StepMessages
		} else {
			leasedSnapshotStep = marks.StepNotStreaming
		}
	}

	var tariffs string
	if frozenSnapshot == "" {
		if tariffs, err = candidateTariffs(in.Candidates, in.At.Unix()); err != nil {
			return Staged{}, err
		}
	}

	generationID := GenerationID(in.AuthorizationID)
	tags := mergeTags(in.KeyTags, in.RequestTags)
	data, err := responseData(in, generationID, tags, async, stream)
	if err != nil {
		return Staged{}, err
	}
	inserted, err := renderHead(data)
	if err != nil {
		return Staged{}, err
	}
	// After a read-back Python's tags are the payload's, which json_body
	// sorted; everything else is the same.
	sorted := slices.Clone(tags)
	slices.SortFunc(sorted, func(a, b ComposeTag) int { return strings.Compare(a.Key, b.Key) })
	for i, m := range data {
		if m.Key == "tags" {
			data = slices.Clone(data)
			data[i].Value = tagsObject(sorted)
			break
		}
	}
	readBack, err := renderHead(data)
	if err != nil {
		return Staged{}, err
	}
	staged := Staged{
		in:                 in,
		generationID:       generationID,
		payload:            payloadMembers(in, tags, rowStageDReason, frozenSnapshot, tariffs),
		inserted:           inserted,
		readBack:           readBack,
		async:              async,
		pricing:            frozenSnapshot,
		leasedSnapshotStep: leasedSnapshotStep,
	}
	return staged, nil
}

// streamPricing is a stream's pricing snapshot (pricingSnapshot): the
// row's text and the 200's candidate_prices.
type streamPricing struct {
	snapshot   string
	candidates []any
}

// Input is what Stage was given, its instant as Python holds it.
func (s Staged) Input() ComposeInput { return s.in }

// Admission is what the lease is told that the authorization is admitted with
// (marks.Admission): "" when the workspace's settles are not marked.
func (in ComposeInput) Admission() string {
	if !in.MarksSettles {
		return ""
	}
	return marks.Admission(in.AuthorizationID, in.ReservationID, in.IdempotencyScope, in.IdempotencyFingerprint, in.Estimate)
}

// Async is the async-v1 additions Stage spliced into the 200: AsyncNone
// for an input without them.
func (s Staged) Async() Async { return s.async }

// Finish adds the front door's envelope and end of life to the payload,
// encodes it as json_body does (sorted, ASCII, compact) and returns the two
// rows and the body. An error, after Admitted, refunds and passes.
func (s Staged) Finish(envelope string, endOfLife time.Time) (Composed, error) {
	if s.payload == nil {
		return Composed{}, composeErr("Finish on a Staged that Stage did not return")
	}
	if !utf8.ValidString(envelope) {
		return Composed{}, composeErr("the envelope is not UTF-8")
	}
	if endOfLife.IsZero() {
		return Composed{}, composeErr("no end of life")
	}
	// An offset with seconds is one Python never writes back as Go does:
	// Go's JSON drops the offset's seconds (RFC 3339 has none), so the text
	// Python parses names another instant. The front door answers in UTC;
	// anything else passes rather than write a payload Python would not.
	if _, offset := endOfLife.Zone(); offset%60 != 0 {
		return Composed{}, composeErr("the end of life's UTC offset has seconds")
	}
	in := s.in
	// A stream's row carries its pricing snapshot and heartbeat_seq 0
	// (storage_gcp.py: heartbeat_seq is 0 when pricing_snapshot is set).
	var pricing *string
	var heartbeatSeq *int64
	if s.pricing != "" {
		text, zero := s.pricing, int64(0)
		pricing, heartbeatSeq = &text, &zero
	}
	// Python's fastpath_marks.lease_mark. A stream Stage D let in is marked by
	// step 8's hundredth and may also carry the second mark at step 12. A
	// leased request that froze its prices without heartbeats (step 17 or step
	// 15) gets settles alone, never the second mark, by its own step's
	// hundredth (never step 8's).
	mark := ""
	if in.MarksSettles && in.StageDReason == StageDOK && pricing != nil && !marks.HeldBack(in.AuthorizationID, marks.StepSettles) {
		mark = marks.Settles
		if in.MarksHeartbeats && !marks.HeldBack(in.AuthorizationID, marks.StepHeartbeats) {
			mark = marks.SettlesAndHeartbeats
		}
	} else if s.leasedSnapshotStep != 0 && pricing != nil && !marks.HeldBack(in.AuthorizationID, s.leasedSnapshotStep) {
		mark = marks.Settles
	}
	expiresAt := in.At.Add(reservationTTL)
	if marks.HasHeartbeats(mark) {
		expiresAt = endOfLife.UTC().Truncate(time.Microsecond).Add(heartbeatMarkExpiryMargin)
	}
	payload := append(slices.Clone(s.payload),
		pyjson.Member{Key: "fastpath_envelope", Value: envelope},
		pyjson.Member{Key: "fastpath_end_of_life", Value: EndOfLifeText(endOfLife)},
	)
	if mark != "" {
		payload = append(payload, pyjson.Member{Key: "lease_mark", Value: mark})
	}
	encoded, err := pyjson.Canonical(payload)
	if err != nil {
		return Composed{}, composeErr("the payload: %v", err)
	}
	return Composed{
		GenerationID: s.generationID,
		Authorization: AuthorizationRow{
			AuthorizationID:        in.AuthorizationID,
			WorkspaceID:            in.WorkspaceID,
			KeyHash:                in.KeyHash,
			ReservationID:          in.ReservationID,
			ModelID:                in.Candidates[0].Model,
			Provider:               in.Candidates[0].Provider,
			UsageType:              usageCredits,
			EstimatedMicrodollars:  in.Estimate,
			CreatedAt:              in.At,
			Payload:                string(encoded),
			IdempotencyFingerprint: in.IdempotencyFingerprint,
			StageDBootKid:          in.BootKid,
			InvocationNonce:        cloneString(in.InvocationNonce),
			GatewayRequestID:       cloneString(in.GatewayRequestID),
			PricingSnapshot:        pricing,
			HeartbeatSeq:           heartbeatSeq,
			LeaseMark:              mark,
		},
		Reservation: ReservationRow{
			ReservationID:          in.ReservationID,
			WorkspaceID:            in.WorkspaceID,
			KeyHash:                in.KeyHash,
			HoldUsageType:          usageCredits,
			AuthorizationID:        in.AuthorizationID,
			IdempotencyScope:       in.IdempotencyScope,
			IdempotencyFingerprint: in.IdempotencyFingerprint,
			ExpiresAt:              expiresAt,
		},
		async:    s.async,
		inserted: s.inserted,
		readBack: s.readBack,
		nonce:    in.InvocationNonce,
	}, nil
}

func cloneString(s *string) *string {
	if s == nil {
		return nil
	}
	v := *s
	return &v
}

// StageDSettings are the edge policy's live Stage D settings (§4's
// stage_d object).
type StageDSettings struct {
	EligibilityEnabled          bool
	HeartbeatEnabled            bool
	RequireHeartbeatDeclaration bool
	PilotWorkspaces             []string
}
