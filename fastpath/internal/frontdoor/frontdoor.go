// Package frontdoor is an admission node's front door (design §4.3, §4.4,
// §4.5): it sends a gateway's authorize to its workspace shard's owner, and
// the request's heartbeats, settle and refund to the owner and lease its
// envelope names. A terminal the owner does not take, because it cannot be
// reached or answers past its cutoff, goes to the lease's drain log and is
// answered recorded, or settled when the authorization already had a row and
// its winner's record is written; a heartbeat it does not take gets retry,
// which stops the stream. Local is the owner's part of each request, on its node.
package frontdoor

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"slices"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// Store is what a front door writes and reads in Spanner: the drain log's
// appends, an authorization's disposition when an append is refused, its
// written record when an append finds an earlier row, and the revocation of a
// lease whose owner no one reaches. *store.Store is one.
type Store interface {
	Append(ctx context.Context, t store.DrainTerminal) (store.AppendResult, error)
	Disposition(ctx context.Context, authorization string) (store.Disposition, error)
	WrittenDisposition(ctx context.Context, authorization string) (store.Disposition, error)
	Revoke(ctx context.Context, ref store.LeaseRef) (bool, time.Time, error)
}

// Waiter is a publish: its acknowledgement's message ID, or its failure.
type Waiter interface {
	Wait(ctx context.Context) (string, error)
}

// RecordLog publishes the record topic (settlelog.Records): a settle's full
// record goes there before the settle is recorded (§4.9).
type RecordLog interface {
	Publish(authorization, kind, origin string, data []byte) Waiter
}

// FromRecords is the record topic's publisher as a RecordLog.
func FromRecords(r *settlelog.Records) RecordLog { return recordLog{r} }

type recordLog struct{ r *settlelog.Records }

func (r recordLog) Publish(authorization, kind, origin string, data []byte) Waiter {
	return r.r.PublishWithOrigin(authorization, kind, origin, data)
}

// Members is a front door's view of the members; *ring.Watcher is one.
type Members interface {
	View() (ring.View, time.Time)
}

// Config is a front door's.
type Config struct {
	// Enabled says whether a workspace is enabled for the fast path; an
	// authorize for one that is not is Off, and goes to no owner.
	Enabled func(workspace string) bool
	Owners  Owners
	Store   Store
	Records RecordLog
	Members Members
	// Key is the fleet's envelope key, which owners seal with; Accept are
	// the keys an envelope may also be sealed with, a rotation's other key,
	// verified as Key is (docs/design/fast-admission-production-rollout.md,
	// W6).
	Key    []byte
	Accept [][]byte
	// Shards is a workspace's shard count K (§4.3), at least 1.
	Shards func(workspace string) int64
	// OwnerWait bounds a call to an owner: one not answered by then is an
	// owner not reached.
	OwnerWait time.Duration
	// PublishWait is a settle's full record publish's share of the answer
	// budget (§4.9): a publish acknowledged within it leaves the owner's
	// and the peer's calls their full waits.
	PublishWait time.Duration
	// PublishMax is the longest a settle waits for its full record's
	// acknowledgement, at least PublishWait; zero is PublishWait. A publish
	// past its share takes its time from the owner's and the peer's waits:
	// each call is then cut to what is left of the budget, and a call left
	// less than its wait is no evidence about whom it called (hop). New
	// takes it only when an owner called after the longest publish keeps
	// more than half its wait, as it does the owner's own hedge of a slow
	// settle log call (service.Defaults, SettleHedge). A publish not
	// acknowledged within it answers the settle Failed, and runs on to its
	// own deadline (2026-11-23: the record topic's tail passed a 250 ms
	// wait for minutes at a time, and each such settle was answered Failed
	// though its publish succeeded and its owner answered in milliseconds).
	PublishMax time.Duration
	// AnswerWithin bounds every gateway request from its arrival (budget):
	// each is answered within it however slow its owner and peer are, so
	// the answer reaches the control plane inside that caller's own budget
	// for the call (fastpath_front_door_timeout_seconds), which must exceed
	// it. New takes it only when a settle's publish share, an owner's and a
	// peer's full waits and the append's time fit in it with room to spare,
	// so each call runs to its own wait, and only a publish past its share
	// or a scheduler that runs late leaves one less: such a call is no
	// evidence about whom it called. Zero bounds a request only by its own
	// context.
	AnswerWithin time.Duration
	// AppendWithin is the end of AnswerWithin a terminal keeps for its
	// drain log append and any disposition read: the calls to the owner and
	// the peer end before it.
	AppendWithin time.Duration

	// Self is this node's address, Peers the other nodes' front doors: a
	// terminal or a heartbeat whose owner this one cannot reach is sent
	// through one of them within PeerWait, which, after an owner's full
	// wait, fits in the answer budget (§4.3). Without Peers it is sent
	// through none, nor is one whose owner is Self.
	Self     string
	Peers    Peers
	PeerWait time.Duration
	// Elsewhere says whether an owner is another region's
	// (docs/design/fast-admission-regions.md, section 5). Such an owner is
	// asked once and through no peer, and one that does not answer is evidence
	// of nothing: no lease is revoked for it, and this front door does not
	// withdraw. nil: every owner is this region's.
	Elsewhere func(owner string) bool
	// Node is this node's row in the ring. Once calls to two or more owners
	// fail here within WithdrawWithin while a peer reaches them, the front
	// door withdraws and takes no new request; every ProbeEvery it tries
	// those owners again, and serves once it reaches each that is still a
	// member (§4.3, spike plan §4). Without Node it never withdraws.
	Node           States
	WithdrawWithin time.Duration
	ProbeEvery     time.Duration
	// Topics are what this node publishes to, which the front door watches.
	// While one does not take its records the front door is withdrawn too, the
	// node's owner admits nothing for a peer, and Run probes the topic every
	// ProbeEvery: no heartbeat or terminal of a hold taken then could be recorded.
	Topics []Topic
	// A lease whose owner neither this front door nor its peer has reached
	// for RevokeAfter is revoked, at most one lease a RevokeEvery; a
	// withdrawn front door revokes none (§4.3). Zero RevokeAfter revokes
	// none. HoldLife is the longest a hold lives after its lease's last
	// renewal, its life and the lease's expiry window: every hold of a
	// lease revoked ends within it.
	RevokeAfter time.Duration
	RevokeEvery time.Duration
	HoldLife    time.Duration
	// AnswerReapSnapshot puts SnapshotSeq and Snapshot in a reap's answers,
	// a terminal's and a disposition's. A router from before them passes
	// over both, but a Go client from before them refuses the answer, so the
	// load generator takes the release too. An owner's answer that a peer
	// relays (RelayTerminal) has them either way.
	AnswerReapSnapshot bool
	// AnswerDigest puts Digest, the winning full record's 32-byte SHA-256, in
	// answers that state a winner with a full record (Won with a settle or a
	// reap; Settled with outcome settled or reaped_snapshot), across every
	// wire: /owner/terminal (through Handler, which also leaves it out when
	// fd is nil), /peer/terminal (RelayTerminal), /v1/settle, /v1/refund and
	// /v1/disposition. Every reader of those answers decodes strictly and
	// refuses an unknown field, so every front door that reads an owner's or
	// a peer's answer, the load generator (which shares this Go client) and
	// the control plane must run a release that accepts Digest before this is
	// turned on. While it is off, no answer on any wire carries Digest.
	AnswerDigest bool
	// SendOrigin puts a settle's Origin, PublishBegan and PublishAcked on
	// OwnerTerminal when sending to an owner (terminalAt and RelayTerminal)
	// or a peer (terminalAt). Owners and peers decode strictly and refuse
	// unknown fields, so every front door, owner and auditor node must run
	// a release that accepts them before this is turned on. While it is
	// off, none of the three is sent on Owners.Terminal or Peers.Terminal
	// (including when a peer relays a terminal or when Owners routes in
	// process); receiving them needs no switch. Drain-log appends write the
	// three without this switch because those columns already exist.
	SendOrigin bool
	Clock      func() time.Time
}

