package main

import (
	"context"
	"errors"
	"flag"
	"strconv"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
)

// TestTheSpannerClientGetsItsKeepaliveOptions: running the node passes
// service.SpannerOptions for -spanner-keepalive-timeout (default 5s) directly
// to spanner.NewClient, and -spanner-keepalive-timeout 0 passes no options,
// making spanner.NewClient as before.
func TestTheSpannerClientGetsItsKeepaliveOptions(t *testing.T) {
	errStop := errors.New("stop after spanner.NewClient")
	baseArgs := []string{
		"-roles", "auditor",
		"-database", "projects/p/instances/i/databases/d",
		"-project", "p",
		"-debug-address", "",
	}

	for _, tc := range []struct {
		name            string
		extra           []string
		wantTimeout     time.Duration
		wantOptCount    int
		wantSwitch      string
		wantBootWait    string
		wantBootAttempt string
		wantWorkers     string
	}{
		{
			name:            "defaults",
			wantTimeout:     5 * time.Second,
			wantOptCount:    1,
			wantSwitch:      "500ms",
			wantBootWait:    "2s",
			wantBootAttempt: "500ms",
			wantWorkers:     strconv.Itoa(auditor.DefaultPendingWorkers),
		},
		{
			name:            "custom values",
			extra:           []string{"-spanner-keepalive-timeout", "12s", "-switch-attempt", "250ms", "-edge-boot-attempt", "400ms", "-pending-workers", "16"},
			wantTimeout:     12 * time.Second,
			wantOptCount:    1,
			wantSwitch:      "250ms",
			wantBootWait:    "2s",
			wantBootAttempt: "400ms",
			wantWorkers:     "16",
		},
		{
			name:            "off values",
			extra:           []string{"-spanner-keepalive-timeout", "0", "-switch-attempt", "0", "-edge-boot-attempt", "0"},
			wantTimeout:     0,
			wantOptCount:    0,
			wantSwitch:      "0s",
			wantBootWait:    "2s",
			wantBootAttempt: "0s",
			wantWorkers:     strconv.Itoa(auditor.DefaultPendingWorkers),
		},
		{
			name:            "shorter boot wait with matching attempt",
			extra:           []string{"-edge-boot-wait", "400ms", "-edge-boot-attempt", "200ms"},
			wantTimeout:     5 * time.Second,
			wantOptCount:    1,
			wantSwitch:      "500ms",
			wantBootWait:    "400ms",
			wantBootAttempt: "200ms",
			wantWorkers:     strconv.Itoa(auditor.DefaultPendingWorkers),
		},
		{
			name:            "shorter boot wait with attempt off",
			extra:           []string{"-edge-boot-wait", "400ms", "-edge-boot-attempt", "0"},
			wantTimeout:     5 * time.Second,
			wantOptCount:    1,
			wantSwitch:      "500ms",
			wantBootWait:    "400ms",
			wantBootAttempt: "0s",
			wantWorkers:     strconv.Itoa(auditor.DefaultPendingWorkers),
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var (
				gotDB       string
				gotOpts     []option.ClientOption
				gotTimeout  time.Duration
				builtOpts   []option.ClientOption
				optCalls    int
				clientCalls int
			)
			oldNew, oldOpts, oldArm := newSpannerClient, spannerOptions, armStartWatch
			t.Cleanup(func() { newSpannerClient, spannerOptions, armStartWatch = oldNew, oldOpts, oldArm })
			// run returns at the client before it disarms the start's watch;
			// no real watch is armed, so none outlives the test.
			armed := 0
			armStartWatch = func(time.Duration, func(int)) func() bool {
				armed++
				return func() bool { return true }
			}
			spannerOptions = func(timeout time.Duration) []option.ClientOption {
				optCalls++
				gotTimeout = timeout
				builtOpts = service.SpannerOptions(timeout)
				return builtOpts
			}
			newSpannerClient = func(ctx context.Context, database string, opts ...option.ClientOption) (*spanner.Client, error) {
				clientCalls++
				gotDB = database
				gotOpts = opts
				return nil, errStop
			}

			args := append(append([]string{}, baseArgs...), tc.extra...)
			err := runWith(t, args...)
			if !errors.Is(err, errStop) {
				t.Fatalf("runWith(%q): err %v, want %v", args, err, errStop)
			}
			if optCalls != 1 || clientCalls != 1 || armed != 1 {
				t.Fatalf("optCalls %d, clientCalls %d, watches armed %d, want 1, 1 and 1", optCalls, clientCalls, armed)
			}
			if gotDB != "projects/p/instances/i/databases/d" {
				t.Fatalf("database %q", gotDB)
			}
			if gotTimeout != tc.wantTimeout {
				t.Fatalf("keepalive timeout %v, want %v", gotTimeout, tc.wantTimeout)
			}
			if len(gotOpts) != tc.wantOptCount || len(builtOpts) != tc.wantOptCount {
				t.Fatalf("opts len %d (built %d), want %d", len(gotOpts), len(builtOpts), tc.wantOptCount)
			}
			if tc.wantOptCount == 1 && gotOpts[0] == nil {
				t.Fatal("got nil ClientOption")
			}
			for name, want := range map[string]string{
				"switch-attempt":    tc.wantSwitch,
				"edge-boot-wait":    tc.wantBootWait,
				"edge-boot-attempt": tc.wantBootAttempt,
				"pending-workers":   tc.wantWorkers,
			} {
				f := flag.CommandLine.Lookup(name)
				if f == nil || f.Value.String() != want {
					t.Errorf("flag -%s = %v, want %q", name, f, want)
				}
			}
		})
	}
}

