// Package auditor is the lease auditor (design §4.8; spike plan §2): a member
// of the consumer group on a region's settle log, and the only writer of
// lease consumption. This part is a member's lease in memory, as
// AuditorCommit's member keeps it (proofs/AuditorCommit.tla,
// internal/auditorcommit): what it loaded from the store, the records it
// applies in the lease's order, and the commit that makes them durable. The
// subscription, ticks, draining, reaps and the close come in later parts of
// S5.
package auditor

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"slices"
	"strings"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// Outcome is what applying a record did.
type Outcome int

const (
	// Applied: the record is applied, and the next commit carries it.
	Applied Outcome = iota
	// Skipped: a redelivery or duplicate (an owner record at or below the
	// progress, a tick at or below the last), or an owner record once S is
	// known, which is ignored whenever it arrives (§4.8).
	Skipped
	// Gap: an owner record beyond the next sequence number. The member
	// commits what it applied, then stops the lease (store.StopForGap), and
	// books nothing after it.
	Gap
	// Behind: the member knows too little of the lease to apply the
	// record. A tick needs the lease's fence F: the member reads the lease
	// (Drained) and applies it again. An owner record of a lease the member
	// knows has drained needs its stored winners (LoadWinners) first, as
	// AuditorCommit's ApplyRecord does. Until it learns the lease drained,
	// at a load, a tick or a commit, a member applies owner records without
	// them: the spec's guard sweep finds that guard breaks no claim, since
	// no stored winner can decide an owner record above the stored
	// progress (proofs/AuditorCommit.guards.toml). A hand-off's manifest
	// needs them too, on any lease: its chunks list holds as they were
	// when cut, and one may have a winner stored since.
	Behind
	// Full: applying the record would push a dirty lease past its pack byte,
	// commit byte, or commit mutation budget; the member is left unchanged so
	// the runtime can commit the applied prefix first.
	Full
)

// emptyPackBytes is the encoded length of {"v":1,"winners":[]}.
const emptyPackBytes = 20

var (
	// ErrPackFull reports that applying a drain-log row would exceed the
	// lease's pack byte, commit byte, or commit mutation budget.
	ErrPackFull = errors.New("auditor: lease commit budget is full")
	// ErrWinnerTooLarge reports that a single winner exceeds the hard
	// single-cell winner-pack byte ceiling on its own.
	ErrWinnerTooLarge = errors.New("auditor: winner exceeds maximum pack cell size")
)

// Lease is a member's lease: the row as it loaded or last committed it, and
// what it has applied since.
type Lease struct {
	ref  store.LeaseRef
	skew time.Duration

	version  int64
	draining bool
	fence    time.Time // F, known once the lease drains and the member loaded it so
	// expiry is the lease's, as the member last read its row: a draining
	// lease's is its last.
	expiry   time.Time
	applied  int64 // the highest owner sequence number applied
	lastTick int64
	osum     int64 // what the owner's terminals applied charge, the checkpoint audit's sum
	s        int64 // the boundary S, once stored or applied
	sKnown   bool
	sStored  bool // S is in the lease's row: loaded so, or committed by this member
	listed   bool
	faulted  bool // the lease has its audit fault, stored or about to be: the first stands
	holds    map[string]*hold
	winners  map[string]bool // decided: stored, or applied since
	// winnersLoaded: the member knows every stored winner, as it does
	// for a lease that was draining when it loaded it, or after LoadWinners.
	winnersLoaded bool
	shortfall     int64 // the highest shortfall total a terminal carried
	// A forced exit's hand-off under way: the chunks applied, kept in the
	// lease's row from the commit after each until the hand-off ends.
	chunks       map[int64][]record.HeldHold
	storedChunks bool

	// Applied and not yet committed.
	dirty          bool
	money          []store.MoneyOp
	won            []store.Winner
	put            map[string]bool
	boundary       *store.Boundary
	listedSeq      *int64
	fault          *int64
	putChunks      []store.Chunk
	dropChunks     bool
	drainSettleSeq drainSeqCounts

	// Preflight budgets (defaulting to store.Max* in Load).
	maxPackBytes       int
	maxPackCellBytes   int
	maxCommitBytes     int
	maxCommitMutations int

	// Incremental O(1) commit-size accounting kept in sync with the dirty
	// fields above so packBytes, commitBytes, and commitMutations match
	// store.CommitRequest's helpers exactly.
	wonBytes       int
	putBytes       int
	chunkBytes     int
	winDeleteBytes int
	hasBookWrite   bool
	returnOps      int

	// Test hook invoked at the start of Committed when non-nil.
	onCommitted func(store.CommitResult) error
}

// Work is a winner's pending work as its pack stores it (§4.8, §4.9),
// version 1: what writing the winner's records needs once its commit has
// landed, kept with the winner since Pub/Sub does not deliver an
// acknowledged record again. A settle's or a reap's full record is the
// staged one with Digest; a refund or a release writes a disposition record
// with Boot, an owner's from its record and a drain-log refund's from its
// hold's row; a reap charged the snapshot of the heartbeat record with
// SnapshotSeq; a drain-log row's Money and Cause are its own.
type Work struct {
	V            int            `json:"v"`
	Estimate     int64          `json:"est"`
	Digest       []byte         `json:"digest,omitempty"`
	Boot         []byte         `json:"boot,omitempty"`
	SnapshotSeq  int64          `json:"snap,omitempty"`
	Money        []byte         `json:"money,omitempty"`
	Cause        string         `json:"cause,omitempty"`
	Counts       *record.Counts `json:"counts,omitempty"`
	Endpoint     string         `json:"endpoint,omitempty"`
	Origin       string         `json:"origin,omitempty"`
	PublishBegan time.Time      `json:"began,omitzero"`
	PublishAcked time.Time      `json:"acked,omitzero"`
}

