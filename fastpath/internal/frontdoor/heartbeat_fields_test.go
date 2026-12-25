package frontdoor

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"
	"unicode"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/owner"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

type jsonField struct {
	key string
	raw string
}

// jsonObj builds a JSON object while preserving exact key spelling, duplicate
// keys, raw number tokens, escape sequences and raw invalid UTF-8 bytes so
// tests can mutate one field at a time from a valid base.
type jsonObj []jsonField

func (o jsonObj) clone() jsonObj {
	return append(jsonObj(nil), o...)
}

func (o jsonObj) set(key, raw string) jsonObj {
	cp := o.clone()
	for i := range cp {
		if cp[i].key == key {
			cp[i].raw = raw
			return cp
		}
	}
	return append(cp, jsonField{key: key, raw: raw})
}

func (o jsonObj) del(key string) jsonObj {
	cp := make(jsonObj, 0, len(o))
	for _, f := range o {
		if f.key != key {
			cp = append(cp, f)
		}
	}
	return cp
}

func (o jsonObj) rename(oldKey, newKey string) jsonObj {
	cp := o.clone()
	for i := range cp {
		if cp[i].key == oldKey {
			cp[i].key = newKey
			return cp
		}
	}
	panic("missing key " + oldKey)
}

func (o jsonObj) add(key, raw string) jsonObj {
	return append(o.clone(), jsonField{key: key, raw: raw})
}

func (o jsonObj) get(key string) string {
	for _, f := range o {
		if f.key == key {
			return f.raw
		}
	}
	panic("missing key " + key)
}

func (o jsonObj) bytes() []byte {
	var buf bytes.Buffer
	buf.WriteByte('{')
	for i, f := range o {
		if i > 0 {
			buf.WriteByte(',')
		}
		buf.WriteByte('"')
		buf.WriteString(f.key)
		buf.WriteString(`":`)
		buf.WriteString(f.raw)
	}
	buf.WriteByte('}')
	return buf.Bytes()
}

func sampleCounts() record.Counts {
	return record.Counts{
		CacheCreationInputTokens: 1,
		CacheReadInputTokens:     2,
		InputTokens:              3,
		OutputTokens:             4,
		PriceTierInputTokens:     5,
		ReasoningTokens:          6,
	}
}

func sampleCountsObj() jsonObj {
	return jsonObj{
		{"cache_creation_input_tokens", "1"},
		{"cache_read_input_tokens", "2"},
		{"input_tokens", "3"},
		{"output_tokens", "4"},
		{"price_tier_input_tokens", "5"},
		{"reasoning_tokens", "6"},
	}
}

func sampleSnapshotObj(charge int64) jsonObj {
	return jsonObj{
		{"counts", string(sampleCountsObj().bytes())},
		{"endpoint", `"ep-1"`},
		{"charge", strconv.FormatInt(charge, 10)},
	}
}

func sampleSnapshot(charge int64) *record.ReapSnapshot {
	return &record.ReapSnapshot{Counts: sampleCounts(), Endpoint: "ep-1", Charge: charge}
}

func int64Ptr(v int64) *int64 { return &v }

func flipFirstASCIICase(s string) string {
	r := []rune(s)
	if unicode.IsUpper(r[0]) {
		r[0] = unicode.ToLower(r[0])
	} else {
		r[0] = unicode.ToUpper(r[0])
	}
	return string(r)
}

