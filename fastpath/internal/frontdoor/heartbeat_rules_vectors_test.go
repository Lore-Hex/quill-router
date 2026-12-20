package frontdoor

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"os"
	"reflect"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

const (
	rulesPath       = "../../testdata/heartbeat_rules_v1.json"
	ruleAnswersPath = "../../testdata/heartbeat_rules_answers_v1.json"
)

// TestAnOwnersRulesAreTheRows: what the authorization's row says of each heartbeat
// of these streams (scripts/fastpath/heartbeat_rules_vectors.py) its lease's owner
// says too, asked by a check, which changes nothing, and then by the heartbeat
// itself. The answers are kept for Python to read (tests/test_fastpath_heartbeat_vectors.py);
// run this test with -update once they change.
func TestAnOwnersRulesAreTheRows(t *testing.T) {
	bubble.Test(t, testAnOwnersRulesAreTheRows)
}

func testAnOwnersRulesAreTheRows(t *testing.T) {
	raw, err := os.ReadFile(rulesPath)
	if err != nil {
		t.Fatal(err)
	}
	var streams []struct {
		Name  string
		Beats []struct {
			Seq, Before            int64
			Digest, Endpoint, Rule string
			Counts                 record.Counts
		}
	}
	if err := json.Unmarshal(raw, &streams); err != nil || len(streams) == 0 {
		t.Fatalf("%d streams, %v", len(streams), err)
	}
	type answers struct {
		Name  string              `json:"name"`
		Beats []map[string]string `json:"beats"`
	}
	var made []answers
	for _, s := range streams {
		lf := newLocalWith(t, func(c *owner.Config) { c.RecordFullHeartbeat = true })
		mesh := &meshTransport{handlers: map[string]http.Handler{}}
		client := &http.Client{Transport: mesh}
		door, err := New(Config{
			Enabled: everyWorkspace, Owners: HTTPOwners{Client: client, Scheme: "http"},
			Store: &fakeStore{ev: &events{}}, Records: &fakeRecords{ev: &events{}},
			Members: fakeMembers{owners("node-a")}, Key: key,
			Shards: func(string) int64 { return 1 }, OwnerWait: time.Second, PublishWait: time.Second,
		})
		if err != nil {
			t.Fatal(err)
		}
		mesh.handlers["node-a"], mesh.handlers["door-a"] = Handler(nil, lf.local), Handler(door, nil)
		gw := Gateway{Client: client, Base: "http://door-a"}
		_, e := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Stream: true, Boot: []byte("boot")})
		sealed := sealedAt(t, "node-a", e.Lease, e.Auth)

		said := answers{Name: s.Name}
		for i, b := range s.Beats {
			digest, err := hex.DecodeString(b.Digest)
			if err != nil {
				t.Fatal(err)
			}
			hb := HeartbeatOf{Envelope: sealed, GatewaySeq: b.Seq, Hash: digest,
				Usage: b.Counts.InputTokens + b.Counts.OutputTokens, Counts: &b.Counts, Endpoint: b.Endpoint}
			want := HeartbeatAnswer{Status: Accepted, Hold: &HeartbeatHold{Before: b.Before, Rule: b.Rule}}
			switch b.Rule {
			case "":
			case owner.RuleStaleSeq:
				want.Status = Stale
			default:
				want.Status = Rejected
			}
			wire := map[string]string{}
			for _, check := range []bool{true, false} {
				ask, of := hb, want
				if ask.Check, ask.Tell = check, !check; !check {
					ask.Running, ask.EchoGranted = 10, b.Seq > 1
					if b.Seq == 1 {
						ask.Basis = []byte("terms")
					}
					if b.Rule == "" {
						of.Deadline = start.Add(30 * time.Second)
						of.Hold = &HeartbeatHold{Before: b.Before, Counts: &b.Counts, Endpoint: b.Endpoint}
					}
				}
				mesh.take()
				got, err := gw.Heartbeat(context.Background(), ask)
				if err != nil || !reflect.DeepEqual(got, of) {
					t.Errorf("%s, heartbeat %d, check %v: %s, %v, want %s", s.Name, i, check, mustJSON(t, got), err, mustJSON(t, of))
				}
				for _, call := range mesh.take() {
					if call.Path == "/v1/heartbeat" {
						wire[map[bool]string{true: "check", false: "tell"}[check]] = call.Response
					}
				}
			}
			said.Beats = append(said.Beats, wire)
		}
		made = append(made, said)
	}
	var text bytes.Buffer
	for i, s := range made {
		text.WriteString(map[bool]string{true: "[\n", false: ",\n"}[i == 0] + mustJSON(t, s))
	}
	text.WriteString("\n]\n")
	if *updateAnswerVectors {
		if err := os.WriteFile(ruleAnswersPath, text.Bytes(), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if onDisk, err := os.ReadFile(ruleAnswersPath); err != nil || !bytes.Equal(onDisk, text.Bytes()) {
		t.Fatalf("%s is stale (%v); run this test with -update", ruleAnswersPath, err)
	}
}
