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
	entered := false
	t.Cleanup(func() {
		// Unblock the reader goroutine if it is waiting in open(O_RDONLY).
		for deadline := time.Now().Add(time.Minute); time.Now().Before(deadline); runtime.Gosched() {
			w, err := os.OpenFile(fifo, os.O_WRONLY|syscall.O_NONBLOCK, 0)
			if err == nil {
				_ = w.Close()
				return
			}
			if !errors.Is(err, syscall.ENXIO) || !entered {
				return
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
	// Wait until the reader enters the blocking open(O_RDONLY) without opening
	// the write end, so cancellation while open is blocked is exercised.
	buf := make([]byte, 64<<10)
	for deadline := time.Now().Add(time.Minute); ; runtime.Gosched() {
		select {
		case err := <-done:
			t.Fatalf("blocking fifo returned before deadline: %v", err)
		default:
		}
		for {
			n := runtime.Stack(buf, true)
			if n < len(buf) {
				buf = buf[:n]
				break
			}
			buf = make([]byte, len(buf)*2)
		}
		for block := range strings.SplitSeq(string(buf), "\n\n") {
			if strings.Contains(block, "[syscall") && strings.Contains(block, "readFileContext") {
				entered = true
				break
			}
		}
		if entered {
			break
		}
		buf = buf[:cap(buf)]
		if time.Now().After(deadline) {
			t.Fatal("reader did not enter blocking open on fifo")
		}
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
