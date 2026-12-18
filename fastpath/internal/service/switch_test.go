package service

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

// TestTheSwitchFailsClosed: a node's copy of the switch enables nothing
// before its first read and once it is three intervals old, enables a
// workspace a read has, and drops one the next read has not.
func TestTheSwitchFailsClosed(t *testing.T) {
	now := time.Date(2026, 10, 9, 12, 0, 0, 0, time.UTC)
	var got map[string]bool
	var failing bool
	w := &workspaceSwitch{every: time.Second, clock: func() time.Time { return now },
		read: func(context.Context) (map[string]bool, time.Time, error) {
			if failing {
				return nil, time.Time{}, errors.New("unreachable")
			}
			return got, now, nil
		}}
	ctx := context.Background()
	if w.Enabled("a") {
		t.Fatal("enabled before any read")
	}
	got = map[string]bool{"a": true}
	if err := w.refresh(ctx); err != nil {
		t.Fatal(err)
	}
	if !w.Enabled("a") || w.Enabled("b") {
		t.Fatalf("after reading {a}: a %v, b %v", w.Enabled("a"), w.Enabled("b"))
	}
	failing = true
	now = now.Add(3*time.Second - time.Nanosecond)
	if err := w.refresh(ctx); err == nil || !w.Enabled("a") {
		t.Fatalf("a failed read just under three intervals on: %v, a %v", err, w.Enabled("a"))
	}
	now = now.Add(time.Nanosecond)
	if w.Enabled("a") {
		t.Fatal("a copy three intervals old still enables a")
	}
	failing, got = false, map[string]bool{}
	if err := w.refresh(ctx); err != nil || w.Enabled("a") {
		t.Fatalf("a read without a: %v, a %v", err, w.Enabled("a"))
	}
	got = map[string]bool{"a": true}
	if err := w.refresh(ctx); err != nil || !w.Enabled("a") {
		t.Fatalf("a read with a again: %v, a %v", err, w.Enabled("a"))
	}
	// A read that takes three intervals answers what was true at its
	// start: the copy it makes is already as old as that, and enables
	// nothing.
	slow := w.read
	w.read = func(ctx context.Context) (map[string]bool, time.Time, error) {
		now = now.Add(3 * time.Second)
		return slow(ctx)
	}
	if err := w.refresh(ctx); err != nil || w.Enabled("a") {
		t.Fatalf("a read three intervals long: %v, a %v", err, w.Enabled("a"))
	}
}

