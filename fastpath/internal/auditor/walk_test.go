package auditor

import (
	"context"
	"errors"
	"fmt"
	"math/rand"
	"os"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	ac "github.com/Lore-Hex/quill-router/fastpath/internal/auditorcommit"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// The member walks run AuditorCommit's shadow (internal/auditorcommit) at
// random, a member of this package beside each of the shadow's members and
// real Refill calls beside each of the shadow's refillers. Each step a member
// or refiller takes in the shadow, the walk drives the real member, refill,
// and (in TestTheMemberWalksWithRealStore) real Spanner store with the same
// input, and after it holds the real memory and stored rows to the shadow's
// state: progress, version, the audit's sum, open holds, winners, whether it
// loaded them, what it would book, S, gap_seq, the fault, and whether it has
// anything to commit.
var walkConfig = ac.Config{
	Auths: []string{"a1", "a2"}, Members: []string{"m1", "m2"}, Refillers: []string{"r1", "r2"}, MaxSeq: 4,
	MaxSnap: 2, MaxDup: 2, MaxAhead: 1, MaxLate: 1, MaxRaise: 2, MaxAssign: 2, MaxCrash: 2, MaxAppend: 2,
	Lying: true,
}

const (
	walkSteps = 160
	walkSkew  = 2 * time.Second
)

var (
	errWalkDone          = errors.New("walk ended before refill committed")
	errWalkPartial       = errors.New("walk stopped refill after partial commit")
	errWalkSwitchPartial = errors.New("walk switched paused refill to partial commit")
)

// walkWeights: the lease drains, and members crash, less often than the
// shadow's other steps, so that walks spend longer on an open lease.
var walkWeights = map[string]int{"MarkDraining": 1, "Crash": 1}

// storeWalkWeights favors the gap and refill steps so a small number of walks
// on the Spanner emulator reaches every refill path and concurrent refill race.
var storeWalkWeights = map[string]int{
	"MarkDraining": 2, "Crash": 1, "StoreAhead": 8, "Gap": 8, "FenceTick": 8,
	"RefillRead": 12, "RefillPartial": 12, "RefillFinish": 6, "RefillReread": 12,
}

const walkWeight = 4

// TestTheMemberWalksWithAuditorCommit runs FASTPATH_MEMBER_WALKS walks
// (default 3000) from FASTPATH_WALK_SEED (default a fixed seed). Runs of
// the default size or more must make every kind of step; a smaller one, to
// replay a seed, need not.
func TestTheMemberWalksWithAuditorCommit(t *testing.T) {
	walks, seed := 3000, int64(20261008)
	if v := os.Getenv("FASTPATH_MEMBER_WALKS"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 {
			t.Fatalf("FASTPATH_MEMBER_WALKS=%q", v)
		}
		walks = n
	}
	if v := os.Getenv("FASTPATH_WALK_SEED"); v != "" {
		n, err := strconv.ParseInt(v, 10, 64)
		if err != nil {
			t.Fatalf("FASTPATH_WALK_SEED=%q", v)
		}
		seed = n
	}
	t.Logf("FASTPATH_WALK_SEED=%d", seed)
	seen := map[string]int{}
	for i := range walks {
		w := newMemberWalk(t, seed+int64(i))
		w.run()
		for k, n := range w.seen {
			seen[k] += n
		}
	}
	keys := make([]string, 0, len(seen))
	for k := range seen {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	var b strings.Builder
	for _, k := range keys {
		fmt.Fprintf(&b, " %s=%d", k, seen[k])
	}
	t.Logf("steps:%s", b.String())
	for _, k := range []string{"Load open", "Load draining", "Load while gap stands", "LoadWinners",
		"ApplyRecord heartbeat", "ApplyRecord settle", "ApplyRecord refund", "ApplyRecord ckpt",
		"a wrong checkpoint", "SkipRecord", "SkipRecord past S", "Gap", "ApplyTick", "ApplyTick behind",
		"ApplyTick with S known", "ApplyRow", "ApplyRow settle", "ApplyRow reap", "a row with a winner",
		"Commit", "Commit with S", "Commit with a fault", "Commit from the drain log", "Commit found draining",
		"Reread", "Reread after refill", "Crash", "Close", "Close after refill",
		"RefillRead", "RefillRead after partial", "RefillPartial", "RefillFinish", "RefillReread",
		"Refill with a fault"} {
		if seen[k] == 0 && walks >= 3000 {
			t.Errorf("no walk made a %s", k)
		}
	}
}

var realStoreChecked = map[string]bool{
	"Raise": true, "MarkDraining": true, "FrontDoorAppend": true, "Gap": true, "Reap": true,
	"Commit": true, "Reread": true, "Close": true,
	"RefillRead": true, "RefillPartial": true, "RefillFinish": true, "RefillReread": true,
}

var realStoreDrainChecked = map[string]bool{
	"FrontDoorAppend": true, "Reap": true, "RefillFinish": true, "Close": true,
}

// TestTheMemberWalksWithRealStore runs walks of AuditorCommit against the real
// Spanner store and the real auditor (members and Refill together), checking
// the stored lease, hold, winner, and drain rows after every store step.
func TestTheMemberWalksWithRealStore(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	walks, seed := 4, int64(20261008)
	if v := os.Getenv("FASTPATH_STORE_WALKS"); v != "" {
		n, err := strconv.Atoi(v)
		if err != nil || n < 1 {
			t.Fatalf("FASTPATH_STORE_WALKS=%q", v)
		}
		walks = n
	}
	if v := os.Getenv("FASTPATH_STORE_WALK_SEED"); v != "" {
		n, err := strconv.ParseInt(v, 10, 64)
		if err != nil {
			t.Fatalf("FASTPATH_STORE_WALK_SEED=%q", v)
		}
		seed = n
	}
	cfg := store.Config{
		LiveFor: time.Minute, Window: 30 * time.Second, Skew: walkSkew,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute,
		Allowance: 1_000_000, RequiredTier: 3,
	}
	s, err := store.New(shared, cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("FASTPATH_STORE_WALK_SEED=%d", seed)
	seen := map[string]int{}
	for i := range walks {
		w := newRealStoreMemberWalk(t, s, cfg, seed+int64(i))
		w.run()
		for k, n := range w.seen {
			seen[k] += n
		}
	}
	keys := make([]string, 0, len(seen))
	for k := range seen {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	var b strings.Builder
	for _, k := range keys {
		fmt.Fprintf(&b, " %s=%d", k, seen[k])
	}
	t.Logf("store walk steps:%s", b.String())
	for _, k := range []string{"Gap", "Load while gap stands", "RefillRead", "RefillRead after partial",
		"RefillPartial", "RefillFinish", "RefillReread", "Reread after refill", "Close", "Close after refill",
		"StopForAge refused young", "aged lease refilled", "StopForAge refused with S"} {
		if seen[k] == 0 && walks >= 4 {
			t.Errorf("no real-store walk made a %s", k)
		}
	}
}

type walkRefillOutcome struct {
	res     RefillResult
	err     error
	commits int
}

type walkRefiller struct {
	archive   Archive
	bySeq     map[int64]record.Record
	loaded    store.Loaded
	grantedAt time.Time
	top       int64
	decide    chan error
	done      chan walkRefillOutcome
}

type walkGateStore struct {
	base      RefillStore
	loaded    store.Loaded
	grantedAt time.Time
	commits   int
}

func (g *walkGateStore) Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
	l, err := g.base.Load(ctx, ref)
	if err == nil {
		g.loaded = l
	}
	return l, err
}

func (g *walkGateStore) GrantedAt(ctx context.Context, ref store.LeaseRef) (time.Time, bool, error) {
	t, ok, err := g.base.GrantedAt(ctx, ref)
	if err == nil && ok {
		g.grantedAt = t
	}
	return t, ok, err
}

func (g *walkGateStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	g.commits++
	return g.base.Commit(ctx, reqs)
}

type walkPartialStore struct {
	base      RefillStore
	loaded    store.Loaded
	grantedAt time.Time
	commits   int
}

func (p *walkPartialStore) Load(context.Context, store.LeaseRef) (store.Loaded, error) {
	return p.loaded, nil
}

func (p *walkPartialStore) GrantedAt(context.Context, store.LeaseRef) (time.Time, bool, error) {
	return p.grantedAt, true, nil
}

func (p *walkPartialStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	p.commits++
	if p.commits > 1 {
		return nil, time.Time{}, errWalkPartial
	}
	return p.base.Commit(ctx, reqs)
}

type walkShadowStore struct {
	w       *memberWalk
	from    ac.State
	to      ac.State
	lastReq store.CommitRequest
	hasReq  bool
}

func (s *walkShadowStore) Load(context.Context, store.LeaseRef) (store.Loaded, error) {
	return s.w.loaded(s.w.state), nil
}

func (s *walkShadowStore) GrantedAt(context.Context, store.LeaseRef) (time.Time, bool, error) {
	return start, true, nil
}

func (s *walkShadowStore) Commit(_ context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	if len(reqs) != 1 {
		return nil, time.Time{}, fmt.Errorf("refill committed %d leases, want 1", len(reqs))
	}
	req := reqs[0]
	if req.ReadVersion != int64(s.from.Ver) {
		return []store.CommitResult{{Ref: s.w.ref, Refused: store.RefusedVersion}}, s.w.tickPub(), nil
	}
	s.lastReq = req
	s.hasReq = true
	return []store.CommitResult{{
		Ref: s.w.ref, NewVersion: int64(s.to.Ver), State: "draining", AuditFault: req.AuditFault,
	}}, s.w.tickPub(), nil
}

type memberWalk struct {
	t         *testing.T
	c         ac.Config
	ref       store.LeaseRef
	real      *store.Store
	storeCfg  store.Config
	fence     time.Time
	shortfall int64
	weights   map[string]int
	rng       *rand.Rand
	seed      int64
	state     ac.State
	members   [ac.MaxMembers]*Lease
	refillers [ac.MaxRefillers]*walkRefiller
	shadow    *walkShadowStore
	// knewFault: the member knows the lease has its audit fault, stored
	// when it loaded the lease or by its own commit; a later wrong
	// checkpoint stores none (the first stands), though the shadow's
	// member raises it again.
	knewFault [ac.MaxMembers]bool
	// tick is the last tick a commit stored, which a load reads.
	tick            int64
	refillCommitted bool
	refillFinished  bool
	aged            bool
	history         []string
	seen            map[string]int
}

func newMemberWalk(t *testing.T, seed int64) *memberWalk {
	t.Helper()
	rng := rand.New(rand.NewSource(seed))
	c := walkConfig
	c.Grant = 1 + rng.Intn(4)
	c.Holder = rng.Intn(len(c.Members))
	if err := c.Validate(); err != nil {
		t.Fatal(err)
	}
	w := &memberWalk{
		t: t, c: c, ref: ref, fence: fence, weights: walkWeights,
		rng: rng, seed: seed, state: c.Init(), seen: map[string]int{},
	}
	w.shadow = &walkShadowStore{w: w}
	return w
}

func newRealStoreMemberWalk(t *testing.T, s *store.Store, cfg store.Config, seed int64) *memberWalk {
	t.Helper()
	rng := rand.New(rand.NewSource(seed))
	c := walkConfig
	c.Grant = 1 + rng.Intn(4)
	c.Holder = rng.Intn(len(c.Members))
	if err := c.Validate(); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{
		storetest.Enabled(ws),
		storetest.Member(grantee.Node, grantee.Epoch),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(1000), "trust_tier": int64(3),
		}),
	}); err != nil {
		t.Fatal(err)
	}
	leaseID := store.NewLeaseID()
	got, err := s.Grant(ctx, store.GrantRequest{
		Workspace: ws, LeaseID: leaseID, Region: "us-central1", Owner: grantee,
		Amount: int64(c.Grant), KeyStatusVersion: 7,
	})
	if err != nil || got.Refused != "" {
		t.Fatalf("Grant: %+v %v", got, err)
	}
	return &memberWalk{
		t: t, c: c, ref: store.LeaseRef{Workspace: ws, LeaseID: leaseID},
		real: s, storeCfg: cfg, weights: storeWalkWeights,
		rng: rng, seed: seed, state: c.Init(), seen: map[string]int{},
	}
}