// encoded is JSON of a value with no channel, function or cyclic part,
// which json.Marshal always encodes.
func encoded(v any) []byte {
	b, err := json.Marshal(v)
	if err != nil {
		panic(err)
	}
	return b
}

// hold is an open hold the log has shown, as its row stores it, together with
// the last row known to be persisted in Spanner so unchanged holds are skipped.
type hold struct {
	row       store.HoldRow
	stored    store.HoldRow
	hasStored bool
	putBytes  int
}

func bytesEqualNil(a, b []byte) bool {
	return (a == nil) == (b == nil) && bytes.Equal(a, b)
}

func holdRowEqual(a, b store.HoldRow) bool {
	return a.AuthorizationID == b.AuthorizationID &&
		a.Estimate == b.Estimate &&
		a.Ceiling == b.Ceiling &&
		a.Deadline.Equal(b.Deadline) &&
		a.Listed == b.Listed &&
		a.SnapshotSeq == b.SnapshotSeq &&
		bytesEqualNil(a.SnapshotHash, b.SnapshotHash) &&
		bytesEqualNil(a.SnapshotUsage, b.SnapshotUsage) &&
		a.RunningCharge == b.RunningCharge &&
		a.SnapshotOwnerSeq == b.SnapshotOwnerSeq &&
		bytesEqualNil(a.ReapBasis, b.ReapBasis) &&
		bytesEqualNil(a.Boot, b.Boot)
}

// Load is a member's lease as store.Load read it. skew is the skew
// allowance: a tick at or past the fence F plus it is the fence tick.
func Load(ref store.LeaseRef, l store.Loaded, skew time.Duration) (*Lease, error) {
	if l.Lease.State == "closed" {
		return nil, errors.New("auditor: the lease is closed")
	}
	out := &Lease{ref: ref, skew: skew, version: l.Lease.CommitVersion, draining: l.Lease.State == "draining",
		applied: l.Lease.AppliedSeq, lastTick: l.Lease.LastTick, osum: l.Lease.AuditOsum,
		listed: l.Lease.HoldsListedSeq.Valid, faulted: l.Lease.AuditFaultSeq.Valid, expiry: l.Lease.Expiry,
		holds:   map[string]*hold{},
		winners: map[string]bool{}, shortfall: l.Lease.ShortfallTotal, put: map[string]bool{},
		chunks:             map[int64][]record.HeldHold{},
		maxPackBytes:       store.MaxPackBytes,
		maxPackCellBytes:   store.MaxPackCellBytes,
		maxCommitBytes:     store.MaxCommitBytes,
		maxCommitMutations: store.MaxCommitMutations}
	if l.Lease.FenceTime.Valid {
		out.fence = l.Lease.FenceTime.Time
	}
	if l.Lease.BoundarySeq.Valid {
		out.s, out.sKnown, out.sStored = l.Lease.BoundarySeq.Int64, true, true
	}
	for _, h := range l.Holds {
		out.holds[h.AuthorizationID] = &hold{row: h, stored: h, hasStored: true}
	}
	for _, c := range l.Chunks {
		// A chunk that does not read back counts as one not applied: its
		// hand-off as a partial one.
		var holds []record.HeldHold
		if json.Unmarshal(c.Holds, &holds) == nil {
			out.chunks[c.Seq] = holds
		}
		out.storedChunks = true
	}
	if out.draining {
		out.loadWinners(l.Packs)
	}
	return out, nil
}

// Drained takes the fence F of a lease that drained since the member loaded
// it open, from the lease's row as read: the draining write stores it.
func (l *Lease) Drained(lease store.Lease) error {
	if !lease.FenceTime.Valid {
		return errors.New("auditor: the lease has no fence: it is still open")
	}
	l.draining, l.fence, l.expiry = true, lease.FenceTime.Time, lease.Expiry
	return nil
}

// LoadWinners takes the lease's stored winners, beside the ones the member
// decided itself: for a lease that drained since the member loaded it open
// (AuditorCommit's LoadWinners), with its fence (Drained), or for a
// hand-off's manifest on a lease still open.
func (l *Lease) LoadWinners(lease store.Lease, packs []store.Pack) error {
	if lease.FenceTime.Valid {
		if err := l.Drained(lease); err != nil {
			return err
		}
	}
	l.loadWinners(packs)
	return nil
}

func (l *Lease) loadWinners(packs []store.Pack) {
	for _, p := range packs {
		for _, w := range p.Winners {
			l.winners[w.AuthorizationID] = true
		}
	}
	l.winnersLoaded = true
}

func (l *Lease) setMaxPackBytes(n int) error {
	if n <= 0 || n > store.MaxPackBytes || n > l.maxPackCellBytes {
		return fmt.Errorf("auditor: invalid maxPackBytes %d", n)
	}
	l.maxPackBytes = n
	return nil
}

func (l *Lease) setMaxPackCellBytes(n int) error {
	if n <= 0 || n > store.MaxPackCellBytes || l.maxPackBytes > n {
		return fmt.Errorf("auditor: invalid maxPackCellBytes %d", n)
	}
	l.maxPackCellBytes = n
	return nil
}

func (l *Lease) setMaxCommitBytes(n int) error {
	if n <= 0 || n > store.MaxCommitBytes {
		return fmt.Errorf("auditor: invalid maxCommitBytes %d", n)
	}
	l.maxCommitBytes = n
	return nil
}

