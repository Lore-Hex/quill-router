package bubble

import (
	"sync"
	"testing"
	"time"
)

// Go 1.26 gives a bubble's timers one race detector context, which two
// threads must not use at once.
func TestDueTimersDoNotMeet(t *testing.T) {
	Test(t, func(t *testing.T) {
		var wg sync.WaitGroup
		for range 8 {
			wg.Go(func() {
				for range 20_000 {
					timer := time.NewTimer(-1)
					select {
					case <-timer.C:
					default:
						t.Error("a due timer has not fired")
						return
					}
				}
			})
		}
		wg.Wait()
	})
}
