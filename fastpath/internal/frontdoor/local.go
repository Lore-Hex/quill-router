package frontdoor

import (
	"context"
	"errors"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// Local answers the owner's part of what front doors forward to its node
// (§4.3, §4.4, §4.5). It admits an authorize under the owner's leases for
// the request's shard and seals the envelope, and hands a heartbeat or a
// terminal to the lease its envelope names. A lease the owner does not
// hold, its predecessor's at the address or one it let go, is answered as
// an owner past its cutoff answers: a terminal gets PastCutoff, which the
// front door takes to the drain log, and a heartbeat Retry. The owner
// never takes such a lease up.
type Local struct {
	owner   *owner.Owner
	address string
	region  string
	key     []byte
}

// NewLocal is the owner's part, at its node's address in its region, with
// the fleet's envelope key.
func NewLocal(o *owner.Owner, address, region string, key []byte) (*Local, error) {
	if o == nil || address == "" || region == "" || len(key) < MinKeySize {
		return nil, errors.New("frontdoor: an owner, its address and region, and a key of at least 32 bytes")
	}
	return &Local{owner: o, address: address, region: region, key: key}, nil
}

// Authorize holds the estimate under one of the shard's leases (§4.4) and
// seals the envelope the gateway echoes. A request no lease takes is Busy:
// the owner asks for a top-up, and the front door tries another shard's
// owner or answers that the request should wait. One for a workspace the
// owner's switch does not enable is Off: a caller that reaches the owner
// directly admits nothing for it either.
func (l *Local) Authorize(req OwnerAuthorize) OwnerAdmitted {
	if !admissible(req.Admission) {
		return OwnerAdmitted{Status: Invalid}
	}
	got, err := l.owner.Admit(owner.ShardKey{Workspace: req.Workspace, Region: l.region, Shard: req.Shard},
		owner.Admission{Estimate: req.Estimate, Stream: req.Stream, Boot: req.Boot, OpenHeartbeat: req.OpenHeartbeat,
			Ceiling: req.Ceiling})
	switch {
	case errors.Is(err, owner.ErrOff):
		return OwnerAdmitted{Status: Off}
	case errors.Is(err, owner.ErrNoRoom):
		return OwnerAdmitted{Status: Busy}
	case err != nil:
		return OwnerAdmitted{Status: Invalid}
	}
	sealed, err := Seal(l.key, Envelope{Auth: got.Auth, Workspace: req.Workspace, Lease: got.Lease, Owner: l.address,
		Estimate: req.Estimate, Stream: req.Stream, EndOfLife: got.EndOfLife, Admission: req.Admission})
	if err != nil {
		// The hold stays, unanswered: it ends uncharged at its lease's
		// close, as a hold whose answer was lost does (§4.3).
		return OwnerAdmitted{Status: Failed}
	}
	return OwnerAdmitted{Status: Admitted, Envelope: sealed, EndOfLife: got.EndOfLife}
}

// Heartbeat hands a heartbeat or a check to its lease. Every answer other
// than the owner's own, a lease it does not hold or a heartbeat it could not
// take, is Retry, which stops the stream. Hold is included only when Tell or
// Check was requested and the owner found the open hold and answered
// accepted, stale or rejected.
func (l *Local) Heartbeat(ctx context.Context, req OwnerHeartbeat) HeartbeatAnswer {
	lease, ok := l.owner.Lease(req.Lease)
	if !ok {
		return HeartbeatAnswer{Status: Retry}
	}
	res, err := lease.HeartbeatWith(ctx, req.Auth, owner.HeartbeatOf{GatewaySeq: req.GatewaySeq, Hash: req.Hash,
		Usage: req.Usage, Running: req.Running, Echoed: req.Echoed, EchoGranted: req.EchoGranted, Basis: req.Basis,
		Counts: req.Counts, Endpoint: req.Endpoint, Check: req.Check})
	var hold *HeartbeatHold
	if (req.Tell || req.Check) && res.Hold != nil {
		hold = &HeartbeatHold{Before: res.Hold.Before, Rule: res.Hold.Rule, Counts: res.Hold.Counts,
			Endpoint: res.Hold.Endpoint}
	}
	switch {
	case err == nil:
		return HeartbeatAnswer{Status: Accepted, Deadline: res.Deadline, Hold: hold}
	case errors.Is(err, owner.ErrStale):
		return HeartbeatAnswer{Status: Stale, Hold: hold}
	case errors.Is(err, owner.ErrRejected):
		return HeartbeatAnswer{Status: Rejected, Hold: hold}
	case errors.Is(err, owner.ErrUnknownHold):
		return HeartbeatAnswer{Status: Rejected}
	case errors.Is(err, owner.ErrDeadlinePassed):
		return HeartbeatAnswer{Status: DeadlinePassed}
	case errors.Is(err, owner.ErrDecided):
		return HeartbeatAnswer{Status: Decided}
	}
	return HeartbeatAnswer{Status: Retry}
}

// Terminal hands a settle or a refund to its lease: the winner's outcome
// once its record is acknowledged before the cutoff, Recorded once it is
// acknowledged after, and PastCutoff when the owner may never publish it. A
// hold the lease never had, or a settle the record cannot carry, a negative
// charge or a digest not SHA-256's, is Invalid; anything else the gateway
// retries. In process, Won carries out.Digest for a settle or a reap so the
// node's own FrontDoor receives it; Handler clears Digest on /owner/terminal
// unless the node's Config.AnswerDigest is on.
func (l *Local) Terminal(ctx context.Context, req OwnerTerminal) OwnerTerminalAnswer {
	lease, ok := l.owner.Lease(req.Lease)
	if !ok {
		return OwnerTerminalAnswer{Status: PastCutoff}
	}
	origin := record.SettleOrigin{Origin: req.Origin, PublishBegan: req.PublishBegan, PublishAcked: req.PublishAcked}
	var out owner.Outcome
	var err error
	if req.Kind != record.Settle && req.Endpoint != "" {
		return OwnerTerminalAnswer{Status: Invalid}
	}
	switch {
	case req.Kind == record.Settle && req.Charge >= 0 && len(req.Digest) == record.DigestSize &&
		origin.Validate() == nil && (req.Endpoint == "" || utf8.ValidString(req.Endpoint)):
		out, err = lease.SettleWithEndpoint(ctx, req.Auth, req.Charge, req.Digest, origin, req.Endpoint)
	case req.Kind == record.Refund && origin.Zero():
		out, err = lease.Refund(ctx, req.Auth)
	default:
		return OwnerTerminalAnswer{Status: Invalid}
	}
	switch {
	case err == nil && out.Recorded:
		return OwnerTerminalAnswer{Status: Recorded}
	case err == nil:
		return wonAnswer(out)
	case errors.Is(err, owner.ErrEndpointMismatch):
		return OwnerTerminalAnswer{Status: EndpointMismatch}
	case errors.Is(err, owner.ErrPastCutoff):
		return OwnerTerminalAnswer{Status: PastCutoff}
	case errors.Is(err, owner.ErrUnknownHold):
		return OwnerTerminalAnswer{Status: Invalid}
	}
	return OwnerTerminalAnswer{Status: Failed}
}

// Decided is what the owner decided for an authorization, in the words of a
// terminal's answer, or Pending: it holds no such lease, or has nothing to tell
// yet.
func (l *Local) Decided(ctx context.Context, req OwnerDecided) OwnerTerminalAnswer {
	lease, ok := l.owner.Lease(req.Lease)
	if !ok {
		return OwnerTerminalAnswer{Status: Pending}
	}
	out, decided := lease.Decided(ctx, req.Auth)
	if !decided {
		return OwnerTerminalAnswer{Status: Pending}
	}
	return wonAnswer(out)
}

func wonAnswer(out owner.Outcome) OwnerTerminalAnswer {
	return OwnerTerminalAnswer{Status: Won, Kind: out.Kind, Charge: out.Charge,
		SnapshotSeq: out.SnapshotSeq, Snapshot: out.Snapshot, Digest: out.Digest}
}