func (w *memberWalk) fatalf(format string, args ...any) {
	w.t.Helper()
	w.t.Fatalf("member walk %d (grant %d, holder %s), after %s: %s", w.seed, w.c.Grant, w.c.Members[w.c.Holder],
		strings.Join(w.history, " "), fmt.Sprintf(format, args...))
}

func (w *memberWalk) run() {
	w.t.Helper()
	defer func() {
		for r, rf := range w.refillers {
			if rf == nil {
				continue
			}
			rf.decide <- errWalkDone
			<-rf.done
			w.refillers[r] = nil
		}
	}()
	if w.real != nil {
		w.checkRealStore(false)
	}
	for range walkSteps {
		next := w.steps()
		if len(next) == 0 {
			break
		}
		tr := w.choose(next)
		w.history = append(w.history, tr.Action)
		if !w.step(tr) {
			break
		}
		w.state = tr.To
		for m := range int8(len(w.c.Members)) {
			w.compare(m)
		}
		if name, _ := label(tr.Action); w.real != nil && realStoreChecked[name] {
			w.checkRealStore(realStoreDrainChecked[name])
		}
	}
	if w.real != nil {
		ctx := context.Background()
		if problems, err := w.real.CheckIdentity(ctx, w.ref.Workspace); err != nil || len(problems) > 0 {
			w.fatalf("CheckIdentity: %v %v", problems, err)
		}
		if problems, err := w.real.CheckWinners(ctx, w.ref.Workspace); err != nil || len(problems) > 0 {
			w.fatalf("CheckWinners: %v %v", problems, err)
		}
	}
}

// steps are the shadow's, but for a member's ApplyRow before it knows S is
// stored and for RefillPartial cut points that refill's commit budget cannot
// split at. The shadow's member reads S off the lease's row on ApplyRow; a
// real one knows S only from its load or its own commit, and one whose version
// is behind reads the lease again (Reread) before it reads the drain log.
func (w *memberWalk) steps() []ac.Transition {
	var out []ac.Transition
	for _, tr := range w.c.Next(w.state) {
		name, args := label(tr.Action)
		if name == "RefillPartial" {
			r := index(w.c.Refillers, args[0])
			k, err := strconv.ParseInt(args[1], 10, 64)
			if err != nil {
				w.fatalf("parse RefillPartial %q: %v", tr.Action, err)
			}
			if _, why, ok := w.refillSplitLimits(w.refillers[r], k); !ok {
				w.seen[why]++
				continue
			}
		}
		if name == "ApplyRow" {
			if l := w.members[index(w.c.Members, args[0])]; l != nil && !l.sStored {
				w.seen["ApplyRow left to a re-read"]++
				continue
			}
		}
		out = append(out, tr)
	}
	return out
}