// publishMax is the longest a settle waits for its full record's
// acknowledgement: PublishMax, or PublishWait when it is zero.
func (c Config) publishMax() time.Duration {
	if c.PublishMax == 0 {
		return c.PublishWait
	}
	return c.PublishMax
}

// Topic is one that the node publishes to; *settlelog.Log and
// *settlelog.Records are.
type Topic interface {
	// Watch has it keep whether it takes this node's records, and call changed,
	// which does not wait, each time that turns.
	Watch(changed func())
	// Lost is why it does not take them; nil while it does.
	Lost() error
	// Probe tries whether it takes them again, for as long as a record may take.
	Probe(ctx context.Context) error
}

// States sets a node's state in the ring; *ring.Node is one.
type States interface {
	SetState(ctx context.Context, state string) error
}

// FrontDoor takes a node's gateway requests.
type FrontDoor struct {
	cfg Config

	mu sync.Mutex
	// withdrawn is set while the front door is withdrawn for its owners;
	// handed is the state that Run last handed the node, which starts out
	// serving. seq numbers the reaches and failures the front door sees, so
	// their order is known whatever the clock says. unreached are the
	// owners whose calls last failed here while a peer reached them; here,
	// when a call to each owner last failed here, whatever the peer did;
	// and reachedAt, when each owner last answered, here, through a peer or
	// for one; failing, each lease's failures since its owner last
	// answered; revoked, the leases revoked, with when, and lastRevoke when
	// the last revocation ended.
	withdrawn  bool
	handed     string
	seq        uint64
	unreached  map[string]seen
	here       map[string]seen
	reachedAt  map[string]seen
	failing    map[store.LeaseRef]failure
	revoked    map[store.LeaseRef]time.Time
	lastRevoke time.Time
	// kick wakes Run for a state to hand the node or a lease to revoke.
	kick chan struct{}

	tally tally
}

// seen is when the front door saw a reach or a failure, by its clock and
// in its order.
type seen struct {
	at  time.Time
	seq uint64
}

// failure is a lease's first and last failure since its owner last
// answered.
type failure struct {
	owner       string
	first, last seen
}

