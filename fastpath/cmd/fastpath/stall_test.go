package main

import (
	"context"
	"errors"
	"flag"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"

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
		wantOut         string
	}{
		{
			name:            "defaults",
			wantTimeout:     5 * time.Second,
			wantOptCount:    1,
			wantSwitch:      "500ms",
			wantBootWait:    "2s",
			wantBootAttempt: "500ms",
			wantWorkers:     "2",
			wantOut:         "1000",
		},
		{
			name: "custom values",
			extra: []string{"-spanner-keepalive-timeout", "12s", "-switch-attempt", "250ms", "-edge-boot-attempt", "400ms",
				"-pending-workers", "16", "-max-outstanding", "4000"},
			wantTimeout:     12 * time.Second,
			wantOptCount:    1,
			wantSwitch:      "250ms",
			wantBootWait:    "2s",
			wantBootAttempt: "400ms",
			wantWorkers:     "16",
			wantOut:         "4000",
		},
		{
			name:            "off values",
			extra:           []string{"-spanner-keepalive-timeout", "0", "-switch-attempt", "0", "-edge-boot-attempt", "0"},
			wantTimeout:     0,
			wantOptCount:    0,
			wantSwitch:      "0s",
			wantBootWait:    "2s",
			wantBootAttempt: "0s",
			wantWorkers:     "2",
			wantOut:         "1000",
		},
		{
			name:            "shorter boot wait with matching attempt",
			extra:           []string{"-edge-boot-wait", "400ms", "-edge-boot-attempt", "200ms"},
			wantTimeout:     5 * time.Second,
			wantOptCount:    1,
			wantSwitch:      "500ms",
			wantBootWait:    "400ms",
			wantBootAttempt: "200ms",
			wantWorkers:     "2",
			wantOut:         "1000",
		},
		{
			name:            "shorter boot wait with attempt off",
			extra:           []string{"-edge-boot-wait", "400ms", "-edge-boot-attempt", "0"},
			wantTimeout:     5 * time.Second,
			wantOptCount:    1,
			wantSwitch:      "500ms",
			wantBootWait:    "400ms",
			wantBootAttempt: "0s",
			wantWorkers:     "2",
			wantOut:         "1000",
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
				"max-outstanding":   tc.wantOut,
			} {
				f := flag.CommandLine.Lookup(name)
				if f == nil || f.Value.String() != want {
					t.Errorf("flag -%s = %v, want %q", name, f, want)
				}
			}
		})
	}
}

// TestANodeOutsideItsRegionsRangeIsRefused: before it creates any client;
// one inside it, or given no range, goes on to them.
func TestANodeOutsideItsRegionsRangeIsRefused(t *testing.T) {
	oldNew, oldArm := newSpannerClient, armStartWatch
	t.Cleanup(func() { newSpannerClient, armStartWatch = oldNew, oldArm })
	armStartWatch = func(time.Duration, func(int)) func() bool { return func() bool { return true } }
	asked := errors.New("the client was asked for")
	newSpannerClient = func(context.Context, string, ...option.ClientOption) (*spanner.Client, error) {
		return nil, asked
	}
	for _, tc := range []struct{ address, within, want string }{
		{"10.128.0.35:8080", "10.128.0.0/20", asked.Error()},
		{"10.142.0.35:8080", "", asked.Error()},
		{"10.142.0.35:8080", "10.128.0.0/20", `the address "10.142.0.35:8080" is not in region us-central1's range 10.128.0.0/20`},
		{"10.128.0.35:8080", "10.128.0.0/0", "region us-central1's range 10.128.0.0/0 is every address"},
		{"[::1]:8080", "::/0", "region us-central1's range ::/0 is every address"},
		{"node-22:8080", "10.128.0.0/20", `the address "node-22:8080" is not in region us-central1's range 10.128.0.0/20`},
	} {
		args := []string{"-roles", "auditor", "-database", "projects/p/instances/i/databases/d", "-project", "p", "-debug-address", "",
			"-region", "us-central1", "-address", tc.address, "-region-range", tc.within}
		if err := runWith(t, args...); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%s in %q: %v, want an error naming %q", tc.address, tc.within, err, tc.want)
		}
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
		{[]string{"-pending-workers", "0"}, "-pending-workers is"},
		{[]string{"-pending-workers", "65"}, "-pending-workers is"},
		{[]string{"-max-outstanding", "0"}, "-max-outstanding is"},
		{[]string{"-max-outstanding", "10001"}, "-max-outstanding is"},
	} {
		err := runWith(t, tc.args...)
		if err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("%q: %v, want an error naming %q", tc.args, err, tc.want)
		}
	}
}
