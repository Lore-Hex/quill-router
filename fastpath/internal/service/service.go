// Package service runs one process of the spike (spike plan §2): an
// admission node's front door and owner, an auditor member, or both, over
// Spanner and Pub/Sub, until its context ends.
//
// The store's configuration is the one source of the times every part must
// agree on: the expiry window, the skew allowance, a hold's longest life and
// the reaper's grace. Run sets the owner's, the front door's and the
// auditor's from it.
package service

import (
	"cmp"
	"context"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"cloud.google.com/go/pubsub/v2"
	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/keepalive"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/edge"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/gwstate"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/ring"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// Config is a process's.
type Config struct {
	// Admission runs the node's front door and owner, which the design runs
	// together on every admission node (§4.1); Auditor runs an auditor
	// member. The spike runs auditor members as processes of their own, so
	// that they can be stopped alone.
	Admission bool
	Auditor   bool

	// Address is the admission node's host and port, as the ring and the
	// other nodes reach it. Listener, when set, is where it serves, and Run
	// closes it however Run returns; without it, it listens at Address.
	Address  string
	Listener net.Listener
	// Region is the settle log's region: the owner's shard keys carry it,
	// and the ticker ticks its leases.
	Region string
	// RegionRange is the address range of the region's nodes: a node sees
	// the members in it alone (ring.Cell), and one whose own address is not
	// in it does not start. The zero range sees every member.
	RegionRange netip.Prefix
	// Key is the fleet's envelope key, which the node seals with; AcceptKeys
	// are the keys it also verifies with, a rotation's other key
	// (docs/design/fast-admission-production-rollout.md, W6).
	Key        []byte
	AcceptKeys [][]byte
	// Shards is every workspace's shard count K (§4.3).
	Shards int64

	// The settle log's topic, the record topic, and the auditor's
	// subscriptions to each.
	SettleTopic, RecordTopic               string
	SettleSubscription, RecordSubscription string
	// SettleHedge is how long a settle log publish call may go unanswered
	// before its batch is sent again beside it (settlelog.Settings.Hedge);
	// zero sends each batch once.
	SettleHedge time.Duration
	// MaxOutstanding sets MaxOutstandingMessages on each subscription, bounding
	// only unacknowledged, unexpired messages inside the client library;
	// messages retained past maxExtension are not counted against it.
	MaxOutstanding int

	// Store's times are the ones every part agrees on.
	Store store.Config
	// SpannerKeepaliveTimeout is how long a Spanner gRPC connection waits for
	// a keepalive ping reply (and Linux TCP_USER_TIMEOUT on the socket) before
	// closing, paired with SpannerKeepaliveTime (120s); 0 leaves
	// spanner.NewClient at its own defaults.
	SpannerKeepaliveTimeout time.Duration
	// Switch is how often a node reads the fast path's switch, which
	// workspaces it may admit for (switch.go).
	Switch time.Duration
	// SwitchAttempt bounds the first try of each switch read inside its
	// budget, with one retry under the rest of the budget on a timeout; 0
	// tries once.
	SwitchAttempt time.Duration
	// Ring is how often a node writes its row and a front door reads the
	// members.
	Ring time.Duration

	// Edge is the edge's (docs/design/fast-admission-enclave-direct.md,
	// E1): Address empty runs none.
	Edge EdgeConfig

	// The parts' own settings. Run fills in what joins them: the store, the
	// logs, the ring, the clock, and the times Store holds.
	Owner     owner.Config
	FrontDoor frontdoor.Config
	Runtime   auditor.Config
	Ticker    auditor.TickerConfig
	Pending   auditor.PendingConfig
	// FleetAudit runs the fleet audit (auditor.Fleet,
	// docs/design/fast-admission-widening.md §7) on the admission node,
	// which audits while it owns the ring key auditor.FleetKey; off, the
	// default, it audits nothing. Fleet is its settings.
	FleetAudit bool
	Fleet      auditor.FleetConfig
	// CompareRecords runs the record comparer (auditor.Comparer,
	// docs/design/fast-admission-terminals.md section 8, step 7) on the
	// admission node while it owns the ring key auditor.CompareKey; a process
	// without one runs none. On by default: a settle with no full record is
	// only counted. Compare is its settings.
	CompareRecords bool
	Compare        auditor.CompareConfig
	// WriteSettles has an auditor member's pending work write the rows of the
	// settles whose authorization is marked
	// (docs/design/fast-admission-terminals.md section 8, step 8), opening
	// their envelopes with Key and AcceptKeys; off, the default, every
	// settle's are Python's. Every auditor member needs it before the first
	// authorization is marked, until the last one is settled.
	WriteSettles bool

	// Alert tells a person what the auditor finds that needs one; nil logs
	// it.
	Alert func(subject, what string)
	// Stopping bounds how long an HTTP server waits for its requests when
	// the process stops. It is past the balancer's timeout of the edge's
	// routes (24 s, infra/control_lb_url_map.tf), so that a request the edge
	// has passed on gets its answer.
	Stopping time.Duration
	// HandOff is how long a stopping admission node's owner has to hand its
	// leases off (§4.2, spike plan K2): it lists each lease's open holds in
	// hand-off records and marks the lease draining, and a lease it has not
	// handed off by then drains by time. Zero hands nothing off.
	HandOff time.Duration
	// Leave, once it is closed or sent on, marks the admission node leaving
	// (spike plan §4, K3): front doors send it no new requests, and its
	// owner retires, taking nothing new and serving the holds of the
	// leases it has, each of which ends once its holds have. A stopping
	// node leaves too.
	Leave <-chan struct{}
	// ClockOffset is added to the owner's clock readings: the fault
	// injector's offset of an owner's clock (spike plan K6), zero for a true
	// one. The front door reads its clock only for spans of time, which an
	// offset leaves as they were, and an auditor's parts keep a true clock.
	ClockOffset time.Duration
	// Exit, when set, ends the process with a code: a part's failure that
	// has not let the process exit within FailStop calls it with 1. The
	// command sets os.Exit; nil leaves the process to its parts.
	Exit func(code int)

	// failStop, when set, is FailStop for a test; startDeadline, startStall
	// and warmStall are StartDeadline, StartStall and WarmStall.
	failStop, startDeadline, startStall, warmStall time.Duration
	// warm, when set, warms the Spanner client's session in place of the
	// store's WarmSession, for a test.
	warm func() error
	// ringStore, when set, is the ring's store, the membership's, for a
	// test.
	ringStore ring.Membership
	// edgeMade, when set, is given the edge once it is made: the tests'
	// view of it.
	edgeMade func(*edge.Edge)
	// edgeLinesWaited, when set, runs as start's wait for the edge's start
	// lines ends, before start looks at its contexts again: a test's stop
	// at that moment.
	edgeLinesWaited func()
	// listen, when set, is admission's net.Listen for a node with no
	// Listener: a test's slow listen.
	listen func(network, address string) (net.Listener, error)
	// edgeClock, when set, is the edge's clock (time.Now otherwise): the
	// tests' clock ahead of the emulator's.
	edgeClock func() time.Time
	// edgeDial, when set, is the dialer wrapped by the edge's transport,
	// for a test.
	edgeDial func(context.Context, string, string) (net.Conn, error)
	// ownerClock and auditorClock, when set, are the owner's clock and the
	// auditor's, its ticker's too (time.Now otherwise): a test's, which makes
	// a stream's reap or a lease's end come when the test says.
	ownerClock, auditorClock func() time.Time
	// ownerTransport, when set, wraps the front door's HTTP transport to
	// other nodes' owners and peers, for a test.
	ownerTransport func(http.RoundTripper) http.RoundTripper
	// frontDoorClock, when set, is the front door's clock (time.Now otherwise).
	frontDoorClock func() time.Time
	// booksAt, when set, overrides the time whose windows WriteSettles uses for
	// key usage (Spanner's current time otherwise).
	booksAt func(now time.Time) time.Time
}

// Defaults is the spike's configuration, but for what a deployment names:
// the address, the region, the key, the topics and subscriptions.
func Defaults() Config {
	maxLife := 2*time.Hour + 20*time.Minute
	return Config{
		Shards:         1,
		MaxOutstanding: 1000,
		// Half the front door's owner wait (500 ms), so a hedge's answer can
		// still reach a heartbeat inside it; a call held past it is the
		// tail, not the norm (2026-11-16: most settle log calls took under
		// 30 ms while a few were held to the 5 s deadline).
		SettleHedge: 250 * time.Millisecond,
		Store: store.Config{LiveFor: 3 * time.Second, Window: 30 * time.Second, Skew: 2 * time.Second,
			PublishDeadline: 5 * time.Second, MaxLife: maxLife, Grace: time.Minute, Allowance: 1 << 50,
			// Tiers 2 and 1 have no allowance, so take no lease, until a
			// deployment sets theirs (docs/design/fast-admission-widening.md,
			// (b)).
			AllowanceTier2: 0, AllowanceTier1: 0, RequiredTier: 1},
		// Five seconds sets Linux TCP_USER_TIMEOUT on each Spanner connection
		// (down from gRPC's 20 s default) and bounds keepalive ping ACK waits,
		// while keeping Spanner's own 120 s ping interval.
		SpannerKeepaliveTimeout: 5 * time.Second,
		Ring:                    time.Second,
		Switch:                  time.Second,
		// Half of Switch (1 s): well above healthy Spanner read latency (about
		// 30 ms, p99 under 140 ms), leaving 500 ms for one retry on another
		// channel if the first try stalls.
		SwitchAttempt: 500 * time.Millisecond,
		// BootWait is 2 s; 500 ms for the first boot read try leaves 1.5 s for
		// a retry, and a retry that answers in about 30 ms finishes around
		// 530 ms, under SlowAtEdge (1 s) and with about 970 ms of DecideBudget
		// (1.5 s) left.
		Edge: EdgeConfig{BootWait: edge.DefaultBootWait, BootAttempt: 500 * time.Millisecond},
		Owner: owner.Config{AnswerWait: 5 * time.Second, HeartbeatEvery: 30 * time.Second, RenewEvery: 5 * time.Second,
			KeyStatus: 1, TopUps: owner.TopUps{LowWater: 1000, Cooldown: time.Second, Horizon: time.Minute, Min: 10_000,
				Max: 10_000_000, IdleAfter: 10 * time.Minute, MaxLife: time.Hour},
			// The authorize-to-heartbeat latency, the provider's out of it:
			// a declared stream's first heartbeat is sent at its opening.
			FirstHeartbeat: 10 * time.Second,
			// The control plane's figures for the same stream: the
			// reservation's life (GATEWAY_RESERVATION_TTL_SECONDS) and a
			// heartbeat's renewal (heartbeat_grace_seconds)
			// (docs/design/fast-admission-streams.md section 4.6 item 4).
			StreamReap: owner.StreamReap{AfterAdmission: 2 * time.Hour, AfterHeartbeat: 300 * time.Second},
			// Increment 2b: every member reads a record's reap deadline
			// since increment 2, so the owner states it, and the auditor
			// that drains a lease honors the floor too
			// (docs/runbooks/fastpath-deploy.md, "A record field the
			// auditors must read first"; this release is pinned only once
			// every member runs increment 2's).
			RecordReapFloor: true,
			// The stream ceiling's PR 3: every member reads a record's
			// ceiling since PR 2 (#2355), so a stream admitted with one
			// runs to it and its records state it
			// (docs/design/fast-admission-streams.md section 12.4; pinned
			// as RecordReapFloor was). No gateway sends a ceiling until
			// PR 4, so no hold has one until then.
			RecordCeiling: true,
			// A heartbeat's counts and endpoint, and a reap's answer with
			// them (AnswerReapSnapshot, below): every auditor reads them
			// since 0a9419f01, and this release is pinned only once every
			// member runs that one or later, as for RecordReapFloor. No
			// gateway sends them until TR_FASTPATH_HEARTBEAT_FIELDS is on.
			RecordFullHeartbeat: true,
			// A settle's origin and its full record's publish interval
			// (SendOrigin, below), kept in its settle record: every auditor,
			// owner and front door reads them since the release of #3661,
			// and this one is pinned only once every member runs that one
			// or later, as for RecordReapFloor.
			RecordOrigin: true,
			// Shadow mode for closing a starved shard's leases
			// (docs/design/billing-503-reduction-2026-11.md, option A):
			// each starved shard is logged, nothing is closed. -starved-leases
			// close turns it on once the lines are read.
			StarvedLeases: owner.StarvedLog},
		// The control plane gives a call to a front door 1.5 s
		// (fastpath_front_door_timeout_seconds), the connection's 0.25 s
		// included, so the front door answers within 1.2 s, in which a
		// settle's publish (0.25 s), an owner's full wait (0.5 s), a peer's
		// (0.25 s, a relay to an owner the peer reaches) and the drain log
		// append's 0.15 s all fit, with 50 ms to spare; an authorize's two
		// owners fit too (2026-11-02: an owner past its second, then a
		// peer's 0.8 s, answered after the control plane had stopped
		// waiting). A publish may run past its share to 0.7 s
		// (PublishMax), taking the spare and the peer's wait, and past
		// 0.55 s the owner's, which keeps at least 0.35 s, past the
		// owner's own 0.25 s settle log hedge (SettleHedge); a call left
		// less than its wait is no evidence (2026-11-23: the record
		// topic's tail passed 0.25 s for minutes at a time, and each such
		// settle was answered Failed though its publish succeeded and its
		// owner answered in milliseconds).
		FrontDoor: frontdoor.Config{OwnerWait: 500 * time.Millisecond, PublishWait: 250 * time.Millisecond,
			PublishMax: 700 * time.Millisecond, PeerWait: 250 * time.Millisecond,
			AnswerWithin: 1200 * time.Millisecond, AppendWithin: 150 * time.Millisecond,
			WithdrawWithin: 5 * time.Second, ProbeEvery: 2 * time.Second, RevokeAfter: 15 * time.Second,
			RevokeEvery: time.Second, AnswerReapSnapshot: true,
			// The winning record's digest in an answer, and a settle's origin
			// and publish interval to its owner: read by every front door,
			// owner and control plane, the settle drain among them, since
			// #3661's release (docs/runbooks/fastpath-deploy.md).
			AnswerDigest: true, SendOrigin: true},
		Runtime: auditor.Config{CommitEvery: time.Second, MaxBatch: 100, Retry: time.Second, ForgetAfter: 10 * time.Minute,
			Wait: 5 * time.Second, DrainOverdue: 10 * time.Minute,
			// A stream that its gateway left is over in the lease two hours
			// after its admission (StreamReap), so the lease may close then.
			// Its row's reservation expires at the hold's longest life, 20
			// minutes later, plus a margin of five (gwauth's
			// heartbeatMarkExpiryMargin), and the reaper runs every five.
			// (2027-01-02: at ten minutes each such stream told a person.)
			RetireOverdue: 45 * time.Minute},
		Ticker: auditor.TickerConfig{Every: time.Second, Limit: 100, Wait: 5 * time.Second},
		Pending: auditor.PendingConfig{Every: 5 * time.Second, Limit: 100, Wait: 5 * time.Second, Overdue: 10 * time.Minute,
			Workers: auditor.DefaultPendingWorkers, DropEvery: auditor.DefaultDropEvery},
		// The fleet audit's figures (docs/design/fast-admission-widening.md
		// §7): a pass an hour, its line written as it begins and every 30
		// minutes as it goes, so no line for 90 minutes is an audit stopped,
		// not a slow pass; a new owner begins within a minute of the ring's
		// change; switches changed within 26 hours; at most five workspaces
		// a second, ten seconds each, and ten for each read of its leases'
		// winners; a leased workspace unaudited for three hours told, and any
		// whose checks failed at every try for as long.
		Fleet: auditor.FleetConfig{Every: time.Hour, Check: time.Minute, Progress: 30 * time.Minute,
			Within: 26 * time.Hour, Rate: 5, Deadline: 10 * time.Second, Stale: 3 * time.Hour},
		// The record comparer's defaults (step 7): ten-minute windows read ten
		// minutes after they end, checked every minute, from an hour behind
		// the newest ready window, 100 packs a page, 100 keys a batched read,
		// 200 packs and settles a second, 15 seconds per store call.
		CompareRecords: true,
		Compare: auditor.CompareConfig{Window: 10 * time.Minute, Delay: 10 * time.Minute, Check: time.Minute,
			Lookback: time.Hour, PageSize: 100, BatchSize: 100, Rate: 200, Deadline: auditor.StoreDeadline},
		Stopping: defaultStopping,
		HandOff:  10 * time.Second,
	}
}

// Clients are the process's connections: to the spike's database, and to
// Pub/Sub in its project.
type Clients struct {
	Spanner *spanner.Client
	PubSub  *pubsub.Client
}

// EdgeConfig is the edge's: where it listens for the enclave's
// control-plane calls (Listener, when set, else Address), Python's
// internal surface it passes them to, the internal token the enclave
// sends, as Python holds it, and how long a boot read may take before the
// verdict is unread (edge.Config).
type EdgeConfig struct {
	Address     string
	Listener    net.Listener
	Upstream    string
	Token       string
	BootWait    time.Duration
	BootAttempt time.Duration
	// The routing snapshot the edge polls (edge.SnapshotConfig, E2): its URL
	// on the upstream, empty for none; the manifest keys' Ed25519 public keys
	// in unpadded base64url and their kids, each a comma-separated list in
	// the same order (two during a rotation); and the plane it is signed
	// for, as cloud/region. Shadow runs the comparator against it.
	SnapshotURL, SnapshotPublicKey, SnapshotKid, SnapshotPlane string
	Shadow                                                     bool
	// PolicyURL is the edge policy the edge polls (edge.PolicyConfig, E2
	// G8) on the upstream, empty for none. It is signed with the routing
	// snapshot's key for the same plane, so it takes SnapshotPublicKey,
	// SnapshotKid and SnapshotPlane.
	PolicyURL string
	// DecideShadow runs the full-response shadow (edge.DecideShadowConfig,
	// E2 G10): the decide pipeline over each authorize the edge passes on,
	// compared with Python's answer and rows, logging counts alone. It needs
	// SnapshotURL and PolicyURL. Off (the default), the key and workspace
	// cache and the decide copy are never made.
	DecideShadow bool
	// Decide runs the decide path (edge.DecideConfig, E2 G11): the edge
	// admits the authorizes it decides through the node's front door,
	// inserts their rows and answers them. It needs SnapshotURL and
	// PolicyURL. Off (the default), the edge answers nothing.
	Decide bool
	// DecideCacheWait is the decide path's read-through
	// (edge.DecideConfig.CacheWait): how long a request whose cached key or
	// credit entry is cold or stale waits for the read that fills it, 0 to
	// edge.MaxCacheWait. 0, the default, waits for none. It needs Decide.
	DecideCacheWait time.Duration
}

func (c Config) valid() error {
	switch {
	case c.Edge.Address != "" && (c.Edge.Upstream == "" || c.Edge.Token == ""):
		return errors.New("service: an edge needs its upstream and the internal token")
	case c.Edge.SnapshotURL != "" && c.Edge.Address == "":
		return errors.New("service: the routing snapshot is the edge's, which needs its address")
	case c.Edge.Shadow && c.Edge.SnapshotURL == "":
		return errors.New("service: the edge's shadow compares against a routing snapshot, which needs its URL")
	case c.Edge.SnapshotURL != "" && (c.Edge.SnapshotPublicKey == "" || c.Edge.SnapshotKid == "" ||
		c.Edge.SnapshotPlane == ""):
		return errors.New("service: the routing snapshot needs its public key, kid and plane")
	case c.Edge.PolicyURL != "" && c.Edge.Address == "":
		return errors.New("service: the edge policy is the edge's, which needs its address")
	case c.Edge.PolicyURL != "" && (c.Edge.SnapshotPublicKey == "" || c.Edge.SnapshotKid == "" ||
		c.Edge.SnapshotPlane == ""):
		return errors.New("service: the edge policy needs the routing snapshot's public key, kid and plane")
	case (c.Edge.DecideShadow || c.Edge.Decide) && (c.Edge.SnapshotURL == "" || c.Edge.PolicyURL == ""):
		return errors.New("service: the edge's decide shadow and decide path decide from the routing snapshot and " +
			"the edge policy, which need their URLs")
	case c.Edge.DecideCacheWait < 0 || c.Edge.DecideCacheWait > edge.MaxCacheWait:
		return fmt.Errorf("service: the edge's decide cache wait is 0 to %v", edge.MaxCacheWait)
	case c.Edge.DecideCacheWait > 0 && !c.Edge.Decide:
		return errors.New("service: the edge's decide cache wait is the decide path's, which needs -edge-decide")
	case c.Edge.Address != "" && !c.Admission:
		// The edge leaves with the admission node, whose Leave it follows; a
		// process without one would answer the balancer serving for ever.
		return errors.New("service: an edge runs beside an admission node")
	case c.FleetAudit && !c.Admission:
		// The key's owner is one of the members that take leases.
		return errors.New("service: the fleet audit runs on an admission node, of which the ring picks its owner")
	case c.WriteSettles && (!c.Auditor || len(c.Key) < frontdoor.MinKeySize):
		return errors.New("service: settles' rows are written by an auditor member, which needs the fleet's envelope key")
	case !c.Admission && !c.Auditor:
		return errors.New("service: a process runs an admission node, an auditor member, or both")
	case c.Address == "":
		return errors.New("service: a process needs its address, an admission node's host and port as other nodes " +
			"reach it, or the name of an auditor member's own row")
	case c.Admission && (len(c.Key) < frontdoor.MinKeySize || c.Shards < 1):
		return errors.New("service: an admission node needs a key of at least 32 bytes and a shard count")
	case c.Region == "" || c.SettleTopic == "" || c.RecordTopic == "":
		return errors.New("service: a process needs its region, the settle log's topic and the record topic")
	case c.Auditor && (c.SettleSubscription == "" || c.RecordSubscription == ""):
		return errors.New("service: an auditor member needs its subscriptions to the settle log and the record topic")
	case c.MaxOutstanding < 1 || c.Ring <= 0 || c.Switch <= 0 || c.Stopping <= 0 || c.HandOff < 0:
		return errors.New("service: a positive subscription bound, ring interval and stopping time, and a hand-off time")
	}
	if err := CheckRange(c); err != nil {
		return err
	}
	return CheckSpanner(c)
}

// CheckRange says what is wrong with the region's address range, nil when
// nothing is. A range of every address would let the regions mix. A node
// whose own address is outside its range would not see itself, and the
// region's other nodes would not see it.
func CheckRange(c Config) error {
	if c.RegionRange == (netip.Prefix{}) {
		return nil
	}
	if c.RegionRange.Bits() == 0 {
		return fmt.Errorf("service: region %s's range %s is every address", c.Region, c.RegionRange)
	}
	if !ring.Within(c.RegionRange, c.Address) {
		return fmt.Errorf("service: the address %q is not in region %s's range %s", c.Address, c.Region, c.RegionRange)
	}
	return nil
}

// SpannerKeepaliveTime is the keepalive ping interval on the Spanner client's
// gRPC connections, matching cloud.google.com/go/spanner's own default (120 s)
// so pings stay within what Google's front end accepts without
// ENHANCE_YOUR_CALM (too_many_pings).
const SpannerKeepaliveTime = 120 * time.Second

// CheckSpanner says what is wrong with the Spanner stall-hardening settings,
// nil when nothing is: the client keepalive timeout is 0 (off) or under
// SpannerKeepaliveTime; the switch read attempt is 0 (off) or under Switch;
// and the edge's boot read attempt is 0 (off) or under BootWait
// (DefaultBootWait when 0).
func CheckSpanner(c Config) error {
	bootWait := c.Edge.BootWait
	if bootWait == 0 {
		bootWait = edge.DefaultBootWait
	}
	switch {
	case c.SpannerKeepaliveTimeout < 0 || c.SpannerKeepaliveTimeout >= SpannerKeepaliveTime:
		return fmt.Errorf("service: the Spanner keepalive timeout is 0 or under %v, not %v",
			SpannerKeepaliveTime, c.SpannerKeepaliveTimeout)
	case c.SwitchAttempt < 0 || (c.SwitchAttempt > 0 && c.SwitchAttempt >= c.Switch):
		return fmt.Errorf("service: the switch read attempt is 0 or under %v, not %v",
			c.Switch, c.SwitchAttempt)
	case c.Edge.BootWait < 0:
		return fmt.Errorf("service: the edge's boot wait must not be negative, not %v", c.Edge.BootWait)
	case c.Edge.BootAttempt < 0 || c.Edge.BootAttempt >= bootWait:
		return fmt.Errorf("service: the edge's boot read attempt is 0 or under %v, not %v",
			bootWait, c.Edge.BootAttempt)
	}
	return nil
}

// The money settings' bounds (docs/design/fast-admission-widening.md,
// (b)), in microdollars, which the node's flags and fastpathctl ready hold
// to, and the node's startup script with them.
const (
	// MaxMoney bounds the allowances and the floor: Defaults' tier-3
	// allowance, 1 << 50, which bounds nothing.
	MaxMoney int64 = 1 << 50
	// MinFloor is the least floor but none, a dollar, so a floor written in
	// dollars is refused.
	MinFloor int64 = 1_000_000
)

// Money is a money setting's flag value: a decimal integer written plainly,
// with no sign, leading zero, underscore or base prefix, so that a value
// such as 020000000 is refused rather than read in octal as a smaller one.
type Money struct{ P *int64 }

func (m Money) String() string {
	if m.P == nil {
		return "0"
	}
	return strconv.FormatInt(*m.P, 10)
}

func (m Money) Set(s string) error {
	if !plainDecimal.MatchString(s) {
		return fmt.Errorf("%q is not a plain decimal integer", s)
	}
	v, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		return err
	}
	*m.P = v
	return nil
}