func (l *Lease) setMaxCommitMutations(n int) error {
	if n <= 0 || n > store.MaxCommitMutations {
		return fmt.Errorf("auditor: invalid maxCommitMutations %d", n)
	}
	l.maxCommitMutations = n
	return nil
}

type itemCost struct {
	bytes     int
	mutations int
	packBytes int
}

type preparedRecord struct {
	winner    store.Winner
	winnerLen int
	holdsJSON []byte
	usage     []byte
}

func satMulNonNeg(a, b int) int {
	if a <= 0 || b <= 0 {
		return 0
	}
	if a > math.MaxInt/b {
		return math.MaxInt
	}
	return a * b
}

func (l *Lease) packBytes() int {
	if len(l.won) == 0 {
		return emptyPackBytes
	}
	return store.SatAdd(store.SatAdd(emptyPackBytes, l.wonBytes), len(l.won)-1)
}

func (l *Lease) commitBytes() int {
	total := store.PackWriteBytes(l.ref, l.packBytes())
	total = store.SatAdd(total, l.putBytes)
	total = store.SatAdd(total, l.winDeleteBytes)
	if l.dropChunks {
		total = store.SatAdd(total, store.DropChunksWriteBytes(l.ref))
	}
	total = store.SatAdd(total, l.chunkBytes)
	total = store.SatAdd(total, store.LeaseBaseWriteBytes(l.ref))
	return store.SatAdd(total, store.MoneyWriteBytes(l.ref, l.hasBookWrite, l.returnOps))
}

func (l *Lease) commitMutations() int {
	total := store.LeaseBaseWriteMutations
	total = store.SatAdd(total, satMulNonNeg(len(l.put), store.HoldWriteMutations))
	total = store.SatAdd(total, satMulNonNeg(len(l.won), store.HoldDeleteWriteMutations))
	if l.dropChunks {
		total = store.SatAdd(total, store.DropChunksWriteMutations)
	}
	total = store.SatAdd(total, satMulNonNeg(len(l.putChunks), store.ChunkWriteMutations))
	return store.SatAdd(total, store.MoneyWriteMutations(l.hasBookWrite, l.returnOps))
}

func (l *Lease) preflight(c itemCost) error {
	if c.packBytes > 0 && store.SatAdd(emptyPackBytes, c.packBytes) > l.maxPackCellBytes {
		return ErrWinnerTooLarge
	}
	if c.bytes == 0 && c.mutations == 0 && c.packBytes == 0 {
		return nil
	}
	if c.packBytes > 0 && len(l.won) > 0 &&
		store.SatAdd(store.SatAdd(l.packBytes(), 1), c.packBytes) > l.maxPackBytes {
		return ErrPackFull
	}
	if l.dirty && (commitBudget{bytes: l.commitBytes(), mutations: l.commitMutations()}).
		wouldExceed(c.bytes, c.mutations, l.maxCommitBytes, l.maxCommitMutations) {
		return ErrPackFull
	}
	return nil
}

func (l *Lease) moneyDelta(addBookWrite bool, addReturnOps int) (int, int) {
	if (!addBookWrite || l.hasBookWrite) && addReturnOps <= 0 {
		return 0, 0
	}
	nextBook := l.hasBookWrite || addBookWrite
	nextRet := store.SatAdd(l.returnOps, addReturnOps)
	curBytes := store.MoneyWriteBytes(l.ref, l.hasBookWrite, l.returnOps)
	nextBytes := store.MoneyWriteBytes(l.ref, nextBook, nextRet)
	curMut := store.MoneyWriteMutations(l.hasBookWrite, l.returnOps)
	nextMut := store.MoneyWriteMutations(nextBook, nextRet)
	db := nextBytes - curBytes
	if nextBytes == math.MaxInt {
		db = math.MaxInt
	}
	dm := nextMut - curMut
	if nextMut == math.MaxInt {
		dm = math.MaxInt
	}
	return db, dm
}

func (l *Lease) packWireDelta(wLen int) int {
	curPack := l.packBytes()
	packDelta := wLen
	if len(l.won) > 0 {
		packDelta = store.SatAdd(wLen, 1)
	}
	curWire := store.PackWriteBytes(l.ref, curPack)
	nextWire := store.PackWriteBytes(l.ref, store.SatAdd(curPack, packDelta))
	if nextWire == math.MaxInt {
		return math.MaxInt
	}
	return nextWire - curWire
}

func (l *Lease) winnerCost(auth string, wLen int, op store.MoneyOp) itemCost {
	_, isBook := store.ClassifyMoneyOp(op)
	mBytes, mMut := l.moneyDelta(isBook, 0)
	b := store.SatAdd(store.SatAdd(l.packWireDelta(wLen), store.HoldDeleteWriteBytes(l.ref, auth)), mBytes)
	m := store.SatAdd(store.HoldDeleteWriteMutations, mMut)
	return itemCost{bytes: b, mutations: m, packBytes: wLen}
}

// attachReapSnapshot adds to a reap's work the counts and endpoint of the
// snapshot it charged, if the hold still has that snapshot and it has them.
func (l *Lease) attachReapSnapshot(work *Work, auth string) {
	h := l.holds[auth]
	if h == nil || work.SnapshotSeq == 0 || h.row.SnapshotOwnerSeq.Int64 != work.SnapshotSeq {
		return
	}
	if _, counts, endpoint, err := record.DecodeHoldUsage(h.row.SnapshotUsage); err == nil && counts != nil {
		work.Counts = counts
		work.Endpoint = endpoint
	}
}