func mustJSON(t *testing.T, v any) string {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

type reapSpanner struct {
	owner.Spanner
}

func (reapSpanner) ReadHoldDrainRows(context.Context, store.LeaseRef, string) ([]store.DrainRow, time.Time, error) {
	return nil, time.Time{}, nil
}

// TestTheStrictDecodersKnowEveryField: a field added to one of these types
// must be added to its decoder's list, or its misspellings would pass.
func TestTheStrictDecodersKnowEveryField(t *testing.T) {
	cases := []struct {
		name       string
		typ        reflect.Type
		known      []string
		noNull     []string
		wantNoNull []string
	}{
		{"HeartbeatOf", reflect.TypeOf(HeartbeatOf{}), heartbeatOfKnownKeys, heartbeatNoNullKeys, []string{"Echoed", "EchoGranted", "Counts", "Endpoint", "Tell", "Check"}},
		{"OwnerHeartbeat", reflect.TypeOf(OwnerHeartbeat{}), ownerHeartbeatKnownKeys, heartbeatNoNullKeys, []string{"Echoed", "EchoGranted", "Counts", "Endpoint", "Tell", "Check"}},
		{"relayHeartbeat", reflect.TypeOf(relayHeartbeat{}), relayHeartbeatKeys, relayHeartbeatKeys, []string{"Owner", "Request"}},
		{"OwnerTerminal", reflect.TypeOf(OwnerTerminal{}), ownerTerminalKnownKeys, ownerTerminalNoNullKeys, []string{"Lease", "Auth", "Kind", "Charge", "Origin", "PublishBegan", "PublishAcked", "Endpoint"}},
		{"OwnerTerminalAnswer", reflect.TypeOf(OwnerTerminalAnswer{}), ownerTerminalAnswerKeys, ownerTerminalAnswerKeys, ownerTerminalAnswerKeys},
		{"TerminalAnswer", reflect.TypeOf(TerminalAnswer{}), terminalAnswerKeys, terminalAnswerKeys, terminalAnswerKeys},
		{"DispositionAnswer", reflect.TypeOf(DispositionAnswer{}), dispositionAnswerKeys, dispositionAnswerKeys, dispositionAnswerKeys},
	}
	for _, tc := range cases {
		var structKeys []string
		for i := range tc.typ.NumField() {
			f := tc.typ.Field(i)
			name := strings.Split(f.Tag.Get("json"), ",")[0]
			if name == "" {
				name = f.Name
			}
			structKeys = append(structKeys, name)
		}
		if !slices.Equal(tc.known, structKeys) {
			t.Errorf("%s knownKeys = %v, want %v", tc.name, tc.known, structKeys)
		}
		if !slices.Equal(tc.noNull, tc.wantNoNull) {
			t.Errorf("%s noNullKeys = %v, want %v", tc.name, tc.noNull, tc.wantNoNull)
		}
	}
}

// TestTheStrictDecodersRefuse: a known key in another case, or in letters that
// fold to it, a key given twice, an unknown key, and a null where a value is
// required; and a refused value leaves the struct it was read into alone. A
// later heartbeat's null Basis and Hash are read as before.
func TestTheStrictDecodersRefuse(t *testing.T) {
	hashJSON := mustJSON(t, digestOf([]byte("h1")))
	basisJSON := mustJSON(t, []byte("terms"))
	timeJSON := mustJSON(t, start)
	countsJSON := string(sampleCountsObj().bytes())
	snapJSON := string(sampleSnapshotObj(31).bytes())
	digestJSON := mustJSON(t, digestOf([]byte("d1")))
	ownerReqObj := jsonObj{
		{"Lease", `"lease-1"`},
		{"Auth", `"gwa-1"`},
		{"GatewaySeq", "1"},
		{"Hash", hashJSON},
		{"Usage", "7"},
		{"Running", "12"},
		{"Echoed", timeJSON},
		{"EchoGranted", "true"},
		{"Basis", basisJSON},
		{"Counts", countsJSON},
		{"Endpoint", `"ep-1"`},
		{"Tell", "true"},
		{"Check", "true"},
	}

	specs := []struct {
		name      string
		base      jsonObj
		known     []string
		noNull    []string
		foldKeys  map[string]string
		dupEscape [2]string
		newDst    func() any
		seeded    func() any
	}{
		{
			name: "HeartbeatOf",
			base: jsonObj{
				{"Envelope", `"env"`},
				{"Row", `{"Admission":"a","Lease":"lease-1","EndOfLife":` + timeJSON + `}`},
				{"GatewaySeq", "1"},
				{"Hash", hashJSON},
				{"Usage", "7"},
				{"Running", "12"},
				{"Echoed", timeJSON},
				{"EchoGranted", "true"},
				{"Basis", basisJSON},
				{"Counts", countsJSON},
				{"Endpoint", `"ep-1"`},
				{"Tell", "true"},
				{"Check", "true"},
			},
			known:     heartbeatOfKnownKeys,
			noNull:    heartbeatNoNullKeys,
			foldKeys:  map[string]string{"Basis": `Ba\u017fis`, "Hash": `Ha\u017fh`, "Usage": `U\u017fage`, "Counts": `Count\u017f`, "Check": `Chec\u212a`},
			dupEscape: [2]string{"Envelope", `\u0045nvelope`},
			newDst:    func() any { return new(HeartbeatOf) },
			seeded:    func() any { return &HeartbeatOf{Envelope: "keep", GatewaySeq: 9} },
		},
		{
			name:      "OwnerHeartbeat",
			base:      ownerReqObj,
			known:     ownerHeartbeatKnownKeys,
			noNull:    heartbeatNoNullKeys,
			foldKeys:  map[string]string{"Lease": `Lea\u017fe`, "Basis": `Ba\u017fis`, "Usage": `U\u017fage`, "Check": `Chec\u212a`},
			dupEscape: [2]string{"Lease", `\u004cease`},
			newDst:    func() any { return new(OwnerHeartbeat) },
			seeded:    func() any { return &OwnerHeartbeat{Lease: "keep", GatewaySeq: 9} },
		},
		{
			name:      "relayHeartbeat",
			base:      jsonObj{{"Owner", `"owner-a"`}, {"Request", string(ownerReqObj.bytes())}},
			known:     relayHeartbeatKeys,
			noNull:    relayHeartbeatKeys,
			foldKeys:  map[string]string{"Request": `Reque\u017ft`},
			dupEscape: [2]string{"Request", `\u0052equest`},
			newDst:    func() any { return new(relayHeartbeat) },
			seeded:    func() any { return &relayHeartbeat{Owner: "keep", Request: OwnerHeartbeat{Lease: "keep"}} },
		},
		{
			name:      "OwnerTerminalAnswer",
			base:      jsonObj{{"Status", `"won"`}, {"Kind", `"reap"`}, {"Charge", "31"}, {"SnapshotSeq", "2"}, {"Snapshot", snapJSON}, {"Digest", digestJSON}},
			known:     ownerTerminalAnswerKeys,
			noNull:    ownerTerminalAnswerKeys,
			foldKeys:  map[string]string{"Status": `\u017ftatus`, "Kind": `\u212aind`, "SnapshotSeq": `\u017fnapshotSeq`, "Snapshot": `\u017fnapshot`, "Digest": `Dige\u017ft`},
			dupEscape: [2]string{"Charge", `\u0043harge`},
			newDst:    func() any { return new(OwnerTerminalAnswer) },
			seeded:    func() any { return &OwnerTerminalAnswer{Status: Won, Charge: 99} },
		},
		{
			name:      "TerminalAnswer",
			base:      jsonObj{{"Status", `"settled"`}, {"Kind", `""`}, {"Charge", "0"}, {"Outcome", `"reaped_snapshot"`}, {"Cost", "31"}, {"CostKnown", "true"}, {"SnapshotSeq", "2"}, {"Snapshot", snapJSON}, {"Digest", digestJSON}, {"Unpublished", "false"}},
			known:     terminalAnswerKeys,
			noNull:    terminalAnswerKeys,
			foldKeys:  map[string]string{"Cost": `Co\u017ft`, "Kind": `\u212aind`, "CostKnown": `Cost\u212anown`, "SnapshotSeq": `\u017fnapshotSeq`, "Digest": `Dige\u017ft`},
			dupEscape: [2]string{"Cost", `\u0043ost`},
			newDst:    func() any { return new(TerminalAnswer) },
			seeded:    func() any { return &TerminalAnswer{Status: Recorded, Cost: 99} },
		},
		{
			name:      "DispositionAnswer",
			base:      jsonObj{{"Status", `"settled"`}, {"Outcome", `"reaped_snapshot"`}, {"Cost", "31"}, {"CostKnown", "true"}, {"SnapshotSeq", "2"}, {"Snapshot", snapJSON}, {"Digest", digestJSON}},
			known:     dispositionAnswerKeys,
			noNull:    dispositionAnswerKeys,
			foldKeys:  map[string]string{"Cost": "Co\u017ft", "CostKnown": "Cost\u212anown", "SnapshotSeq": "\u017fnapshotSeq", "Digest": "Dige\u017ft"},
			dupEscape: [2]string{"Outcome", `\u004futcome`},
			newDst:    func() any { return new(DispositionAnswer) },
			seeded:    func() any { return &DispositionAnswer{Status: Pending} },
		},
	}

	for _, sp := range specs {
		t.Run(sp.name, func(t *testing.T) {
			if err := readOne(bytes.NewReader(sp.base.bytes()), sp.newDst()); err != nil {
				t.Fatalf("valid base failed: %v\n%s", err, sp.base.bytes())
			}
			for _, k := range sp.known {
				raw := sp.base.rename(k, flipFirstASCIICase(k)).bytes()
				if err := readOne(bytes.NewReader(raw), sp.newDst()); err == nil {
					t.Errorf("accepted wrong-case key for %q: %s", k, raw)
				}
			}
			for orig, folded := range sp.foldKeys {
				raw := sp.base.rename(orig, folded).bytes()
				if err := readOne(bytes.NewReader(raw), sp.newDst()); err == nil {
					t.Errorf("accepted Unicode-folded key %q for %q: %s", folded, orig, raw)
				}
			}
			// Exact duplicate key and Unicode-escaped duplicate key.
			dupExact := sp.base.add(sp.known[0], sp.base[0].raw).bytes()
			if err := readOne(bytes.NewReader(dupExact), sp.newDst()); err == nil {
				t.Errorf("accepted duplicate exact key %q", sp.known[0])
			}
			dupEsc := sp.base.add(sp.dupEscape[1], sp.base.get(sp.dupEscape[0])).bytes()
			if err := readOne(bytes.NewReader(dupEsc), sp.newDst()); err == nil {
				t.Errorf("accepted escaped duplicate key %q", sp.dupEscape[0])
			}
			// Unknown key.
			if err := readOne(bytes.NewReader(sp.base.add("Extra", "1").bytes()), sp.newDst()); err == nil {
				t.Errorf("accepted unknown key")
			}
			// Null on every noNullKey (including padded null on the first).
			for i, k := range sp.noNull {
				val := "null"
				if i == 0 {
					val = "  null\n"
				}
				raw := sp.base.set(k, val).bytes()
				if err := readOne(bytes.NewReader(raw), sp.newDst()); err == nil {
					t.Errorf("accepted null for %q: %s", k, raw)
				}
			}
			// Failed decode leaves a pre-populated target struct unchanged.
			dst := sp.seeded()
			before := sp.seeded()
			bad := sp.base.add("Extra", "1").bytes()
			if err := json.Unmarshal(bad, dst); err == nil {
				t.Fatalf("expected error on invalid decode")
			}
			if !reflect.DeepEqual(dst, before) {
				t.Errorf("failed decode mutated target: got %+v, want %+v", dst, before)
			}
			// Control: valid decode updates the pre-populated target struct.
			if err := json.Unmarshal(sp.base.bytes(), dst); err != nil {
				t.Fatalf("valid decode failed on seeded target: %v", err)
			}
			if reflect.DeepEqual(dst, before) {
				t.Errorf("valid decode did not overwrite seeded target")
			}
		})
	}

	// Subsequent heartbeats with Basis: null and Hash: null and no new fields remain accepted.
	var hb HeartbeatOf
	hbNull := `{"Envelope":"env","GatewaySeq":2,"Hash":null,"Usage":7,"Running":12,"EchoGranted":true,"Basis":null}`
	if err := readOne(strings.NewReader(hbNull), &hb); err != nil || hb.Hash != nil || hb.Basis != nil || !hb.EchoGranted {
		t.Fatalf("HeartbeatOf with null Basis/Hash: %+v %v", hb, err)
	}
	var ohb OwnerHeartbeat
	ohbNull := `{"Lease":"l","Auth":"a","GatewaySeq":2,"Hash":null,"Usage":7,"Running":12,"EchoGranted":true,"Basis":null}`
	if err := readOne(strings.NewReader(ohbNull), &ohb); err != nil || ohb.Hash != nil || ohb.Basis != nil || !ohb.EchoGranted {
		t.Fatalf("OwnerHeartbeat with null Basis/Hash: %+v %v", ohb, err)
	}
	var rhb relayHeartbeat
	rhbNull := `{"Owner":"o","Request":` + ohbNull + `}`
	if err := readOne(strings.NewReader(rhbNull), &rhb); err != nil || rhb.Request.Hash != nil || rhb.Request.Basis != nil {
		t.Fatalf("relayHeartbeat with null Basis/Hash: %+v %v", rhb, err)
	}
	// Duplicate Request and nested duplicate key on relayHeartbeat are rejected.
	for name, raw := range map[string]string{
		"duplicate Request": `{"Owner":"o","Request":{"Lease":"l"},"Request":{"Auth":"a"}}`,
		"nested duplicate":  `{"Owner":"o","Request":{"Lease":"l","Lease":"m"}}`,
		"null Request":      `{"Owner":"o","Request":null}`,
		"no Request":        `{"Owner":"o"}`,
		"no Owner":          `{"Request":` + ohbNull + `}`,
	} {
		var got relayHeartbeat
		if err := readOne(strings.NewReader(raw), &got); err == nil {
			t.Errorf("relayHeartbeat %s: unexpectedly accepted %+v", name, got)
		}
	}
}

// TestAHeartbeatsCountsAndEndpointAreReadStrictly: on each of the three routes a
// heartbeat takes, one whose counts and endpoint are not both there, or not
// both valid, is a bad request that reaches no owner.
func TestAHeartbeatsCountsAndEndpointAreReadStrictly(t *testing.T) {
	var calls atomic.Int64
	mux := http.NewServeMux()
	mux.HandleFunc("POST /owner/heartbeat", serve(func(context.Context, OwnerHeartbeat) (HeartbeatAnswer, error) {
		calls.Add(1)
		return HeartbeatAnswer{Status: Accepted, Deadline: start.Add(time.Minute)}, nil
	}))
	ownerSrv := httptest.NewServer(mux)
	t.Cleanup(ownerSrv.Close)
	ownerAddr := ownerSrv.Listener.Addr().String()
	door, err := New(Config{
		Enabled:     everyWorkspace,
		Owners:      HTTPOwners{Client: ownerSrv.Client(), Scheme: "http"},
		Store:       &fakeStore{ev: &events{}},
		Records:     &fakeRecords{ev: &events{}},
		Members:     fakeMembers{owners(ownerAddr)},
		Key:         key,
		Shards:      func(string) int64 { return 1 },
		OwnerWait:   time.Minute,
		PublishWait: time.Minute,
	})
	if err != nil {
		t.Fatal(err)
	}
	doorSrv := httptest.NewServer(Handler(door, nil))
	t.Cleanup(doorSrv.Close)

	fields := jsonObj{
		{"GatewaySeq", "1"},
		{"Hash", mustJSON(t, digestOf([]byte("h1")))},
		{"Usage", "7"},
		{"Running", "12"},
		{"Basis", mustJSON(t, []byte("terms"))},
		{"Counts", string(sampleCountsObj().bytes())},
		{"Endpoint", `"ep-1"`},
	}
	owned := append(jsonObj{{"Lease", `"lease-1"`}, {"Auth", `"gwa-1"`}}, fields...)
	routes := map[string]func(change func(jsonObj) jsonObj) []byte{
		doorSrv.URL + "/v1/heartbeat": func(change func(jsonObj) jsonObj) []byte {
			sealed := mustJSON(t, sealedAt(t, ownerAddr, "lease-1", "gwa-1"))
			return change(append(jsonObj{{"Envelope", sealed}}, fields...)).bytes()
		},
		doorSrv.URL + "/peer/heartbeat": func(change func(jsonObj) jsonObj) []byte {
			return jsonObj{{"Owner", mustJSON(t, ownerAddr)}, {"Request", string(change(owned).bytes())}}.bytes()
		},
		ownerSrv.URL + "/owner/heartbeat": func(change func(jsonObj) jsonObj) []byte { return change(owned).bytes() },
	}
	counts := func(key, raw string) func(jsonObj) jsonObj {
		return func(o jsonObj) jsonObj { return o.set("Counts", string(sampleCountsObj().set(key, raw).bytes())) }
	}
	for url, body := range routes {
		for _, tc := range []struct {
			name   string
			change func(jsonObj) jsonObj
			want   int
		}{
			{"both", func(o jsonObj) jsonObj { return o }, http.StatusOK},
			{"neither", func(o jsonObj) jsonObj { return o.del("Counts").del("Endpoint") }, http.StatusOK},
			{"every count zero", func(o jsonObj) jsonObj { return o.set("Counts", mustJSON(t, record.Counts{})) }, http.StatusOK},
			{"the largest count", counts("input_tokens", "9223372036854775807"), http.StatusOK},
			{"counts alone", func(o jsonObj) jsonObj { return o.del("Endpoint") }, http.StatusBadRequest},
			{"an endpoint alone", func(o jsonObj) jsonObj { return o.del("Counts") }, http.StatusBadRequest},
			{"an empty endpoint", func(o jsonObj) jsonObj { return o.set("Endpoint", `""`) }, http.StatusBadRequest},
			{"an empty endpoint alone", func(o jsonObj) jsonObj { return o.del("Counts").set("Endpoint", `""`) }, http.StatusBadRequest},
			{"an endpoint with a space after it", func(o jsonObj) jsonObj { return o.set("Endpoint", `"ep-1 "`) }, http.StatusBadRequest},
			// json.Unmarshal would read it as U+FFFD, a valid endpoint.
			{"half a surrogate pair", func(o jsonObj) jsonObj { return o.set("Endpoint", `"ep\uD800"`) }, http.StatusBadRequest},
			{"a negative count", counts("input_tokens", "-1"), http.StatusBadRequest},
			// json.Unmarshal would leave the number 0.
			{"no sequence", func(o jsonObj) jsonObj { return o.del("GatewaySeq") }, http.StatusBadRequest},
			{"no usage", func(o jsonObj) jsonObj { return o.del("Usage") }, http.StatusBadRequest},
			{"no running charge", func(o jsonObj) jsonObj { return o.del("Running") }, http.StatusBadRequest},
			{"a null sequence", func(o jsonObj) jsonObj { return o.set("GatewaySeq", "null") }, http.StatusBadRequest},
			{"a null usage", func(o jsonObj) jsonObj { return o.set("Usage", "null") }, http.StatusBadRequest},
			{"a null running charge", func(o jsonObj) jsonObj { return o.set("Running", "null") }, http.StatusBadRequest},
			{"a negative running charge", func(o jsonObj) jsonObj { return o.set("Running", "-1") }, http.StatusBadRequest},
			{"a seventh count", counts("other_tokens", "1"), http.StatusBadRequest},
		} {
			before := calls.Load()
			resp, err := http.Post(url, "application/json", bytes.NewReader(body(tc.change)))
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
			if resp.StatusCode != tc.want || (calls.Load() != before) != (tc.want == http.StatusOK) {
				t.Errorf("%s: %s: HTTP %d, want %d; %d calls to the owner", url, tc.name, resp.StatusCode, tc.want,
					calls.Load()-before)
			}
		}
	}
}

// TestAnOwnersAnswerIsReadStrictly: the public answers' rules are in
// TestTheSharedAnswerVectors; an owner's, which only this package reads, are
// here. One with no snapshot is an owner's from before snapshots.
func TestAnOwnersAnswerIsReadStrictly(t *testing.T) {
	reap := jsonObj{{"Status", `"won"`}, {"Kind", `"reap"`}, {"Charge", "31"}, {"SnapshotSeq", "2"},
		{"Snapshot", string(sampleSnapshotObj(31).bytes())}}
	before := reap.del("SnapshotSeq").del("Snapshot")
	for _, tc := range []struct {
		name   string
		answer jsonObj
		ok     bool
	}{
		{"a reap with its snapshot", reap, true},
		{"a reap with no counts", reap.del("Snapshot"), true},
		{"a reap from before snapshots", before, true},
		{"one that charged nothing", before.set("Charge", "0"), true},
		{"a settle", jsonObj{{"Status", `"won"`}, {"Kind", `"settle"`}, {"Charge", "55"}}, true},
		{"recorded", jsonObj{{"Status", `"recorded"`}, {"Kind", `""`}, {"Charge", "0"}}, true},
		{"no status", reap.del("Status"), false},
		{"an empty status", reap.set("Status", `""`), false},
		{"no charge", before.del("Charge"), false},
		{"a negative charge", before.set("Charge", "-1"), false},
		{"a charge that is not its snapshot's", reap.set("Charge", "30"), false},
		{"a snapshot with no sequence", reap.del("SnapshotSeq"), false},
		{"sequence 0", before.set("SnapshotSeq", "0"), false},
		{"a sequence spelled -0", before.set("SnapshotSeq", "-0"), false},
		{"a negative sequence", before.set("SnapshotSeq", "-1"), false},
		{"a reap only recorded", before.set("Status", `"recorded"`), false},
		{"a settle with a sequence", before.set("Kind", `"settle"`).set("SnapshotSeq", "2"), false},
		{"a settle with a snapshot", before.set("Kind", `"settle"`).set("Snapshot", reap.get("Snapshot")), false},
	} {
		var got OwnerTerminalAnswer
		if err := readOne(bytes.NewReader(tc.answer.bytes()), &got); (err == nil) != tc.ok {
			t.Errorf("%s: %v, want read %t", tc.name, err, tc.ok)
		} else if tc.ok && mustJSON(t, got) != string(tc.answer.bytes()) {
			t.Errorf("%s: read as %s, want %s", tc.name, mustJSON(t, got), tc.answer.bytes())
		}
	}
}

// TestTheFrontDoorNeverGivesAnAnswerNoReapCanBe: what its owner or its store
// says that contradicts itself is answered Failed, and a snapshot with another
// outcome than a reap is left out.
func TestTheFrontDoorNeverGivesAnAnswerNoReapCanBe(t *testing.T) {
	bubble.Test(t, testTheFrontDoorNeverGivesAnAnswerNoReapCanBe)
}

func testTheFrontDoorNeverGivesAnAnswerNoReapCanBe(t *testing.T) {
	ctx := context.Background()
	_, sealed := envelope(t)
	validTerm := TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: sampleSnapshot(31)}
	if err := validTerm.Validate(); err != nil {
		t.Fatalf("valid TerminalAnswer rejected: %v", err)
	}
	for name, bad := range map[string]TerminalAnswer{
		"empty status":     {Kind: record.Reap, Charge: 31},
		"negative charge":  {Status: Won, Kind: record.Settle, Charge: -1},
		"negative cost":    {Status: Settled, Outcome: "settled", Cost: -1, CostKnown: true},
		"negative seq":     {Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(-1)},
		"negative count":   {Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: &record.ReapSnapshot{Counts: record.Counts{InputTokens: -1}, Endpoint: "ep-1", Charge: 31}},
		"invalid endpoint": {Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: &record.ReapSnapshot{Counts: sampleCounts(), Endpoint: " ep-1 ", Charge: 31}},
		"charge mismatch":  {Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: sampleSnapshot(30)},
		"snap without seq": {Status: Won, Kind: record.Reap, Charge: 31, Snapshot: sampleSnapshot(31)},
	} {
		if err := bad.Validate(); err == nil {
			t.Errorf("TerminalAnswer.Validate accepted %s: %+v", name, bad)
		}
	}

	validDisp := DispositionAnswer{Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 31, CostKnown: true, SnapshotSeq: int64Ptr(2), Snapshot: sampleSnapshot(31)}
	if err := validDisp.Validate(); err != nil {
		t.Fatalf("valid DispositionAnswer rejected: %v", err)
	}
	for name, bad := range map[string]DispositionAnswer{
		"empty status":     {},
		"won status":       {Status: Won},
		"negative cost":    {Status: Settled, Outcome: "settled", Cost: -1, CostKnown: true},
		"negative seq":     {Status: Settled, Outcome: outcomeReapedSnapshot, CostKnown: true, SnapshotSeq: int64Ptr(-1)},
		"negative count":   {Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 31, CostKnown: true, SnapshotSeq: int64Ptr(2), Snapshot: &record.ReapSnapshot{Counts: record.Counts{ReasoningTokens: -1}, Endpoint: "ep-1", Charge: 31}},
		"invalid endpoint": {Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 31, CostKnown: true, SnapshotSeq: int64Ptr(2), Snapshot: &record.ReapSnapshot{Counts: sampleCounts(), Endpoint: "", Charge: 31}},
		"snap without seq": {Status: Settled, Outcome: outcomeReapedSnapshot, Cost: 31, CostKnown: true, Snapshot: sampleSnapshot(31)},
	} {
		if err := bad.Validate(); err == nil {
			t.Errorf("DispositionAnswer.Validate accepted %s: %+v", name, bad)
		}
	}

	f := newDoor(t, 1)
	f.door.cfg.AnswerReapSnapshot = true
	for name, ans := range map[string]OwnerTerminalAnswer{
		"won reap seq 0":           {Status: Won, Kind: record.Reap, Charge: 0, SnapshotSeq: int64Ptr(0)},
		"won reap charge mismatch": {Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: sampleSnapshot(30)},
	} {
		f.owners.terminal = ans
		if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, TerminalAnswer{Status: Failed}) {
			t.Errorf("FrontDoor.terminal %s: got %+v, want Failed", name, got)
		}
	}
	f.owners.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55, SnapshotSeq: int64Ptr(2), Snapshot: sampleSnapshot(55)}
	if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, TerminalAnswer{Status: Won, Kind: record.Settle, Charge: 55}) {
		t.Errorf("FrontDoor.terminal non-reap with snapshot: got %+v", got)
	}

	f.owners.terminal = OwnerTerminalAnswer{Status: PastCutoff}
	f.store.refuse = true
	for name, disp := range map[string]store.Disposition{
		"snapshot without seq": {Outcome: outcomeReapedSnapshot, Cost: spanner.NullInt64{Int64: 31, Valid: true}, Snapshot: sampleSnapshot(31)},
		"unknown cost nonzero": {Outcome: outcomeReapedSnapshot, Cost: spanner.NullInt64{Int64: 5, Valid: false}},
	} {
		f.store.disposition = disp
		if got := f.door.Settle(ctx, settle(sealed)); !reflect.DeepEqual(got, TerminalAnswer{Status: Failed}) {
			t.Errorf("FrontDoor.appendTerminal %s: got %+v, want Failed", name, got)
		}
		if got := f.door.Disposition(ctx, DispositionOf{Envelope: sealed}); !reflect.DeepEqual(got, DispositionAnswer{Status: Failed}) {
			t.Errorf("FrontDoor.Disposition %s: got %+v, want Failed", name, got)
		}
	}
	f.store.disposition = store.Disposition{Outcome: "settled", Cost: spanner.NullInt64{Int64: 10, Valid: true}, SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, Snapshot: sampleSnapshot(10)}
	if got := f.door.Disposition(ctx, DispositionOf{Envelope: sealed}); !reflect.DeepEqual(got, DispositionAnswer{Status: Settled, Outcome: "settled", Cost: 10, CostKnown: true}) {
		t.Errorf("FrontDoor.Disposition non-reap with snapshot: got %+v", got)
	}
}