var plainDecimal = regexp.MustCompile(`^(0|[1-9][0-9]*)$`)

// CheckMoney says what is wrong with the store's money settings, nil when
// nothing is: the tier leases need 0 to 3; the allowance, tier 3's, at
// least the owner's largest top-up, so one can be granted (a figure written
// in dollars is below it), and at most MaxMoney; tier 2's and tier 1's each
// none, 0, or within the same bounds, and no lower tier's above a higher
// one's; the floor none, or MinFloor to MaxMoney.
func CheckMoney(c Config) error {
	st := c.Store
	tierAllowance := func(v int64) bool {
		return v == 0 || v >= c.Owner.TopUps.Max && v <= MaxMoney
	}
	switch {
	case st.RequiredTier < 0 || st.RequiredTier > 3:
		return fmt.Errorf("service: the required tier is 0 to 3, not %d", st.RequiredTier)
	case st.Allowance < c.Owner.TopUps.Max || st.Allowance > MaxMoney:
		return fmt.Errorf("service: the allowance is %d to %d microdollars, not %d", c.Owner.TopUps.Max, MaxMoney,
			st.Allowance)
	case !tierAllowance(st.AllowanceTier2):
		return fmt.Errorf("service: the tier-2 allowance is 0 or %d to %d microdollars, not %d", c.Owner.TopUps.Max,
			MaxMoney, st.AllowanceTier2)
	case !tierAllowance(st.AllowanceTier1):
		return fmt.Errorf("service: the tier-1 allowance is 0 or %d to %d microdollars, not %d", c.Owner.TopUps.Max,
			MaxMoney, st.AllowanceTier1)
	case st.AllowanceTier2 > st.Allowance || st.AllowanceTier1 > st.AllowanceTier2:
		return fmt.Errorf("service: the allowances must not rise as the tier falls: tier 3 %d, tier 2 %d, tier 1 %d",
			st.Allowance, st.AllowanceTier2, st.AllowanceTier1)
	case st.Floor != 0 && (st.Floor < MinFloor || st.Floor > MaxMoney):
		return fmt.Errorf("service: the floor is 0 or %d to %d microdollars, not %d", MinFloor, MaxMoney, st.Floor)
	}
	return nil
}