// New is a front door with its configuration.
func New(cfg Config) (*FrontDoor, error) {
	if cfg.Enabled == nil || cfg.Owners == nil || cfg.Store == nil || cfg.Records == nil || cfg.Members == nil ||
		len(cfg.Key) < MinKeySize || cfg.Shards == nil || cfg.OwnerWait <= 0 || cfg.PublishWait <= 0 {
		return nil, errors.New("frontdoor: the switch, owners, a store, the record topic, the members, a key of " +
			"at least 32 bytes, the workspaces' shard counts and positive waits")
	}
	for _, k := range cfg.Accept {
		if len(k) < MinKeySize {
			return nil, errors.New("frontdoor: every key accepted is at least 32 bytes")
		}
	}
	if (cfg.Peers != nil && (cfg.Self == "" || cfg.PeerWait <= 0)) ||
		(cfg.Node != nil && (cfg.WithdrawWithin <= 0 || cfg.ProbeEvery <= 0)) ||
		(cfg.Node == nil && len(cfg.Topics) > 0) || cfg.RevokeAfter < 0 ||
		(cfg.RevokeAfter > 0 && (cfg.RevokeEvery <= 0 || cfg.HoldLife <= 0)) {
		return nil, errors.New("frontdoor: peers need this node's address and a wait, withdrawing a row, a window " +
			"and a probe interval, and revoking an interval and the holds' life")
	}
	if cfg.PublishMax != 0 && cfg.PublishMax < cfg.PublishWait {
		return nil, errors.New("frontdoor: a publish's longest wait at least its share")
	}
	if cfg.AnswerWithin < 0 || cfg.AppendWithin < 0 || (cfg.AnswerWithin > 0 && (cfg.AppendWithin <= 0 ||
		cfg.PublishWait+cfg.OwnerWait+cfg.PeerWait+cfg.AppendWithin >= cfg.AnswerWithin ||
		cfg.publishMax()+cfg.OwnerWait/2+cfg.AppendWithin >= cfg.AnswerWithin)) {
		return nil, errors.New("frontdoor: an answer budget past a publish's share, an owner's and a peer's full " +
			"waits and the drain log append's, and past a publish's longest wait, half an owner's and the append's")
	}
	if cfg.Clock == nil {
		cfg.Clock = time.Now
	}
	f := &FrontDoor{cfg: cfg, handed: store.Serving, unreached: map[string]seen{}, here: map[string]seen{}, reachedAt: map[string]seen{},
		failing: map[store.LeaseRef]failure{}, revoked: map[store.LeaseRef]time.Time{}, kick: make(chan struct{}, 1)}
	for _, t := range cfg.Topics {
		t.Watch(f.wake)
	}
	return f, nil
}

// AuthorizeOf is a gateway's authorize.
type AuthorizeOf struct {
	Workspace string
	// Request is the request's own hash, which picks its shard (§4.3).
	Request string
	// Estimate is the credit reservation the lease holds (Python's
	// _fastpath_admission sends the reservation, the edge
	// Decision.Reservation), not the authorization row's spend ceiling.
	Estimate int64
	Stream   bool
	Boot     []byte
	// OpenHeartbeat: the boot that asked declares the heartbeat at stream
	// open, so a stream's hold with no heartbeat record issued by the
	// first-heartbeat allowance is released (§4.5). It is sent only when
	// set, here and to the owner: a node from before it reads an undeclared
	// authorize as it did, and refuses a declared one, so owners take it
	// before front doors send it, and front doors before gateways.
	OpenHeartbeat bool `json:",omitempty"`
	// Ceiling is a stream's spend ceiling when above Estimate, the row's
	// estimate beside the lease's hold (owner.Admission.Ceiling); zero when
	// they are equal. It is sent only when set, in the order OpenHeartbeat
	// is: owners and front doors take it before gateways send it.
	Ceiling int64 `json:",omitempty"`
	// Admission is what the stored authorization will be held to
	// (marks.Admission), which the owner seals in the envelope. It is sent only
	// for a workspace whose settles are marked: a release from before it opens no
	// envelope that has one, so every node runs this one before the first mark,
	// and none an older one until the last envelope with one has ended.
	Admission string `json:",omitempty"`
}

// admissible says whether an authorize can carry the admission.
func admissible(admission string) bool {
	b, err := hex.DecodeString(admission)
	return admission == "" || err == nil && len(admission) == marks.AdmissionSize && hex.EncodeToString(b) == admission
}

// Authorized is an authorize's answer: Admitted with the sealed envelope,
// the hold's end of life, and the lease id that admitted it; or Busy,
// Invalid, Off or Failed.
type Authorized struct {
	Status    Status
	Envelope  string
	EndOfLife time.Time
	// Lease is the lease id that admitted the hold, read from the sealed
	// envelope so older owners need no new wire field. Production Python
	// ignores unknown fields; Go clients decode answers with
	// DisallowUnknownFields (http.go), so the load generator takes the same
	// release pin as the nodes.
	Lease string `json:",omitempty"`
}

// keys are the keys an envelope may be sealed with: the fleet's, then those
// it accepts.
func (f *FrontDoor) keys() [][]byte {
	return append([][]byte{f.cfg.Key}, f.cfg.Accept...)
}

// Enabled says whether the workspace is enabled for the fast path by the
// front door's own copy of the switch, the one Authorize asks: the edge
// asks it too, before it would admit (edge.PassWorkspaceNotEnabled).
func (f *FrontDoor) Enabled(workspace string) bool {
	return f.cfg.Enabled(workspace)
}