// TestAReapsAnswersHaveItsSnapshotOnlyWithTheSwitch: with AnswerReapSnapshot
// off, a terminal's and a disposition's answers have the bytes they had before
// the fields existed, whatever the owner and the store say, and a peer relays
// the owner's answer whole. With it on they have the snapshot.
func TestAReapsAnswersHaveItsSnapshotOnlyWithTheSwitch(t *testing.T) {
	bubble.Test(t, testAReapsAnswersHaveItsSnapshotOnlyWithTheSwitch)
}

func testAReapsAnswersHaveItsSnapshotOnlyWithTheSwitch(t *testing.T) {
	ctx := context.Background()
	rawBaseline, err := os.ReadFile(filepath.Join("testdata", "baseline_frontdoor_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var baseline frontdoorBaseline
	if err := json.Unmarshal(rawBaseline, &baseline); err != nil {
		t.Fatal(err)
	}
	baselineResp := func(flow, path string) string {
		for _, r := range baseline.Flows[flow] {
			if r.Path == path {
				return r.Response
			}
		}
		t.Fatalf("missing baseline flow %s path %s", flow, path)
		return ""
	}

	ev := &events{}
	stub := &fakeOwners{ev: ev, admitted: map[int64]OwnerAdmitted{}}
	st := &fakeStore{ev: ev}
	ownerMux := http.NewServeMux()
	ownerMux.HandleFunc("POST /owner/terminal", serve(func(ctx context.Context, req OwnerTerminal) (OwnerTerminalAnswer, error) {
		return stub.Terminal(ctx, "owner-a", req)
	}))
	mesh := &meshTransport{handlers: map[string]http.Handler{"owner-a": ownerMux}, refuse: map[string]bool{}}
	client := &http.Client{Transport: mesh}
	cutOffClient := &http.Client{Transport: &meshTransport{handlers: mesh.handlers, refuse: map[string]bool{"owner-a": true}}}

	makeDoor := func(self string, own Owners, peers Peers, answerSnap bool) *FrontDoor {
		d, err := New(Config{
			Enabled:            everyWorkspace,
			Owners:             own,
			Store:              st,
			Records:            &fakeRecords{ev: ev},
			Members:            fakeMembers{owners("owner-a", "peer-off", "door-off", "door-on")},
			Key:                key,
			Shards:             func(string) int64 { return 1 },
			OwnerWait:          time.Second,
			PublishWait:        time.Second,
			Self:               self,
			Peers:              peers,
			PeerWait:           time.Second,
			AnswerReapSnapshot: answerSnap,
		})
		if err != nil {
			t.Fatal(err)
		}
		return d
	}

	// Only owner-a, peer-off and the calling door are in the view so relay picks peer-off deterministically.
	peerOff := makeDoor("peer-off", HTTPOwners{Client: client, Scheme: "http"}, nil, false)
	doorOff := makeDoor("door-off", HTTPOwners{Client: cutOffClient, Scheme: "http"}, HTTPPeers{Client: client, Scheme: "http"}, false)
	doorOff.cfg.Members = fakeMembers{owners("owner-a", "peer-off", "door-off")}
	doorOn := makeDoor("door-on", HTTPOwners{Client: cutOffClient, Scheme: "http"}, HTTPPeers{Client: client, Scheme: "http"}, true)
	doorOn.cfg.Members = fakeMembers{owners("owner-a", "peer-off", "door-on")}
	mesh.handlers["peer-off"] = Handler(peerOff, nil)
	mesh.handlers["door-off"] = Handler(doorOff, nil)
	mesh.handlers["door-on"] = Handler(doorOn, nil)

	gwOff := Gateway{Client: client, Base: "http://door-off"}
	gwOn := Gateway{Client: client, Base: "http://door-on"}
	sealed := sealedAt(t, "owner-a", "lease-1", "gwa-1")

	stub.terminal = OwnerTerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: sampleSnapshot(31)}
	mesh.take()
	gotOff, err := gwOff.Settle(ctx, settle(sealed))
	if err != nil {
		t.Fatal(err)
	}
	if gotOff.SnapshotSeq != nil || gotOff.Snapshot != nil {
		t.Fatalf("switch off emitted snapshot: %+v", gotOff)
	}
	var sawPeer, sawPublic bool
	for _, r := range mesh.take() {
		if r.Path == "/peer/terminal" {
			sawPeer = true
			if r.Response != mustJSON(t, stub.terminal) {
				t.Errorf("peer-off relay altered OwnerTerminalAnswer:\n got: %s\nwant: %s", r.Response, mustJSON(t, stub.terminal))
			}
		}
		if r.Path == "/v1/settle" {
			sawPublic = true
			if want := baselineResp("terminal_relay_won_reap", "/v1/settle"); r.Response != want {
				t.Errorf("switch-off public settle != baseline:\n got: %s\nwant: %s", r.Response, want)
			}
		}
	}
	if !sawPeer || !sawPublic {
		t.Fatalf("expected peer and public calls, sawPeer=%v sawPublic=%v", sawPeer, sawPublic)
	}

	// Control: door-on relaying through the same peer-off receives and returns the full snapshot.
	gotOn, err := gwOn.Settle(ctx, settle(sealed))
	if err != nil {
		t.Fatal(err)
	}
	wantOn := TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: int64Ptr(2), Snapshot: sampleSnapshot(31)}
	if !reflect.DeepEqual(gotOn, wantOn) {
		t.Fatalf("door-on via peer-off: got %+v, want %+v", gotOn, wantOn)
	}

	// Disposition and refused-append paths: switch off matches baseline bytes even with snapshot and zero-reap seq populated.
	for _, tc := range []struct {
		name     string
		disp     store.Disposition
		flowDisp string
		flowTerm string
		wantSeq  int64
		wantSnap *record.ReapSnapshot
	}{
		{
			name:     "snapshot reap",
			disp:     store.Disposition{Outcome: outcomeReapedSnapshot, Cost: spanner.NullInt64{Int64: 31, Valid: true}, SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}, Snapshot: sampleSnapshot(31)},
			flowDisp: "disposition_reaped_snapshot",
			flowTerm: "settle_refused_reaped_snapshot",
			wantSeq:  2,
			wantSnap: sampleSnapshot(31),
		},
		{
			name:     "zero reap",
			disp:     store.Disposition{Outcome: outcomeReapedSnapshot, Cost: spanner.NullInt64{Int64: 0, Valid: true}, SnapshotSeq: spanner.NullInt64{Int64: 0, Valid: true}},
			flowDisp: "disposition_reaped_snapshot_zero",
			flowTerm: "settle_refused_reaped_snapshot_zero",
			wantSeq:  0,
		},
		{
			name:     "undecided reap with seq only",
			disp:     store.Disposition{Outcome: outcomeReapedSnapshot, Cost: spanner.NullInt64{Int64: 31, Valid: true}, SnapshotSeq: spanner.NullInt64{Int64: 2, Valid: true}},
			flowDisp: "disposition_reaped_snapshot",
			flowTerm: "settle_refused_reaped_snapshot",
			wantSeq:  2,
		},
	} {
		st.refuse = true
		st.disposition = tc.disp
		stub.terminal = OwnerTerminalAnswer{Status: PastCutoff}

		mesh.take()
		if _, err := gwOff.Disposition(ctx, DispositionOf{Envelope: sealed}); err != nil {
			t.Fatal(err)
		}
		if got := mesh.take()[0].Response; got != baselineResp(tc.flowDisp, "/v1/disposition") {
			t.Errorf("%s switch-off disposition != baseline:\n got: %s\nwant: %s", tc.name, got, baselineResp(tc.flowDisp, "/v1/disposition"))
		}
		mesh.take()
		dOn, err := gwOn.Disposition(ctx, DispositionOf{Envelope: sealed})
		if err != nil {
			t.Fatal(err)
		}
		if dOn.SnapshotSeq == nil || *dOn.SnapshotSeq != tc.wantSeq || !reflect.DeepEqual(dOn.Snapshot, tc.wantSnap) {
			t.Errorf("%s switch-on disposition: got %+v", tc.name, dOn)
		}

		mesh.take()
		if _, err := gwOff.Settle(ctx, settle(sealed)); err != nil {
			t.Fatal(err)
		}
		hops := mesh.take()
		if got := hops[len(hops)-1].Response; got != baselineResp(tc.flowTerm, "/v1/settle") {
			t.Errorf("%s switch-off refused settle != baseline:\n got: %s\nwant: %s", tc.name, got, baselineResp(tc.flowTerm, "/v1/settle"))
		}
		tOn, err := gwOn.Settle(ctx, settle(sealed))
		if err != nil {
			t.Fatal(err)
		}
		if tOn.SnapshotSeq == nil || *tOn.SnapshotSeq != tc.wantSeq || !reflect.DeepEqual(tOn.Snapshot, tc.wantSnap) {
			t.Errorf("%s switch-on refused settle: got %+v", tc.name, tOn)
		}
	}
}