func (w *memberWalk) choose(next []ac.Transition) ac.Transition {
	weight := func(tr ac.Transition) int {
		name, _ := label(tr.Action)
		if n, ok := w.weights[name]; ok {
			return n
		}
		return walkWeight
	}
	total := 0
	for _, tr := range next {
		total += weight(tr)
	}
	n := w.rng.Intn(total)
	for _, tr := range next {
		if n -= weight(tr); n < 0 {
			return tr
		}
	}
	panic("unreachable")
}

func label(action string) (string, []string) {
	i := strings.IndexByte(action, '(')
	if i < 0 {
		return action, nil
	}
	return action[:i], strings.Split(action[i+1:len(action)-1], ",")
}

func index(names []string, name string) int8 {
	for i, n := range names {
		if n == name {
			return int8(i)
		}
	}
	return -1
}

var stateNames = map[int8]string{ac.Open: "open", ac.Draining: "draining", ac.Closed: "closed"}

// step gives the real member, refill, and store the step the shadow takes,
// from the state before it, and reports whether the walk goes on: it ends at
// the close, which the offline member walk does not make.
func (w *memberWalk) step(tr ac.Transition) bool {
	w.t.Helper()
	ctx := context.Background()
	from := w.state
	name, args := label(tr.Action)
	switch name {
	case "RefillRead":
		w.refillRead(index(w.c.Refillers, args[0]), from)
		return true
	case "RefillPartial":
		k, err := strconv.ParseInt(args[1], 10, 64)
		if err != nil {
			w.fatalf("parse RefillPartial %q: %v", tr.Action, err)
		}
		w.refillPartial(index(w.c.Refillers, args[0]), k, from, tr.To)
		return true
	case "RefillFinish":
		w.refillFinish(index(w.c.Refillers, args[0]), from, tr.To)
		return true
	case "RefillReread":
		w.refillReread(index(w.c.Refillers, args[0]), from)
		return true
	case "Raise":
		if w.real != nil {
			got, err := w.real.ShortfallWrite(ctx, grantee, w.ref, w.shortfall+1)
			if err != nil || got.Refused != "" || got.Rise != 1 {
				w.fatalf("ShortfallWrite: %+v %v", got, err)
			}
			w.shortfall++
		}
		return true
	case "MarkDraining":
		if w.real != nil {
			ok, _, err := w.real.OwnerMarkDraining(ctx, grantee, w.ref)
			if err != nil || !ok {
				w.fatalf("OwnerMarkDraining: %v %v", ok, err)
			}
			row, _, err := w.real.ReadLease(ctx, w.ref)
			if err != nil || !row.FenceTime.Valid {
				w.fatalf("ReadLease after draining: %+v %v", row, err)
			}
			w.fence = row.FenceTime.Time
		}
		return true
	case "FrontDoorAppend":
		if w.real != nil {
			a := index(w.c.Auths, args[0])
			recID := fmt.Sprintf("d%d", from.DrainLen+1)
			got, err := w.real.Append(ctx, store.DrainTerminal{
				Ref: w.ref, AuthorizationID: w.c.Auths[a], RecordID: recID, Kind: "settle",
				Charge: ac.DoorCharge, Estimate: ac.DoorCharge, Digest: sum("drain " + recID),
				Money: []byte(`{}`), Cause: "walk",
			})
			if err != nil || got.Refused != "" || got.Raise != 0 {
				w.fatalf("Append: %+v %v", got, err)
			}
		}
		return true
	}
	if len(args) == 0 || index(w.c.Members, args[0]) < 0 {
		return true // the owner's or the log's
	}
	m := index(w.c.Members, args[0])
	l := w.members[m]
	switch name {
	case "Load":
		var loaded store.Loaded
		if w.real != nil {
			var err error
			loaded, err = w.real.Load(ctx, w.ref)
			if err != nil {
				w.fatalf("member %s's store load: %v", args[0], err)
			}
		} else {
			loaded = w.loaded(from)
		}
		got, err := Load(w.ref, loaded, walkSkew)
		if err != nil {
			w.fatalf("member %s's load: %v", args[0], err)
		}
		w.members[m], w.knewFault[m] = got, from.Alert
		w.seen["Load "+stateNames[from.St]]++
		if from.Gap {
			w.seen["Load while gap stands"]++
		}
	case "LoadWinners":
		var row store.Lease
		var packs []store.Pack
		if w.real != nil {
			var err error
			row, _, err = w.real.ReadLease(ctx, w.ref)
			if err != nil {
				w.fatalf("member %s's read lease: %v", args[0], err)
			}
			packs, _, err = w.real.LoadWinners(ctx, w.ref)
			if err != nil {
				w.fatalf("member %s's load winners: %v", args[0], err)
			}
		} else {
			row, packs = w.leaseRow(from), w.packs(from)
		}
		if err := l.LoadWinners(row, packs); err != nil {
			w.fatalf("member %s's winners: %v", args[0], err)
		}
		w.seen[name]++
	case "ApplyRecord", "SkipRecord", "Gap":
		r := from.Log[from.Pos[m]-1]
		want := map[string]Outcome{"ApplyRecord": Applied, "SkipRecord": Skipped, "Gap": Gap}[name]
		if got, err := l.Apply(w.record(r), start); err != nil || got != want {
			w.fatalf("member %s applies %+v: %v %v, and the shadow's step is %s", args[0], r, got, err, name)
		}
		if name == "Gap" && w.real != nil {
			ok, _, err := w.real.StopForGap(ctx, w.ref, l.version, int64(r.Seq))
			if err != nil || !ok {
				w.fatalf("member %s StopForGap: %v %v", args[0], ok, err)
			}
		}
		w.count(name, r, from.Mem[m])
	case "ApplyTick":
		w.applyTick(m, from)
	case "ApplyRow":
		r := from.Drain[from.Dpos[m]-1]
		var row store.DrainRow
		if w.real != nil {
			rows, _, err := w.real.ReadDrainSince(ctx, w.ref, time.Time{})
			if err != nil {
				w.fatalf("member %s reads drain log: %v", args[0], err)
			}
			if len(rows) != int(from.DrainLen) {
				w.fatalf("member %s read %d drain rows, shadow has %d", args[0], len(rows), from.DrainLen)
			}
			row = rows[from.Dpos[m]-1]
		} else {
			row = w.row(from, r)
		}
		if err := l.ApplyRow(row); err != nil {
			w.fatalf("member %s applies row %+v: %v", args[0], r, err)
		}
		w.seen[name]++
		w.seen["ApplyRow "+map[int8]string{ac.KSettle: "settle", ac.KReap: "reap"}[r.K]]++
		if from.Mem[m].Win[r.A] != ac.NoWin {
			w.seen["a row with a winner"]++
		}
	case "Reap":
		if w.real != nil {
			a := index(w.c.Auths, args[1])
			recID := fmt.Sprintf("d%d", from.DrainLen+1)
			reapAt := deadline.Add(w.storeCfg.Grace + time.Second)
			refused, _, err := w.real.Reap(ctx, w.ref, l.version, reapAt, store.ReapRow{
				AuthorizationID: w.c.Auths[a], RecordID: recID,
				Charge: int64(from.Mem[m].Holds[a]), Estimate: 100,
				SnapshotOwnerSeq: w.snapSeq(from, a, from.Mem[m].Holds[a]),
				Digest:           sum("reap " + recID), Money: []byte(`{}`),
			})
			if err != nil || refused != "" {
				w.fatalf("member %s Reap %s: %q %v", args[0], args[1], refused, err)
			}
		}
		w.seen[name]++
	case "Commit":
		if w.real != nil && !w.aged && from.S == ac.NoS && !from.Gap {
			if ok, _, err := w.real.StopForAge(ctx, w.ref, l.version, 0); err != nil || ok {
				w.fatalf("StopForAge on young lease: ok=%v err=%v", ok, err)
			}
			w.seen["StopForAge refused young"]++
		}
		w.commit(m, from, tr.To)
	case "Reread":
		if l != nil {
			var res store.CommitResult
			if w.real != nil {
				results, _, err := w.real.Commit(ctx, []store.CommitRequest{l.Request()})
				if err != nil || len(results) != 1 || results[0].Refused != store.RefusedVersion {
					w.fatalf("member %s's stale commit: %+v %v", args[0], results, err)
				}
				res = results[0]
			} else {
				res = store.CommitResult{Ref: w.ref, Refused: store.RefusedVersion}
			}
			if err := l.Committed(res); !errors.Is(err, ErrReread) {
				w.fatalf("member %s's refused commit: %v", args[0], err)
			}
		}
		w.members[m], w.knewFault[m] = nil, false
		w.seen[name]++
		if w.refillCommitted {
			w.seen["Reread after refill"]++
		}
	case "Crash":
		w.members[m], w.knewFault[m] = nil, false
		w.seen[name]++
	case "Close":
		if w.real != nil {
			rows, drainRead, err := w.real.ReadDrainSince(ctx, w.ref, time.Time{})
			if err != nil || len(rows) != int(from.DrainLen) {
				w.fatalf("member %s ReadDrainSince before close: %d %v", args[0], len(rows), err)
			}
			row, _, err := w.real.ReadLease(ctx, w.ref)
			if err != nil {
				w.fatalf("member %s ReadLease before close: %v", args[0], err)
			}
			closeAt := row.Expiry.Add(w.storeCfg.MaxLife + w.storeCfg.Grace + time.Second)
			res, err := w.real.CloseLease(ctx, w.ref, l.version, drainRead, closeAt)
			if err != nil || res.Refused != "" || res.NewVersion != int64(tr.To.Ver) {
				w.fatalf("member %s CloseLease: %+v %v", args[0], res, err)
			}
			w.state = tr.To
			w.checkRealStore(true)
		}
		w.seen[name]++
		if w.refillFinished {
			w.seen["Close after refill"]++
		}
		return false
	}
	return true
}