// TestTheNodeRefusesInvalidSpannerStallFlags: out-of-bounds values for
// -spanner-keepalive-timeout, -switch-attempt, -edge-boot-wait and
// -edge-boot-attempt are refused in parsed before creating any client.
func TestTheNodeRefusesInvalidSpannerStallFlags(t *testing.T) {
	oldNew := newSpannerClient
	t.Cleanup(func() { newSpannerClient = oldNew })
	newSpannerClient = func(context.Context, string, ...option.ClientOption) (*spanner.Client, error) {
		t.Error("spanner.NewClient was called for an invalid flag")
		return nil, errors.New("unexpected client call")
	}

	for _, tc := range []struct {
		args []string
		want string
	}{
		{[]string{"-spanner-keepalive-timeout", "-1s"}, "Spanner keepalive timeout"},
		{[]string{"-spanner-keepalive-timeout", "120s"}, "Spanner keepalive timeout"},
		{[]string{"-spanner-keepalive-timeout", "3m"}, "Spanner keepalive timeout"},
		{[]string{"-switch-attempt", "-1ms"}, "switch read attempt"},
		{[]string{"-switch-attempt", "1s"}, "switch read attempt"},
		{[]string{"-switch-attempt", "2s"}, "switch read attempt"},
		{[]string{"-edge-boot-attempt", "-1ms"}, "boot read attempt"},
		{[]string{"-edge-boot-attempt", "2s"}, "boot read attempt"},
		{[]string{"-edge-boot-attempt", "3s"}, "boot read attempt"},
		{[]string{"-edge-boot-wait", "400ms"}, "boot read attempt"},
		{[]string{"-edge-boot-wait", "400ms", "-edge-boot-attempt", "400ms"}, "boot read attempt"},
		{[]string{"-edge-boot-wait", "-1s", "-edge-boot-attempt", "0"}, "boot wait"},
		{[]string{"-pending-workers", "0"}, "pending workers"},
		{[]string{"-pending-workers", "-1"}, "pending workers"},
		{[]string{"-pending-workers", "65"}, "pending workers"},
	} {
		err := runWith(t, tc.args...)
		if err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%q: %v, want an error naming %q", tc.args, err, tc.want)
		}
	}
}

// TestPendingWorkersFlag checks the default (auditor.DefaultPendingWorkers),
// the accepted edges (1 and 64) and out-of-bounds refusals before any client
// is created.
func TestPendingWorkersFlag(t *testing.T) {
	errStop := errors.New("stop after spanner.NewClient")
	baseArgs := []string{
		"-roles", "auditor",
		"-database", "projects/p/instances/i/databases/d",
		"-project", "p",
		"-debug-address", "",
	}
	oldNew, oldArm := newSpannerClient, armStartWatch
	t.Cleanup(func() { newSpannerClient, armStartWatch = oldNew, oldArm })
	armStartWatch = func(time.Duration, func(int)) func() bool { return func() bool { return true } }

	for _, tc := range []struct {
		extra []string
		want  string
	}{
		{nil, strconv.Itoa(auditor.DefaultPendingWorkers)},
		{[]string{"-pending-workers", "1"}, "1"},
		{[]string{"-pending-workers", "64"}, "64"},
	} {
		called := 0
		newSpannerClient = func(context.Context, string, ...option.ClientOption) (*spanner.Client, error) {
			called++
			return nil, errStop
		}
		err := runWith(t, append(append([]string{}, baseArgs...), tc.extra...)...)
		if !errors.Is(err, errStop) || called != 1 {
			t.Fatalf("%q: err=%v called=%d, want %v and 1", tc.extra, err, called, errStop)
		}
		f := flag.CommandLine.Lookup("pending-workers")
		if f == nil || f.Value.String() != tc.want {
			t.Fatalf("%q: flag -pending-workers = %v, want %q", tc.extra, f, tc.want)
		}
	}

	newSpannerClient = func(context.Context, string, ...option.ClientOption) (*spanner.Client, error) {
		t.Error("spanner.NewClient was called for an invalid -pending-workers")
		return nil, errors.New("unexpected client call")
	}
	for _, bad := range []string{"0", "-1", "65"} {
		err := runWith(t, append(append([]string{}, baseArgs...), "-pending-workers", bad)...)
		if err == nil || !strings.Contains(err.Error(), "pending workers") {
			t.Errorf("-pending-workers %s: err=%v, want error naming pending workers", bad, err)
		}
	}
}
