package edge

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"net/http"
	"net/url"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

type scriptedBoots struct {
	calls atomic.Int64
	fn    func(ctx context.Context, call int64, kid string) (Boot, bool, error)
}

func (b *scriptedBoots) Boot(ctx context.Context, kid string) (Boot, bool, error) {
	return b.fn(ctx, b.calls.Add(1), kid)
}

// TestBootReadRetriesOnceOnTimeout: with BootAttempt set inside BootWait, a
// first boot read that blocks until its context ends is followed by one more
// try under the rest of BootWait; a first try that answers runs once; two
// stalled tries fail at BootWait; a non-timeout error is not repeated; and
// BootAttempt 0 tries once.
func TestBootReadRetriesOnceOnTimeout(t *testing.T) {
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	goodBoot := Boot{Kid: "boot-1", PublicKey: public, Verified: true}
	sig := ed25519.Sign(private, Digest(http.MethodPost, authorizePath, []byte(authorizeBody)))
	header := []string{"kid=boot-1,sig=" + base64.RawURLEncoding.EncodeToString(sig)}
	upstream, _ := url.Parse("http://python.invalid")

	newEdge := func(t *testing.T, reader Boots, wait, attempt time.Duration) *Edge {
		t.Helper()
		e, err := New(Config{
			Token:       token,
			Upstream:    upstream,
			Boots:       reader,
			BootWait:    wait,
			BootAttempt: attempt,
			Clock:       time.Now,
		})
		if err != nil {
			t.Fatal(err)
		}
		return e
	}

	t.Run("first stalls second answers", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			var firstBound time.Duration
			began := time.Now()
			reader := &scriptedBoots{fn: func(ctx context.Context, call int64, kid string) (Boot, bool, error) {
				if call == 1 {
					deadline, ok := ctx.Deadline()
					if !ok {
						t.Error("first attempt has no deadline")
					}
					firstBound = deadline.Sub(began)
					<-ctx.Done()
					return Boot{}, false, ctx.Err()
				}
				time.Sleep(30 * time.Millisecond)
				return goodBoot, true, nil
			}}
			e := newEdge(t, reader, 2*time.Second, 500*time.Millisecond)
			got := e.verdict(context.Background(), header, http.MethodPost, authorizePath, []byte(authorizeBody))
			took := time.Since(began)
			if got != Verified || reader.calls.Load() != 2 || firstBound != 500*time.Millisecond || took != 530*time.Millisecond {
				t.Fatalf("verdict %q, calls %d, first bound %v, took %v", got, reader.calls.Load(), firstBound, took)
			}
			// The verified boot is cached, so a second check makes no new read.
			if again := e.verdict(context.Background(), header, http.MethodPost, authorizePath, []byte(authorizeBody)); again != Verified || reader.calls.Load() != 2 {
				t.Fatalf("cached check: verdict %q, calls %d", again, reader.calls.Load())
			}
		})
	})

	t.Run("first returns spanner DeadlineExceeded second answers", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			began := time.Now()
			reader := &scriptedBoots{fn: func(ctx context.Context, call int64, kid string) (Boot, bool, error) {
				if call == 1 {
					<-ctx.Done()
					return Boot{}, false, spanner.ToSpannerError(ctx.Err())
				}
				return goodBoot, true, nil
			}}
			e := newEdge(t, reader, 2*time.Second, 500*time.Millisecond)
			got := e.verdict(context.Background(), header, http.MethodPost, authorizePath, []byte(authorizeBody))
			if got != Verified || reader.calls.Load() != 2 || time.Since(began) != 500*time.Millisecond {
				t.Fatalf("verdict %q, calls %d, took %v", got, reader.calls.Load(), time.Since(began))
			}
		})
	})

	t.Run("first answers without second", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			began := time.Now()
			reader := &scriptedBoots{fn: func(ctx context.Context, call int64, kid string) (Boot, bool, error) {
				time.Sleep(30 * time.Millisecond)
				return goodBoot, true, nil
			}}
			e := newEdge(t, reader, 2*time.Second, 500*time.Millisecond)
			got := e.verdict(context.Background(), header, http.MethodPost, authorizePath, []byte(authorizeBody))
			if got != Verified || reader.calls.Load() != 1 || time.Since(began) != 30*time.Millisecond {
				t.Fatalf("verdict %q, calls %d, took %v", got, reader.calls.Load(), time.Since(began))
			}
		})
	})

	t.Run("both stall fails at BootWait", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			began := time.Now()
			reader := &scriptedBoots{fn: func(ctx context.Context, call int64, kid string) (Boot, bool, error) {
				<-ctx.Done()
				return Boot{}, false, ctx.Err()
			}}
			e := newEdge(t, reader, 2*time.Second, 500*time.Millisecond)
			got := e.verdict(context.Background(), header, http.MethodPost, authorizePath, []byte(authorizeBody))
			if got != Unread || reader.calls.Load() != 2 || time.Since(began) != 2*time.Second {
				t.Fatalf("verdict %q, calls %d, took %v", got, reader.calls.Load(), time.Since(began))
			}
		})
	})

	t.Run("non-timeout error is not repeated", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			err  error
		}{
			{"plain error", errors.New("spanner away")},
			{"spanner unavailable", spanner.ToSpannerError(status.Error(codes.Unavailable, "down"))},
			{"canceled", context.Canceled},
		} {
			t.Run(tc.name, func(t *testing.T) {
				bubble.Test(t, func(t *testing.T) {
					began := time.Now()
					reader := &scriptedBoots{fn: func(ctx context.Context, call int64, kid string) (Boot, bool, error) {
						return Boot{}, false, tc.err
					}}
					e := newEdge(t, reader, 2*time.Second, 500*time.Millisecond)
					got := e.verdict(context.Background(), header, http.MethodPost, authorizePath, []byte(authorizeBody))
					if got != Unread || reader.calls.Load() != 1 || time.Since(began) != 0 {
						t.Fatalf("verdict %q, calls %d, took %v", got, reader.calls.Load(), time.Since(began))
					}
				})
			})
		}
	})

	t.Run("a caller's deadline that ends the first try is not retried", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			began := time.Now()
			reader := &scriptedBoots{fn: func(ctx context.Context, call int64, kid string) (Boot, bool, error) {
				if call == 1 {
					<-ctx.Done()
					return Boot{}, false, ctx.Err()
				}
				return goodBoot, true, nil
			}}
			e := newEdge(t, reader, 2*time.Second, 500*time.Millisecond)
			// The request's own context ends at 400 ms, before the first
			// try's 500 ms: its timeout is the caller's, so no second try.
			ctx, cancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
			defer cancel()
			got := e.verdict(ctx, header, http.MethodPost, authorizePath, []byte(authorizeBody))
			if got != Unread || reader.calls.Load() != 1 || time.Since(began) != 400*time.Millisecond {
				t.Fatalf("verdict %q, calls %d, took %v", got, reader.calls.Load(), time.Since(began))
			}
		})
	})

	t.Run("BootAttempt 0 tries once", func(t *testing.T) {
		bubble.Test(t, func(t *testing.T) {
			began := time.Now()
			reader := &scriptedBoots{fn: func(ctx context.Context, call int64, kid string) (Boot, bool, error) {
				if call == 1 {
					<-ctx.Done()
					return Boot{}, false, ctx.Err()
				}
				return goodBoot, true, nil
			}}
			e := newEdge(t, reader, 2*time.Second, 0)
			got := e.verdict(context.Background(), header, http.MethodPost, authorizePath, []byte(authorizeBody))
			if got != Unread || reader.calls.Load() != 1 || time.Since(began) != 2*time.Second {
				t.Fatalf("verdict %q, calls %d, took %v", got, reader.calls.Load(), time.Since(began))
			}
		})
	})
}