func (w *memberWalk) refillStore() RefillStore {
	if w.real != nil {
		return w.real
	}
	return w.shadow
}

func (w *memberWalk) tickPub() time.Time {
	return w.fence.Add(walkSkew + time.Second).UTC()
}

func (w *memberWalk) tickRecord(n int64, at time.Time) record.Record {
	r := tick(n, at)
	r.Lease = w.ref.LeaseID
	return r
}

func (w *memberWalk) refillArchive(s ac.State) (Archive, map[int64]record.Record, int64) {
	w.t.Helper()
	tickAt := w.fence.Add(walkSkew)
	tickPub := w.tickPub()
	tickRec := w.tickRecord(w.tick+1, tickAt)
	bySeq := map[int64]record.Record{}
	var top int64
	var msgs []ArchivedMessage
	for _, r := range s.Log[:s.LogLen] {
		if r.K == ac.KTick {
			data, err := record.Encode(tickRec)
			if err != nil {
				w.fatalf("encode fence tick: %v", err)
			}
			msgs = append(msgs, ArchivedMessage{Data: data, Published: tickPub})
			continue
		}
		rec := w.record(r)
		data, err := record.Encode(rec)
		if err != nil {
			w.fatalf("encode owner record %+v: %v", r, err)
		}
		msgs = append(msgs, ArchivedMessage{Data: data, Published: tickPub.Add(-time.Second)})
		if rec.Seq > int64(s.Prog) {
			bySeq[rec.Seq] = rec
		}
		if rec.Seq > top {
			top = rec.Seq
		}
	}
	return Archive{
		Messages:      msgs,
		SampledAt:     tickPub.Add(RefillTickMargin + time.Minute),
		OldestUnacked: 30 * time.Second,
	}, bySeq, top
}

// refillSplitLimits finds a refillLimits cap that lets refill apply records
// (applied + 1)..k and return Full on record k + 1. Where refill cannot split
// at k because the next item adds zero budget cost or an earlier hold removal
// lowered the budget below a prior record, it returns the left-out reason.
func (w *memberWalk) refillSplitLimits(rf *walkRefiller, k int64) (refillLimits, string, bool) {
	w.t.Helper()
	if rf == nil {
		w.fatalf("RefillPartial for inactive refiller")
	}
	if k == rf.top {
		// Without stored handoff chunks, the fence tick adds zero budget cost,
		// so refill folds it into the commit and clears gap_seq with S.
		return refillLimits{}, "RefillPartial at top left out", false
	}
	nextRec, ok := rf.bySeq[k+1]
	if !ok {
		w.fatalf("missing record %d in refiller archive up to %d", k+1, rf.top)
	}
	if nextRec.Kind == record.Checkpoint {
		// A zero-return checkpoint adds zero budget cost, so Lease.Apply never returns Full before it.
		return refillLimits{}, "RefillPartial before checkpoint left out", false
	}
	sim, err := Load(w.ref, rf.loaded, walkSkew)
	if err != nil {
		w.fatalf("simulate refill load: %v", err)
	}
	applied := rf.loaded.Lease.AppliedSeq
	var maxNeedBytes, maxNeedMut, maxNeedPack int
	for seq := applied + 1; seq <= k; seq++ {
		rec := rf.bySeq[seq]
		cost, err := sim.recordCost(rec)
		if err != nil {
			w.fatalf("simulate recordCost %d: %v", seq, err)
		}
		if sim.dirty && (cost.bytes > 0 || cost.mutations > 0 || cost.packBytes > 0) {
			maxNeedBytes = max(maxNeedBytes, sim.commitBytes()+cost.bytes)
			maxNeedMut = max(maxNeedMut, sim.commitMutations()+cost.mutations)
			if cost.packBytes > 0 && len(sim.won) > 0 {
				maxNeedPack = max(maxNeedPack, sim.packBytes()+1+cost.packBytes)
			}
		}
		if out, err := sim.Apply(rec, start); err != nil || out != Applied {
			w.fatalf("simulate apply %d: %v %v", seq, out, err)
		}
	}
	nextCost, err := sim.recordCost(nextRec)
	if err != nil {
		w.fatalf("simulate next recordCost %d: %v", k+1, err)
	}
	if nextCost.packBytes > 0 && len(sim.won) > 0 {
		if need := sim.packBytes() + 1 + nextCost.packBytes; need > maxNeedPack && need-1 <= store.MaxPackBytes {
			return refillLimits{maxPackBytes: need - 1}, "", true
		}
	}
	if nextCost.bytes > 0 {
		if need := sim.commitBytes() + nextCost.bytes; need > maxNeedBytes && need-1 <= store.MaxCommitBytes {
			return refillLimits{maxCommitBytes: need - 1}, "", true
		}
	}
	if nextCost.mutations > 0 {
		if need := sim.commitMutations() + nextCost.mutations; need > maxNeedMut && need-1 <= store.MaxCommitMutations {
			return refillLimits{maxCommitMutations: need - 1}, "", true
		}
	}
	// Removing an earlier hold lowered the commit cost at k below a prior record's peak.
	return refillLimits{}, "RefillPartial below earlier peak cost left out", false
}

