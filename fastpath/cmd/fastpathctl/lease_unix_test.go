//go:build unix

package main

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// timedOut is a context whose deadline passes when the test says so.
type timedOut struct {
	context.Context
	now chan struct{}
}

func (c timedOut) Done() <-chan struct{} { return c.now }

func (c timedOut) Err() error {
	select {
	case <-c.now:
		return context.DeadlineExceeded
	default:
		return nil
	}
}

// slowParent is a context that takes a while to say it has no deadline, as a
// context.WithTimeout of it asks, once it has fixed its own.
type slowParent struct {
	context.Context
	takes time.Duration
}

func (c slowParent) Deadline() (time.Time, bool) {
	time.Sleep(c.takes)
	return c.Context.Deadline()
}

// readingKey says whether the goroutine that reads the key file is in fn.
func readingKey(fn string) bool {
	buf := make([]byte, 64<<10)
	n := runtime.Stack(buf, true)
	for n == len(buf) {
		buf = make([]byte, 2*len(buf))
		n = runtime.Stack(buf, true)
	}
	for stack := range strings.SplitSeq(string(buf[:n]), "\n\n") {
		if strings.Contains(stack, "frontdoor.readFileContext") && strings.Contains(stack, fn) {
			return true
		}
	}
	return false
}

// TestLeaseIDBackfillFIFOKeyHonorsTimeout: a key file that never answers, a
// FIFO nobody writes to, holds the command up until its context's deadline, as
// it opens the file and as it reads it, and no longer: a goroutine in a system
// call holds the bubble's clock still, so a command that let time pass after
// its deadline would not end. And -timeout is such a deadline, to the
// nanosecond.
func TestLeaseIDBackfillFIFOKeyHonorsTimeout(t *testing.T) {
	type answer struct {
		code int
		out  string
		err  error
	}
	backfill := func(ctx context.Context, open opener, key string, flags ...string) chan answer {
		env := runEnv{now: time.Now, getenv: func(string) string { return "" }}
		ended := make(chan answer, 1)
		go func() {
			var out bytes.Buffer
			code, err := env.run(ctx, append(append([]string{"-database", "d"}, flags...), "lease-id-backfill",
				"-checked-at", "2026-12-15T10:00:00Z", "-key", key), &out, open)
			ended <- answer{code, out.String(), err}
		}()
		return ended
	}
	unopened := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Error("the store was opened")
		return nil, nil, errors.New("the store was opened")
	}
	tooLate := func(t *testing.T, got answer) {
		t.Helper()
		if got.code != 1 || got.out != "" || got.err == nil || !strings.Contains(got.err.Error(), "DeadlineExceeded") {
			t.Errorf("code=%d err=%v, wrote %q", got.code, got.err, got.out)
		}
	}
	for _, at := range []string{"open", "read"} {
		t.Run("as it "+at+"s", func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				fifo := filepath.Join(t.TempDir(), "key.fifo")
				if err := syscall.Mkfifo(fifo, 0o600); err != nil {
					t.Fatal(err)
				}
				ctx := timedOut{context.Background(), make(chan struct{})}
				ended := backfill(ctx, unopened, fifo)
				// Opening a FIFO to write waits for it to be opened to read, as
				// opening it to read waits for a writer.
				writer := func() *os.File {
					w, err := os.OpenFile(fifo, os.O_WRONLY, 0)
					if err != nil {
						t.Fatal(err)
					}
					return w
				}
				const opening, reading = "os.OpenFile(", "os.(*File).Read("
				until := func(in string) {
					for !readingKey(in) {
						runtime.Gosched()
					}
				}
				var w *os.File
				if at == "read" {
					w = writer()
					until(reading)
				} else {
					until(opening)
				}
				select {
				case got := <-ended:
					t.Fatalf("the command did not wait for its key: %+v", got)
				default:
				}
				began := time.Now()
				close(ctx.now)
				tooLate(t, <-ended)
				if took := time.Since(began); took != 0 {
					t.Errorf("the command took %v past its deadline", took)
				}
				if w == nil {
					// macOS can leave a reader waiting for ever if the writer
					// opens and closes before the reader's own open returns.
					w = writer()
					until(reading)
				}
				_ = w.Close() // Ends the read.
			})
		})
	}
	t.Run("-timeout", func(t *testing.T) {
		key := filepath.Join(t.TempDir(), "key")
		if err := os.WriteFile(key, bytes.Repeat([]byte{5}, 32), 0o600); err != nil {
			t.Fatal(err)
		}
		const timeout = 45 * time.Second
		bubble.Test(t, func(t *testing.T) {
			tooLate(t, <-backfill(slowParent{context.Background(), timeout}, unopened, key, "-timeout", timeout.String()))
		})
		bubble.Test(t, func(t *testing.T) {
			ends, opened, opens := time.Now().Add(timeout), errors.New("opened"), 0
			open := func(ctx context.Context, _ string, _ store.Config) (*store.Store, func(), error) {
				opens++
				if end, ok := ctx.Deadline(); !ok || !end.Equal(ends) {
					t.Errorf("the store is opened with a deadline of %v, %v; want %v", end, ok, ends)
				}
				return nil, nil, opened
			}
			got := <-backfill(slowParent{context.Background(), timeout - 1}, open, key, "-timeout", timeout.String())
			if opens != 1 || got.code != 1 || got.err == nil || strings.Contains(got.err.Error(), "DeadlineExceeded") {
				t.Errorf("a nanosecond before the deadline: %+v, the store opened %d times", got, opens)
			}
		})
	})
}
