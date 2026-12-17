// Package bubble runs a test in a synctest bubble that cannot hang.
package bubble

import (
	"runtime/debug"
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
	synctest.Test(t, func(t *testing.T) {
		time.Sleep(uneven)
		f(t)
	})
}
