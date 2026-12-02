package edge

import (
	"math"
	"sync"
	"time"
)

// The pending sums of capped keys (docs/design/fast-admission-e2-soft-caps.md
// section 4.5). The edge holds nothing on a key's rows, so a request it
// answered is not in the key's usage until Python settles it, and the next
// cap read cannot see it. Each edge process therefore keeps, in memory, the
// estimates it answered on each capped key lately, and admits a request of
// the key only when the room it reads holds ten of the request's holds and
// that sum on top (keycap.Check's pending).
//
// The sums are this process's alone: no Spanner write, nothing shared with
// another node, nothing kept across a restart. An estimate is charged when
// the request is checked, in the same hold of the lock as the check, so two
// requests of a key on one node never both count the room the other takes;
// it is given back when the edge passes the request after all, and stays
// once the request's row may exist: from the insert on, unless the insert
// says it wrote none (a 200, the 503 of an insert whose outcome is not
// known, and a request that failed after its insert). A settle never takes
// it out: it ages out, CapPendingWindow
// after it was charged, so for a while a settled request counts both in the
// key's usage and here, which only passes more to Python.
//
// What the process cannot say it does not guess: until one window after it
// started (the process before it may have answered on any key), and for a
// key it has no room to keep a sum for, the key's request is passed
// (keycap.PassUntracked), never checked against a sum of zero.

// CapPendingWindow is how long an estimate the edge answered on a capped
// key stays in the node's pending sum for the key. No constant of the fast
// path bounds how long an answered request ordinarily takes to reach the
// key's usage (its run at the provider, then Python's settle, or the drain's
// when that commit fails): the one bound there is, a hold's longest life
// (store.Config.MaxLife, over two hours), would keep a steady key's whole
// last two hours on top of its usage. Five minutes covers a request that is
// not a long stream, with the settle and the drain's first delay. A request
// still running past it is outside the sum (section 4.5 says what that
// leaves open).
const CapPendingWindow = 5 * time.Minute

const (
	// capPendingBuckets split the window: an estimate is charged to the
	// bucket of its instant and counted until that many later buckets have
	// passed, so for at least the window and less than a bucket more.
	capPendingBuckets = 10
	// capPendingKeys bounds the keys with a sum at once. Past it a key with
	// none is not tracked, and its requests are passed, until a sum ages
	// out: no sum younger than the window is ever dropped to make room.
	capPendingKeys = 16384
)

// capSums are one key's estimates by bucket: sum[i] is the sum charged in
// the bucket numbered at[i]-1, at[i] 0 for a slot never used. A bucket's
// slot is its number modulo the slots, one more than capPendingBuckets, so
// the bucket a slot is reused for begins only once the one it held is out
// of the window.
type capSums struct {
	at  [capPendingBuckets + 1]int64
	sum [capPendingBuckets + 1]int64
}

// pending is the sum of the buckets still in the window at bucket b,
// int64's largest where it is past it.
func (s *capSums) pending(b int64) int64 {
	var total int64
	for i, at := range s.at {
		if at == 0 || b-(at-1) > capPendingBuckets {
			continue
		}
		if s.sum[i] > math.MaxInt64-total {
			return math.MaxInt64
		}
		total += s.sum[i]
	}
	return total
}

// capPending is the process's pending sums by key hash.
type capPending struct {
	mu      sync.Mutex
	window  time.Duration
	maxKeys int
	// now is the clock (time.Now; a test steps it). began is its reading
	// when the process started keeping sums: buckets are counted from it,
	// and until a window after it no key is tracked.
	now   func() time.Time
	began time.Time
	keys  map[string]*capSums
	// swept is the bucket of the last sweep of sums aged out.
	swept int64
}

func newCapPending(window time.Duration, maxKeys int, now func() time.Time) *capPending {
	return &capPending{window: window, maxKeys: maxKeys, now: now, began: now(), keys: map[string]*capSums{}}
}

// capCharge is an estimate charged to a key's pending sum (capPending.admit),
// which release gives back; the zero value is none.
type capCharge struct {
	key    string
	at     int64 // the bucket's number plus one, 0 for no charge
	amount int64
}

// bucket is the bucket of the clock's reading now, and whether a window has
// passed since the sums began.
func (p *capPending) bucket() (b int64, seasoned bool) {
	since := p.now().Sub(p.began)
	if since < 0 {
		since = 0
	}
	return int64(since / (p.window / capPendingBuckets)), since >= p.window
}

// sweep drops the keys whose every bucket is out of the window.
func (p *capPending) sweep(b int64) {
	p.swept = b
	for key, s := range p.keys {
		if s.pending(b) == 0 {
			delete(p.keys, key)
		}
	}
}

// room reports whether a sum can be kept for key at bucket b: it has one, or
// the table has room for one more, after a sweep (one a bucket) when it is
// full.
func (p *capPending) room(key string, b int64) bool {
	if _, held := p.keys[key]; held || len(p.keys) < p.maxKeys {
		return true
	}
	if p.swept != b {
		p.sweep(b)
	}
	return len(p.keys) < p.maxKeys
}

// tracks reports whether the process can say what it answered on key
// lately. The decide path asks before it reads the key's rows: a key that
// is not tracked is passed without the read. admit asks again, under the
// same hold of the lock as its charge.
func (p *capPending) tracks(key string) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	b, seasoned := p.bucket()
	return seasoned && p.room(key, b)
}

// admit puts key's pending sum to check and, when check admits, charges
// hold to the sum, in one hold of the lock: a request checked after it sees
// the charge. tracked is false and nothing is charged when the process
// cannot say what it answered on the key (tracks; check is not run), or
// cannot keep the sum with hold (it would leave int64): the caller passes
// the request either way.
func (p *capPending) admit(key string, hold int64, check func(pending int64) bool) (charge capCharge, tracked bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	b, seasoned := p.bucket()
	if !seasoned || !p.room(key, b) {
		return capCharge{}, false
	}
	if b-p.swept >= capPendingBuckets {
		p.sweep(b)
	}
	s := p.keys[key]
	var pending int64
	if s != nil {
		pending = s.pending(b)
	}
	if !check(pending) || hold <= 0 {
		return capCharge{}, true
	}
	if pending > math.MaxInt64-hold {
		// A sum the process cannot keep: not admitted on it.
		return capCharge{}, false
	}
	if s == nil {
		s = &capSums{}
		p.keys[key] = s
	}
	slot := b % int64(len(s.at))
	if s.at[slot] < b+1 {
		// The slot's last bucket is out of the window (its number is this
		// one's less a multiple of the slots). A later one, which only a
		// clock that went back leaves, is kept and added to: its charges
		// then count for longer, never for less.
		s.at[slot], s.sum[slot] = b+1, 0
	}
	s.sum[slot] += hold
	return capCharge{key: key, at: s.at[slot], amount: hold}, true
}

// release gives a charge back: the edge passed the request after all, so
// Python answers it, with its own hold on the key's row. A charge whose
// bucket has left the window is gone already. The charge is cleared as it
// is given back, so a second release of it takes nothing more out of the
// sum: what is left there is other requests' charges.
func (p *capPending) release(c *capCharge) {
	if c == nil || c.at == 0 {
		return
	}
	given := *c
	*c = capCharge{}
	p.mu.Lock()
	defer p.mu.Unlock()
	s := p.keys[given.key]
	if s == nil {
		return
	}
	slot := (given.at - 1) % int64(len(s.at))
	if s.at[slot] == given.at {
		s.sum[slot] = max(0, s.sum[slot]-given.amount)
	}
}

// size is the number of keys with a sum, for a test.
func (p *capPending) size() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.keys)
}
