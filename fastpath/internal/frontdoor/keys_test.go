//go:build unix

package frontdoor

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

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
	t.Cleanup(func() {
		// Unblock the reader goroutine if it is waiting in open(O_RDONLY).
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

	ctx, stop := context.WithTimeout(context.Background(), 80*time.Millisecond)
	defer stop()
	began := time.Now()
	if _, _, err := LoadKeys(ctx, fifo, "", "", 0); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("blocking fifo: got %v, want context.DeadlineExceeded", err)
	}
	if took := time.Since(began); took > 2*time.Second {
		t.Fatalf("blocking fifo took too long: %v", took)
	}
}