// TestTheSwitchRetriesOnceOnTimeout: with attempt set inside the switch read's
// budget, a first try that stalls until its context ends is followed by one
// more try under the rest of the budget; a first try that answers runs once;
// two stalled tries fail at the budget; a non-timeout error is not repeated;
// and attempt 0 tries once.
func TestTheSwitchRetriesOnceOnTimeout(t *testing.T) {
	t.Run("first stalls second answers", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var calls int
			var firstBound time.Duration
			began := time.Now()
			w := &workspaceSwitch{every: time.Second, attempt: 500 * time.Millisecond, clock: time.Now,
				read: func(ctx context.Context) (map[string]bool, time.Time, error) {
					calls++
					if calls == 1 {
						deadline, ok := ctx.Deadline()
						if !ok {
							t.Error("first attempt has no deadline")
						}
						firstBound = deadline.Sub(began)
						<-ctx.Done()
						return nil, time.Time{}, ctx.Err()
					}
					time.Sleep(30 * time.Millisecond)
					return map[string]bool{"a": true}, time.Now(), nil
				}}
			rctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			if err := w.refresh(rctx); err != nil {
				t.Fatalf("refresh: %v", err)
			}
			took := time.Since(began)
			if calls != 2 || firstBound != 500*time.Millisecond || took != 530*time.Millisecond || !w.Enabled("a") {
				t.Fatalf("calls %d, first bound %v, took %v, enabled %v", calls, firstBound, took, w.Enabled("a"))
			}
			// The copy's start time is the second attempt's start (500 ms), so
			// it stays fresh for 3 s from then.
			if got := w.copy.Load().at.Sub(began); got != 500*time.Millisecond {
				t.Fatalf("copy start %v after begin, want 500ms", got)
			}
		})
	})

	t.Run("first returns spanner DeadlineExceeded second answers", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var calls int
			began := time.Now()
			w := &workspaceSwitch{every: time.Second, attempt: 500 * time.Millisecond, clock: time.Now,
				read: func(ctx context.Context) (map[string]bool, time.Time, error) {
					calls++
					if calls == 1 {
						<-ctx.Done()
						return nil, time.Time{}, spanner.ToSpannerError(ctx.Err())
					}
					return map[string]bool{"b": true}, time.Now(), nil
				}}
			rctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			if err := w.refresh(rctx); err != nil {
				t.Fatalf("refresh: %v", err)
			}
			if calls != 2 || time.Since(began) != 500*time.Millisecond || !w.Enabled("b") {
				t.Fatalf("calls %d, took %v, enabled %v", calls, time.Since(began), w.Enabled("b"))
			}
		})
	})

	t.Run("first answers without second", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var calls int
			began := time.Now()
			w := &workspaceSwitch{every: time.Second, attempt: 500 * time.Millisecond, clock: time.Now,
				read: func(ctx context.Context) (map[string]bool, time.Time, error) {
					calls++
					time.Sleep(30 * time.Millisecond)
					return map[string]bool{"a": true}, time.Now(), nil
				}}
			rctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			if err := w.refresh(rctx); err != nil {
				t.Fatalf("refresh: %v", err)
			}
			if calls != 1 || time.Since(began) != 30*time.Millisecond || !w.Enabled("a") {
				t.Fatalf("calls %d, took %v, enabled %v", calls, time.Since(began), w.Enabled("a"))
			}
		})
	})

	t.Run("both stall fails at budget", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var calls int
			began := time.Now()
			w := &workspaceSwitch{every: time.Second, attempt: 500 * time.Millisecond, clock: time.Now,
				read: func(ctx context.Context) (map[string]bool, time.Time, error) {
					calls++
					<-ctx.Done()
					return nil, time.Time{}, ctx.Err()
				}}
			rctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			err := w.refresh(rctx)
			if !errors.Is(err, context.DeadlineExceeded) || calls != 2 || time.Since(began) != time.Second {
				t.Fatalf("err %v, calls %d, took %v", err, calls, time.Since(began))
			}
		})
	})

	t.Run("non-timeout error is not repeated", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			err  error
		}{
			{"plain error", errors.New("unreachable")},
			{"spanner unavailable", spanner.ToSpannerError(status.Error(codes.Unavailable, "down"))},
			{"canceled", context.Canceled},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					var calls int
					began := time.Now()
					w := &workspaceSwitch{every: time.Second, attempt: 500 * time.Millisecond, clock: time.Now,
						read: func(ctx context.Context) (map[string]bool, time.Time, error) {
							calls++
							return nil, time.Time{}, tc.err
						}}
					rctx, cancel := context.WithTimeout(context.Background(), time.Second)
					defer cancel()
					err := w.refresh(rctx)
					if err == nil || calls != 1 || time.Since(began) != 0 {
						t.Fatalf("err %v, calls %d, took %v", err, calls, time.Since(began))
					}
				})
			})
		}
	})

	t.Run("an outer deadline that ends the first try is not retried", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var calls int
			began := time.Now()
			w := &workspaceSwitch{every: time.Second, attempt: 500 * time.Millisecond, clock: time.Now,
				read: func(ctx context.Context) (map[string]bool, time.Time, error) {
					calls++
					if calls == 1 {
						<-ctx.Done()
						return nil, time.Time{}, ctx.Err()
					}
					return map[string]bool{"a": true}, time.Now(), nil
				}}
			// The refresh's own context ends at 400 ms, before the first
			// try's 500 ms: its timeout is the caller's, so no second try.
			rctx, cancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
			defer cancel()
			err := w.refresh(rctx)
			if !errors.Is(err, context.DeadlineExceeded) || calls != 1 || time.Since(began) != 400*time.Millisecond || w.Enabled("a") {
				t.Fatalf("err %v, calls %d, took %v, enabled %v", err, calls, time.Since(began), w.Enabled("a"))
			}
		})
	})

	t.Run("attempt 0 tries once", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var calls int
			began := time.Now()
			w := &workspaceSwitch{every: time.Second, attempt: 0, clock: time.Now,
				read: func(ctx context.Context) (map[string]bool, time.Time, error) {
					calls++
					if calls == 1 {
						<-ctx.Done()
						return nil, time.Time{}, ctx.Err()
					}
					return map[string]bool{"a": true}, time.Now(), nil
				}}
			rctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			err := w.refresh(rctx)
			if !errors.Is(err, context.DeadlineExceeded) || calls != 1 || time.Since(began) != time.Second {
				t.Fatalf("err %v, calls %d, took %v", err, calls, time.Since(began))
			}
		})
	})

	t.Run("run recovers on tick", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var calls atomic.Int32
			w := &workspaceSwitch{every: time.Second, attempt: 500 * time.Millisecond, clock: time.Now,
				read: func(ctx context.Context) (map[string]bool, time.Time, error) {
					if calls.Add(1) == 1 {
						<-ctx.Done()
						return nil, time.Time{}, spanner.ToSpannerError(ctx.Err())
					}
					time.Sleep(30 * time.Millisecond)
					return map[string]bool{"a": true}, time.Now(), nil
				}}
			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan struct{})
			go func() {
				defer close(done)
				w.run(ctx)
			}()
			defer func() { <-done }()
			defer cancel()
			time.Sleep(1530 * time.Millisecond)
			synctest.Wait()
			if !w.Enabled("a") || calls.Load() != 2 {
				t.Fatalf("after first tick: enabled %v, calls %d", w.Enabled("a"), calls.Load())
			}
		})
	})
}