// agreed is the configuration with the times every part must agree on set
// from the store's: the owner's skew allowance, window, grace and hold life,
// the front door's hold life, and the auditor's skew allowance, grace and
// hold life.
func (c Config) agreed() Config {
	st := c.Store
	c.Owner.Skew, c.Owner.Window, c.Owner.Grace, c.Owner.HoldLife = st.Skew, st.Window, st.Grace, st.MaxLife
	// A revoked lease's holds end within their life and the lease's expiry
	// window.
	c.FrontDoor.HoldLife = st.MaxLife + st.Window
	c.Runtime.Skew, c.Runtime.Grace, c.Runtime.MaxLife = st.Skew, st.Grace, st.MaxLife
	return c
}

// publish is a publish's deadline, the owner's (§4.5): the fence waits for
// it to pass, so a publisher that kept trying longer could land a record
// after the fence tick.
func (c Config) publish() settlelog.Settings {
	return settlelog.Settings{Deadline: c.Store.PublishDeadline}
}

// settle is the settle log's: the owner's deadline, and its hedge, which
// sends a batch again only within that deadline.
func (c Config) settle() settlelog.Settings {
	s := c.publish()
	s.Hedge = c.SettleHedge
	return s
}

// spannerKeepaliveOption wraps grpc.WithKeepaliveParams so tests can check the
// exact keepalive.ClientParameters passed by SpannerOptions.
var spannerKeepaliveOption = grpc.WithKeepaliveParams

// newEdge is edge.New; a test reads the edge's config through it.
var newEdge = edge.New

// newPending is auditor.NewPending; a test reads its config through it.
var newPending = auditor.NewPending

// SpannerOptions are the Spanner client's options for keepaliveTimeout: nil
// when keepaliveTimeout is 0 (leaving spanner.NewClient at its own defaults),
// else gRPC keepalive with SpannerKeepaliveTime (120 s) and that ACK timeout,
// which gRPC also applies as Linux TCP_USER_TIMEOUT on each connection.
func SpannerOptions(keepaliveTimeout time.Duration) []option.ClientOption {
	if keepaliveTimeout <= 0 {
		return nil
	}
	return []option.ClientOption{
		option.WithGRPCDialOption(spannerKeepaliveOption(keepalive.ClientParameters{
			Time:    SpannerKeepaliveTime,
			Timeout: keepaliveTimeout,
		})),
	}
}

// PubSubOptions are the Pub/Sub client's options for a region: its
// locational endpoint, so that every publisher of a lease's records orders
// them as one (settlelog.Endpoint), unless PUBSUB_EMULATOR_HOST names an
// emulator.
func PubSubOptions(region string) []option.ClientOption {
	if os.Getenv("PUBSUB_EMULATOR_HOST") != "" {
		return nil
	}
	return []option.ClientOption{option.WithEndpoint(settlelog.Endpoint(region))}
}

// Run runs the process until ctx ends, or one of its parts fails, and
// returns once every part has stopped: the first failure, though ctx ended
// too, else nil. When ctx ends, the parts run on while the process leaves:
// an admission node is marked leaving and its owner hands its leases off,
// within HandOff; then they stop. A part that fails stops them all at once,
// a leaving under way too (lifecycle). A Listener given it is its own,
// closed however it returns.
func Run(ctx context.Context, cfg Config, c Clients) error {
	if cfg.Edge.Listener != nil {
		defer cfg.Edge.Listener.Close()
	}
	if cfg.Listener != nil {
		defer cfg.Listener.Close()
	}
	if err := cfg.valid(); err != nil {
		return err
	}
	if c.Spanner == nil || c.PubSub == nil {
		return errors.New("service: a Spanner client and a Pub/Sub client")
	}
	if cfg.Alert == nil {
		cfg.Alert = func(subject, what string) { writeAlert(alertOutput, subject, what) }
	}
	cfg = cfg.agreed()
	s, err := store.New(c.Spanner, cfg.Store)
	if err != nil {
		return err
	}
	if cfg.booksAt != nil {
		s.SetBooksAt(cfg.booksAt)
	}
	settle, err := settlelog.OpenLog(c.PubSub, cfg.SettleTopic, cfg.settle())
	if err != nil {
		return err
	}
	defer settle.Stop()
	records, err := settlelog.OpenRecords(c.PubSub, cfg.RecordTopic, cfg.publish())
	if err != nil {
		return err
	}
	defer records.Stop()

	if cfg.ClockOffset != 0 {
		log.Printf("fastpath: the owner's clock readings offset by %v", cfg.ClockOffset)
	}
	return lifecycle(ctx, func(p *parts) { p.start(ctx, cfg, c, s, settle, records) })
}