func (l *Lease) terminalWinner(r record.Record) store.Winner {
	id := fmt.Sprintf("o%d", r.Seq)
	if r.Drain != "" {
		// An adopted row: its drain-log copy is recognized by its ID.
		id = r.Drain
	}
	work := Work{V: 1, Estimate: r.Estimate, Digest: r.Digest, Boot: r.Boot, SnapshotSeq: r.SnapshotSeq}
	if r.Kind == record.Settle {
		work.Origin, work.PublishBegan, work.PublishAcked = r.Origin, r.PublishBegan, r.PublishAcked
	}
	// Only a reap states a snapshot (record.Record.SnapshotSeq).
	l.attachReapSnapshot(&work, r.Auth)
	return store.Winner{AuthorizationID: r.Auth, Kind: string(r.Kind), Charge: r.Charge,
		RecordID: id, Work: encoded(work)}
}

func (l *Lease) drainWinner(row store.DrainRow) store.Winner {
	work := Work{V: 1, Estimate: row.Estimate, Digest: row.Digest, Money: row.Money, Cause: row.Cause}
	if row.Kind == "settle" {
		origin := row.SettleOrigin()
		work.Origin, work.PublishBegan, work.PublishAcked = origin.Origin, origin.PublishBegan, origin.PublishAcked
	}
	if row.SnapshotOwnerSeq.Valid {
		work.SnapshotSeq = row.SnapshotOwnerSeq.Int64
	}
	if row.Kind == "reap" {
		l.attachReapSnapshot(&work, row.AuthorizationID)
	}
	if h := l.holds[row.AuthorizationID]; h != nil && row.Kind == "refund" {
		// A refund has no full record to read a boot binding from: its
		// disposition record states the hold's (§4.9), which the owner's
		// refund record would carry, and the hold's row keeps the owner's
		// statement of it, from the first heartbeat record or the hand-off.
		work.Boot = h.row.Boot
	}
	return store.Winner{AuthorizationID: row.AuthorizationID, Kind: row.Kind, Charge: row.Charge,
		FromDrain: true, RecordID: row.RecordID, Work: encoded(work)}
}

func (l *Lease) prepareRecordCost(r record.Record) (itemCost, preparedRecord, error) {
	switch r.Kind {
	case record.Tick:
		if !l.sKnown && !r.TickAt.Before(l.fence.Add(l.skew)) && !l.dropChunks && l.storedChunks {
			return itemCost{bytes: store.DropChunksWriteBytes(l.ref), mutations: store.DropChunksWriteMutations},
				preparedRecord{}, nil
		}
		return itemCost{}, preparedRecord{}, nil
	case record.Heartbeat:
		if r.Snapshot == nil {
			return itemCost{}, preparedRecord{}, errors.New("auditor: heartbeat without snapshot")
		}
		usage, err := record.EncodeHoldUsage(r.Snapshot)
		if err != nil {
			return itemCost{}, preparedRecord{}, fmt.Errorf("auditor: heartbeat snapshot: %w", err)
		}
		if l.winners[r.Auth] {
			return itemCost{}, preparedRecord{}, nil
		}
		var basisLen, bootLen int
		if r.First {
			basisLen, bootLen = len(r.Basis), len(r.Boot)
		} else if h := l.holds[r.Auth]; h != nil {
			basisLen, bootLen = len(h.row.ReapBasis), len(h.row.Boot)
		}
		b := store.HoldWriteBytes(l.ref, r.Auth, len(r.Snapshot.Hash), len(usage), basisLen, bootLen)
		return itemCost{bytes: b, mutations: store.HoldWriteMutations}, preparedRecord{usage: usage}, nil
	case record.Settle, record.Refund, record.Reap, record.Release:
		if !l.winners[r.Auth] {
			w := l.terminalWinner(r)
			wLen := len(encoded(w))
			return l.winnerCost(r.Auth, wLen, store.Book(r.Charge, r.Shortfall)),
				preparedRecord{winner: w, winnerLen: wLen}, nil
		}
		if r.Shortfall > l.shortfall {
			_, isBook := store.ClassifyMoneyOp(store.Book(0, r.Shortfall))
			mBytes, mMut := l.moneyDelta(isBook, 0)
			return itemCost{bytes: mBytes, mutations: mMut}, preparedRecord{}, nil
		}
		return itemCost{}, preparedRecord{}, nil
	case record.Checkpoint:
		if r.Checkpoint == nil {
			return itemCost{}, preparedRecord{}, errors.New("auditor: checkpoint without body")
		}
		addRet := 0
		if isReturn, _ := store.ClassifyMoneyOp(store.Checkpoint(r.Seq, r.Checkpoint.Return, r.Checkpoint.OpenSum)); isReturn {
			addRet = 1
		}
		mBytes, mMut := l.moneyDelta(false, addRet)
		return itemCost{bytes: mBytes, mutations: mMut}, preparedRecord{}, nil
	case record.Handoff:
		for _, held := range r.Holds {
			if _, err := record.EncodeHoldUsage(held.Snapshot); err != nil {
				return itemCost{}, preparedRecord{}, fmt.Errorf("auditor: handoff snapshot: %w", err)
			}
		}
		holdsJSON := encoded(r.Holds)
		return itemCost{bytes: store.ChunkWriteBytes(l.ref, len(holdsJSON)), mutations: store.ChunkWriteMutations},
			preparedRecord{holdsJSON: holdsJSON}, nil
	case record.Manifest:
		if r.Manifest == nil {
			return itemCost{}, preparedRecord{}, errors.New("auditor: manifest without body")
		}
		var totalBytes, totalMut int
		if !l.dropChunks && l.storedChunks {
			totalBytes = store.SatAdd(totalBytes, store.DropChunksWriteBytes(l.ref))
			totalMut = store.SatAdd(totalMut, store.DropChunksWriteMutations)
		}
		allPresent := true
		for _, seq := range r.Manifest.Seqs {
			if _, ok := l.chunks[seq]; !ok {
				allPresent = false
				break
			}
		}
		if allPresent {
			for _, seq := range r.Manifest.Seqs {
				for _, held := range l.chunks[seq] {
					if l.winners[held.Auth] {
						continue
					}
					var hashLen, usageLen, basisLen int
					bootLen := len(held.Boot)
					if held.Snapshot != nil {
						hashLen = len(held.Snapshot.Hash)
						if held.Snapshot.Counts != nil {
							usageLen = record.MaxWrappedUsageBytes
						} else {
							usageLen = len(held.Snapshot.Usage)
						}
						basisLen = len(held.Basis)
					}
					if h := l.holds[held.Auth]; h != nil {
						hashLen = max(hashLen, len(h.row.SnapshotHash))
						usageLen = max(usageLen, len(h.row.SnapshotUsage))
						basisLen = max(basisLen, len(h.row.ReapBasis))
						bootLen = max(bootLen, len(h.row.Boot))
					}
					totalBytes = store.SatAdd(totalBytes,
						store.HoldWriteBytes(l.ref, held.Auth, hashLen, usageLen, basisLen, bootLen))
					totalMut = store.SatAdd(totalMut, store.HoldWriteMutations)
				}
			}
		}
		return itemCost{bytes: totalBytes, mutations: totalMut}, preparedRecord{}, nil
	default:
		return itemCost{}, preparedRecord{}, fmt.Errorf("auditor: a %s record of the owner", r.Kind)
	}
}

