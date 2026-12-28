package main

import (
	"io"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
)

// TestAStartThatStallsExits: the watch exits with 1 once its time is up,
// and a stop after that says so, after the exit, so Run is never entered;
// a watch stopped in time never exits.
func TestAStartThatStallsExits(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		old := watchLog
		watchLog = io.Discard
		t.Cleanup(func() { watchLog = old })
		exited := make(chan int, 1)
		const stall = 20 * time.Millisecond
		began := time.Now()
		stop := startWatch(stall, func(code int) { exited <- code })
		select {
		case code := <-exited:
			if code != 1 {
				t.Fatalf("exit %d", code)
			}
			if took := time.Since(began); took != stall {
				t.Fatalf("exited after %v, want %v", took, stall)
			}
		case <-time.After(time.Minute):
			t.Fatal("a stalled start did not exit")
		}
		if stop() || stop() {
			t.Fatal("a stop after the watch fired disarmed it")
		}

		stopped := make(chan int, 1)
		stop = startWatch(50*time.Millisecond, func(code int) { stopped <- code })
		if !stop() || !stop() {
			t.Fatal("a stop in time did not disarm the watch")
		}
		time.Sleep(200 * time.Millisecond)
		synctest.Wait()
		select {
		case code := <-stopped:
			t.Fatalf("a start that reached Run exited %d", code)
		default:
		}
	})
}

// blocked is a stderr that never takes a write until release closes.
type blocked struct{ release <-chan struct{} }

func (b blocked) Write([]byte) (int, error) {
	<-b.release
	return 0, nil
}

var _ io.Writer = blocked{}

// TestABlockedLogDoesNotHoldTheExit: the watch exits though its line cannot
// be written, a second after it fired.
func TestABlockedLogDoesNotHoldTheExit(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		release := make(chan struct{})
		defer close(release)
		old := watchLog
		watchLog = blocked{release: release}
		t.Cleanup(func() { watchLog = old })
		exited := make(chan int, 1)
		const stall = 10 * time.Millisecond
		began := time.Now()
		startWatch(stall, func(code int) { exited <- code })
		select {
		case <-exited:
		case <-time.After(time.Minute):
			t.Fatal("a blocked log held the exit")
		}
		if took := time.Since(began); took != stall+time.Second {
			t.Fatalf("exited after %v, want %v", took, stall+time.Second)
		}
	})
}

// TestTheBudgetCoversEveryRead: a start whose secret reads each take nearly
// their whole deadline, however many the flags name, still has
// service.StartStall left for its clients.
func TestTheBudgetCoversEveryRead(t *testing.T) {
	for _, reads := range []int{0, 1, 3, 8} {
		spent := time.Duration(reads) * (secretDeadline - time.Millisecond)
		if left := startBudget(reads) - spent; left < service.StartStall {
			t.Errorf("%d reads leave %v for the clients", reads, left)
		}
	}
}
