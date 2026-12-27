package frontdoor

import (
	"context"
	"errors"
	"slices"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// Status is an answer's kind.
type Status string

// What a front door answers a gateway, and an owner a front door.
const (
	// Admitted: an authorize held under a lease; the sealed envelope
	// follows.
	Admitted Status = "admitted"
	// Busy: no lease took the authorize. The gateway waits Retry-After
	// (503); it is never 402 (§4.4).
	Busy Status = "busy"
	// Off: the workspace is not enabled for the fast path (the production
	// rollout's switch); the gateway takes today's path.
	Off Status = "off"
	// Accepted: a heartbeat taken, with the deadline it grants.
	Accepted Status = "accepted"
	// Retry: a heartbeat not taken, which stops the stream (§4.3); the
	// stream then settles, into the drain log if need be.
	Retry Status = "retry"
	// Stale, Rejected and DeadlinePassed are today's heartbeat answers
	// (§4.5); Decided, a heartbeat for a hold that has its terminal.
	Stale          Status = "stale"
	Rejected       Status = "rejected"
	DeadlinePassed Status = "deadline_passed"
	Decided        Status = "decided"
	// Won: a terminal's winner as its owner decided it, acknowledged before
	// the owner's cutoff: its kind and charge.
	Won Status = "won"
	// Recorded: the terminal is durable and the lease's order decides its
	// outcome, today's intent_durable (§4.5).
	Recorded Status = "recorded"
	// Settled: the authorization's disposition answers (§4.5), as today's
	// already_settled does, when a closed lease refuses the append, or when
	// the authorization had a drain-log row already and its record is written.
	Settled Status = "settled"
	// PastCutoff is an owner's answer to a terminal it may never publish:
	// past its cutoff, or for a lease it does not hold. The front door
	// takes the terminal to the drain log.
	PastCutoff Status = "past_cutoff"
	// Failed: the gateway retries, as today after an error.
	Failed Status = "failed"
	// Pending: a disposition with no winner or record found yet; never a
	// refund.
	Pending Status = "pending"
	// Invalid: a request no retry makes good: an envelope whose seal does
	// not hold, or what the owner cannot take.
	Invalid Status = "invalid"
	// EndpointMismatch: an owner's refusal of a settle that names an endpoint
	// the catalog no longer lists when the open hold's heartbeats named
	// another. Decides nothing and keeps nothing.
	EndpointMismatch Status = "endpoint_mismatch"
)

// HeartbeatStatuses are a heartbeat's answers that the edge counts by their
// names. It counts any other as unknown.
var HeartbeatStatuses = []Status{
	Accepted,
	DeadlinePassed,
	Decided,
	Invalid,
	Rejected,
	Retry,
	Stale,
}

// OwnerAuthorize is an authorize as a front door forwards it to its shard's
// owner.
type OwnerAuthorize struct {
	Workspace string
	Shard     int64
	Estimate  int64
	Stream    bool
	Boot      []byte
	// OpenHeartbeat is the authorize's, sent only when set (AuthorizeOf).
	OpenHeartbeat bool `json:",omitempty"`
	// Ceiling is the authorize's, sent only when set (AuthorizeOf).
	Ceiling int64 `json:",omitempty"`
	// Admission is the authorize's, sent only when set (AuthorizeOf).
	Admission string `json:",omitempty"`
}

// OwnerAdmitted is an owner's answer to an authorize: Admitted with the
// sealed envelope, Busy, Invalid or Failed.
type OwnerAdmitted struct {
	Status    Status
	Envelope  string
	EndOfLife time.Time
}

// OwnerHeartbeat is a heartbeat as a front door forwards it to the owner
// its envelope names.
type OwnerHeartbeat struct {
	Lease      string
	Auth       string
	GatewaySeq int64
	Hash       []byte
	Usage      int64
	Running    int64
	Echoed     time.Time
	// EchoGranted, Counts, Endpoint, Tell and Check are the gateway's, sent
	// only when set (HeartbeatOf).
	EchoGranted bool `json:",omitempty"`
	Basis       []byte
	Counts      *record.Counts `json:",omitempty"`
	Endpoint    string         `json:",omitempty"`
	Tell        bool           `json:",omitempty"`
	Check       bool           `json:",omitempty"`
}

// HeartbeatHold is what an owner's open hold said to a heartbeat or a check,
// returned only when Tell or Check was requested and the answer is accepted,
// stale or rejected by an owner that found the open hold.
type HeartbeatHold struct {
	Before   int64          `json:"Before"`
	Rule     string         `json:"Rule,omitempty"`
	Counts   *record.Counts `json:"Counts,omitempty"`
	Endpoint string         `json:"Endpoint,omitempty"`
}

// HeartbeatAnswer is a heartbeat's answer, the owner's and the front
// door's: Accepted with the deadline it grants (zero for a check), or why
// not, and Hold when asked for by Tell or Check.
type HeartbeatAnswer struct {
	Status   Status
	Deadline time.Time
	Hold     *HeartbeatHold `json:",omitempty"`
}

// OwnerTerminal is a settle or a refund as a front door forwards it to the
// owner its envelope names: a settle's charge and its full record's digest.
type OwnerTerminal struct {
	Lease  string
	Auth   string
	Kind   record.Kind
	Charge int64
	Digest []byte
	// Origin, PublishBegan and PublishAcked are a settle's origin and its
	// full record's publish interval (UTC, paired, acked not before began),
	// omitted when empty or zero, and sent only while Config.SendOrigin is
	// on. None is allowed on a refund.
	Origin       string    `json:",omitempty"`
	PublishBegan time.Time `json:",omitzero"`
	PublishAcked time.Time `json:",omitzero"`
	// Endpoint is a settle's endpoint when a second-marked open row names one
	// the catalog no longer lists, so the owner checks it against the endpoint
	// its open hold's heartbeats named and answers EndpointMismatch if they
	// differ. Omitted when empty, and not allowed on a refund. An owner from
	// before this field refuses the whole message because its decoder is
	// strict, which is safe: such a settle is answered as an owner that cannot
	// be reached. The field is sent only for second-marked rows, which exist
	// only once every node runs a release that reads it.
	Endpoint string `json:",omitempty"`
}

// OwnerDecided asks an owner what it decided for an authorization, which
// decides nothing. The answer is a terminal's (OwnerTerminalAnswer): Won with
// the winner, or Pending while the owner has none to tell.
type OwnerDecided struct {
	Lease string
	Auth  string
}

// OwnerTerminalAnswer is an owner's answer to a terminal: Won with the
// winner's kind and charge, a reap's heartbeat (TerminalAnswer), and for a
// settle or a reap the winning full record's SHA-256 (Config.AnswerDigest);
// Recorded, PastCutoff, Invalid or Failed.
type OwnerTerminalAnswer struct {
	Status      Status
	Kind        record.Kind
	Charge      int64
	SnapshotSeq *int64               `json:",omitempty"`
	Snapshot    *record.ReapSnapshot `json:",omitempty"`
	Digest      []byte               `json:",omitempty"`
}

// Owners reaches owners by address: a node's own, or another node's over
// the network. An error is an owner not reached in time; an answer is the
// owner's own. Ping only reaches the owner.
type Owners interface {
	Authorize(ctx context.Context, address string, req OwnerAuthorize) (OwnerAdmitted, error)
	Heartbeat(ctx context.Context, address string, req OwnerHeartbeat) (HeartbeatAnswer, error)
	Terminal(ctx context.Context, address string, req OwnerTerminal) (OwnerTerminalAnswer, error)
	Decided(ctx context.Context, address string, req OwnerDecided) (OwnerTerminalAnswer, error)
	Ping(ctx context.Context, address string) error
}

// Peers reaches other nodes' front doors, to have one send a request to an
// owner this front door cannot reach (§4.3). An error is the peer not
// reached, or the owner not reached from it either; an answer is the
// owner's own.
type Peers interface {
	Heartbeat(ctx context.Context, peer, owner string, req OwnerHeartbeat) (HeartbeatAnswer, error)
	Terminal(ctx context.Context, peer, owner string, req OwnerTerminal) (OwnerTerminalAnswer, error)
}

// ErrUnreachable is an owner a front door cannot reach.
var ErrUnreachable = errors.New("frontdoor: the owner cannot be reached")

// Direct reaches the owners in this process, by address. A call ends with
// its context, as one over the network would, though the owner may finish
// what it began: an admission whose answer is lost ends uncharged at its
// lease's close, and a terminal decided past the wait is the lease's to
// order with what the front door then appends (§4.3, §4.5).
type Direct map[string]*Local

// call runs f with the owner at address, and returns its answer, or the
// context's end if that comes first; f starts nothing once the context has
// ended. Its caller hands f copies of what it keeps, since f may run on
// after call returns.
func call[A any](ctx context.Context, d Direct, address string, f func(*Local) A) (A, error) {
	var zero A
	if err := ctx.Err(); err != nil {
		return zero, err
	}
	l := d[address]
	if l == nil {
		return zero, ErrUnreachable
	}
	answer := make(chan A, 1)
	go func() {
		if ctx.Err() != nil {
			return
		}
		answer <- f(l)
	}()
	select {
	case a := <-answer:
		return a, nil
	case <-ctx.Done():
		return zero, ctx.Err()
	}
}

// Authorize forwards to the owner at address.
func (d Direct) Authorize(ctx context.Context, address string, req OwnerAuthorize) (OwnerAdmitted, error) {
	req.Boot = slices.Clone(req.Boot)
	return call(ctx, d, address, func(l *Local) OwnerAdmitted { return l.Authorize(req) })
}

// Heartbeat forwards to the owner at address.
func (d Direct) Heartbeat(ctx context.Context, address string, req OwnerHeartbeat) (HeartbeatAnswer, error) {
	req.Hash, req.Basis, req.Counts = slices.Clone(req.Hash), slices.Clone(req.Basis), req.Counts.Clone()
	return call(ctx, d, address, func(l *Local) HeartbeatAnswer { return l.Heartbeat(ctx, req) })
}

// Terminal forwards to the owner at address.
func (d Direct) Terminal(ctx context.Context, address string, req OwnerTerminal) (OwnerTerminalAnswer, error) {
	req.Digest = slices.Clone(req.Digest)
	return call(ctx, d, address, func(l *Local) OwnerTerminalAnswer { return l.Terminal(ctx, req) })
}

// Decided asks the owner at address.
func (d Direct) Decided(ctx context.Context, address string, req OwnerDecided) (OwnerTerminalAnswer, error) {
	return call(ctx, d, address, func(l *Local) OwnerTerminalAnswer { return l.Decided(ctx, req) })
}

// Ping reaches the owner at address.
func (d Direct) Ping(ctx context.Context, address string) error {
	_, err := call(ctx, d, address, func(*Local) struct{} { return struct{}{} })
	return err
}