// Authorize sends an authorize to its shard's owner, the shard its own hash
// picks (§4.3). If that owner has no lease to take it, or cannot be reached,
// a sharded workspace tries one other shard's owner, and then is Busy
// (§4.4). The spike has no synchronous path, so an unsharded workspace is
// Busy at once. A withdrawn front door takes no new request: Busy.
func (f *FrontDoor) Authorize(ctx context.Context, a AuthorizeOf) Authorized {
	k := f.cfg.Shards(a.Workspace)
	if a.Workspace == "" || k < 1 || a.Estimate < 0 || a.Ceiling < 0 || len(a.Boot) == 0 || !admissible(a.Admission) {
		return Authorized{Status: Invalid}
	}
	if !f.cfg.Enabled(a.Workspace) {
		return Authorized{Status: Off}
	}
	if f.Withdrawn() {
		return Authorized{Status: Busy}
	}
	shard := pick(a.Request, k)
	shards := []int64{shard}
	if k > 1 {
		shards = append(shards, (shard+1)%k)
	}
	_, hops, cancelBudget := f.budget(ctx, 0)
	defer cancelBudget()
	view, _ := f.cfg.Members.View()
	for _, s := range shards {
		m, ok := view.Owner(ring.ShardKey(a.Workspace, s))
		if !ok {
			continue
		}
		if hops.Err() != nil {
			// The answer budget is spent: no other shard's owner is asked.
			break
		}
		octx, cancel, full := hop(hops, f.cfg.OwnerWait)
		got, err := f.cfg.Owners.Authorize(octx, m.Address, OwnerAuthorize{Workspace: a.Workspace, Shard: s,
			Estimate: a.Estimate, Stream: a.Stream, Boot: a.Boot, OpenHeartbeat: a.OpenHeartbeat, Ceiling: a.Ceiling,
			Admission: a.Admission})
		cancel()
		switch {
		case err == nil:
			f.reached(m.Address)
		case ctx.Err() != nil:
		case full:
			// Neither the request ended first nor the budget left the call
			// less than its wait.
			f.failedHere(m.Address)
		default:
			f.tally.short()
		}
		switch {
		case err != nil, got.Status == Busy:
		case got.Status == Admitted:
			env, err := OpenWith(f.keys(), got.Envelope)
			if err != nil {
				// An upgraded front door never answers Admitted without its
				// lease id. Because OpenWith failed, neither Auth nor Lease
				// is authenticated, so no refund can be sent to the owner;
				// the hold ends uncharged at its lease's close, as when the
				// owner cannot seal it (Local.Authorize).
				f.tally.failed(failedAdmitEnvelope)
				return Authorized{Status: Failed}
			}
			return Authorized{Status: Admitted, Envelope: got.Envelope, EndOfLife: got.EndOfLife, Lease: env.Lease}
		default:
			return Authorized{Status: got.Status}
		}
	}
	return Authorized{Status: Busy}
}

// errBudget is the cause of a context the answer budget ended.
var errBudget = errors.New("frontdoor: the answer budget is spent")

// budget is a gateway request's answer budget (AnswerWithin): answer ends
// AnswerWithin from now, and hops, which bounds the calls to owners and
// peers and a settle's publish, ends keep before it, so what follows them,
// a terminal's drain log append, has that long. Both end with ctx too, and
// without AnswerWithin only with it; either ending at the budget has
// errBudget for its cause. Its clock is the process's, as every call's own
// wait is.
func (f *FrontDoor) budget(ctx context.Context, keep time.Duration) (answer, hops context.Context,
	cancel context.CancelFunc) {
	if f.cfg.AnswerWithin <= 0 {
		return ctx, ctx, func() {}
	}
	by := time.Now().Add(f.cfg.AnswerWithin)
	answer, cancelAnswer := context.WithDeadlineCause(ctx, by, errBudget)
	hops, cancelHops := context.WithDeadlineCause(answer, by.Add(-keep), errBudget)
	return answer, hops, func() {
		cancelHops()
		cancelAnswer()
	}
}

// hop is a call to an owner or a peer: its context, its own wait under
// hops (budget), and whether the call has that whole wait. A call the
// budget leaves less, after a publish past its share (PublishMax) or behind
// a scheduler running late, is no evidence about whom it called if it does
// not answer, however it fails: the cut may have failed it as well as its
// callee. full is read from the deadline the call is given, before the
// call, so it does not race that deadline: a dial whose timeout is the
// deadline can fail before the context's own timer says the budget ended
// it.
func hop(hops context.Context, wait time.Duration) (call context.Context, cancel context.CancelFunc, full bool) {
	call, cancel = context.WithTimeout(hops, wait)
	limit, bounded := hops.Deadline()
	end, _ := call.Deadline()
	return call, cancel, !bounded || end.Before(limit)
}

// pick is the shard a request's own hash picks, of k.
func pick(request string, k int64) int64 {
	h := sha256.Sum256([]byte(request))
	return int64(binary.BigEndian.Uint64(h[:8]) % uint64(k))
}