// start starts the process's parts, ctx being Run's: the Spanner client's
// session under WarmStall, then under StartStall what its subscriptions
// read, the edge and its pass totals start lines, then the admission node
// and the auditor member. A
// watchdog that fires fails the process, which arms its exit (FailStop).
func (p *parts) start(ctx context.Context, cfg Config, c Clients, s *store.Store, settle *settlelog.Log,
	records *settlelog.Records) {
	p.exit, p.failStop = cfg.Exit, cmp.Or(cfg.failStop, FailStop)
	// The client's session before anything else uses it: no session take
	// of the process's ever waits, so none is served on an ended context
	// (which ends the client's session worker for good) and none blocks the
	// client's close (store.WarmSession). Bounded by the client's own
	// session creations, past Run's context: a node that cannot get a
	// session does not start.
	warm := s.WarmSession
	if cfg.warm != nil {
		warm = cfg.warm
	}
	if err := p.watch(cmp.Or(cfg.warmStall, WarmStall), ErrWarmStalled, warm); err != nil {
		p.startFailed(ctx, fmt.Errorf("service: the Spanner client's session: %w", err))
		return
	}
	// began is read before the watchdog is armed, so its StartStall ends no
	// sooner than StartStall after began.
	began := time.Now()
	stall := cmp.Or(cfg.startStall, StartStall)
	defer p.watching(stall, ErrStartStalled)()
	if cfg.Edge.Address != "" {
		// A node with an edge waits for its start lines before its ring join,
		// so it comes to the join only within a quarter of the parts'
		// StartStall, one StartDeadline, and the start's three Spanner calls
		// from there (the ring's join, the members' and the switch's first
		// reads) have the other three: one held longer, by its lines or
		// anything else, fails before it takes its ring row, not after.
		p.joinWithin, p.joinBy = stall/4, began.Add(stall/4)
	}
	if err := p.readsItsTopics(cfg, c.PubSub); err != nil {
		p.startFailed(ctx, err)
		return
	}
	// The edge and its pass totals start lines come before the admission node:
	// one that cannot listen, has no upstream or stalls writing its start
	// lines fails the process before the node takes its ring row and work
	// from its peers.
	if cfg.Edge.Address != "" {
		if err := p.edge(cfg, s); err != nil {
			p.startFailed(ctx, err)
		} else {
			// A stop while the lines are held ends the start here: the node
			// takes no ring row it would only have to leave.
			select {
			case <-p.edgeStarted:
			case <-p.ctx.Done():
			case <-ctx.Done():
			}
			if cfg.edgeLinesWaited != nil {
				cfg.edgeLinesWaited()
			}
			// Lines written as the stop came may be the case chosen.
			if p.ctx.Err() != nil || ctx.Err() != nil {
				return
			}
		}
	}
	if cfg.Admission && p.ctx.Err() == nil {
		if err := p.admission(cfg, s, settle, records); err != nil {
			p.startFailed(ctx, err)
		}
	}
	if cfg.Auditor && p.ctx.Err() == nil {
		if err := p.auditor(cfg, c, s, settle, records); err != nil {
			p.startFailed(ctx, err)
		}
	}
}

// edgeDecide is the configuration of the edge's decide shadow and of its
// decide path, each only with its flag, over the node's store: the store is
// the reader of everything either reads, the cap check's rows among them
// (docs/design/fast-admission-e2-soft-caps.md section 4.3). Without that
// reader the decide path passes every capped key (key_cap.unread) and the
// shadow checks none, so TestTheDecidePathAndItsShadowReadCapsFromTheStore
// holds it.
func edgeDecide(cfg EdgeConfig, cache *gwstate.Cache, s *store.Store,
	edgeAlert func(kind, subject, what string)) (decideShadow *edge.DecideShadowConfig, decide *edge.DecideConfig) {
	if cfg.DecideShadow {
		decideShadow = &edge.DecideShadowConfig{Cache: cache, Decides: s, Rows: s, Windows: s, Credit: s, Alert: edgeAlert}
		decideShadow.Caps = s
	}
	if cfg.Decide {
		decide = &edge.DecideConfig{Cache: cache, Decides: s, Rows: s, Windows: s, Alert: edgeAlert}
		decide.CacheWait = cfg.DecideCacheWait
		decide.Caps = s
	}
	return decideShadow, decide
}

// edge starts the edge's server: the enclave's control-plane calls, checked
// and passed to Python with the edge's verdict (edge.Edge). It reads boots
// from the store and nothing else of the node's; it stops as the node's
// own server stops, requests under way given Stopping to end.
func (p *parts) edge(cfg Config, s *store.Store) (err error) {
	ln := cfg.Edge.Listener
	if ln == nil {
		if ln, err = net.Listen("tcp", cfg.Edge.Address); err != nil {
			return err
		}
	}
	upstream, err := url.Parse(cfg.Edge.Upstream)
	if err != nil || (upstream.Scheme != "http" && upstream.Scheme != "https") {
		_ = ln.Close()
		return fmt.Errorf("service: the edge's upstream %q is not an http or https URL", cfg.Edge.Upstream)
	}
	// The transport is the process's: its idle connections close once the
	// edge's handlers have returned, as the node's own do.
	transport := edge.NewTransport(cfg.edgeDial)
	snapshot, err := snapshotConfig(cfg.Edge)
	if err != nil {
		_ = ln.Close()
		return err
	}
	policy, err := policyConfig(cfg.Edge)
	if err != nil {
		_ = ln.Close()
		return err
	}
	// The key and workspace cache and its reads exist only with the decide
	// shadow or the decide path on; the two share it.
	var cache *gwstate.Cache
	if cfg.Edge.DecideShadow || cfg.Edge.Decide {
		if cache, err = gwstate.NewCache(gwstate.CacheConfig{Reader: s}); err != nil {
			_ = ln.Close()
			return err
		}
	}
	// The edge's alerts (edge.AlertWouldAdmit, the decide path's) are written
	// as the auditor's are, each kind with a policy of its own
	// (docs/runbooks/fastpath-alerts.md).
	edgeAlert := func(kind, subject, what string) { writeAlertOf(alertOutput, subject, what, kind) }
	decideShadow, decide := edgeDecide(cfg.Edge, cache, s, edgeAlert)
	// The settles that reach the edge are worked out beside Python whenever the
	// policy has rules for them, and answered only as it says, so no flag of the
	// node's is about them (docs/design/fast-admission-terminals.md section 5.1).
	var settles *edge.SettleConfig
	var heartbeats *edge.HeartbeatConfig
	if snapshot.URL != nil && policy.URL != nil {
		settles = &edge.SettleConfig{
			Rows:    s,
			Records: s,
			LogDiff: func(line string) { writeError(alertOutput, line) },
		}
		heartbeats = &edge.HeartbeatConfig{
			Rows:    s,
			LogDiff: func(line string) { writeError(alertOutput, line) },
		}
	}
	e, err := newEdge(edge.Config{Token: cfg.Edge.Token, Upstream: upstream, Boots: storeBoots{s},
		BootWait: cfg.Edge.BootWait, BootAttempt: cfg.Edge.BootAttempt,
		Clock: cfg.edgeClock, Transport: transport, Serving: p.serving, Snapshot: snapshot, Policy: policy,
		Admitter:     &p.admitter,
		DecideShadow: decideShadow, Decide: decide, Settles: settles, Heartbeats: heartbeats})
	if err != nil {
		_ = ln.Close()
		return err
	}
	// The cache is closed (its reads ended, before the store's client
	// closes) only after the last Lookup: once the edge's handlers have
	// returned, the decide path's refunds and inserts have ended, and the
	// decide shadow has compared what it followed.
	followed := make(chan struct{})
	if cache != nil {
		p.run("edge decide cache", func(ctx context.Context) error {
			cache.Run(ctx)
			<-followed
			cache.Close()
			return nil
		})
	}
	if cfg.edgeMade != nil {
		cfg.edgeMade(e)
	}
	// The snapshot's and the policy's polls, the shadow comparator, the
	// settles and heartbeats minute workers, and the pass totals writer run
	// beside the server; the server waits for the pass totals start lines
	// before accepting any request so every timer emits an all-zero start line
	// before any pass can complete, and start waits on the same channel before
	// admission so a stalled write fails before the node takes its ring row.
	p.edgeStarted = e.PassTotalsStarted()
	edgeRunCtx, stopEdgeRun := context.WithCancel(p.ctx)
	edgeRunDone := make(chan struct{})
	p.run("edge snapshot", func(ctx context.Context) error {
		defer close(edgeRunDone)
		e.Run(edgeRunCtx)
		return nil
	})
	p.whenLeaving(func() { p.retiring.Store(true) })
	handlers := &inFlight{}
	requests, endRequests := context.WithCancel(context.Background())
	srv := &http.Server{Handler: handlers.wrap(e), ReadHeaderTimeout: 5 * time.Second,
		BaseContext: func(net.Listener) context.Context { return requests }}
	p.run("edge", func(ctx context.Context) error {
		defer stopEdgeRun()
		// Serve only while both the parts context and the lifecycle caller
		// context are live, so the server never starts after shutdown begins
		// even if the start lines finish during leaving handoff.
		canServe := func() bool {
			return ctx.Err() == nil && (p.caller == nil || p.caller.Err() == nil)
		}
		if canServe() {
			if p.startLinesWritten(ctx, e.PassTotalsStarted(), cmp.Or(cfg.startStall, StartStall)) && canServe() {
				served := make(chan error, 1)
				go func() { served <- srv.Serve(ln) }()
				var err error
				select {
				case err = <-served:
				case <-ctx.Done():
					stopping, cancel := context.WithTimeout(context.Background(), cfg.Stopping)
					_ = srv.Shutdown(stopping)
					cancel()
					err = <-served
				}
				// A server that failed, not one shut down, fails the process at
				// once, whatever the context did meanwhile; either way it is
				// closed, its connections with it, and its handlers waited for.
				if !errors.Is(err, http.ErrServerClosed) {
					p.fail(fmt.Errorf("service: edge: %w", err))
				}
			}
		}
		_ = srv.Close()
		_ = ln.Close()
		endRequests()
		handlers.wait()
		// The decide path's refunds run beside its passes, and its inserts'
		// transactions can outlive the inserts: Run returns, and the client
		// closes, only once both have ended, since closing the client under
		// a transaction still waiting for its session panics. The refunds
		// are best effort here: the owner and the front door are parts of
		// their own and may stop first, and a refund they no longer serve
		// fails within its 1 s, its hold ending with the lease as any refund
		// not sent does (decision 12). The drain is short: with the session
		// warmed no take waits, an insert's transaction ends within its
		// 1.5 s, a refund within 1 s, all well inside the node's 60 s stop
		// (TimeoutStopSec) after the hand-off and the server's Stopping.
		e.WaitDecide()
		s.WaitLeasedInserts()
		// What the decide shadow follows ends with its requests; its reads
		// end with them, and then the cache may close.
		e.WaitDecideShadow()
		// Stop the edge's background workers (including the settles minute
		// worker) and wait for them to return before the final settle drain so
		// no periodic retry or flush can race WaitSettles or write after last=1.
		stopEdgeRun()
		<-edgeRunDone
		// Bound the final retry of pending settle differences so the drain and
		// last totals line finish well inside FailStop.
		drainCtx, cancelDrain := context.WithTimeout(context.Background(), settleDrainBound(p.failStop, cfg.Stopping))
		e.WaitSettles(drainCtx)
		e.WaitHeartbeats(drainCtx)
		cancelDrain()
		// The timed passes' last counts, after their queued lines, once no
		// handler can time another (pass_timing.go).
		e.FlushPasses()
		close(followed)
		transport.CloseIdleConnections()
		return nil
	})
	return nil
}

// snapshotConfig is the edge's routing snapshot from the node's flags; the
// zero config, polling nothing, when no URL is given.
func snapshotConfig(c EdgeConfig) (edge.SnapshotConfig, error) {
	if c.SnapshotURL == "" {
		return edge.SnapshotConfig{}, nil
	}
	u, keys, err := pinned("routing snapshot", c.SnapshotURL, c)
	if err != nil {
		return edge.SnapshotConfig{}, err
	}
	return edge.SnapshotConfig{URL: u, Keys: keys, Plane: c.SnapshotPlane, Shadow: c.Shadow}, nil
}

