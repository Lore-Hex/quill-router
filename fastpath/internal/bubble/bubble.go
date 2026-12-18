// Package bubble runs a test in a synctest bubble that cannot hang.
package bubble

import (
	"runtime"
	"runtime/debug"
	"sync"
	"testing"
	"testing/synctest"
	"time"
)

// uneven is how far past a round instant a bubble's clock starts f, as a real
// clock would: code that cuts a time to a whole millisecond or microsecond shows.
const uneven = 750_123 * time.Nanosecond

// Test is synctest.Test with a limit of real time: a minute, which a passing
// test never nears, after which the process stops with every goroutine's
// stack. A bubble sees a deadlock for itself, but not a goroutine at a mutex,
// which stops its clock, nor one that never rests (a loop that should have
// ended or waited), which keeps the clock from moving.
func Test(t *testing.T, f func(t *testing.T)) {
	t.Helper()
	guard := time.AfterFunc(time.Minute, func() {
		debug.SetTraceback("all")
		panic(t.Name() + " is not over after a minute")
	})
	defer guard.Stop()
	if raceEnabled {
		defer oneThread()()
	}
	synctest.Test(t, func(t *testing.T) {
		time.Sleep(uneven)
		f(t)
	})
}

var threads struct {
	sync.Mutex
	bubbles, before int
}

// oneThread has one thread at a time run Go code, until each caller has called
// what it got. Go 1.26 has one race detector context for all of a bubble's
// timers, and two threads that each see a timer due at the same moment, at a
// select as much as at time.AfterFunc, crash the process. Go 1.27 has a context
// for each thread ("runtime: avoid concurrent use of synctest timer race
// context"): with it this is left out, and can go.
func oneThread() (end func()) {
	threads.Lock()
	defer threads.Unlock()
	if threads.bubbles++; threads.bubbles == 1 {
		threads.before = runtime.GOMAXPROCS(1)
	}
	return func() {
		threads.Lock()
		defer threads.Unlock()
		if threads.bubbles--; threads.bubbles == 0 {
			runtime.GOMAXPROCS(threads.before)
		}
	}
}
