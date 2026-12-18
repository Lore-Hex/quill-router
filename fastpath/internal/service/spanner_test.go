package service

import (
	"reflect"
	"testing"
	"time"

	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/keepalive"
)

type sentinelDialOption struct{ grpc.EmptyDialOption }

// TestSpannerOptionsAndDefaults: Defaults sets the keepalive timeout, switch
// attempt and boot attempt to their chosen literals, SpannerOptions builds the
// exact gRPC keepalive parameters (120s interval, given timeout,
// PermitWithoutStream false), and 0 returns nil so spanner.NewClient runs as
// before.
func TestSpannerOptionsAndDefaults(t *testing.T) {
	cfg := Defaults()
	if SpannerKeepaliveTime != 120*time.Second ||
		cfg.SpannerKeepaliveTimeout != 5*time.Second ||
		cfg.Switch != time.Second ||
		cfg.SwitchAttempt != 500*time.Millisecond ||
		cfg.Edge.BootWait != 2*time.Second ||
		cfg.Edge.BootAttempt != 500*time.Millisecond {
		t.Fatalf("defaults: keepalive time %v timeout %v, switch %v attempt %v, boot wait %v attempt %v",
			SpannerKeepaliveTime, cfg.SpannerKeepaliveTimeout, cfg.Switch, cfg.SwitchAttempt,
			cfg.Edge.BootWait, cfg.Edge.BootAttempt)
	}

	// Unhooked check with the real grpc.WithKeepaliveParams.
	if got := SpannerOptions(0); got != nil {
		t.Fatalf("SpannerOptions(0) = %v, want nil", got)
	}
	if got := SpannerOptions(5 * time.Second); len(got) != 1 || got[0] == nil {
		t.Fatalf("SpannerOptions(5s) = %v, want 1 option", got)
	}

	var seen []keepalive.ClientParameters
	sentinel := sentinelDialOption{}
	old := spannerKeepaliveOption
	spannerKeepaliveOption = func(kp keepalive.ClientParameters) grpc.DialOption {
		seen = append(seen, kp)
		return sentinel
	}
	t.Cleanup(func() { spannerKeepaliveOption = old })

	got := SpannerOptions(cfg.SpannerKeepaliveTimeout)
	wantOpts := []option.ClientOption{option.WithGRPCDialOption(sentinel)}
	wantKP := []keepalive.ClientParameters{
		{Time: 120 * time.Second, Timeout: 5 * time.Second, PermitWithoutStream: false},
	}
	if !reflect.DeepEqual(got, wantOpts) || !reflect.DeepEqual(seen, wantKP) {
		t.Fatalf("default SpannerOptions: opts %#v (want %#v), params %#v (want %#v)",
			got, wantOpts, seen, wantKP)
	}

	seen = nil
	if got := SpannerOptions(0); got != nil || len(seen) != 0 {
		t.Fatalf("off SpannerOptions(0): opts %#v, params %#v, want nil and none", got, seen)
	}

	seen = nil
	got = SpannerOptions(12 * time.Second)
	wantCustom := []keepalive.ClientParameters{
		{Time: 120 * time.Second, Timeout: 12 * time.Second, PermitWithoutStream: false},
	}
	if !reflect.DeepEqual(got, wantOpts) || !reflect.DeepEqual(seen, wantCustom) {
		t.Fatalf("custom SpannerOptions(12s): opts %#v, params %#v (want %#v)", got, seen, wantCustom)
	}
}

// TestCheckSpannerHoldsTheStallSettingsToTheirBounds: valid accepts defaults,
// off values and bounds under their budgets, and rejects negative values or
// bounds at or above their budgets.
func TestCheckSpannerHoldsTheStallSettingsToTheirBounds(t *testing.T) {
	base := func() Config {
		cfg := Defaults()
		cfg.Admission, cfg.Address, cfg.Region, cfg.Key = true, "127.0.0.1:1", "us-central1", key
		cfg.SettleTopic, cfg.RecordTopic = "projects/spike/topics/settle-log", "projects/spike/topics/records"
		return cfg
	}

	for _, tc := range []struct {
		name   string
		change func(*Config)
		ok     bool
	}{
		{"defaults", func(c *Config) {}, true},
		{"all off", func(c *Config) {
			c.SpannerKeepaliveTimeout = 0
			c.SwitchAttempt = 0
			c.Edge.BootAttempt = 0
		}, true},
		{"keepalive just under 120s", func(c *Config) { c.SpannerKeepaliveTimeout = 119 * time.Second }, true},
		{"keepalive negative", func(c *Config) { c.SpannerKeepaliveTimeout = -time.Second }, false},
		{"keepalive equal to 120s", func(c *Config) { c.SpannerKeepaliveTimeout = 120 * time.Second }, false},
		{"keepalive above 120s", func(c *Config) { c.SpannerKeepaliveTimeout = 121 * time.Second }, false},
		{"switch attempt just under Switch", func(c *Config) { c.SwitchAttempt = 999 * time.Millisecond }, true},
		{"switch attempt negative", func(c *Config) { c.SwitchAttempt = -time.Millisecond }, false},
		{"switch attempt equal to Switch", func(c *Config) { c.SwitchAttempt = time.Second }, false},
		{"switch attempt above Switch", func(c *Config) { c.SwitchAttempt = 2 * time.Second }, false},
		{"boot attempt just under BootWait", func(c *Config) { c.Edge.BootAttempt = 1999 * time.Millisecond }, true},
		{"boot attempt negative", func(c *Config) { c.Edge.BootAttempt = -time.Millisecond }, false},
		{"boot attempt equal to BootWait", func(c *Config) { c.Edge.BootAttempt = 2 * time.Second }, false},
		{"boot attempt above BootWait", func(c *Config) { c.Edge.BootAttempt = 3 * time.Second }, false},
		{"boot wait zero uses default 2s", func(c *Config) {
			c.Edge.BootWait = 0
			c.Edge.BootAttempt = 500 * time.Millisecond
		}, true},
		{"boot wait zero rejects 2s attempt", func(c *Config) {
			c.Edge.BootWait = 0
			c.Edge.BootAttempt = 2 * time.Second
		}, false},
		{"boot wait negative", func(c *Config) {
			c.Edge.BootWait = -time.Second
			c.Edge.BootAttempt = 0
		}, false},
		{"boot wait shorter than default attempt", func(c *Config) { c.Edge.BootWait = 400 * time.Millisecond }, false},
		{"boot wait shorter with matching attempt", func(c *Config) {
			c.Edge.BootWait = 400 * time.Millisecond
			c.Edge.BootAttempt = 200 * time.Millisecond
		}, true},
		{"boot wait shorter with attempt off", func(c *Config) {
			c.Edge.BootWait = 400 * time.Millisecond
			c.Edge.BootAttempt = 0
		}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := base()
			tc.change(&cfg)
			checkErr := CheckSpanner(cfg)
			validErr := cfg.valid()
			if (checkErr == nil) != tc.ok || (validErr == nil) != tc.ok {
				t.Fatalf("CheckSpanner=%v valid=%v, want ok=%v", checkErr, validErr, tc.ok)
			}
		})
	}
}