// policyConfig is the edge policy from the node's flags: its URL, and the
// routing snapshot's keys and plane; the zero config, polling nothing, when
// no URL is given.
func policyConfig(c EdgeConfig) (edge.PolicyConfig, error) {
	if c.PolicyURL == "" {
		return edge.PolicyConfig{}, nil
	}
	u, keys, err := pinned("edge policy", c.PolicyURL, c)
	if err != nil {
		return edge.PolicyConfig{}, err
	}
	return edge.PolicyConfig{URL: u, Keys: keys, Plane: c.SnapshotPlane}, nil
}

// pinned parses a document's URL and the routing snapshot key's public
// keys and kids, each a comma-separated list in the same order.
func pinned(what, rawURL string, c EdgeConfig) (*url.URL, []edge.SnapshotKey, error) {
	u, err := url.Parse(rawURL)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return nil, nil, fmt.Errorf("service: the %s's URL %q is not an http or https URL", what, rawURL)
	}
	publics, kids := strings.Split(c.SnapshotPublicKey, ","), strings.Split(c.SnapshotKid, ",")
	if len(publics) != len(kids) {
		return nil, nil, errors.New("service: the routing snapshot's public keys and kids pair up")
	}
	var keys []edge.SnapshotKey
	for i, public := range publics {
		key, err := base64.RawURLEncoding.Strict().DecodeString(public)
		if err != nil || len(key) != ed25519.PublicKeySize {
			return nil, nil, errors.New("service: a routing snapshot public key is not 32 bytes of " +
				"unpadded base64url")
		}
		keys = append(keys, edge.SnapshotKey{Kid: kids[i], PublicKey: key})
	}
	return u, keys, nil
}

// storeBoots reads the edge's boots from the store: production's entity
// table, by key id.
type storeBoots struct{ s *store.Store }

func (b storeBoots) Boot(ctx context.Context, kid string) (edge.Boot, bool, error) {
	boot, found, err := b.s.ReadBoot(ctx, kid)
	if err != nil || !found {
		return edge.Boot{}, false, err
	}
	return edge.Boot{
		Kid:                       boot.Kid,
		PublicKey:                 boot.PublicKey,
		Verified:                  boot.Verified,
		ImageDigest:               boot.ImageDigest,
		DeclaresUsageHeartbeat:    boot.DeclaresUsageHeartbeat,
		DeclaresMessagesHeartbeat: boot.DeclaresMessagesHeartbeat,
	}, true, nil
}

// lifecycle starts a process's parts with start and runs them until ctx
// ends or one fails, and returns once every part has stopped: the first
// failure, whenever it came, else nil. While start runs, ctx's end stops
// the parts, a start under way too; once they have started, it begins the
// process's leaving: what whenLeaving was given runs while every part still
// runs, and then the parts stop. A part's failure stops them at once, a
// leaving under way too, which it may have left undone, so it is returned
// though ctx had ended: a failure that ends ctx itself, as a server's whose
// listener's close does, comes after ctx's end all the same.
func lifecycle(ctx context.Context, start func(p *parts)) error {
	p := &parts{caller: ctx, armed: make(chan struct{})}
	p.ctx, p.cancel = context.WithCancel(context.WithoutCancel(ctx))
	defer p.cancel()
	starting := context.AfterFunc(ctx, p.cancel)
	start(p)
	if starting() {
		defer context.AfterFunc(ctx, func() {
			p.leave()
			p.cancel()
		})()
		close(p.armed)
	}
	p.wait()
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.err
}

// parts are a process's running parts: the first to fail ends them all.
type parts struct {
	// caller is Run's context, whose end begins the process's leaving; ctx
	// is the parts', which ends once it has left, or a part has failed.
	// armed is closed once the parts have started and caller's end will
	// begin their leaving.
	caller context.Context
	armed  chan struct{}
	ctx    context.Context
	cancel context.CancelFunc
	group  sync.WaitGroup
	stops  []func()
	// leaving run when the caller's context ends, while every part still
	// runs, in order.
	leaving []func()
	// retiring also follows Leave, which keeps the parts running.
	retiring atomic.Bool
	// door is the front door of a node that is given its region's range: the
	// balancer has another region then, so it passes over the node while its
	// front door is withdrawn.
	door atomic.Pointer[frontdoor.FrontDoor]
	// admitter is the edge's: the admission node's front door, bound once
	// it is made, and none on a process without one.
	admitter edge.LateAdmitter
	// members is the admission node's view of the membership, by which its
	// auditor divides the pending work; nil in a process without admission.
	members *ring.Watcher
	// edgeStarted is the edge's PassTotalsStarted channel, set once the edge
	// is made so start waits for its start lines before admission joins the
	// ring.
	edgeStarted <-chan struct{}
	// joinBy is when the node's ring join must have begun, joinWithin after
	// its parts' start (start), so the start's calls from there have the
	// rest of StartStall; zero for no bound.
	joinBy     time.Time
	joinWithin time.Duration
	// exit, when set, ends the process failStop after its first failure
	// unless it has ended by then (Config.Exit, FailStop). Set before any
	// part runs.
	exit     func(code int)
	failStop time.Duration

	mu  sync.Mutex
	err error
}

// serving is the edge's answer to the balancer: the node serves until the
// process begins leaving (Leave, or the caller's context) or a part has
// failed, which ends the parts without their leaving, and not while door is
// withdrawn.
func (p *parts) serving() bool {
	door := p.door.Load()
	return !p.retiring.Load() && p.ctx.Err() == nil && (door == nil || !door.Withdrawn())
}

// defaultStopping is Defaults().Stopping: past the load balancer's 24 s
// route timeout so in-flight requests finish before connections close.
const defaultStopping = 25 * time.Second

// FailStop bounds how long a failed process takes to exit. A part's
// failure stops the others, and the process exits once each has returned;
// a part wedged in a call that does not heed its context would keep it
// running, failed and serving nothing, and systemd restarts a unit only
// once its process exits. So from the first failure the process has
// FailStop, and then it exits with code 1 whatever still runs, at most
// failStopLogWait later if its standard error takes no more lines. Its parts
// let go of what they hold when the failure cancels them, the auditor's
// subscription its records among it (within its own releaseWait, 15 s), so
// the exit loses nothing another member needs; 40 s is past that, and
// past the HTTP servers' Stopping and what the edge ends after it.
const FailStop = 40 * time.Second

// settleDrainBound bounds WaitSettles's final retry of pending settle
// differences at shutdown so the HTTP drain, other post-handler waits, the
// retry, and the final totals line finish within FailStop.
func settleDrainBound(failStop, stopping time.Duration) time.Duration {
	if failStop <= 0 {
		failStop = FailStop
	}
	if stopping <= 0 {
		stopping = defaultStopping
	}
	// A Stopping as long as the process has to stop in leaves the retry no
	// time: it is given none, and the totals line is still written.
	rem := failStop - stopping
	if rem <= 0 {
		return 0
	}
	// Reserve two thirds of the post-Stopping gap for WaitDecide,
	// WaitLeasedInserts, WaitDecideShadow, and the final totals line.
	bound := rem / 3
	if def := (FailStop - defaultStopping) / 3; bound > def {
		bound = def
	}
	return bound
}

// failStopLogWait is how long the exit FailStop arms waits for its line to
// be written before it exits without it.
const failStopLogWait = time.Second

// fail ends the process with err, the first failure kept; the first arms
// the process's exit (FailStop).
func (p *parts) fail(err error) {
	p.mu.Lock()
	first := p.err == nil
	if first {
		p.err = err
	}
	p.mu.Unlock()
	if first && p.exit != nil {
		exit, stop := p.exit, p.failStop
		time.AfterFunc(stop, func() {
			// The line goes beside the exit, not before it: a process whose
			// standard error has stopped draining still exits.
			logged := make(chan struct{})
			go func() {
				log.Printf("service: the process had not stopped %v after its failure (%v); exiting", stop, err)
				close(logged)
			}()
			select {
			case <-logged:
			case <-time.After(failStopLogWait):
			}
			exit(1)
		})
	}
	p.cancel()
}

// StartDeadline bounds each Spanner call a process makes as it starts,
// before its parts run: its ring row's join, the first read of the members
// and the first read of the switch. It bounds the two questions of
// readsItsTopics together, too. Run's context has no deadline, nor have
// Spanner's reads, so one that stalled would hold the start for good: the
// auditor would never start, nor the admission node serve, while the edge,
// which serves before them, answered the balancer serving all the while.
// Each is one small transaction or strong read, well under a second; the
// auditor's StoreDeadline, 15 s, leaves as much room here. A join or a read
// of the members that runs out of time fails the process, which exits and
// systemd starts again five seconds later with a Spanner client of its own:
// the restart is the retry, so there is no loop here. A join that landed
// after all does no harm, as the next start's join takes a newer epoch
// still. The switch's read that fails is logged, as before, and the node
// admits for no workspace until a later read succeeds.
const StartDeadline = auditor.StoreDeadline

// StartStall bounds the start of a process's parts, once its session is
// warm: one still under way then, held by a call deaf to its deadline,
// fails the process with ErrStartStalled, and the process then exits
// within FailStop. It is four times StartDeadline, as the auditor's
// CommitStall is its StoreDeadline's, so a start whose three calls each
// take nearly their deadline still finishes.
const StartStall = auditor.CommitStall

// WarmStall bounds the warming of the Spanner client's session, the
// start's first call, which has a budget of its own: its read waits behind
// the client's session creations, so its deadline (store.WarmSessionWait,
// 2 min) is longer than any of the parts' calls, and it runs before
// StartStall's clock. A warming still under way StartDeadline past its
// deadline, deaf to it, fails the process with ErrWarmStalled, and the
// process then exits within FailStop. So a process exits within
// WarmStall, StartStall and FailStop, under four minutes, however its
// start stalls.
const WarmStall = store.WarmSessionWait + StartDeadline

// ErrStartStalled is Run's failure when its parts' start has run past
// StartStall, or when a node with an edge comes to its ring join at or after
// a quarter of StartStall, the rest kept for the join and the two reads
// after it; ErrWarmStalled when warming the client's session has run past
// WarmStall.
var (
	ErrStartStalled = errors.New("service: the process had not started within its limit, a Spanner call's " +
		"deadline notwithstanding")
	ErrWarmStalled = errors.New("service: the Spanner client's session was not warm within its limit, its " +
		"deadline notwithstanding")
)

// startLinesWritten waits for the edge's start lines and reports whether
// they were written before ctx or the caller's context ended. They are part
// of the start: a write of one that has not returned within stall fails the
// process with ErrStartStalled, as any stalled start does, so that it exits
// and systemd starts it again rather than staying up and never serving. The
// limit is read here, where the wait is, so lines written as it runs out
// still count; and the wait ends with the caller's context, systemd's stop,
// which fails nothing: the process is leaving, and serves no more.
func (p *parts) startLinesWritten(ctx context.Context, written <-chan struct{}, stall time.Duration) bool {
	var stopping <-chan struct{}
	if p.caller != nil {
		stopping = p.caller.Done()
	}
	limit := time.NewTimer(stall)
	defer limit.Stop()
	select {
	case <-written:
		return true
	case <-ctx.Done():
	case <-stopping:
	case <-limit.C:
		select {
		case <-written:
			return true
		default:
		}
		if p.caller == nil || p.caller.Err() == nil {
			p.fail(fmt.Errorf("%w (%v)", ErrStartStalled, stall))
		}
	}
	return false
}