// TestAReapsSnapshotComesFromItsHeartbeat: a refund that comes after a real
// owner reaped the request is answered with the counts and endpoint of the
// heartbeat the reap charged at.
func TestAReapsSnapshotComesFromItsHeartbeat(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		ctx := context.Background()
		lf := newLocalWith(t, func(c *owner.Config) {
			c.RecordFullHeartbeat = true
			c.Grace = 10 * time.Second
			c.Records = fakeRecordTopic{}
			c.Spanner = reapSpanner{c.Spanner}
		})
		_, env := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Stream: true, Boot: []byte("boot")})
		c := sampleCounts()
		if hb := lf.local.Heartbeat(ctx, OwnerHeartbeat{Lease: env.Lease, Auth: env.Auth, GatewaySeq: 1,
			Hash: digestOf([]byte("h1")), Usage: 7, Running: 31, Basis: []byte("terms"), Counts: &c, Endpoint: "ep-1"}); hb.Status != Accepted {
			t.Fatalf("the heartbeat: %+v", hb)
		}
		lf.clock.advance(45 * time.Second)
		if err := lf.owner.Reap(ctx); err != nil {
			t.Fatal(err)
		}
		f := newDoor(t, 1)
		f.door.cfg.AnswerReapSnapshot = true
		f.door.cfg.Owners = Direct{"node-a": lf.local}
		f.door.cfg.Members = fakeMembers{owners("node-a")}
		got := f.door.Refund(ctx, RefundOf{Envelope: sealedAt(t, "node-a", env.Lease, env.Auth), Money: []byte("{}")})
		want := TerminalAnswer{Status: Won, Kind: record.Reap, Charge: 31, SnapshotSeq: got.SnapshotSeq, Snapshot: sampleSnapshot(31)}
		if got.SnapshotSeq == nil || *got.SnapshotSeq < 1 || !reflect.DeepEqual(got, want) {
			t.Fatalf("the refund: %+v", got)
		}
	})
}