// TestBootRetryStaysUnderSlowAtEdgeAndDecides: on the decide path, a stalled
// first boot read (500 ms) followed by a healthy second try (30 ms) finishes
// at 530 ms, under SlowAtEdge (1 s) and well inside DecideBudget (1.5 s), so
// the edge answers 200 with zero boot.unread or slow counts.
func TestBootRetryStaysUnderSlowAtEdgeAndDecides(t *testing.T) {
	f := authorizeGoldens(t)
	c := authorizeCaseNamed(t, "answer:app_categories_empty")
	bubble.Test(t, func(t *testing.T) {
		h := newDecideEdge(t, f, c, nil)
		base := bootsOf(t, f, c)
		reader := &scriptedBoots{fn: func(ctx context.Context, call int64, kid string) (Boot, bool, error) {
			if call == 1 {
				<-ctx.Done()
				return Boot{}, false, spanner.ToSpannerError(ctx.Err())
			}
			time.Sleep(30 * time.Millisecond)
			return base.Boot(ctx, kid)
		}}
		h.edge.cfg.Boots = reader
		h.edge.cfg.BootWait = 2 * time.Second
		h.edge.cfg.BootAttempt = 500 * time.Millisecond
		began := time.Now()
		rec := h.send(t, c)
		took := time.Since(began)
		counts := h.edge.DecideCounts()
		if rec.Code != http.StatusOK || reader.calls.Load() != 2 || took != 530*time.Millisecond ||
			counts.Answered != 1 || len(counts.Passed) != 0 || len(counts.Slow) != 0 {
			t.Fatalf("code %d, calls %d, took %v, counts %+v", rec.Code, reader.calls.Load(), took, counts)
		}
	})
}

// TestEdgeRefusesInvalidBootAttemptBounds: New accepts 0 or a BootAttempt
// strictly below BootWait (default 2s), and refuses negative values or an
// attempt at or above BootWait.
func TestEdgeRefusesInvalidBootAttemptBounds(t *testing.T) {
	upstream, _ := url.Parse("http://python.invalid")
	reader := &scriptedBoots{fn: func(context.Context, int64, string) (Boot, bool, error) {
		return Boot{}, false, nil
	}}
	for _, tc := range []struct {
		name    string
		wait    time.Duration
		attempt time.Duration
		ok      bool
	}{
		{"default wait with 500ms attempt", 0, 500 * time.Millisecond, true},
		{"2s wait with 500ms attempt", 2 * time.Second, 500 * time.Millisecond, true},
		{"2s wait with attempt off", 2 * time.Second, 0, true},
		{"2s wait with negative attempt", 2 * time.Second, -time.Millisecond, false},
		{"2s wait with attempt equal to wait", 2 * time.Second, 2 * time.Second, false},
		{"2s wait with attempt above wait", 2 * time.Second, 3 * time.Second, false},
		{"default wait with 2s attempt", 0, 2 * time.Second, false},
		{"400ms wait with 500ms attempt", 400 * time.Millisecond, 500 * time.Millisecond, false},
		{"negative wait", -time.Second, 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e, err := New(Config{
				Token:       token,
				Upstream:    upstream,
				Boots:       reader,
				BootWait:    tc.wait,
				BootAttempt: tc.attempt,
			})
			if (err == nil) != tc.ok {
				t.Fatalf("New(wait=%v, attempt=%v): err=%v, want ok=%v", tc.wait, tc.attempt, err, tc.ok)
			}
			if tc.ok && tc.wait == 0 && e.cfg.BootWait != 2*time.Second {
				t.Fatalf("default BootWait = %v, want 2s", e.cfg.BootWait)
			}
		})
	}
}