// HeartbeatOf is a gateway's heartbeat, with the envelope it echoes.
// EchoGranted (owner.HeartbeatOf) is sent only when set, here and to the
// owner: a node from before it refuses a request carrying it, so owners
// take it before front doors, and front doors before the control plane
// sends it (docs/design/fast-admission-streams.md section 4.6). Counts and
// Endpoint, the request's token counts so far and the endpoint serving it,
// are sent both or neither. A node from before them refuses them as well, so
// they are taken, and then sent, in the same order. So are Row, Tell and
// Check: Tell asks for Hold in the answer, and Check judges the heartbeat
// against the hold's rules without logging, keeping or changing anything.
type HeartbeatOf struct {
	Envelope    string
	Row         *RowOf `json:",omitempty"`
	GatewaySeq  int64
	Hash        []byte
	Usage       int64
	Running     int64
	Echoed      time.Time
	EchoGranted bool `json:",omitempty"`
	Basis       []byte
	Counts      *record.Counts `json:",omitempty"`
	Endpoint    string         `json:",omitempty"`
	Tell        bool           `json:",omitempty"`
	Check       bool           `json:",omitempty"`
}

// Heartbeat sends a heartbeat to the owner its envelope names, through a
// peer if this front door cannot reach it. One that no owner answers gets
// Retry, which stops the stream (§4.3). A check goes to the owner alone
// (checkAt).
func (f *FrontDoor) Heartbeat(ctx context.Context, hb HeartbeatOf) HeartbeatAnswer {
	env, err := f.open(hb.Envelope, hb.Row)
	if err != nil {
		return HeartbeatAnswer{Status: Invalid}
	}
	_, hops, cancel := f.budget(ctx, 0)
	defer cancel()
	send := f.heartbeatAt
	if hb.Check {
		send = f.checkAt
	}
	got, ok := send(ctx, hops, env, OwnerHeartbeat{Lease: env.Lease, Auth: env.Auth,
		GatewaySeq: hb.GatewaySeq, Hash: hb.Hash, Usage: hb.Usage, Running: hb.Running, Echoed: hb.Echoed,
		EchoGranted: hb.EchoGranted, Basis: hb.Basis, Counts: hb.Counts, Endpoint: hb.Endpoint,
		Tell: hb.Tell, Check: hb.Check})
	if !ok {
		return HeartbeatAnswer{Status: Retry}
	}
	return got
}

// RowOf is the stored authorization that an envelope was read off, by what the
// row says of its hold beside the envelope. Only a front door can open an
// envelope, so only it can tell that one is on another request's row: it then
// answers Invalid, and asks and sends nothing.
type RowOf struct {
	// Admission is what the row says it was admitted with (marks.Admission). One
	// that was not sealed with its own is no row of this envelope's.
	Admission string
	Lease     string
	// EndOfLife is the hold's, in the microseconds that a row keeps.
	EndOfLife time.Time
	// Unmarked is a row with no mark, which says its admission alone. Its envelope
	// need have none, and is held to it if it has one, as each has that is admitted
	// where settles are marked: so a marked row's envelope is found on it too.
	Unmarked bool `json:",omitempty"`
}

// open opens an envelope whose seal holds, and which is its row's own when the
// caller names one. A router with no marks names none.
func (f *FrontDoor) open(sealed string, row *RowOf) (Envelope, error) {
	env, err := OpenWith(f.keys(), sealed)
	if err != nil || row == nil || row.Unmarked && env.Admission == "" {
		return env, err
	}
	if env.Admission == "" || row.Admission != env.Admission || !row.Unmarked && (row.Lease != env.Lease ||
		!row.EndOfLife.Equal(env.EndOfLife.Truncate(time.Microsecond))) {
		return Envelope{}, errors.New("frontdoor: an envelope on another request's row")
	}
	return env, nil
}

// DispositionOf asks for an authorization's disposition by the envelope its
// gateway echoes.
type DispositionOf struct {
	Envelope string
	Row      *RowOf `json:",omitempty"`
	// Decided has the owner that the envelope names asked first. Only the owner
	// knows a winner that the auditor has not stored yet.
	Decided bool `json:",omitempty"`
}

// DispositionAnswer is a disposition's answer: Settled with the stored
// outcome (settled, refunded, reaped_snapshot or released) and its cost
// when known; Pending when no winner or record is found; Invalid for an
// envelope whose seal does not hold; Failed when the store was not read, or
// holds what no reap can be.
type DispositionAnswer struct {
	Status    Status
	Outcome   string `json:",omitempty"`
	Cost      int64  `json:",omitempty"`
	CostKnown bool   `json:",omitempty"`
	// SnapshotSeq and Snapshot are a reap's (TerminalAnswer).
	SnapshotSeq *int64               `json:",omitempty"`
	Snapshot    *record.ReapSnapshot `json:",omitempty"`
	// Digest is the winning full record's 32-byte SHA-256 for settled and
	// reaped_snapshot, omitted unless known and Config.AnswerDigest is on.
	Digest []byte `json:",omitempty"`
}