// watching fails the process with why once stall has passed; what it
// returns notes the work watched ended. Set p.exit first, so that the
// failure arms the process's exit.
func (p *parts) watching(stall time.Duration, why error) (ended func()) {
	t := time.AfterFunc(stall, func() { p.fail(fmt.Errorf("%w (%v)", why, stall)) })
	return func() { t.Stop() }
}

// watch runs f, watching it as watching does.
func (p *parts) watch(stall time.Duration, why error, f func() error) error {
	defer p.watching(stall, why)()
	return f()
}

// startCall runs one of the start's calls under StartDeadline.
func startCall[T any](p *parts, cfg Config, what string, f func(context.Context) (T, error)) (T, error) {
	ctx, cancel := context.WithTimeout(p.ctx, cmp.Or(cfg.startDeadline, StartDeadline))
	defer cancel()
	v, err := f(ctx)
	if err != nil {
		err = fmt.Errorf("service: %s as the process started: %w", what, err)
	}
	return v, err
}

// readsItsTopics refuses a node with a RegionRange whose auditor would read
// other topics than it publishes to: with two regions, a subscription made on
// the other's topic has its name right and leaves its own region's records
// unread (docs/design/fast-admission-regions.md, section 5, point 3); and one
// made with no message ordering gives a lease's records in any order. It asks
// before the edge serves and the node takes its ring row, both of its
// questions under StartDeadline.
func (p *parts) readsItsTopics(cfg Config, client *pubsub.Client) error {
	if cfg.RegionRange == (netip.Prefix{}) || !cfg.Auditor {
		return nil
	}
	_, err := startCall(p, cfg, "asking what its subscriptions read", func(ctx context.Context) (struct{}, error) {
		if err := settlelog.Reads(ctx, client, cfg.SettleSubscription, cfg.SettleTopic, true); err != nil {
			return struct{}{}, err
		}
		return struct{}{}, settlelog.Reads(ctx, client, cfg.RecordSubscription, cfg.RecordTopic, false)
	})
	return err
}

// join takes the process's ring row, its join under StartDeadline; its
// heartbeats then run until it is stopped.
func (p *parts) join(cfg Config, s *store.Store) (*ring.Node, error) {
	return startCall(p, cfg, "joining the ring", func(ctx context.Context) (*ring.Node, error) {
		return ring.Start(ctx, cfg.membership(s), cfg.Address, roles(cfg), cfg.Ring)
	})
}

// watchMembers reads the members, the first read under StartDeadline; the
// later reads then run until it is stopped.
func (p *parts) watchMembers(cfg Config, s *store.Store) (*ring.Watcher, error) {
	return startCall(p, cfg, "reading the members", func(ctx context.Context) (*ring.Watcher, error) {
		return ring.Watch(ctx, cfg.membership(s), cfg.Ring)
	})
}

// frontDoor is the front door's settings, with what the node's own address
// and its region's range say: an owner outside the range is another region's,
// and a node that cannot publish to one of topics withdraws.
func (c Config) frontDoor(topics ...frontdoor.Topic) frontdoor.Config {
	fc := c.FrontDoor
	fc.Self = c.Address
	if c.RegionRange != (netip.Prefix{}) {
		fc.Elsewhere = func(owner string) bool { return !ring.Within(c.RegionRange, owner) }
		fc.Topics = topics
	}
	return fc
}

// openDoor makes the node's front door, and has the health check go by it in a
// node with its region's range (door).
func (p *parts) openDoor(cfg Config, fc frontdoor.Config) (*frontdoor.FrontDoor, error) {
	door, err := frontdoor.New(fc)
	if err == nil && cfg.RegionRange != (netip.Prefix{}) {
		p.door.Store(door)
	}
	return door, err
}

// membership is the ring's store: the process's, unless a test gives its
// own.
func (c Config) membership(s *store.Store) ring.Membership {
	var m ring.Membership = s
	if c.ringStore != nil {
		m = c.ringStore
	}
	if c.RegionRange != (netip.Prefix{}) {
		m = ring.Cell{Membership: m, Range: c.RegionRange}
	}
	return m
}

// readSwitch reads the switch before the node serves, under StartDeadline.
func (p *parts) readSwitch(cfg Config, sw *workspaceSwitch) error {
	_, err := startCall(p, cfg, "reading the fast path's switch", func(ctx context.Context) (struct{}, error) {
		return struct{}{}, sw.refresh(ctx)
	})
	return err
}

// startFailed ends a process whose part could not start: a failure, unless
// the caller's ctx ending is why.
func (p *parts) startFailed(ctx context.Context, err error) {
	if ctx.Err() != nil {
		p.cancel()
		return
	}
	p.fail(err)
}

// run runs f until it returns; an error, unless ctx ended it, fails the
// process.
func (p *parts) run(name string, f func(context.Context) error) {
	p.group.Add(1)
	go func() {
		defer p.group.Done()
		if err := f(p.ctx); err != nil && p.ctx.Err() == nil {
			p.fail(fmt.Errorf("service: %s: %w", name, err))
		}
	}()
}

// failing fails the process with a part's failure, named as run names it,
// for a part that learns of its failure before it returns.
func (p *parts) failing(name string) func(error) {
	return func(err error) { p.fail(fmt.Errorf("service: %s: %w", name, err)) }
}

// stop is run once every part has returned, latest first.
func (p *parts) stop(f func()) { p.stops = append(p.stops, f) }

// whenLeaving is run when the caller's context ends, before the parts are
// stopped.
func (p *parts) whenLeaving(f func()) { p.leaving = append(p.leaving, f) }

// leave runs what whenLeaving was given, unless a part's failure has
// stopped the process already.
func (p *parts) leave() {
	for _, f := range p.leaving {
		if p.ctx.Err() != nil {
			return
		}
		f()
	}
}

// ownersClock is a reading of the owner's clock, offset as the
// configuration says.
func (c Config) ownersClock() time.Time { return orNow(c.ownerClock)().Add(c.ClockOffset) }

// orNow is a clock, time.Now for nil.
func orNow(clock func() time.Time) func() time.Time {
	if clock == nil {
		return time.Now
	}
	return clock
}

func (p *parts) wait() {
	<-p.ctx.Done()
	p.group.Wait()
	for i := len(p.stops) - 1; i >= 0; i-- {
		p.stops[i]()
	}
}

// admission starts the node's listener, its ring row, its owner, its front
// door and its HTTP server. The listener comes first: a node that cannot
// listen at its address, as when another serves there, takes no ring row,
// which would stop the node that serves.
func (p *parts) admission(cfg Config, s *store.Store, settle *settlelog.Log,
	records *settlelog.Records) (err error) {
	ln := cfg.Listener
	if ln == nil {
		listen := net.Listen
		if cfg.listen != nil {
			listen = cfg.listen
		}
		if ln, err = listen("tcp", cfg.Address); err != nil {
			return err
		}
		// One Run made is closed with the server, or here if a part after
		// it cannot start (Run closes one it was given).
		defer func() {
			if err != nil {
				_ = ln.Close()
			}
		}()
	}
	// Late for the join, the node takes no ring row (start's joinBy).
	if !p.joinBy.IsZero() && !time.Now().Before(p.joinBy) {
		return fmt.Errorf("%w (%v, before the ring join)", ErrStartStalled, p.joinWithin)
	}
	node, err := p.join(cfg, s)
	if err != nil {
		return err
	}
	p.stop(node.Stop)
	members, err := p.watchMembers(cfg, s)
	if err != nil {
		return err
	}
	p.stop(members.Stop)
	p.members = members

	// The switch is read once before serving, and then every interval: a
	// node that cannot read it admits for no workspace. The owner asks it
	// as it makes each hold, and the front door before it routes.
	sw := &workspaceSwitch{read: s.EnabledWorkspaces, every: cfg.Switch, attempt: cfg.SwitchAttempt, clock: time.Now}
	if err := p.readSwitch(cfg, sw); err != nil {
		log.Print(err)
	}
	p.run("switch", func(ctx context.Context) error {
		sw.run(ctx)
		return nil
	})
	oc := cfg.Owner
	oc.Epoch, oc.Spanner, oc.Node, oc.Records = node.Epoch(), s, cfg.Address, owner.FromRecords(records)
	oc.NewAuthorization, oc.Clock, oc.Enabled = store.NewAuthorizationID, cfg.ownersClock, sw.Enabled
	o, err := owner.New(oc, owner.FromLog(settle))
	if err != nil {
		return err
	}
	p.stop(o.Stop)
	p.run("owner", func(ctx context.Context) error {
		o.Run(ctx)
		return nil
	})
	p.run("owner tally", func(ctx context.Context) error {
		t := time.NewTicker(time.Minute)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				// The period's last part: a stopping node's answers are
				// what a hand-off's slow ones would be.
				log.Print(ownerTallyLine(o.TakeTally(), settle.TakeCalls()))
				return nil
			case <-t.C:
				log.Print(ownerTallyLine(o.TakeTally(), settle.TakeCalls()))
			}
		}
	})
	l, err := frontdoor.NewLocal(o, cfg.Address, cfg.Region, cfg.Key)
	if err != nil {
		return err
	}
	local := &localOwner{local: l}
	// The owner stops only once every call to it has returned: a call can
	// run on after its caller's context ends.
	p.stop(local.calls.wait)

	transport := &http.Transport{MaxIdleConnsPerHost: 256, IdleConnTimeout: 90 * time.Second}
	var rt http.RoundTripper = transport
	if cfg.ownerTransport != nil {
		rt = cfg.ownerTransport(transport)
	}
	client := &http.Client{Transport: rt}
	// Once every caller has stopped, its idle connections close.
	p.stop(transport.CloseIdleConnections)
	fc := cfg.frontDoor(settle, records)
	fc.Enabled = sw.Enabled
	fc.Owners = owners{self: cfg.Address, local: local, remote: frontdoor.HTTPOwners{Client: client, Scheme: "http"}}
	fc.Store, fc.Records, fc.Members, fc.Key, fc.Accept = s, frontdoor.FromRecords(records), members, cfg.Key,
		cfg.AcceptKeys
	fc.Shards = func(string) int64 { return cfg.Shards }
	fc.Peers, fc.Node = frontdoor.HTTPPeers{Client: client, Scheme: "http"}, node
	fc.Clock = orNow(cfg.frontDoorClock)
	door, err := p.openDoor(cfg, fc)
	if err != nil {
		return err
	}
	p.run("front door", door.Run)
	p.run("front door tally", func(ctx context.Context) error {
		t := time.NewTicker(time.Minute)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				log.Print(frontDoorTallyLine(door.TakeTally()))
				return nil
			case <-t.C:
				log.Print(frontDoorTallyLine(door.TakeTally()))
			}
		}
	})
	if cfg.FleetAudit {
		fc := cfg.Fleet
		fc.Store, fc.Members, fc.Self, fc.Clock = s, members, cfg.Address, time.Now
		// Its alerts are written as the edge's are, the kind given
		// (docs/runbooks/fastpath-alerts.md).
		fc.Alert = func(kind, subject, what string) { writeAlertOf(alertOutput, subject, what, kind) }
		fleet, err := auditor.NewFleet(fc)
		if err != nil {
			return err
		}
		p.run("fleet audit", fleet.Run)
	}
	if cfg.CompareRecords {
		cc := cfg.Compare
		cc.Store, cc.Members, cc.Self, cc.Alert = s, members, cfg.Address, cfg.Alert
		cc.Open = cfg.openHold
		comparer, err := auditor.NewComparer(cc)
		if err != nil {
			return err
		}
		p.run("record compare", comparer.Run)
	}
	// The edge, made before the node, admits through its front door.
	p.admitter.Bind(door)

	handlers := &inFlight{}
	requests, endRequests := context.WithCancel(context.Background())
	srv := &http.Server{Handler: handlers.wrap(frontdoor.Handler(door, l)), ReadHeaderTimeout: 5 * time.Second,
		BaseContext: func(net.Listener) context.Context { return requests }}
	p.run("http", func(ctx context.Context) error {
		served := make(chan error, 1)
		go func() { served <- srv.Serve(ln) }()
		var err error
		select {
		case err = <-served:
		case <-ctx.Done():
			// Requests under way get Stopping to end; then their
			// connections close and their contexts end.
			stopping, cancel := context.WithTimeout(context.Background(), cfg.Stopping)
			_ = srv.Shutdown(stopping)
			cancel()
			err = <-served
		}
		// A server that failed, not one shut down, fails the process at
		// once: its handlers are waited for below, and the process's
		// context may end meanwhile.
		if !errors.Is(err, http.ErrServerClosed) {
			p.fail(fmt.Errorf("service: http: %w", err))
		}
		_ = srv.Close()
		endRequests()
		// The parts the handlers call stop only once every handler has
		// returned.
		handlers.wait()
		return nil
	})
	// The node leaves when Leave says so, and when the process stops: its
	// owner retires, and its row is marked leaving, within LiveFor; a write
	// that fails is written again with the node's next heartbeat. A
	// stopping node's owner then hands its leases off.
	leave := func(ctx context.Context) {
		p.retiring.Store(true)
		o.Retire()
		ctx, cancel := context.WithTimeout(ctx, cfg.Store.LiveFor)
		defer cancel()
		if err := node.SetState(ctx, store.Leaving); err != nil {
			log.Printf("fastpath: marking %s leaving: %v", cfg.Address, err)
		}
	}
	if cfg.Leave != nil {
		p.run("leaving", func(ctx context.Context) error {
			select {
			case <-cfg.Leave:
				// The write ends when the process begins to leave, which
				// writes the row itself, or when a part fails.
				lctx, cancel := context.WithCancel(p.caller)
				defer context.AfterFunc(ctx, cancel)()
				leave(lctx)
				cancel()
			case <-ctx.Done():
			}
			return nil
		})
	}
	p.whenLeaving(func() {
		leave(p.ctx)
		if cfg.HandOff == 0 {
			return
		}
		hctx, cancel := context.WithTimeout(p.ctx, cfg.HandOff)
		defer cancel()
		if err := o.Handoff(hctx); err != nil {
			log.Printf("fastpath: the owner's hand-off: %v", err)
		}
	})
	// A node whose row another process took stops: its epoch is not the
	// row's, so its leases' writes are refused.
	p.run("ring", func(ctx context.Context) error {
		select {
		case <-node.Lost():
			return errors.New("the ring row was taken")
		case <-ctx.Done():
			return nil
		}
	})
	return nil
}