// TestAHeartbeatsCountsReachItsOwnerByEveryHop: called in the same process, over
// the network, and through a peer.
func TestAHeartbeatsCountsReachItsOwnerByEveryHop(t *testing.T) {
	for _, hop := range []string{"local", "direct_remote", "peer_relay"} {
		t.Run(hop, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				lf := newLocalWith(t, func(c *owner.Config) {
					c.RecordFullHeartbeat = true
				})
				mesh := &meshTransport{handlers: map[string]http.Handler{}}
				client := &http.Client{Transport: mesh}
				var ownersImpl Owners
				var peersImpl Peers
				ownerAddr := "node-a"
				members := []string{"door-a"}
				switch hop {
				case "local":
					ownersImpl = Direct{ownerAddr: lf.local}
					members = append(members, ownerAddr)
				case "direct_remote":
					mesh.handlers[ownerAddr] = Handler(nil, lf.local)
					ownersImpl = HTTPOwners{Client: client, Scheme: "http"}
					members = append(members, ownerAddr)
				case "peer_relay":
					mesh.handlers[ownerAddr] = Handler(nil, lf.local)
					peerDoor, err := New(Config{
						Enabled:     everyWorkspace,
						Owners:      HTTPOwners{Client: client, Scheme: "http"},
						Store:       &fakeStore{ev: &events{}},
						Records:     &fakeRecords{ev: &events{}},
						Members:     fakeMembers{owners(ownerAddr)},
						Key:         key,
						Shards:      func(string) int64 { return 1 },
						OwnerWait:   time.Second,
						PublishWait: time.Second,
					})
					if err != nil {
						t.Fatal(err)
					}
					peerAddr := "peer-a"
					mesh.handlers[peerAddr] = Handler(peerDoor, nil)
					cutOff := &http.Client{Transport: &meshTransport{handlers: mesh.handlers, refuse: map[string]bool{ownerAddr: true}}}
					ownersImpl = HTTPOwners{Client: cutOff, Scheme: "http"}
					peersImpl = HTTPPeers{Client: client, Scheme: "http"}
					members = append(members, ownerAddr, peerAddr)
				}
				door, err := New(Config{
					Enabled:     everyWorkspace,
					Owners:      ownersImpl,
					Store:       &fakeStore{ev: &events{}},
					Records:     &fakeRecords{ev: &events{}},
					Members:     fakeMembers{owners(members...)},
					Key:         key,
					Shards:      func(string) int64 { return 1 },
					OwnerWait:   time.Second,
					PublishWait: time.Second,
					Self:        "door-a",
					Peers:       peersImpl,
					PeerWait:    time.Second,
				})
				if err != nil {
					t.Fatal(err)
				}
				mesh.handlers["door-a"] = Handler(door, nil)

				_, e := lf.admit(t, OwnerAuthorize{Workspace: "ws-1", Shard: 0, Estimate: 100, Stream: true, Boot: []byte("boot")})
				sealed := sealedAt(t, ownerAddr, e.Lease, e.Auth)
				body := jsonObj{
					{"Envelope", mustJSON(t, sealed)},
					{"GatewaySeq", "1"},
					{"Hash", mustJSON(t, digestOf([]byte("h1")))},
					{"Usage", "7"},
					{"Running", "12"},
					{"Basis", mustJSON(t, []byte("terms"))},
					{"Counts", string(sampleCountsObj().bytes())},
					{"Endpoint", `"\uD83D\uDE00"`},
				}.bytes()
				resp, err := client.Post("http://door-a/v1/heartbeat", "application/json", bytes.NewReader(body))
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				var ans HeartbeatAnswer
				if err := readOne(resp.Body, &ans); err != nil || resp.StatusCode != http.StatusOK || ans.Status != Accepted {
					t.Fatalf("heartbeat response: status=%d ans=%+v err=%v", resp.StatusCode, ans, err)
				}

				lf.log.mu.Lock()
				recs := slices.Clone(lf.log.records[e.Lease])
				lf.log.mu.Unlock()
				if len(recs) == 0 {
					t.Fatal("no record published")
				}
				rawRec := recs[len(recs)-1]
				r, err := record.Decode(rawRec)
				if err != nil || r.Kind != record.Heartbeat {
					t.Fatalf("published record: %+v %v", r, err)
				}
				if r.Snapshot.Counts == nil || *r.Snapshot.Counts != sampleCounts() || r.Snapshot.Endpoint != "\U0001f600" {
					t.Fatalf("the snapshot recorded: %+v", r.Snapshot)
				}
			})
		})
	}
}