// Disposition reads an authorization's disposition, the read a refused
// append answers from (store.Disposition), for the control plane's reaper
// of a leased stream (docs/design/fast-admission-streams.md section 6.4). It
// writes nothing, and asks no owner unless the caller has it ask: a winner the
// owner decided and the auditor has not stored yet then reads as pending, which
// the caller never takes for a refund. An owner that does not answer, or has
// nothing to tell, leaves the store's answer, and is no evidence against it.
func (f *FrontDoor) Disposition(ctx context.Context, d DispositionOf) DispositionAnswer {
	env, err := f.open(d.Envelope, d.Row)
	if err != nil {
		return DispositionAnswer{Status: Invalid}
	}
	answer, hops, cancel := f.budget(ctx, f.cfg.AppendWithin)
	defer cancel()
	if d.Decided {
		if ans, ok := f.decidedAt(hops, env); ok {
			return ans
		}
	}
	got, err := f.cfg.Store.Disposition(answer, env.Auth)
	switch {
	case err != nil:
		return DispositionAnswer{Status: Failed}
	case got.Outcome == "" || got.Outcome == string(Pending):
		return DispositionAnswer{Status: Pending}
	}
	ans := DispositionAnswer{Status: Settled, Outcome: got.Outcome, Cost: got.Cost.Int64, CostKnown: got.Cost.Valid}
	ans.SnapshotSeq, ans.Snapshot = f.reapSnapshot(got)
	ans.Digest = f.answerDigest(got)
	if ans.Validate() != nil {
		return DispositionAnswer{Status: Failed}
	}
	return ans
}

// dispositions are the outcomes a disposition tells of a winner's kinds.
var dispositions = map[record.Kind]string{record.Settle: outcomeSettled, record.Refund: "refunded",
	record.Reap: outcomeReapedSnapshot, record.Release: "released"}

// decidedAt is the disposition of an authorization whose owner says that it
// decided it, within the owner's wait and hops.
func (f *FrontDoor) decidedAt(hops context.Context, env Envelope) (DispositionAnswer, bool) {
	octx, cancel, _ := hop(hops, f.cfg.OwnerWait)
	defer cancel()
	got, err := f.cfg.Owners.Decided(octx, env.Owner, OwnerDecided{Lease: env.Lease, Auth: env.Auth})
	if err != nil || got.Validate() != nil || got.Status != Won || dispositions[got.Kind] == "" {
		return DispositionAnswer{}, false
	}
	ans := DispositionAnswer{Status: Settled, Outcome: dispositions[got.Kind], Cost: got.Charge, CostKnown: true}
	if f.cfg.AnswerReapSnapshot && got.Kind == record.Reap {
		ans.SnapshotSeq, ans.Snapshot = got.SnapshotSeq, got.Snapshot
	}
	if f.cfg.AnswerDigest {
		ans.Digest = got.Digest
	}
	return ans, ans.Validate() == nil
}

// SettleOf is a gateway's settle: the envelope it echoes, its charge, its
// full record, and its money fields, which a drain-log row carries (§4.13).
type SettleOf struct {
	Envelope string
	Row      *RowOf `json:",omitempty"`
	Charge   int64
	Full     []byte
	Money    []byte
	// Origin names the route, wire or worker that sent the settle
	// (record.ValidOrigin). Empty is allowed; an invalid value is Invalid.
	Origin string `json:",omitempty"`
	// Endpoint is sent only for a second-marked open row whose settle names an
	// endpoint the catalog no longer lists, so the owner can check it against
	// the endpoint its open hold's heartbeats named. Empty is allowed; any
	// non-empty valid UTF-8 string within the wire body limit is accepted, and
	// invalid UTF-8 is Invalid. On /v1/settle a body with any Endpoint token
	// that is neither null nor a strict JSON string is refused once it has
	// decoded (checkBody).
	Endpoint string `json:",omitempty"`
}

// RefundOf is a gateway's refund, with the envelope it echoes and its money
// fields.
type RefundOf struct {
	Envelope string
	Row      *RowOf `json:",omitempty"`
	Money    []byte
}

// TerminalAnswer is a terminal's answer: Won with the winner's kind and
// charge, Recorded, Settled with the authorization's disposition, Failed or
// Invalid.
type TerminalAnswer struct {
	Status Status
	Kind   record.Kind
	Charge int64
	// Outcome and Cost are a disposition's (store.Disposition); CostKnown
	// is false when it has no cost.
	Outcome   string
	Cost      int64
	CostKnown bool
	// SnapshotSeq is the owner's sequence of the heartbeat a reap charged
	// at, 0 if the request never had one and was charged nothing, and
	// Snapshot that heartbeat's counts, endpoint and charge. Without them a
	// reap's answer does not say which (Config.AnswerReapSnapshot).
	SnapshotSeq *int64               `json:",omitempty"`
	Snapshot    *record.ReapSnapshot `json:",omitempty"`
	// Digest is the winning full record's 32-byte SHA-256 for a Won settle or
	// reap, or a Settled disposition with outcome settled or reaped_snapshot;
	// omitted unless known and Config.AnswerDigest is on.
	Digest []byte `json:",omitempty"`
	// Unpublished is of a settle that Failed since its full record was not
	// acknowledged in time: this front door asked no owner and no drain. The
	// record can still land, and its readers take it once. Another front door
	// may publish it, so its caller asks the next.
	Unpublished bool `json:",omitempty"`
}

// Settle records a settle (§4.5, §4.9): its full record is published to the
// record topic first, and only once that is acknowledged is the settle sent
// to its owner, or to the drain log, with the full record's digest.
func (f *FrontDoor) Settle(ctx context.Context, s SettleOf) TerminalAnswer {
	ans, _ := f.settle(ctx, s, true)
	return ans
}