// roles are a process's membership roles (tr_fastpath_member): an
// admission node's owner and front door, and the auditor's, so that a
// deploy sees what a node runs (docs/runbooks/fastpath-deploy.md).
func roles(cfg Config) []string {
	var out []string
	if cfg.Admission {
		out = append(out, ring.OwnerRole, "frontdoor")
	}
	if cfg.Auditor {
		out = append(out, ring.AuditorRole)
	}
	if cfg.Edge.Address != "" {
		out = append(out, "edge")
	}
	return out
}

// maxAuditorView is how old the view of the membership may be before an
// auditor no longer leaves work to others by it, or three Ring intervals when
// that is longer.
const maxAuditorView = time.Minute

// auditorRank is self's place for a lease among the live, serving auditors
// members names. It is 0, so that self leaves nothing to the others, when the
// view is older than maxAge.
func auditorRank(members interface{ View() (ring.View, time.Time) }, self string, maxAge time.Duration,
	since func(time.Time) time.Duration) func(leaseID string) int {
	return func(leaseID string) int {
		view, readAt := members.View()
		if since(readAt) > maxAge {
			return 0
		}
		return view.Rank(ring.AuditorRole, self, leaseID)
	}
}

// auditor starts an auditor member: the runtime on the settle log's
// subscription, the ticker, the pending work and the record topic's stager.
// One of its own joins the membership with the auditor role, so that a
// deploy sees it live; one beside an admission node is on the node's row.
func (p *parts) auditor(cfg Config, c Clients, s *store.Store, settle *settlelog.Log, records *settlelog.Records) error {
	if !cfg.Admission {
		node, err := p.join(cfg, s)
		if err != nil {
			return err
		}
		p.stop(node.Stop)
	}
	rc := cfg.Runtime
	rc.Store, rc.Region, rc.Records, rc.Alert, rc.Clock = s, cfg.Region, auditor.FromRecords(records), cfg.Alert, orNow(cfg.auditorClock)
	rt, err := auditor.New(rc)
	if err != nil {
		return err
	}
	startedAt := time.Now().UTC()
	startupEnd := rt.InitTally(startedAt)
	auditorDone := make(chan struct{})
	sub := settlelog.Subscribe(c.PubSub, cfg.SettleSubscription, cfg.MaxOutstanding)
	src := reporting{Source: auditor.FromSubscription(sub), fail: p.failing("auditor")}
	// An auditor Spanner call under way past auditor.CommitStall, the
	// runtime's, the ticker's, the pending work's or the stager's (one set
	// of calls per process, which the runtime's watchdog reads), ends Run
	// with auditor.ErrCommitStalled, which fails the process (run): the
	// subscription asks again for every record the member held, so the other
	// members take its leases, and the process exits (FailStop), which
	// systemd starts again.
	p.run("auditor", func(ctx context.Context) error {
		defer close(auditorDone)
		return rt.Run(ctx, src)
	})
	p.run("auditor tally", func(ctx context.Context) error {
		runAuditorTally(ctx, rt, startedAt, startupEnd, auditorDone, time.Now, newRealTimer,
			func(line string) { log.Print(line) })
		return nil
	})

	tc := cfg.Ticker
	tc.Store, tc.Log, tc.Region, tc.Clock = s, auditor.FromLog(settle), cfg.Region, orNow(cfg.auditorClock)
	ticker, err := auditor.NewTicker(tc)
	if err != nil {
		return err
	}
	p.run("ticker", ticker.Run)

	pc := cfg.Pending
	pc.Store, pc.Records, pc.Alert = s, auditor.FromRecords(records), cfg.Alert
	if p.members != nil {
		pc.Rank = auditorRank(p.members, cfg.Address, max(maxAuditorView, 3*cfg.Ring), time.Since)
	}
	if cfg.WriteSettles {
		pc.Settles = &auditor.SettleRowsConfig{Store: s, Open: cfg.openHold}
	}
	pending, err := newPending(pc)
	if err != nil {
		return err
	}
	p.run("pending work", pending.Run)

	stager, err := auditor.NewStager(s, cfg.Alert)
	if err != nil {
		return err
	}
	staged := gatedStaged{src: auditor.FromRecordSubscription(settlelog.SubscribeRecords(c.PubSub,
		cfg.RecordSubscription, cfg.MaxOutstanding)), calls: &inFlight{}, fail: p.failing("stager")}
	p.run("stager", func(ctx context.Context) error {
		err := stager.Run(ctx, staged)
		// The subscription can end before its callbacks have, and a
		// callback's record can begin a transaction as it leaves.
		staged.calls.wait()
		stager.Wait()
		return err
	})
	return nil
}

// owners reaches the node's own owner in the process, and the others over
// the network.
type owners struct {
	self   string
	local  *localOwner
	remote frontdoor.HTTPOwners
}

func (o owners) at(address string) frontdoor.Owners {
	if address == o.self {
		return o.local
	}
	return o.remote
}

func (o owners) Authorize(ctx context.Context, address string, req frontdoor.OwnerAuthorize) (frontdoor.OwnerAdmitted,
	error) {
	return o.at(address).Authorize(ctx, address, req)
}

func (o owners) Heartbeat(ctx context.Context, address string, req frontdoor.OwnerHeartbeat) (frontdoor.HeartbeatAnswer,
	error) {
	return o.at(address).Heartbeat(ctx, address, req)
}

func (o owners) Terminal(ctx context.Context, address string, req frontdoor.OwnerTerminal) (
	frontdoor.OwnerTerminalAnswer, error) {
	return o.at(address).Terminal(ctx, address, req)
}

func (o owners) Decided(ctx context.Context, address string, req frontdoor.OwnerDecided) (
	frontdoor.OwnerTerminalAnswer, error) {
	return o.at(address).Decided(ctx, address, req)
}

func (o owners) Ping(ctx context.Context, address string) error {
	return o.at(address).Ping(ctx, address)
}

// inFlight counts the requests a server's handler is serving, so that its
// process stops the parts they call only once each has returned. A request
// that comes after wait began is turned away.
type inFlight struct {
	mu      sync.RWMutex
	ending  bool
	serving sync.WaitGroup
}

// enter counts a call in, unless wait has begun; leave counts it out.
func (f *inFlight) enter() bool {
	f.mu.RLock()
	defer f.mu.RUnlock()
	if f.ending {
		return false
	}
	f.serving.Add(1)
	return true
}

func (f *inFlight) leave() { f.serving.Done() }

func (f *inFlight) wrap(h http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !f.enter() {
			http.Error(w, "stopping", http.StatusServiceUnavailable)
			return
		}
		defer f.leave()
		h.ServeHTTP(w, r)
	})
}

func (f *inFlight) wait() {
	f.mu.Lock()
	f.ending = true
	f.mu.Unlock()
	f.serving.Wait()
}

// localOwner reaches the node's own owner in the process, as
// frontdoor.Direct does: each call's work runs in a goroutine of its own, so
// a call ends with its context, though the owner may finish what it began.
// Unlike Direct's, those goroutines are counted, so the owner is stopped
// only once each has returned.
type localOwner struct {
	local *frontdoor.Local
	calls inFlight
}

// callLocal runs f with the owner and returns its answer, or the context's
// end if that comes first; f starts nothing once the context has ended, nor
// once the process is stopping, when the owner is one no longer reached.
func callLocal[A any](ctx context.Context, lo *localOwner, f func(*frontdoor.Local) A) (A, error) {
	var zero A
	if err := ctx.Err(); err != nil {
		return zero, err
	}
	if !lo.calls.enter() {
		return zero, frontdoor.ErrUnreachable
	}
	answer := make(chan A, 1)
	go func() {
		defer lo.calls.leave()
		if ctx.Err() != nil {
			return
		}
		answer <- f(lo.local)
	}()
	select {
	case a := <-answer:
		return a, nil
	case <-ctx.Done():
		return zero, ctx.Err()
	}
}

