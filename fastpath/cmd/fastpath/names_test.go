package main

import (
	"context"
	"errors"
	"flag"
	"net/netip"
	"slices"
	"strings"
	"testing"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"

	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
)

// TestANodeUsesItsRegionsLogs: its region's topics and subscriptions, unless
// the command line names others; us-central1's are the first ones.
func TestANodeUsesItsRegionsLogs(t *testing.T) {
	for _, tc := range []struct {
		region                       string
		args                         []string
		settle, record, audit, stage string
	}{
		{"us-central1", nil, "topics/settle-log", "topics/records", "subscriptions/auditor", "subscriptions/stager"},
		{"us-central1", []string{"-topics", "settle-log,records", "-subscriptions", "auditor,stager"},
			"topics/settle-log", "topics/records", "subscriptions/auditor", "subscriptions/stager"},
		{"us-east4", nil, "topics/settle-log-us-east4", "topics/records-us-east4",
			"subscriptions/auditor-us-east4", "subscriptions/stager-us-east4"},
		{"europe-west4", nil, "topics/settle-log-europe-west4", "topics/records-europe-west4",
			"subscriptions/auditor-europe-west4", "subscriptions/stager-europe-west4"},
		{"us-east4", []string{"-topics", "a,b"}, "topics/a", "topics/b",
			"subscriptions/auditor-us-east4", "subscriptions/stager-us-east4"},
		{"us-east4", []string{"-topics", "a,b", "-subscriptions", "c,d"}, "topics/a", "topics/b", "subscriptions/c", "subscriptions/d"},
		{"us-east4", []string{"-subscriptions", "c,d"}, "topics/settle-log-us-east4", "topics/records-us-east4", "subscriptions/c", "subscriptions/d"},
	} {
		cfg, fs := service.Config{Region: tc.region}, flag.NewFlagSet("fastpath", flag.ContinueOnError)
		project, name := logFlags(fs)
		if err := fs.Parse(append([]string{"-project", "p"}, tc.args...)); err != nil {
			t.Fatal(err)
		}
		if err := name(&cfg); err != nil || *project != "p" {
			t.Fatalf("%+v: project %q, %v", tc, *project, err)
		}
		got := [4]string{cfg.SettleTopic, cfg.RecordTopic, cfg.SettleSubscription, cfg.RecordSubscription}
		want := [4]string{tc.settle, tc.record, tc.audit, tc.stage}
		for i := range want {
			if got[i] != "projects/p/"+want[i] {
				t.Errorf("%+v: %q, want %q", tc, got[i], "projects/p/"+want[i])
			}
		}
	}
}

// TestANodeWithARangeOpensItsRegionsLogsAlone: named or left out, they are the
// region's own four, each in its place.
func TestANodeWithARangeOpensItsRegionsLogsAlone(t *testing.T) {
	name := func(region string, args ...string) (service.Config, error) {
		t.Helper()
		cfg, fs := service.Config{Region: region, RegionRange: netip.MustParsePrefix("10.150.0.0/20")},
			flag.NewFlagSet("fastpath", flag.ContinueOnError)
		_, name := logFlags(fs)
		if err := fs.Parse(append([]string{"-project", "p"}, args...)); err != nil {
			t.Fatal(err)
		}
		err := name(&cfg)
		return cfg, err
	}
	for region, end := range map[string]string{"us-central1": "", "us-east4": "-us-east4"} {
		topics, subs := "settle-log"+end+",records"+end, "auditor"+end+",stager"+end
		want, err := name(region)
		if err != nil || want.SettleTopic != "projects/p/topics/settle-log"+end {
			t.Fatalf("%s: %+v, %v", region, want, err)
		}
		got, err := name(region, "-topics", topics, "-subscriptions", subs)
		if err != nil || got.SettleTopic != want.SettleTopic || got.RecordTopic != want.RecordTopic ||
			got.SettleSubscription != want.SettleSubscription || got.RecordSubscription != want.RecordSubscription {
			t.Errorf("%s by name: %+v, %v", region, got, err)
		}
		other := map[string]string{"": "-us-east4", "-us-east4": ""}[end]
		for _, args := range [][]string{
			{"-topics", "settle-log" + other + ",records" + end},
			{"-topics", "settle-log" + end + ",records" + other},
			{"-topics", "records" + end + ",settle-log" + end},
			{"-subscriptions", "auditor" + other + ",stager" + end},
			{"-subscriptions", "auditor" + end + ",stager" + other},
			{"-topics", topics, "-subscriptions", "auditor" + other + ",stager" + other},
			{"-topics", "settle-log" + other + ",records" + other, "-subscriptions", subs},
		} {
			if cfg, err := name(region, args...); err == nil || cfg.SettleTopic != "" || !strings.Contains(err.Error(), topics+" and "+subs) {
				t.Errorf("%s, %v: %v", region, args, err)
			}
		}
	}
}

// TestTheNodeRefusesNamesThatAreNotTwo: before it makes a client.
func TestTheNodeRefusesNamesThatAreNotTwo(t *testing.T) {
	oldNew := newSpannerClient
	t.Cleanup(func() { newSpannerClient = oldNew })
	newSpannerClient = func(context.Context, string, ...option.ClientOption) (*spanner.Client, error) {
		t.Error("spanner.NewClient was called for names that are not two")
		return nil, errors.New("unexpected client call")
	}
	args := []string{"-database", "projects/p/instances/i/databases/d", "-project", "p", "-region", "us-central1", "-debug-address", ""}
	for _, flags := range [][]string{{"-topics", "settle-log"}, {"-topics", "a,b,c"}, {"-subscriptions", "auditor"},
		{"-subscriptions", "auditor,stager,third"}} {
		if err := runWith(t, append(slices.Clone(args), flags...)...); err == nil || !strings.Contains(err.Error(), "name two each") {
			t.Errorf("%q: %v, want it refused", flags, err)
		}
	}
}