func (w *memberWalk) refillRead(r int8, from ac.State) {
	w.t.Helper()
	if w.refillers[r] != nil {
		w.fatalf("refiller %s already active", w.c.Refillers[r])
	}
	if w.real != nil && !w.aged && w.seed%2 == 0 {
		ctx := context.Background()
		_, now, err := w.real.ReadLease(ctx, w.ref)
		if err != nil {
			w.fatalf("ReadLease before aging: %v", err)
		}
		agedAt := now.Add(-26 * 24 * time.Hour).UTC().Truncate(time.Microsecond)
		if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_lease SET granted_at = @g WHERE workspace_id = @w AND lease_id = @l`,
				Params: map[string]any{"w": w.ref.Workspace, "l": w.ref.LeaseID, "g": agedAt},
			})
			return err
		}); err != nil {
			w.fatalf("age granted_at: %v", err)
		}
		w.aged = true
		// While gap_seq stands on an aged lease, StopForAge still refuses and an
		// ordinary commit answers RefusedGap before RefusedTooOld.
		if ok, _, err := w.real.StopForAge(ctx, w.ref, int64(from.Ver), 0); err != nil || ok {
			w.fatalf("StopForAge with existing gap on aged lease: ok=%v err=%v", ok, err)
		}
		res, _, err := w.real.Commit(ctx, []store.CommitRequest{{
			Ref: w.ref, ReadVersion: int64(from.Ver), AppliedSeq: int64(from.Prog),
		}})
		if err != nil || len(res) != 1 || res[0].Refused != store.RefusedGap {
			w.fatalf("ordinary commit on aged gap-stopped lease: %+v %v", res, err)
		}
	}
	archive, bySeq, top := w.refillArchive(from)
	gate := &walkGateStore{base: w.refillStore()}
	ready := make(chan struct{})
	decide := make(chan error, 1)
	done := make(chan walkRefillOutcome, 1)
	go func() {
		res, err := Refill(context.Background(), gate, w.ref, archive, walkSkew, func(context.Context) error {
			close(ready)
			return <-decide
		})
		done <- walkRefillOutcome{res: res, err: err, commits: gate.commits}
	}()
	select {
	case <-ready:
	case out := <-done:
		w.fatalf("refiller %s RefillRead ended before confirm: %+v %v", w.c.Refillers[r], out.res, out.err)
	}
	if gate.commits != 0 {
		w.fatalf("refiller %s committed %d times during RefillRead", w.c.Refillers[r], gate.commits)
	}
	w.refillers[r] = &walkRefiller{
		archive: archive, bySeq: bySeq, loaded: gate.loaded, grantedAt: gate.grantedAt,
		top: top, decide: decide, done: done,
	}
	w.seen["RefillRead"]++
	if w.refillCommitted {
		w.seen["RefillRead after partial"]++
	}
}

func (w *memberWalk) refillPartial(r int8, k int64, from, to ac.State) {
	w.t.Helper()
	rf := w.refillers[r]
	if rf == nil {
		w.fatalf("refiller %s RefillPartial while inactive", w.c.Refillers[r])
	}
	limits, why, ok := w.refillSplitLimits(rf, k)
	if !ok {
		w.fatalf("refiller %s RefillPartial(%d) cannot split: %s", w.c.Refillers[r], k, why)
	}
	// Release the paused RefillRead call without committing, then run refill
	// with the split limits against the exact row and archive loaded at RefillRead.
	rf.decide <- errWalkSwitchPartial
	canceled := <-rf.done
	if canceled.commits != 0 || !errors.Is(canceled.err, errWalkSwitchPartial) {
		w.fatalf("refiller %s cancel before partial: %+v %v", w.c.Refillers[r], canceled.res, canceled.err)
	}
	w.refillers[r] = nil

	if w.shadow != nil {
		w.shadow.from, w.shadow.to, w.shadow.hasReq = from, to, false
	}
	pStore := &walkPartialStore{base: w.refillStore(), loaded: rf.loaded, grantedAt: rf.grantedAt}
	res, err := refill(context.Background(), pStore, w.ref, rf.archive, walkSkew,
		func(context.Context) error { return nil }, limits)
	if !errors.Is(err, ErrRefillCommitUnknown) || !errors.Is(err, errWalkPartial) {
		w.fatalf("refiller %s RefillPartial(%d): got (%+v, %v), want ErrRefillCommitUnknown wrapping errWalkPartial",
			w.c.Refillers[r], k, res, err)
	}
	if res.Commits != 1 || pStore.commits != 2 || res.ToSeq != k || res.Boundary != (store.Boundary{}) {
		w.fatalf("refiller %s RefillPartial(%d): res=%+v storeCommits=%d", w.c.Refillers[r], k, res, pStore.commits)
	}
	if w.shadow != nil {
		if !w.shadow.hasReq {
			w.fatalf("refiller %s RefillPartial(%d) recorded no commit request", w.c.Refillers[r], k)
		}
		w.checkCommit("refill "+w.c.Refillers[r], w.shadow.lastReq, from, to, true)
		if w.shadow.lastReq.LastTick > w.tick {
			w.tick = w.shadow.lastReq.LastTick
		}
	}
	w.refillCommitted = true
	w.seen["RefillPartial"]++
	if to.Alert && !from.Alert {
		w.seen["Refill with a fault"]++
	}
}

func (w *memberWalk) refillFinish(r int8, from, to ac.State) {
	w.t.Helper()
	rf := w.refillers[r]
	if rf == nil {
		w.fatalf("refiller %s RefillFinish while inactive", w.c.Refillers[r])
	}
	if w.shadow != nil {
		w.shadow.from, w.shadow.to, w.shadow.hasReq = from, to, false
	}
	rf.decide <- nil
	out := <-rf.done
	w.refillers[r] = nil
	if out.err != nil {
		w.fatalf("refiller %s RefillFinish: %v", w.c.Refillers[r], out.err)
	}
	if out.commits != 1 || out.res.Commits != 1 || out.res.Boundary.S != int64(to.S) ||
		!out.res.Boundary.T.Equal(w.tickPub()) {
		w.fatalf("refiller %s RefillFinish result %+v (commits=%d), want S=%d", w.c.Refillers[r], out.res, out.commits, to.S)
	}
	if w.shadow != nil {
		if !w.shadow.hasReq {
			w.fatalf("refiller %s RefillFinish recorded no commit request", w.c.Refillers[r])
		}
		w.checkCommit("refill "+w.c.Refillers[r], w.shadow.lastReq, from, to, true)
		if w.shadow.lastReq.LastTick > w.tick {
			w.tick = w.shadow.lastReq.LastTick
		}
	}
	if out.res.TickNumber > w.tick {
		w.tick = out.res.TickNumber
	}
	w.refillCommitted = true
	w.refillFinished = true
	w.seen["RefillFinish"]++
	if w.aged && w.real != nil {
		w.seen["aged lease refilled"]++
		if ok, _, err := w.real.StopForAge(context.Background(), w.ref, int64(to.Ver), 0); err != nil || ok {
			w.fatalf("StopForAge on aged lease with stored S: ok=%v err=%v", ok, err)
		}
		w.seen["StopForAge refused with S"]++
	}
	if to.Alert && !from.Alert {
		w.seen["Refill with a fault"]++
	}
}

func (w *memberWalk) refillReread(r int8, from ac.State) {
	w.t.Helper()
	rf := w.refillers[r]
	if rf == nil {
		w.fatalf("refiller %s RefillReread while inactive", w.c.Refillers[r])
	}
	if w.shadow != nil {
		w.shadow.from, w.shadow.to = from, from
	}
	rf.decide <- nil
	out := <-rf.done
	w.refillers[r] = nil
	if !errors.Is(out.err, ErrRefillChanged) || out.commits != 1 {
		w.fatalf("refiller %s RefillReread: got (%+v, %v, commits=%d), want ErrRefillChanged after 1 commit",
			w.c.Refillers[r], out.res, out.err, out.commits)
	}
	w.seen["RefillReread"]++
}

func (w *memberWalk) count(name string, r ac.Rec, mem ac.Mem) {
	w.seen[name]++
	switch {
	case name == "ApplyRecord":
		w.seen["ApplyRecord "+map[int8]string{ac.KHb: "heartbeat", ac.KSettle: "settle", ac.KRefund: "refund",
			ac.KCkpt: "ckpt"}[r.K]]++
		if r.K == ac.KCkpt && r.C != mem.Osum {
			w.seen["a wrong checkpoint"]++
		}
	case name == "SkipRecord" && mem.S != ac.NoS && r.Seq > mem.Prog:
		w.seen["SkipRecord past S"]++
	}
}

// applyTick gives the member the fence tick. One that loaded the lease open
// has not read its fence: it reads the lease's row, as the auditor's
// runtime does when Apply answers Behind, and applies the tick again.
func (w *memberWalk) applyTick(m int8, from ac.State) {
	w.t.Helper()
	l := w.members[m]
	r := w.tickRecord(1, w.fence.Add(walkSkew))
	got, err := l.Apply(r, w.tickPub())
	if err == nil && got == Behind {
		w.seen["ApplyTick behind"]++
		var row store.Lease
		if w.real != nil {
			row, _, err = w.real.ReadLease(context.Background(), w.ref)
			if err != nil {
				w.fatalf("member %s reads lease for fence: %v", w.c.Members[m], err)
			}
		} else {
			row = w.leaseRow(from)
		}
		if err := l.Drained(row); err != nil {
			w.fatalf("member %s reads the fence: %v", w.c.Members[m], err)
		}
		got, err = l.Apply(r, w.tickPub())
	}
	if err != nil || (got != Applied && got != Skipped) {
		w.fatalf("member %s applies the fence tick: %v %v", w.c.Members[m], got, err)
	}
	w.seen["ApplyTick"]++
	if from.Mem[m].S != ac.NoS {
		w.seen["ApplyTick with S known"]++
	}
}

// commit holds member m's commit to the shadow's Commit: from the state
// before it, the stored rows after it.
func (w *memberWalk) commit(m int8, from, to ac.State) {
	w.t.Helper()
	l, mem := w.members[m], from.Mem[m]
	req := l.Request()
	w.seen["Commit"]++
	if (req.AuditFault != nil) != (mem.Fault && !w.knewFault[m]) {
		w.fatalf("member %s commits %+v, and the shadow's commit stores %+v from %+v", w.c.Members[m], req, to, mem)
	}
	w.checkCommit("member "+w.c.Members[m], req, from, to, false)
	switch {
	case req.AuditFault != nil:
		w.seen["Commit with a fault"]++
		w.knewFault[m] = true
	case mem.Fault:
		w.seen["Commit with a fault stored before"]++
	}
	var res store.CommitResult
	if w.real != nil {
		results, _, err := w.real.Commit(context.Background(), []store.CommitRequest{req})
		if err != nil || len(results) != 1 || results[0].Refused != "" {
			w.fatalf("member %s's store commit: %+v %v", w.c.Members[m], results, err)
		}
		res = results[0]
		if res.NewVersion != int64(to.Ver) || res.State != stateNames[from.St] {
			w.fatalf("member %s's store commit result %+v, want version %d state %s", w.c.Members[m], res, to.Ver, stateNames[from.St])
		}
	} else {
		state := stateNames[from.St]
		res = store.CommitResult{Ref: w.ref, NewVersion: int64(to.Ver), State: state, AuditFault: req.AuditFault}
	}
	if stateNames[from.St] != "open" {
		w.seen["Commit found draining"]++
	}
	if err := l.Committed(res); err != nil {
		w.fatalf("member %s's commit: %v", w.c.Members[m], err)
	}
	if req.LastTick > w.tick {
		w.tick = req.LastTick
	}
}

func (w *memberWalk) checkCommit(who string, req store.CommitRequest, from, to ac.State, isRefill bool) {
	w.t.Helper()
	if req.Ref != w.ref || req.ReadVersion != int64(from.Ver) || req.AppliedSeq != int64(to.Prog) ||
		req.AuditOsum != int64(to.Osum) || req.LastTick < w.tick {
		w.fatalf("%s commits %+v, and the shadow's commit stores %+v from %+v", who, req, to, from)
	}
	if isRefill {
		if req.Gap == nil || *req.Gap != int64(from.GapSeq) {
			w.fatalf("%s commits Gap %v, want %d", who, req.Gap, from.GapSeq)
		}
		if (req.AuditFault != nil) != (to.Alert && !from.Alert) {
			w.fatalf("%s commits AuditFault %v, and shadow alert moved %v -> %v", who, req.AuditFault, from.Alert, to.Alert)
		}
	} else if req.Gap != nil {
		w.fatalf("%s commits unexpected Gap %v", who, req.Gap)
	}
	var booked int64
	for _, op := range req.Money {
		if !op.Book || op.ShortfallTotal != 0 {
			w.fatalf("%s commits money %+v", who, req.Money)
		}
		booked += op.Charge
	}
	if int64(to.Booked) != int64(from.Booked)+booked {
		w.fatalf("%s books %d, and the shadow's booked moved %d -> %d", who, booked, from.Booked, to.Booked)
	}
	switch {
	case req.Boundary != nil:
		if from.S != ac.NoS || to.S != int8(req.Boundary.S) {
			w.fatalf("%s stores S %+v, and the shadow's S was %d and is %d", who, req.Boundary, from.S, to.S)
		}
		if !isRefill {
			w.seen["Commit with S"]++
		}
	case to.S != from.S:
		w.fatalf("the shadow's commit stores S %d, and %s's stores none", to.S, who)
	}
	// The winners: the shadow's new ones, each as decided.
	var won [ac.MaxAuths]bool
	for _, win := range req.Winners {
		a := index(w.c.Auths, win.AuthorizationID)
		if a < 0 || won[a] || from.Win[a] != ac.NoWin {
			w.fatalf("%s commits winner %+v, and the shadow's is %+v", who, win, to.Win)
		}
		if w.real == nil || !win.FromDrain {
			if !reflect.DeepEqual(win, w.winner(to, to.Win[a])) {
				w.fatalf("%s commits winner %+v, and the shadow's is %+v", who, win, to.Win[a])
			}
		} else {
			want := w.winner(to, to.Win[a])
			if win.AuthorizationID != want.AuthorizationID || win.Kind != want.Kind ||
				win.Charge != want.Charge || win.FromDrain != want.FromDrain || win.RecordID != want.RecordID {
				w.fatalf("%s commits drain winner %+v, want %+v", who, win, want)
			}
		}
		won[a] = true
		if win.FromDrain {
			w.seen["Commit from the drain log"]++
		}
	}
	// The holds: the rows the commit leaves, those before it with the
	// changed ones put and the decided ones gone, are the shadow's.
	holds := from.Holds
	for _, h := range req.PutHolds {
		a := index(w.c.Auths, h.AuthorizationID)
		if a < 0 || !h.RunningCharge.Valid {
			w.fatalf("%s puts hold %+v", who, h)
		}
		holds[a] = int8(h.RunningCharge.Int64)
		if want := w.holdRow(from, a, holds[a]); !reflect.DeepEqual(h, want) {
			w.fatalf("%s puts hold %+v, and its heartbeat's row is %+v", who, h, want)
		}
	}
	for a := range w.c.Auths {
		if won[a] {
			holds[a] = ac.NoHold
		}
		if (to.Win[a] != ac.NoWin && from.Win[a] == ac.NoWin) != won[a] {
			w.fatalf("%s commits winners %+v, and the shadow's are %+v", who, req.Winners, to.Win)
		}
	}
	if holds != to.Holds {
		w.fatalf("%s's commit leaves holds %v, and the shadow's %v", who, holds, to.Holds)
	}
}

func (w *memberWalk) checkRealStore(checkDrain bool) {
	w.t.Helper()
	ctx := context.Background()
	s := w.state
	loaded, err := w.real.Load(ctx, w.ref)
	if err != nil {
		w.fatalf("checkRealStore Load: %v", err)
	}
	l := loaded.Lease
	booked := l.Consumed + l.FaultUsage
	alloc := l.Allocation + l.Returned - l.Consumed - l.FaultUsage
	if l.State != stateNames[s.St] || l.CommitVersion != int64(s.Ver) || l.AppliedSeq != int64(s.Prog) ||
		l.LastTick != w.tick || l.AuditOsum != int64(s.Osum) || booked != int64(s.Booked) || alloc != int64(s.Alloc) ||
		l.BoundarySeq.Valid != (s.S != ac.NoS) || (l.BoundarySeq.Valid && l.BoundarySeq.Int64 != int64(s.S)) ||
		l.GapSeq.Valid != s.Gap || (l.GapSeq.Valid && l.GapSeq.Int64 != int64(s.GapSeq)) ||
		l.AuditFaultSeq.Valid != s.Alert || (s.Alert && !l.Revoked) {
		w.fatalf("real lease row %+v disagrees with shadow %+v", l, s)
	}
	gotHolds := map[string]store.HoldRow{}
	for _, h := range loaded.Holds {
		gotHolds[h.AuthorizationID] = h
	}
	wantHoldCount := 0
	for a, auth := range w.c.Auths {
		h, ok := gotHolds[auth]
		if ok != (s.Holds[a] != ac.NoHold) {
			w.fatalf("real holds %+v disagree with shadow holds %v", loaded.Holds, s.Holds)
		}
		if ok {
			wantHoldCount++
			if want := w.holdRow(s, int8(a), s.Holds[a]); !reflect.DeepEqual(h, want) {
				w.fatalf("real hold %s is %+v, want %+v", auth, h, want)
			}
		}
	}
	if len(loaded.Holds) != wantHoldCount {
		w.fatalf("real holds count %d, want %d", len(loaded.Holds), wantHoldCount)
	}
	packs := loaded.Packs
	if s.St == ac.Open {
		if len(packs) != 0 {
			w.fatalf("open lease Load returned %d packs", len(packs))
		}
		packs, _, err = w.real.LoadWinners(ctx, w.ref)
		if err != nil {
			w.fatalf("checkRealStore LoadWinners: %v", err)
		}
	}
	gotWins := map[string]store.Winner{}
	for _, p := range packs {
		for _, win := range p.Winners {
			if _, dup := gotWins[win.AuthorizationID]; dup {
				w.fatalf("duplicate stored winner for %s across packs %+v", win.AuthorizationID, packs)
			}
			gotWins[win.AuthorizationID] = win
		}
	}
	wantWinCount := 0
	for a, auth := range w.c.Auths {
		win, ok := gotWins[auth]
		if ok != (s.Win[a] != ac.NoWin) {
			w.fatalf("real winners %+v disagree with shadow winners %+v", gotWins, s.Win)
		}
		if ok {
			wantWinCount++
			want := w.winner(s, s.Win[a])
			if win.AuthorizationID != want.AuthorizationID || win.Kind != want.Kind ||
				win.Charge != want.Charge || win.FromDrain != want.FromDrain || win.RecordID != want.RecordID {
				w.fatalf("real winner %s is %+v, want %+v", auth, win, want)
			}
		}
	}
	if len(gotWins) != wantWinCount {
		w.fatalf("real winners count %d, want %d", len(gotWins), wantWinCount)
	}
	if checkDrain && s.St != ac.Open {
		rows, _, err := w.real.ReadDrainSince(ctx, w.ref, time.Time{})
		if err != nil {
			w.fatalf("checkRealStore ReadDrainSince: %v", err)
		}
		if len(rows) != int(s.DrainLen) {
			w.fatalf("real drain rows count %d, shadow has %d", len(rows), s.DrainLen)
		}
		for i := range int(s.DrainLen) {
			want := w.row(s, s.Drain[i])
			if rows[i].AuthorizationID != want.AuthorizationID || rows[i].Kind != want.Kind ||
				rows[i].Charge != want.Charge || rows[i].RecordID != want.RecordID {
				w.fatalf("real drain row %d is %+v, want %+v", i, rows[i], want)
			}
		}
	}
}

// compare holds the real member's memory to the shadow's.
func (w *memberWalk) compare(m int8) {
	w.t.Helper()
	mem, l := w.state.Mem[m], w.members[m]
	if !mem.Loaded {
		if l != nil {
			w.fatalf("member %s has a lease in memory, and the shadow's has none", w.c.Members[m])
		}
		return
	}
	if l == nil {
		w.fatalf("member %s has no lease in memory, and the shadow's has %+v", w.c.Members[m], mem)
	}
	var booked int64
	for _, op := range l.money {
		booked += op.Charge
	}
	switch {
	case l.version != int64(mem.Ver), l.applied != int64(mem.Prog), l.osum != int64(mem.Osum),
		l.dirty != mem.Dirty, l.winnersLoaded != mem.WL, (l.fault != nil) != (mem.Fault && !w.knewFault[m]),
		booked != int64(mem.Dbooked), l.sKnown != (mem.S != ac.NoS), l.sKnown && l.s != int64(mem.S):
		w.fatalf("member %s: version %d, progress %d, sum %d, dirty %v, winners loaded %v, fault %v, booking %d, S %v %d; "+
			"the shadow's %+v", w.c.Members[m], l.version, l.applied, l.osum, l.dirty, l.winnersLoaded, l.fault != nil, booked,
			l.sKnown, l.s, mem)
	}
	for a, auth := range w.c.Auths {
		h := l.holds[auth]
		if (h != nil) != (mem.Holds[a] != ac.NoHold) ||
			(h != nil && !reflect.DeepEqual(h.row, w.holdRow(w.state, int8(a), mem.Holds[a]))) {
			w.fatalf("member %s holds %s as %+v, and the shadow's at %d", w.c.Members[m], auth, h, mem.Holds[a])
		}
		if l.winners[auth] != (mem.Win[a] != ac.NoWin) {
			w.fatalf("member %s's winner of %s is %v, and the shadow's %+v", w.c.Members[m], auth, l.winners[auth],
				mem.Win[a])
		}
	}
}

// record is the real record of a shadow's log record: a heartbeat's
// running charge is its snapshot index, the first its first.
func (w *memberWalk) record(r ac.Rec) record.Record {
	w.t.Helper()
	var out record.Record
	switch r.K {
	case ac.KHb:
		out = hb(int64(r.Seq), w.c.Auths[r.A], int64(r.C)+1, int64(r.C))
	case ac.KSettle:
		out = settle(int64(r.Seq), w.c.Auths[r.A], int64(r.C), 0)
	case ac.KRefund:
		out = refund(int64(r.Seq), w.c.Auths[r.A])
	case ac.KCkpt:
		out = ckpt(int64(r.Seq), record.CheckpointOf{Consumed: int64(r.C), KeyStatus: 7})
	default:
		w.fatalf("a log record %+v", r)
	}
	out.Lease = w.ref.LeaseID
	if err := out.Validate(); err != nil {
		w.fatalf("the walk's record %+v: %v", out, err)
	}
	return out
}

func (w *memberWalk) snapSeq(s ac.State, a, c int8) int64 {
	w.t.Helper()
	seq := int8(-1)
	for _, r := range s.Log[:s.LogLen] {
		if r.K == ac.KHb && r.A == a && r.C == c {
			seq = r.Seq
		}
	}
	if seq < 0 {
		w.fatalf("no heartbeat of %s at %d in the log", w.c.Auths[a], c)
	}
	return int64(seq)
}

// holdRow is the row of a's hold at its heartbeat with running charge c:
// the snapshot that heartbeat record carried, and the basis of the hold's
// first, which every row has, since each began at its hold's first
// heartbeat.
func (w *memberWalk) holdRow(s ac.State, a, c int8) store.HoldRow {
	w.t.Helper()
	seq := w.snapSeq(s, a, c)
	snap := hb(seq, w.c.Auths[a], int64(c)+1, int64(c)).Snapshot
	return store.HoldRow{AuthorizationID: w.c.Auths[a], Estimate: 100, Deadline: snap.Deadline,
		SnapshotSeq: spanner.NullInt64{Int64: snap.GatewaySeq, Valid: true}, SnapshotHash: snap.Hash,
		SnapshotUsage: snap.Usage, RunningCharge: spanner.NullInt64{Int64: snap.Running, Valid: true},
		SnapshotOwnerSeq: spanner.NullInt64{Int64: seq, Valid: true}, ReapBasis: []byte("terms")}
}

// row is the drain-log row of a shadow's: its record ID is its index.
func (w *memberWalk) row(s ac.State, r ac.Rec) store.DrainRow {
	kind := map[int8]string{ac.KSettle: "settle", ac.KReap: "reap"}[r.K]
	if kind == "" {
		w.fatalf("a drain row %+v", r)
	}
	out := store.DrainRow{AuthorizationID: w.c.Auths[r.A], RecordID: fmt.Sprintf("d%d", r.Idx), Kind: kind,
		Charge: int64(r.C)}
	if r.K == ac.KReap {
		out.SnapshotOwnerSeq = spanner.NullInt64{Int64: w.snapSeq(s, r.A, r.C), Valid: true}
	}
	return out
}

// winner is the winner a commit stores for a shadow's: an owner terminal's
// record ID is its sequence number, a drain row's its index.
func (w *memberWalk) winner(s ac.State, r ac.Rec) store.Winner {
	if r.Idx > 0 {
		row := w.row(s, r)
		work := Work{V: 1}
		if row.SnapshotOwnerSeq.Valid {
			work.SnapshotSeq = row.SnapshotOwnerSeq.Int64
		}
		return store.Winner{AuthorizationID: row.AuthorizationID, Kind: row.Kind, Charge: row.Charge, FromDrain: true,
			RecordID: row.RecordID, Work: encoded(work)}
	}
	return store.Winner{AuthorizationID: w.c.Auths[r.A], Kind: map[int8]string{ac.KSettle: "settle",
		ac.KRefund: "refund"}[r.K], Charge: int64(r.C), RecordID: fmt.Sprintf("o%d", r.Seq), Work: workOf(w.record(r))}
}

// leaseRow is the lease's row as a member reads it. The shadow's allocation
// is what is left of it; the row's consumption is booked up to the
// allocation, the rest as faults.
func (w *memberWalk) leaseRow(s ac.State) store.Lease {
	allocation := int64(s.Alloc) + int64(s.Booked)
	consumed := min(int64(s.Booked), allocation)
	l := store.Lease{Ref: w.ref, State: stateNames[s.St], Granted: int64(w.c.Grant), Allocation: allocation,
		Consumed: consumed, FaultUsage: int64(s.Booked) - consumed, CommitVersion: int64(s.Ver),
		AppliedSeq: int64(s.Prog), AuditOsum: int64(s.Osum), LastTick: w.tick}
	if s.Alert {
		l.AuditFaultSeq = spanner.NullInt64{Int64: 1, Valid: true}
		l.Revoked = true
	}
	if s.Gap {
		l.GapSeq = spanner.NullInt64{Int64: int64(s.GapSeq), Valid: true}
	}
	if s.St != ac.Open {
		l.FenceTime = spanner.NullTime{Time: w.fence, Valid: true}
	}
	if s.S != ac.NoS {
		l.BoundarySeq = spanner.NullInt64{Int64: int64(s.S), Valid: true}
	}
	return l
}

// packs are the stored winners, one pack when any exist, none otherwise.
func (w *memberWalk) packs(s ac.State) []store.Pack {
	var p store.Pack
	for a := range w.c.Auths {
		if s.Win[a] != ac.NoWin {
			p.Winners = append(p.Winners, w.winner(s, s.Win[a]))
		}
	}
	if len(p.Winners) == 0 {
		return nil
	}
	return []store.Pack{p}
}

// loaded is what store.Load reads: the row, the open holds, and the
// winners once the lease is not open.
func (w *memberWalk) loaded(s ac.State) store.Loaded {
	out := store.Loaded{Lease: w.leaseRow(s)}
	for a := range w.c.Auths {
		if s.Holds[a] != ac.NoHold {
			out.Holds = append(out.Holds, w.holdRow(s, int8(a), s.Holds[a]))
		}
	}
	if s.St != ac.Open {
		out.Packs = w.packs(s)
	}
	return out
}