// SettleByOwner is Settle for a caller that has another way to settle: the
// edge, which passes what is not decided here to the control plane
// (docs/design/fast-admission-terminals.md, section 5.1). It asks the owner
// directly, never a peer, and writes nothing in the drain log. Where Settle
// would ask a peer or write the drain log, it answers Failed and the cause,
// and the control plane's own call of the same settle takes over.
func (f *FrontDoor) SettleByOwner(ctx context.Context, s SettleOf) (ans TerminalAnswer, cause string) {
	return f.settle(ctx, s, false)
}

// settle is Settle, and with drain false SettleByOwner.
func (f *FrontDoor) settle(ctx context.Context, s SettleOf, drain bool) (TerminalAnswer, string) {
	env, err := f.open(s.Envelope, s.Row)
	if err != nil || s.Charge < 0 || len(s.Full) == 0 || len(s.Money) == 0 ||
		(s.Origin != "" && !record.ValidOrigin(s.Origin)) ||
		(s.Endpoint != "" && !utf8.ValidString(s.Endpoint)) {
		return TerminalAnswer{Status: Invalid}, ""
	}
	// The publish may outlive the request: it publishes its own copy.
	full := slices.Clone(s.Full)
	digest := sha256.Sum256(full)
	// The publish is waited for up to PublishMax. Within its share,
	// PublishWait, which New fits in the budget ahead of the owner's and
	// the peer's waits, they keep theirs; past it, they have what is left,
	// more than half an owner's wait, and a call left less than its wait is
	// no evidence (hop). The settle goes to its owner or the drain log only
	// once the full record is acknowledged (§4.9).
	answer, hops, cancelBudget := f.budget(ctx, f.cfg.AppendWithin)
	defer cancelBudget()
	pctx, cancel := context.WithTimeout(hops, f.cfg.publishMax())
	began := time.Now()
	pubBegan := f.cfg.Clock().UTC()
	_, err = f.cfg.Records.Publish(env.Auth, settlelog.FullRecord, s.Origin, full).Wait(pctx)
	pubAcked := f.cfg.Clock().UTC()
	took, waitEnded := time.Since(began), pctx.Err() != nil
	cancel()
	switch {
	case err == nil:
		f.tally.published(took, took > f.cfg.PublishWait)
	case ctx.Err() != nil:
		f.tally.failed(failedGone)
		return TerminalAnswer{Status: Failed}, ""
	case waitEnded:
		f.tally.failed(failedPublishTimeout)
		return TerminalAnswer{Status: Failed, Unpublished: true}, ""
	default:
		f.tally.failed(failedPublishError)
		return TerminalAnswer{Status: Failed, Unpublished: true}, ""
	}
	if (record.SettleOrigin{PublishBegan: pubBegan, PublishAcked: pubAcked}).Validate() != nil {
		pubBegan, pubAcked = time.Time{}, time.Time{}
	}
	req := OwnerTerminal{Lease: env.Lease, Auth: env.Auth, Kind: record.Settle, Charge: s.Charge, Digest: digest[:],
		Origin: s.Origin, PublishBegan: pubBegan, PublishAcked: pubAcked, Endpoint: s.Endpoint}
	if !drain {
		return f.decided(ctx, hops, env, req, false)
	}
	return f.terminal(ctx, answer, hops, env, req, rowID(req, s.Money), s.Money), ""
}

// rowID names a terminal's drain-log row by all it states, its kind, charge,
// full record's digest and money fields: a retry of it, through this front
// door or another, finds its row, and another terminal for the hold makes
// its own (§4.5).
func rowID(req OwnerTerminal, money []byte) string {
	h := sha256.New()
	for _, part := range [][]byte{[]byte(req.Kind), binary.BigEndian.AppendUint64(nil, uint64(req.Charge)), req.Digest,
		money} {
		h.Write(binary.BigEndian.AppendUint64(nil, uint64(len(part))))
		h.Write(part)
	}
	return string(req.Kind) + "-" + hex.EncodeToString(h.Sum(nil)[:16])
}

// Refund records a refund (§4.5).
func (f *FrontDoor) Refund(ctx context.Context, r RefundOf) TerminalAnswer {
	env, err := f.open(r.Envelope, r.Row)
	if err != nil || len(r.Money) == 0 {
		return TerminalAnswer{Status: Invalid}
	}
	req := OwnerTerminal{Lease: env.Lease, Auth: env.Auth, Kind: record.Refund}
	answer, hops, cancel := f.budget(ctx, f.cfg.AppendWithin)
	defer cancel()
	return f.terminal(ctx, answer, hops, env, req, rowID(req, r.Money), r.Money)
}

// terminal sends a terminal to the owner its envelope names, through a peer
// if this front door cannot reach it, the calls ending with hops. If no
// owner answers, or the owner answers that it may never publish it, the
// terminal goes to the lease's drain log at once, under the row ID given
// and with the cause terminalAt names, the append ending with answer
// (budget).
func (f *FrontDoor) terminal(ctx, answer, hops context.Context, env Envelope, req OwnerTerminal, recordID string,
	money []byte) TerminalAnswer {
	ans, cause := f.decided(ctx, hops, env, req, true)
	if cause == "" {
		return ans
	}
	if ctx.Err() != nil {
		// The gateway stopped waiting: it retries.
		f.tally.failed(failedGone)
		return TerminalAnswer{Status: Failed}
	}
	return f.appendTerminal(answer, env, req, recordID, money, cause)
}