func (l *Lease) recordCost(r record.Record) (itemCost, error) {
	c, _, err := l.prepareRecordCost(r)
	return c, err
}

func (l *Lease) prepareDrainRowCost(row store.DrainRow) (itemCost, store.Winner, int) {
	w := l.drainWinner(row)
	wLen := len(encoded(w))
	return l.winnerCost(row.AuthorizationID, wLen, store.Book(row.Charge, 0)), w, wLen
}

func (l *Lease) drainRowCost(row store.DrainRow) itemCost {
	c, _, _ := l.prepareDrainRowCost(row)
	return c
}

func (l *Lease) appendWinner(w store.Winner, wLen int) {
	l.won = append(l.won, w)
	l.wonBytes = store.SatAdd(l.wonBytes, wLen)
	l.winDeleteBytes = store.SatAdd(l.winDeleteBytes, store.HoldDeleteWriteBytes(l.ref, w.AuthorizationID))
}

func (l *Lease) appendMoney(op store.MoneyOp) {
	l.money = append(l.money, op)
	isReturn, isBooking := store.ClassifyMoneyOp(op)
	if isBooking {
		l.hasBookWrite = true
	}
	if isReturn {
		l.returnOps = store.SatAdd(l.returnOps, 1)
	}
}

func (l *Lease) holdRowWriteBytes(row store.HoldRow) int {
	return store.HoldWriteBytes(l.ref, row.AuthorizationID,
		len(row.SnapshotHash), len(row.SnapshotUsage), len(row.ReapBasis), len(row.Boot))
}

func (l *Lease) recomputePutBytes() {
	total := 0
	for auth := range l.put {
		if h := l.holds[auth]; h != nil {
			total = store.SatAdd(total, h.putBytes)
		}
	}
	l.putBytes = total
}

func (l *Lease) unput(auth string) {
	if !l.put[auth] {
		return
	}
	delete(l.put, auth)
	if h := l.holds[auth]; h != nil {
		if l.putBytes == math.MaxInt {
			l.recomputePutBytes()
		} else {
			l.putBytes -= h.putBytes
		}
		h.putBytes = 0
	}
}

func (l *Lease) syncPut(auth string, h *hold) {
	l.unput(auth)
	if !h.hasStored || !holdRowEqual(h.row, h.stored) {
		h.row = withoutRefusedBytes(h.row)
		h.putBytes = l.holdRowWriteBytes(h.row)
		l.put[auth] = true
		l.putBytes = store.SatAdd(l.putBytes, h.putBytes)
	}
}

// Apply applies a record of the lease, delivered in the lease's order, the
// tick's publish time with it.
func (l *Lease) Apply(r record.Record, published time.Time) (Outcome, error) {
	if r.Lease != l.ref.LeaseID {
		return 0, fmt.Errorf("auditor: a record of lease %s applied to %s", r.Lease, l.ref.LeaseID)
	}
	if r.Kind == record.Tick {
		if r.TickNumber <= l.lastTick {
			return Skipped, nil
		}
		if l.fence.IsZero() {
			return Behind, nil
		}
		cost, _, err := l.prepareRecordCost(r)
		if err != nil {
			return 0, err
		}
		if err := l.preflight(cost); err != nil {
			if errors.Is(err, ErrPackFull) {
				return Full, nil
			}
			return 0, err
		}
		return l.applyTick(r, published), nil
	}
	switch {
	case l.sKnown || r.Seq <= l.applied:
		return Skipped, nil
	case r.Seq > l.applied+1:
		return Gap, nil
	case !l.winnersLoaded && (l.draining || r.Kind == record.Manifest):
		return Behind, nil
	}
	cost, prep, err := l.prepareRecordCost(r)
	if err != nil {
		return 0, err
	}
	if err := l.preflight(cost); err != nil {
		if errors.Is(err, ErrPackFull) {
			return Full, nil
		}
		return 0, err
	}
	switch r.Kind {
	case record.Heartbeat:
		l.heartbeat(r, prep.usage)
	case record.Settle, record.Refund, record.Reap, record.Release:
		l.terminal(r, prep)
	case record.Checkpoint:
		l.checkpoint(r)
	case record.Handoff:
		l.handoff(r, prep.holdsJSON)
	case record.Manifest:
		l.manifest(r)
	default:
		return 0, fmt.Errorf("auditor: a %s record of the owner", r.Kind)
	}
	l.applied, l.dirty = r.Seq, true
	return Applied, nil
}