func (lo *localOwner) Authorize(ctx context.Context, _ string, req frontdoor.OwnerAuthorize) (frontdoor.OwnerAdmitted,
	error) {
	req.Boot = slices.Clone(req.Boot)
	return callLocal(ctx, lo, func(l *frontdoor.Local) frontdoor.OwnerAdmitted { return l.Authorize(req) })
}

func (lo *localOwner) Heartbeat(ctx context.Context, _ string, req frontdoor.OwnerHeartbeat) (frontdoor.HeartbeatAnswer,
	error) {
	req.Hash, req.Basis, req.Counts = slices.Clone(req.Hash), slices.Clone(req.Basis), req.Counts.Clone()
	return callLocal(ctx, lo, func(l *frontdoor.Local) frontdoor.HeartbeatAnswer { return l.Heartbeat(ctx, req) })
}

func (lo *localOwner) Terminal(ctx context.Context, _ string, req frontdoor.OwnerTerminal) (
	frontdoor.OwnerTerminalAnswer, error) {
	req.Digest = slices.Clone(req.Digest)
	return callLocal(ctx, lo, func(l *frontdoor.Local) frontdoor.OwnerTerminalAnswer { return l.Terminal(ctx, req) })
}

func (lo *localOwner) Decided(ctx context.Context, _ string, req frontdoor.OwnerDecided) (
	frontdoor.OwnerTerminalAnswer, error) {
	return callLocal(ctx, lo, func(l *frontdoor.Local) frontdoor.OwnerTerminalAnswer { return l.Decided(ctx, req) })
}

func (lo *localOwner) Ping(ctx context.Context, _ string) error {
	_, err := callLocal(ctx, lo, func(*frontdoor.Local) struct{} { return struct{}{} })
	return err
}

// gatedStaged is the record topic's subscription as the stager takes it,
// each callback counted: the subscription can end before its callbacks
// have, and the process stops the store they write only once each has
// returned. A message that comes once stopping has begun is left for
// redelivery. The subscription's failure fails the process as soon as
// Receive returns it, before the stager waits for its callbacks.
type gatedStaged struct {
	src   auditor.StagedSource
	calls *inFlight
	fail  func(error)
}

func (g gatedStaged) Receive(ctx context.Context, handle func(context.Context, auditor.Staged)) error {
	err := g.src.Receive(ctx, func(ctx context.Context, s auditor.Staged) {
		if !g.calls.enter() {
			return
		}
		defer g.calls.leave()
		handle(ctx, s)
	})
	if err != nil && ctx.Err() == nil {
		g.fail(err)
	}
	return err
}

// reporting is a settle log subscription whose failure fails the process as
// soon as its Receive returns it: the runtime waits for its handlers before
// it returns, and the process's context may end meanwhile.
type reporting struct {
	auditor.Source
	fail func(error)
}

func (r reporting) Receive(ctx context.Context, handle func(context.Context, auditor.Delivery)) error {
	err := r.Source.Receive(ctx, handle)
	if err != nil && ctx.Err() == nil {
		r.fail(err)
	}
	return err
}

// alertOutput is where the default alert writes: the process's standard
// error, which Cloud Logging reads.
var alertOutput io.Writer = os.Stderr

// writeAlert writes an alert as one line of JSON, as Cloud Logging reads a
// process's standard error: severity ERROR, under the plain name Cloud
// Logging's own agents read and under the Ops Agent's special field, which
// a node's journal reaches Cloud Logging through; the message, the subject,
// and the alert's kind (auditor.AlertKind) as the label fastpath_alert,
// which the alert policies match (docs/runbooks/fastpath-alerts.md). It
// carries what the alert carries: a lease or an authorization and what
// happened, never a record's contents.
func writeAlert(w io.Writer, subject, what string) {
	writeAlertOf(w, subject, what, auditor.AlertKind(what))
}

// writeAlertOf is writeAlert with its kind given: an alert that is not the
// auditor's (edge.AlertWouldAdmit).
func writeAlertOf(w io.Writer, subject, what, kind string) {
	line, err := json.Marshal(map[string]any{
		"message":                       "fastpath alert: " + what,
		"subject":                       subject,
		"logging.googleapis.com/labels": map[string]string{"fastpath_alert": kind},
	})
	if err != nil {
		log.Printf("alert: %s: %s", subject, what)
		return
	}
	// The line's severity is the journal's priority: systemd reads a
	// service's stdout line's "<3>" prefix as PRIORITY=3 (err) and strips
	// it, and the Ops Agent's journald receiver maps that priority to the
	// entry's ERROR. A severity written inside the JSON instead, the
	// agent's special field included, is parsed but outranked by the
	// priority (seen in Cloud Logging as INFO alerts, 2026-10-14).
	fmt.Fprintln(w, "<3>"+string(line))
}

// writeError writes an error-severity line with journald's "<3>" priority
// prefix, the same way writeAlertOf writes alerts, keeping the line unchanged.
func writeError(w io.Writer, line string) {
	fmt.Fprintln(w, "<3>"+line)
}

// ownerTallyLine is the owner's period line: what its records waited from
// hand-over to acknowledgement, the most a lease awaited at once, the
// publishes that failed, and how long heartbeats and terminals took to
// answer, each slow count past 500 ms (owner's slowAnswer), the front
// door's wait for an owner;
// then the settle log's calls: the batches sent, so the hedges read as a
// share of them, the hedges sent, the batches a hedge acknowledged, those
// a hedge was withheld from by its size or budget, and of those, the ones
// withheld for their size;
// then winning settles decided by the owner, grouped by each hold's last
// gateway heartbeat sequence class.
func ownerTallyLine(t owner.Tally, c settlelog.Calls) string {
	var avg time.Duration
	if t.Acks > 0 {
		avg = t.AckTotal / time.Duration(t.Acks)
	}
	return fmt.Sprintf("fastpath owner: acks=%d ack_avg_ms=%d ack_max_ms=%d acks_slow=%d depth_max=%d "+
		"publish_failures=%d heartbeats=%d heartbeat_max_ms=%d heartbeats_slow=%d terminals=%d "+
		"terminal_max_ms=%d terminals_slow=%d publish_calls=%d publish_hedges=%d hedges_won=%d hedges_withheld=%d "+
		"hedges_withheld_size=%d settle_seq_0=%d settle_seq_1=%d settle_seq_2_9=%d settle_seq_10p=%d",
		t.Acks, avg.Milliseconds(), t.AckMax.Milliseconds(), t.AcksSlow, t.DepthMax, t.PublishFailures, t.Heartbeats,
		t.HeartbeatMax.Milliseconds(), t.HeartbeatsSlow, t.Terminals, t.TerminalMax.Milliseconds(), t.TerminalsSlow,
		c.Batches, c.Hedges, c.Won, c.Withheld, c.WithheldSize,
		t.SettleSeq0, t.SettleSeq1, t.SettleSeq2To9, t.SettleSeq10Plus)
}

// openHold opens an envelope that any of the keys a process takes sealed, for
// the record comparer and the settle writer.
func (c Config) openHold(sealed string) (auditor.SealedHold, bool) {
	e, err := frontdoor.OpenWith(append([][]byte{c.Key}, c.AcceptKeys...), sealed)
	return auditor.SealedHold{Auth: e.Auth, Lease: store.LeaseRef{Workspace: e.Workspace, LeaseID: e.Lease},
		Estimate: e.Estimate, Stream: e.Stream, EndOfLife: e.EndOfLife, Admission: e.Admission}, err == nil
}

// frontDoorTallyLine is the front door's period line: the settles whose
// full record was acknowledged, the longest wait for one, and those past
// the publish's share, which took from the owner's and the peer's waits;
// the calls to owners and peers the budget left less than their wait that
// did not answer, kept as no evidence; and the answers returned Failed, by
// why: the publish not acknowledged in time or failed, the gateway's request
// ended, the owner answered Failed, the drain log's append failed, a refused
// append's disposition read failed, or an owner's admitted envelope failed
// OpenWith.
func frontDoorTallyLine(t frontdoor.Tally) string {
	f := t.Failed
	return fmt.Sprintf("fastpath front door: published=%d publish_max_ms=%d published_late=%d calls_short=%d "+
		"failed_publish_timeout=%d failed_publish_error=%d failed_gone=%d failed_owner=%d failed_append=%d "+
		"failed_disposition=%d failed_admit_envelope=%d",
		t.Published, t.PublishMax.Milliseconds(), t.PublishedLate, t.Short, f.PublishTimeout, f.PublishError, f.Gone,
		f.Owner, f.Append, f.Disposition, f.AdmitEnvelope)
}

// auditorTallyGrace delays each aligned 1-minute auditor summary past
// auditor.StoreDeadline (15 s) plus a 5 s skew margin so in-flight commits
// from that minute normally publish before its bucket is emitted.
const auditorTallyGrace = 20 * time.Second

func newRealTimer(d time.Duration) (<-chan time.Time, func()) {
	t := time.NewTimer(d)
	return t.C, func() { t.Stop() }
}

// runAuditorTally emits each aligned 1-minute auditor summary and its sibling
// drain_settle_seq line after auditorTallyGrace (including quiet minutes) using
// the startedAt and startupEnd captured synchronously before starting
// Runtime.Run. When ctx ends or auditorDone closes, it waits for auditorDone
// before flushing any remaining buckets via FlushTally.
func runAuditorTally(ctx context.Context, rt *auditor.Runtime, startedAt, startupEnd time.Time,
	auditorDone <-chan struct{}, now func() time.Time,
	newTimer func(time.Duration) (<-chan time.Time, func()), emit func(string)) {
	flush := func() {
		<-auditorDone
		for _, t := range rt.FlushTally(now().UTC(), startedAt) {
			emit(auditorTallyLine(t))
			emit(t.DrainSettleSeqLine())
		}
	}
	nextEnd := startupEnd
	first := true
	for {
		due := nextEnd.Add(auditorTallyGrace)
		for {
			cur := now().UTC()
			if !cur.Before(due) {
				break
			}
			ch, stop := newTimer(due.Sub(cur))
			select {
			case <-ctx.Done():
				stop()
				flush()
				return
			case <-auditorDone:
				stop()
				flush()
				return
			case <-ch:
				stop()
			}
		}
		select {
		case <-ctx.Done():
			flush()
			return
		case <-auditorDone:
			flush()
			return
		default:
		}
		periodS := int64(60)
		if first {
			periodS = min(59, max(0, int64(startupEnd.Sub(startedAt).Seconds())))
			first = false
		}
		t := rt.TakeTally(nextEnd, now().UTC(), periodS, periodS == 60)
		emit(auditorTallyLine(t))
		emit(t.DrainSettleSeqLine())
		nextEnd = nextEnd.Add(time.Minute)
	}
}

// auditorTallyLine formats the auditor's aligned 1-minute summary line by
// delegating directly to auditor.Tally.Line.
func auditorTallyLine(t auditor.Tally) string { return t.Line() }
