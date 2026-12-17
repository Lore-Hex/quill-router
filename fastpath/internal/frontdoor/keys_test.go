//go:build unix

package frontdoor

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

type manualDeadlineCtx struct {
	context.Context
	done chan struct{}
	mu   sync.Mutex
	err  error
}

func newManualDeadlineCtx() (*manualDeadlineCtx, func()) {
	c := &manualDeadlineCtx{Context: context.Background(), done: make(chan struct{})}
	return c, sync.OnceFunc(func() {
		c.mu.Lock()
		c.err = context.DeadlineExceeded
		c.mu.Unlock()
		close(c.done)
	})
}

func (c *manualDeadlineCtx) Done() <-chan struct{} { return c.done }
func (c *manualDeadlineCtx) Err() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.err
}

// fileReaders counts the goroutines in readFileContext whose stack shows
// state.
func fileReaders(state string) int {
	buf := make([]byte, 64<<10)
	n := runtime.Stack(buf, true)
	for n == len(buf) {
		buf = make([]byte, 2*len(buf))
		n = runtime.Stack(buf, true)
	}
	found := 0
	for block := range strings.SplitSeq(string(buf[:n]), "\n\n") {
		if strings.Contains(block, state) && strings.Contains(block, ".readFileContext") {
			found++
		}
	}
	return found
}

func TestLoadKeysFileHonorsContext(t *testing.T) {
	want := bytes.Repeat([]byte{5}, MinKeySize)
	file := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(file, want, 0o600); err != nil {
		t.Fatal(err)
	}
	got, accepted, err := LoadKeys(context.Background(), file, "", "", 0)
	if err != nil || !bytes.Equal(got, want) || accepted != nil {
		t.Fatalf("regular file: got=%x accepted=%v err=%v", got, accepted, err)
	}

	canceled, cancel := context.WithCancel(context.Background())
	cancel()
	if _, _, err := LoadKeys(canceled, file, "", "", 0); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled context: got %v, want context.Canceled", err)
	}

	fifo := filepath.Join(t.TempDir(), "key.fifo")
	if err := syscall.Mkfifo(fifo, 0o600); err != nil {
		t.Fatal(err)
	}
	blocked := false
	t.Cleanup(func() {
		// The reader is still in open, which a writer ends. Wait until it has
		// gone: the next run of this test looks for a reader of its own.
		for deadline := time.Now().Add(time.Minute); blocked && fileReaders("") > 0; runtime.Gosched() {
			if w, err := os.OpenFile(fifo, os.O_WRONLY|syscall.O_NONBLOCK, 0); err == nil {
				_ = w.Close()
			}
			if time.Now().After(deadline) {
				t.Fatal("the fifo's reader did not end")
			}
		}
	})
	ctx, expire := newManualDeadlineCtx()
	defer expire()
	done := make(chan error, 1)
	go func() {
		_, _, err := LoadKeys(ctx, fifo, "", "", 0)
		done <- err
	}()
	// Wait until the reader is in the blocking open(O_RDONLY), which nobody
	// has opened the write end for: the deadline then comes while it blocks.
	for deadline := time.Now().Add(time.Minute); !blocked; runtime.Gosched() {
		select {
		case err := <-done:
			t.Fatalf("blocking fifo returned before deadline: %v", err)
		default:
		}
		if time.Now().After(deadline) {
			t.Fatal("reader did not enter blocking open on fifo")
		}
		blocked = fileReaders("[syscall") > 0
	}
	expire()
	select {
	case err := <-done:
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("blocking fifo: got %v, want context.DeadlineExceeded", err)
		}
	case <-time.After(time.Minute):
		t.Fatal("blocking fifo did not return after deadline")
	}
}