// heartbeat keeps an open hold's latest valid snapshot (the owner validated
// it): a hold decided already keeps none.
func (l *Lease) heartbeat(r record.Record, usage []byte) {
	if l.winners[r.Auth] {
		return
	}
	h := l.holds[r.Auth]
	if h == nil {
		h = &hold{row: store.HoldRow{AuthorizationID: r.Auth, Estimate: r.Estimate}}
		l.holds[r.Auth] = h
	}
	s := r.Snapshot
	// The row's deadline is the one a reap waits for, plus the grace: a
	// stream's reap floor when its record carries one (record.Snapshot
	// ReapDeadline), else the heartbeat's.
	h.row.Deadline = s.ReapAfter()
	// And its ceiling, which bounds the snapshot's running charge and a
	// reap of the hold, the one the record states (record.Record.Ceiling).
	h.row.Ceiling = ceilingOf(r.Ceiling)
	h.row.SnapshotSeq = spanner.NullInt64{Int64: s.GatewaySeq, Valid: true}
	h.row.SnapshotHash, h.row.SnapshotUsage = s.Hash, usage
	h.row.RunningCharge = spanner.NullInt64{Int64: s.Running, Valid: true}
	h.row.SnapshotOwnerSeq = spanner.NullInt64{Int64: r.Seq, Valid: true}
	if r.First {
		h.row.ReapBasis = r.Basis
		// The owner states the authorization's boot binding on the first
		// heartbeat record: the hold's row keeps it, as a hold handed over
		// does, for a reap of the hold to state.
		h.row.Boot = r.Boot
	}
	l.syncPut(r.Auth, h)
}

// terminal applies an owner terminal: the first for its authorization wins
// and is booked, its record's shortfall total first (§4.2, §4.5), with its
// pending work; a later one charges nothing, though its total, if higher,
// is stored. The checkpoint audit's sum counts every one.
func (l *Lease) terminal(r record.Record, prep preparedRecord) {
	if !l.winners[r.Auth] {
		l.winners[r.Auth] = true
		l.appendWinner(prep.winner, prep.winnerLen)
		l.book(r.Charge, r.Shortfall)
		l.unput(r.Auth)
		delete(l.holds, r.Auth)
	} else if r.Shortfall > l.shortfall {
		l.book(0, r.Shortfall)
	}
	l.osum += r.Charge
}

// book books a charge once the shortfall total is raised to total, in the
// commit (store.Book).
func (l *Lease) book(charge, total int64) {
	l.appendMoney(store.Book(charge, total))
	l.shortfall = max(l.shortfall, total)
}

// checkpoint audits the owner (§4.2, §4.8): its consumed must be what its
// terminals with lower numbers charged. Its return, and the audit that the
// allocation less the consumption booked covers its open holds, are the
// commit's (store.Checkpoint), on the lease's row as the commit reads it,
// since a raise a front door made since the member loaded the lease
// counts. A difference is a fault, which the commit stores and which
// revokes the lease; the first stands. A final checkpoint lists the open
// holds: none.
func (l *Lease) checkpoint(r record.Record) {
	c := r.Checkpoint
	if c.Return > 0 || c.OpenSum > 0 {
		l.appendMoney(store.Checkpoint(r.Seq, c.Return, c.OpenSum))
	}
	if c.Consumed != l.osum && !l.faulted {
		seq := r.Seq
		l.fault, l.faulted = &seq, true
	}
	if c.Final {
		l.list(r.Seq)
	}
}

// handoff keeps a forced exit's chunk of open holds until its manifest: in
// memory, and in the lease's row from the next commit, so a member that
// takes the lease over still has it.
func (l *Lease) handoff(r record.Record, holdsJSON []byte) {
	l.chunks[r.Seq] = slices.Clone(r.Holds)
	l.putChunks = append(l.putChunks, store.Chunk{Seq: r.Seq, Holds: holdsJSON})
	l.chunkBytes = store.SatAdd(l.chunkBytes, store.ChunkWriteBytes(l.ref, len(holdsJSON)))
}

// endHandoff ends a hand-off under way, complete or not: its chunks go, from
// memory, and from the lease's row with the next commit.
func (l *Lease) endHandoff() {
	l.chunks, l.putChunks, l.chunkBytes = map[int64][]record.HeldHold{}, nil, 0
	l.dropChunks = l.dropChunks || l.storedChunks
}