// decided is the answer of the owner that a terminal's envelope names, or
// Failed and the cause when none decides it: one not reached, or one that
// may never publish it. With allowPeer false, only the owner is asked directly.
func (f *FrontDoor) decided(ctx, hops context.Context, env Envelope, req OwnerTerminal, allowPeer bool) (TerminalAnswer, string) {
	got, cause := f.terminalAt(ctx, hops, env, req, allowPeer)
	switch {
	case cause != "":
		return TerminalAnswer{Status: Failed}, cause
	case got.Status == PastCutoff:
		return TerminalAnswer{Status: Failed}, "past_cutoff"
	case got.Status == Won:
		ans := TerminalAnswer{Status: Won, Kind: got.Kind, Charge: got.Charge}
		if f.cfg.AnswerReapSnapshot && got.Kind == record.Reap {
			ans.SnapshotSeq, ans.Snapshot = got.SnapshotSeq, got.Snapshot
		}
		if f.cfg.AnswerDigest && (got.Kind == record.Settle || got.Kind == record.Reap) {
			ans.Digest = got.Digest
		}
		if ans.Validate() != nil {
			f.tally.failed(failedOwner)
			return TerminalAnswer{Status: Failed}, ""
		}
		return ans, ""
	default:
		if got.Status == Failed {
			f.tally.failed(failedOwner)
		}
		return TerminalAnswer{Status: got.Status}, ""
	}
}

// appendTerminal appends a terminal to its lease's drain log, with the
// hold's estimate its envelope carries, so a charge above it raises the
// lease's allocation in the same transaction for the authorization's first
// row (§4.2). The terminal is then Recorded: the lease's order decides it.
// A closed lease refuses the append, and the authorization's disposition
// answers. An append that finds an earlier row of the authorization is
// Settled once its winner's record is written, and Recorded until then or if
// that read fails.
func (f *FrontDoor) appendTerminal(ctx context.Context, env Envelope, req OwnerTerminal, recordID string,
	money []byte, cause string) TerminalAnswer {
	if req.Endpoint != "" {
		// A settle carrying Endpoint (a second-marked open row whose settle
		// names an endpoint the catalog no longer lists) is decided by its
		// owner alone and never appended to the drain log, because the drain
		// log does not carry Endpoint and neither adoption nor the auditor
		// can check it against the hold's heartbeats. Consequence: a hold
		// whose owner never decides its settle ends as its lease decides it
		// without one (reaped at its last acknowledged heartbeat, or
		// released), which its row reads as any marked row's, so in that rare
		// case part of a charge can be lost and never a wrong one taken.
		f.tally.failed(failedOwner)
		return TerminalAnswer{Status: Failed}
	}
	got, err := f.cfg.Store.Append(ctx, store.DrainTerminal{Ref: store.LeaseRef{Workspace: env.Workspace,
		LeaseID: env.Lease}, AuthorizationID: env.Auth, RecordID: recordID, Kind: string(req.Kind),
		Charge: req.Charge, Estimate: env.Estimate, Digest: req.Digest, Money: money, Cause: cause,
		Origin: req.Origin, PublishBegan: req.PublishBegan, PublishAcked: req.PublishAcked})
	switch {
	case err != nil:
		f.tally.failed(failedAppend)
		return TerminalAnswer{Status: Failed}
	case got.Refused != "":
		d, err := f.cfg.Store.Disposition(ctx, env.Auth)
		if ans, ok := f.settledAs(d); err == nil && ok {
			return ans
		}
		f.tally.failed(failedDisposition)
		return TerminalAnswer{Status: Failed}
	case got.HadRow:
		d, err := f.cfg.Store.WrittenDisposition(ctx, env.Auth)
		if ans, ok := f.settledAs(d); err == nil && ok && d.Outcome != string(Pending) {
			return ans
		}
	}
	return TerminalAnswer{Status: Recorded}
}

// settledAs is the answer d gives a terminal, and whether it is a valid one.
func (f *FrontDoor) settledAs(d store.Disposition) (TerminalAnswer, bool) {
	ans := TerminalAnswer{Status: Settled, Outcome: d.Outcome, Cost: d.Cost.Int64, CostKnown: d.Cost.Valid}
	ans.SnapshotSeq, ans.Snapshot = f.reapSnapshot(d)
	ans.Digest = f.answerDigest(d)
	return ans, ans.Validate() == nil
}

// reapSnapshot is what a disposition's answer says of the heartbeat a reap
// charged at, which is nothing unless Config.AnswerReapSnapshot.
func (f *FrontDoor) reapSnapshot(d store.Disposition) (*int64, *record.ReapSnapshot) {
	if !f.cfg.AnswerReapSnapshot || d.Outcome != outcomeReapedSnapshot {
		return nil, nil
	}
	var seq *int64
	if d.SnapshotSeq.Valid {
		seq = &d.SnapshotSeq.Int64
	}
	return seq, d.Snapshot
}

// answerDigest is the winning full record's SHA-256 a disposition's answer
// carries: none unless Config.AnswerDigest is on and the outcome has one.
func (f *FrontDoor) answerDigest(d store.Disposition) []byte {
	if !f.cfg.AnswerDigest || (d.Outcome != outcomeSettled && d.Outcome != outcomeReapedSnapshot) {
		return nil
	}
	return d.Digest
}