type blockingHeartbeatOwner struct {
	Owners
	entered chan struct{}
	release chan struct{}
	seen    chan record.Counts
}

func (b blockingHeartbeatOwner) Heartbeat(_ context.Context, _ string, req OwnerHeartbeat) (HeartbeatAnswer, error) {
	close(b.entered)
	<-b.release
	b.seen <- *req.Counts
	return HeartbeatAnswer{Status: Accepted}, nil
}

// TestAPeerKeepsItsOwnCopyOfTheCounts: a caller that stops waiting may reuse its
// counts while the heartbeat it sent through a peer is still under way to an
// owner that keeps no copy of its own. TestDirectCopiesWhatItHandsTheOwner is
// the same for a heartbeat that goes to its owner.
func TestAPeerKeepsItsOwnCopyOfTheCounts(t *testing.T) {
	endsWithinAMinute(t)
	blk := blockingHeartbeatOwner{
		entered: make(chan struct{}),
		release: make(chan struct{}),
		seen:    make(chan record.Counts, 1),
	}
	peer, err := New(Config{
		Enabled:     everyWorkspace,
		Owners:      blk,
		Store:       &fakeStore{ev: &events{}},
		Records:     &fakeRecords{ev: &events{}},
		Members:     fakeMembers{owners("node-a")},
		Key:         key,
		Shards:      func(string) int64 { return 1 },
		OwnerWait:   time.Minute,
		PublishWait: time.Minute,
	})
	if err != nil {
		t.Fatal(err)
	}
	counts := sampleCounts()
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		<-blk.entered
		cancel()
	}()
	_, err = (DirectPeers{"peer-a": peer}).Heartbeat(ctx, "peer-a", "node-a", OwnerHeartbeat{Lease: "lease-1", Auth: "gwa-1",
		GatewaySeq: 1, Hash: digestOf([]byte("h1")), Usage: 7, Running: 12, Basis: []byte("terms"), Counts: &counts, Endpoint: "ep-1"})
	counts.OutputTokens = 888888
	close(blk.release)
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("DirectPeers.Heartbeat: %v, want context.Canceled", err)
	}
	if got := <-blk.seen; got != sampleCounts() {
		t.Fatalf("the owner was given %+v, want %+v", got, sampleCounts())
	}
}