// manifest ends a hand-off. It lists the open holds once every chunk it names
// is applied and their holds have its digest; a partial hand-off counts as
// none (§4.8). A hold decided since its chunk was cut is not put again, and
// one whose heartbeat the member applied since keeps that newer snapshot.
func (l *Lease) manifest(r record.Record) {
	m := r.Manifest
	var holds []record.HeldHold
	for _, seq := range m.Seqs {
		chunk, ok := l.chunks[seq]
		if !ok {
			l.endHandoff()
			return
		}
		holds = append(holds, chunk...)
	}
	l.endHandoff()
	digest, err := record.HoldsDigest(holds)
	if err != nil || !bytes.Equal(digest, m.HoldsDigest) {
		return
	}
	// HoldsDigest checked every snapshot, so none fails to encode. If one did,
	// no hold is changed yet.
	usages := make([][]byte, len(holds))
	for i, held := range holds {
		if l.winners[held.Auth] || held.Snapshot == nil {
			continue
		}
		u, err := record.EncodeHoldUsage(held.Snapshot)
		if err != nil {
			return
		}
		usages[i] = u
	}
	for i, held := range holds {
		if l.winners[held.Auth] {
			continue
		}
		row := store.HoldRow{AuthorizationID: held.Auth, Estimate: held.Estimate, Ceiling: ceilingOf(held.Ceiling),
			Deadline: held.Deadline, Boot: held.Boot}
		if s := held.Snapshot; s != nil {
			row.SnapshotSeq = spanner.NullInt64{Int64: s.GatewaySeq, Valid: true}
			row.SnapshotHash, row.SnapshotUsage = s.Hash, usages[i]
			row.RunningCharge = spanner.NullInt64{Int64: s.Running, Valid: true}
			row.SnapshotOwnerSeq = spanner.NullInt64{Int64: held.SnapshotSeq, Valid: true}
			row.ReapBasis = held.Basis
			row.Deadline = s.ReapAfter()
		}
		var stored store.HoldRow
		var hasStored bool
		if h := l.holds[held.Auth]; h != nil {
			if !snapshotIsWhole(h.row) {
				// Part of a snapshot says neither what to charge nor that
				// nothing is owed: the hold stays as it is, and is not reaped.
				continue
			}
			stored, hasStored = h.stored, h.hasStored
			older := row
			if h.row.SnapshotOwnerSeq.Valid &&
				(!row.SnapshotOwnerSeq.Valid || h.row.SnapshotOwnerSeq.Int64 > row.SnapshotOwnerSeq.Int64) {
				row, older = h.row, row
			} else {
				older = h.row
			}
			if len(row.ReapBasis) == 0 {
				row.ReapBasis = older.ReapBasis
			}
			if len(row.Boot) == 0 {
				row.Boot = older.Boot
			}
			// The ceiling is the newer snapshot's, as a heartbeat's is: one
			// that states none bounds its running charge by the hold.
		}
		row.Listed = true
		l.unput(held.Auth)
		next := &hold{row: row, stored: stored, hasStored: hasStored}
		l.holds[held.Auth] = next
		l.syncPut(held.Auth, next)
	}
	l.list(r.Seq)
}

// ceilingOf is a hold row's ceiling from a record's: none for zero, which a
// record writes for a hold with none.
func ceilingOf(c int64) spanner.NullInt64 {
	return spanner.NullInt64{Int64: c, Valid: c != 0}
}

func (l *Lease) list(seq int64) {
	if !l.listed {
		l.listed, l.listedSeq = true, &seq
	}
}

// applyTick applies one of the auditor's ticks: one at or below the last is
// a redelivery. The first past the fence F plus the skew allowance, on a
// draining lease, is the fence tick: S becomes the highest owner sequence
// number applied, with T its publish time, unless the member knows a stored
// S (§4.8). Another tick changes nothing a commit must store: the next
// commit carries it as the last, and one redelivered after a crash before
// then changes nothing again.
func (l *Lease) applyTick(r record.Record, published time.Time) Outcome {
	l.lastTick = r.TickNumber
	if !l.sKnown && !r.TickAt.Before(l.fence.Add(l.skew)) {
		l.s, l.sKnown, l.dirty = l.applied, true, true
		l.boundary = &store.Boundary{S: l.applied, T: published}
		// No owner record past S is applied: a hand-off under way never
		// ends whole. The holds' rows are stored with S: none is listed by
		// this.
		l.endHandoff()
	}
	return Applied
}

// holdHasSnapshotEvidence reports whether a hold row has any field that only a
// snapshot brings. An empty value counts: it is not NULL.
func holdHasSnapshotEvidence(h store.HoldRow) bool {
	return h.SnapshotSeq.Valid || h.RunningCharge.Valid ||
		h.SnapshotHash != nil || h.SnapshotUsage != nil || h.ReapBasis != nil
}

// snapshotIsWhole reports whether a hold row has no part of a snapshot, or the
// sequences and charge that a reap needs.
func snapshotIsWhole(h store.HoldRow) bool {
	if !h.SnapshotOwnerSeq.Valid {
		return !holdHasSnapshotEvidence(h)
	}
	return h.SnapshotOwnerSeq.Int64 > 0 && h.SnapshotSeq.Valid && h.RunningCharge.Valid
}

// withoutRefusedBytes is a hold row as a commit takes it: without empty bytes,
// and without usage that does not decode. Neither was refused before, so a
// stored row may have them. The charge and sequences stay.
func withoutRefusedBytes(h store.HoldRow) store.HoldRow {
	for _, b := range []*[]byte{&h.SnapshotHash, &h.SnapshotUsage, &h.ReapBasis} {
		if len(*b) == 0 {
			*b = nil
		}
	}
	if record.ValidateStoredHoldUsage(h.SnapshotUsage) != nil {
		h.SnapshotUsage = nil
	}
	return h
}

