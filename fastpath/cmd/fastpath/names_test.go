package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"net/netip"
	"os"
	"slices"
	"strings"
	"testing"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"

	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
)

// TestANodeUsesItsRegionsLogs: its region's topics and subscriptions, unless
// the command line names others; us-central1's are the first ones. What a
// region's are is of the cases that Python's tests read too
// (tests/test_fastpath_close_off.py).
func TestANodeUsesItsRegionsLogs(t *testing.T) {
	type names struct {
		region                       string
		args                         []string
		settle, record, audit, stage string
	}
	raw, err := os.ReadFile("../../testdata/region_names_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var shared struct {
		Regions []struct {
			Region, Auditor, Stager string
			SettleTopic             string `json:"settle_topic"`
			RecordTopic             string `json:"record_topic"`
		}
	}
	if err := json.Unmarshal(raw, &shared); err != nil || len(shared.Regions) < 2 {
		t.Fatalf("%d regions: %v", len(shared.Regions), err)
	}
	var cases []names
	for _, r := range shared.Regions {
		cases = append(cases, names{r.Region, nil, "topics/" + r.SettleTopic, "topics/" + r.RecordTopic,
			"subscriptions/" + r.Auditor, "subscriptions/" + r.Stager})
	}
	for _, tc := range append(cases, []names{
		{"us-central1", []string{"-topics", "settle-log,records", "-subscriptions", "auditor,stager"},
			"topics/settle-log", "topics/records", "subscriptions/auditor", "subscriptions/stager"},
		{"us-east4", []string{"-topics", "one,two"}, "topics/one", "topics/two",
			"subscriptions/auditor-us-east4", "subscriptions/stager-us-east4"},
		{"us-east4", []string{"-topics", "one,two", "-subscriptions", "three,four"}, "topics/one", "topics/two",
			"subscriptions/three", "subscriptions/four"},
		{"us-east4", []string{"-subscriptions", "three,four"}, "topics/settle-log-us-east4", "topics/records-us-east4",
			"subscriptions/three", "subscriptions/four"},
	}...) {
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
		for _, args := range [][]string{nil, {"-topics", topics, "-subscriptions", subs}} {
			got, err := name(region, args...)
			if err != nil || got.SettleTopic != "projects/p/topics/settle-log"+end || got.RecordTopic != "projects/p/topics/records"+end ||
				got.SettleSubscription != "projects/p/subscriptions/auditor"+end || got.RecordSubscription != "projects/p/subscriptions/stager"+end {
				t.Errorf("%s, %v: %+v, %v", region, args, got, err)
			}
		}
		other := map[string]string{"": "-us-east4", "-us-east4": ""}[end]
		for _, args := range [][]string{
			{"-topics", "settle-log" + other + ",records" + end},
			{"-topics", "settle-log" + end + ",records" + other},
			{"-topics", "records" + end + ",settle-log" + end},
			{"-subscriptions", "auditor" + other + ",stager" + end},
			{"-subscriptions", "auditor" + end + ",stager" + other},
			{"-subscriptions", "stager" + end + ",auditor" + end},
			{"-topics", topics, "-subscriptions", "auditor" + other + ",stager" + other},
			{"-topics", "settle-log" + other + ",records" + other, "-subscriptions", subs},
		} {
			if cfg, err := name(region, args...); err == nil || cfg.SettleTopic != "" || !strings.Contains(err.Error(), topics+" and "+subs) {
				t.Errorf("%s, %v: %v", region, args, err)
			}
		}
	}
}

// TestANameIsAsLongAsPubSubTakesIt: 3 to 255 characters, the first a letter.
func TestANameIsAsLongAsPubSubTakesIt(t *testing.T) {
	for name, want := range map[string]bool{"a": false, "ab": false, "abc": true, strings.Repeat("a", 255): true, strings.Repeat("a", 256): false,
		"1bc": false, "-bc": false, ".bc": false, "a1-._~+%Z": true, "a/c": false, "a c": false, "a\u00e9c": false} {
		for _, args := range [][]string{{"-topics", name + ",records"}, {"-topics", "settle-log," + name},
			{"-subscriptions", name + ",stager"}, {"-subscriptions", "auditor," + name}} {
			cfg, fs := service.Config{Region: "us-central1"}, flag.NewFlagSet("fastpath", flag.ContinueOnError)
			_, logs := logFlags(fs)
			if err := fs.Parse(append([]string{"-project", "p"}, args...)); err != nil {
				t.Fatal(err)
			}
			if err := logs(&cfg); (err == nil) != want || err != nil && !strings.Contains(err.Error(), "is no name that Pub/Sub takes") {
				t.Errorf("%q: %v, want it taken: %v", args, err, want)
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
	for _, flags := range [][]string{{"-topics", "settle-log,"}, {"-topics", ",records"}, {"-topics", "settle-log, records"},
		{"-topics", "projects/p/topics/settle-log,records"}, {"-subscriptions", "auditor,"},
		{"-topics", "googlog,records"}, {"-topics", "settle-log,goog-records"},
		{"-subscriptions", "google,stager"}, {"-subscriptions", "auditor,googstage"}} {
		if err := runWith(t, append(slices.Clone(args), flags...)...); err == nil || !strings.Contains(err.Error(), "is no name that Pub/Sub takes") {
			t.Errorf("%q: %v, want it refused", flags, err)
		}
	}
}
