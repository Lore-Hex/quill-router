package main

import (
	"strings"
	"testing"

	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
)

// TestANodeUsesItsRegionsLogs: its region's topics and subscriptions, unless
// the command line names others; us-central1's are the first ones.
func TestANodeUsesItsRegionsLogs(t *testing.T) {
	for _, tc := range []struct {
		region, topics, subs         string
		settle, record, audit, stage string
	}{
		{"us-central1", "", "", "topics/settle-log", "topics/records", "subscriptions/auditor", "subscriptions/stager"},
		{"us-central1", "settle-log,records", "auditor,stager",
			"topics/settle-log", "topics/records", "subscriptions/auditor", "subscriptions/stager"},
		{"us-east4", "", "", "topics/settle-log-us-east4", "topics/records-us-east4",
			"subscriptions/auditor-us-east4", "subscriptions/stager-us-east4"},
		{"us-east4", "a,b", "", "topics/a", "topics/b", "subscriptions/auditor-us-east4", "subscriptions/stager-us-east4"},
		{"us-east4", "", "c,d", "topics/settle-log-us-east4", "topics/records-us-east4", "subscriptions/c", "subscriptions/d"},
	} {
		cfg := service.Config{Region: tc.region}
		if err := nameLogs(&cfg, "p", tc.topics, tc.subs); err != nil {
			t.Fatalf("%+v: %v", tc, err)
		}
		got := [4]string{cfg.SettleTopic, cfg.RecordTopic, cfg.SettleSubscription, cfg.RecordSubscription}
		want := [4]string{tc.settle, tc.record, tc.audit, tc.stage}
		for i := range want {
			if got[i] != "projects/p/"+want[i] {
				t.Errorf("%+v: %q, want %q", tc, got[i], "projects/p/"+want[i])
			}
		}
	}
	args := []string{"-database", "projects/p/instances/i/databases/d", "-project", "p", "-region", "us-central1"}
	for _, flags := range [][]string{{"-topics", "settle-log"}, {"-subscriptions", "auditor,stager,third"}} {
		if err := runWith(t, append(args, flags...)...); err == nil || !strings.Contains(err.Error(), "name two each") {
			t.Errorf("%q: %v, want it refused", flags, err)
		}
	}
}