// validateReapRow checks the snapshot a drain-log reap says it charged. Zero
// says the hold had none, so the row must charge nothing and the hold must
// agree.
func (l *Lease) validateReapRow(row store.DrainRow) error {
	if !row.SnapshotOwnerSeq.Valid || row.SnapshotOwnerSeq.Int64 < 0 {
		return errors.New("auditor: reap drain row lacks non-negative snapshot owner seq")
	}
	if row.SnapshotOwnerSeq.Int64 != 0 {
		return nil
	}
	if row.Charge != 0 || row.DoorRaise != 0 {
		return errors.New("auditor: zero-reap drain row carries non-zero charge or door raise")
	}
	h := l.holds[row.AuthorizationID]
	if h == nil || !h.row.Listed || h.row.SnapshotOwnerSeq.Valid || holdHasSnapshotEvidence(h.row) {
		return errors.New("auditor: zero-reap drain row requires a listed hold without snapshot evidence")
	}
	return nil
}

// ApplyRow applies a draining lease's next drain-log row, once S is stored
// and every owner record up to it applied (§4.8, AuditorCommit's
// StoredSFirst): the first terminal for its authorization wins, after the
// owner's records, with its pending work. Its booking raises no shortfall
// total: the row's raise is the append's, already on the row, and every
// total the member knows a booking before it in the commit carries.
func (l *Lease) ApplyRow(row store.DrainRow) error {
	if !l.draining || !l.sStored || !l.winnersLoaded {
		return errors.New("auditor: a drain-log row before S is stored")
	}
	if l.winners[row.AuthorizationID] {
		return nil
	}
	if row.Kind == "reap" {
		if err := l.validateReapRow(row); err != nil {
			return err
		}
	}
	cost, w, wLen := l.prepareDrainRowCost(row)
	if err := l.preflight(cost); err != nil {
		return err
	}
	if row.Kind == "settle" {
		var seq int64
		if h := l.holds[row.AuthorizationID]; h != nil && h.row.SnapshotSeq.Valid {
			seq = h.row.SnapshotSeq.Int64
		}
		l.drainSettleSeq.record(seq)
	}
	l.winners[row.AuthorizationID] = true
	l.appendWinner(w, wLen)
	l.book(row.Charge, 0)
	l.unput(row.AuthorizationID)
	delete(l.holds, row.AuthorizationID)
	l.dirty = true
	return nil
}

// openHolds are the open holds' rows, in order of their authorizations.
func (l *Lease) openHolds() []store.HoldRow {
	out := make([]store.HoldRow, 0, len(l.holds))
	for _, h := range l.holds {
		out = append(out, h.row)
	}
	slices.SortFunc(out, func(a, b store.HoldRow) int { return strings.Compare(a.AuthorizationID, b.AuthorizationID) })
	return out
}

// Dirty reports whether the member applied anything since its last commit.
func (l *Lease) Dirty() bool { return l.dirty }

// Request is the commit of what the member applied (§4.8): its version and
// progress, the last tick, the audit's sum, the money in log order, the
// holds it changed, the winners, and S, the holds' listing and a fault once
// known.
func (l *Lease) Request() store.CommitRequest {
	req := store.CommitRequest{Ref: l.ref, ReadVersion: l.version, AppliedSeq: l.applied, LastTick: l.lastTick,
		AuditOsum: l.osum, Money: slices.Clone(l.money), Winners: slices.Clone(l.won), Boundary: l.boundary,
		HoldsListedSeq: l.listedSeq, AuditFault: l.fault, DropChunks: l.dropChunks,
		PutChunks: slices.Clone(l.putChunks)}
	for auth := range l.put {
		req.PutHolds = append(req.PutHolds, l.holds[auth].row)
	}
	slices.SortFunc(req.PutHolds, func(a, b store.HoldRow) int {
		switch {
		case a.AuthorizationID < b.AuthorizationID:
			return -1
		case a.AuthorizationID > b.AuthorizationID:
			return 1
		}
		return 0
	})
	return req
}

// ErrReread: the store refused the member's write; the member re-reads the
// lease (Load again) and applies again from what Pub/Sub redelivers.
var ErrReread = errors.New("auditor: another member has the lease's newer state; re-read it")

// Committed takes the commit's result: the version it advanced to, the
// lease's state, and nothing pending; or ErrReread.
func (l *Lease) Committed(got store.CommitResult) error {
	if l.onCommitted != nil {
		if err := l.onCommitted(got); err != nil {
			return err
		}
	}
	if got.Refused != "" {
		return fmt.Errorf("%w: %s", ErrReread, got.Refused)
	}
	for auth := range l.put {
		if h := l.holds[auth]; h != nil {
			h.stored, h.hasStored, h.putBytes = h.row, true, 0
		}
	}
	l.version = got.NewVersion
	l.draining = l.draining || got.State != "open"
	l.faulted = l.faulted || got.AuditFault != nil
	l.sStored = l.sStored || l.boundary != nil
	l.storedChunks = (l.storedChunks && !l.dropChunks) || len(l.putChunks) > 0
	l.dirty, l.money, l.won, l.put, l.boundary, l.listedSeq, l.fault = false, nil, nil, map[string]bool{}, nil, nil, nil
	l.putChunks, l.dropChunks = nil, false
	l.drainSettleSeq = drainSeqCounts{}
	l.wonBytes, l.putBytes, l.chunkBytes, l.winDeleteBytes = 0, 0, 0, 0
	l.hasBookWrite, l.returnOps = false, 0
	return nil
}
