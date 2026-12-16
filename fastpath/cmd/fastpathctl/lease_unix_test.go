//go:build unix

package main

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

func TestLeaseIDBackfillFIFOKeyHonorsTimeout(t *testing.T) {
	fifo := filepath.Join(t.TempDir(), "key.fifo")
	if err := syscall.Mkfifo(fifo, 0o600); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		deadline := time.Now().Add(time.Second)
		for time.Now().Before(deadline) {
			w, err := os.OpenFile(fifo, os.O_WRONLY|syscall.O_NONBLOCK, 0)
			if err == nil {
				_ = w.Close()
				return
			}
			time.Sleep(5 * time.Millisecond)
		}
	})
	never := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Fatal("the store was opened")
		return nil, nil, nil
	}
	env := runEnv{
		now:    func() time.Time { return time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC) },
		getenv: func(string) string { return "" },
	}
	began := time.Now()
	code, _, _, err := runEnvCmd(t, env, never, "-timeout", "100ms",
		"lease-id-backfill", "-checked-at", "2026-12-15T10:00:00Z", "-key", fifo)
	if code != 1 || err == nil || !strings.Contains(err.Error(), "DeadlineExceeded") {
		t.Fatalf("blocking fifo key: code=%d err=%v", code, err)
	}
	if took := time.Since(began); took > 2*time.Second {
		t.Fatalf("blocking fifo key took too long: %v", took)
	}
}
