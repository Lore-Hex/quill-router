package record

import (
	"bytes"
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestValidOrigin(t *testing.T) {
	for _, s := range []string{
		"a", "0", "_",
		"async_v1", "sync", "older", "drain", "edge",
		"future_route_9",
		strings.Repeat("a", 32),
	} {
		if !ValidOrigin(s) {
			t.Errorf("ValidOrigin(%q) = false, want true", s)
		}
	}
	for _, s := range []string{
		"",
		strings.Repeat("a", 33),
		"Sync",
		"SYNC",
		"async-v1",
		"async.v1",
		"async/v1",
		"async v1",
		"sync\n",
		"sync\x00",
		"caf\u00e9",
	} {
		if ValidOrigin(s) {
			t.Errorf("ValidOrigin(%q) = true, want false", s)
		}
	}
}

func TestSettleOriginRoundTripAndBytes(t *testing.T) {
	began := time.Date(2026, 10, 8, 12, 0, 0, 125_000_000, time.UTC)
	acked := time.Date(2026, 10, 8, 12, 0, 0, 375_000_000, time.UTC)

	base := one()[Settle]
	wantPlain := `{"v":1,"lease":"L0oJBwYFBAMCAQ0ODw4ODw","epoch":2,"seq":2,"kind":"settle","a":"gwa-1","est":500,` +
		`"charge":640,"sf":140,"digest":"q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s="}`
	gotPlain, err := Encode(base)
	if err != nil || string(gotPlain) != wantPlain {
		t.Fatalf("plain settle: %s %v, want %s", gotPlain, err, wantPlain)
	}

	full := base
	full.Origin, full.PublishBegan, full.PublishAcked = "async_v1", began, acked
	wantFull := `{"v":1,"lease":"L0oJBwYFBAMCAQ0ODw4ODw","epoch":2,"seq":2,"kind":"settle","a":"gwa-1","est":500,` +
		`"charge":640,"sf":140,"digest":"q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s=",` +
		`"origin":"async_v1","began":"2026-10-08T12:00:00.125Z","acked":"2026-10-08T12:00:00.375Z"}`
	gotFull, err := Encode(full)
	if err != nil || string(gotFull) != wantFull {
		t.Fatalf("full settle: %s %v, want %s", gotFull, err, wantFull)
	}
	decoded, err := Decode(gotFull)
	if err != nil || !reflect.DeepEqual(decoded, full) {
		t.Fatalf("decoded full settle: %+v %v, want %+v", decoded, err, full)
	}

	onlyOrigin := base
	onlyOrigin.Origin = "future_2"
	wantOrigin := `{"v":1,"lease":"L0oJBwYFBAMCAQ0ODw4ODw","epoch":2,"seq":2,"kind":"settle","a":"gwa-1","est":500,` +
		`"charge":640,"sf":140,"digest":"q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s=","origin":"future_2"}`
	gotOrigin, err := Encode(onlyOrigin)
	if err != nil || string(gotOrigin) != wantOrigin {
		t.Fatalf("origin-only settle: %s %v, want %s", gotOrigin, err, wantOrigin)
	}
	if d, err := Decode(gotOrigin); err != nil || !reflect.DeepEqual(d, onlyOrigin) {
		t.Fatalf("decoded origin-only: %+v %v", d, err)
	}

	onlyInterval := base
	onlyInterval.PublishBegan, onlyInterval.PublishAcked = began, began
	wantInterval := `{"v":1,"lease":"L0oJBwYFBAMCAQ0ODw4ODw","epoch":2,"seq":2,"kind":"settle","a":"gwa-1","est":500,` +
		`"charge":640,"sf":140,"digest":"q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s=",` +
		`"began":"2026-10-08T12:00:00.125Z","acked":"2026-10-08T12:00:00.125Z"}`
	gotInterval, err := Encode(onlyInterval)
	if err != nil || string(gotInterval) != wantInterval {
		t.Fatalf("interval-only settle: %s %v, want %s", gotInterval, err, wantInterval)
	}
	if d, err := Decode(gotInterval); err != nil || !reflect.DeepEqual(d, onlyInterval) {
		t.Fatalf("decoded interval-only: %+v %v", d, err)
	}
}

func TestSettleOriginRefusals(t *testing.T) {
	began := time.Date(2026, 10, 8, 12, 0, 0, 0, time.UTC)
	acked := time.Date(2026, 10, 8, 12, 0, 1, 0, time.UTC)
	plus2 := time.FixedZone("UTC+2", 2*3600)
	yearZero := time.Date(0, 12, 31, 0, 0, 0, 0, time.UTC)

	with := func(k Kind, f func(*Record)) Record {
		r := one()[k]
		f(&r)
		return r
	}
	cases := map[string]Record{
		"invalid origin uppercase": with(Settle, func(r *Record) { r.Origin = "Sync" }),
		"invalid origin hyphen":    with(Settle, func(r *Record) { r.Origin = "async-v1" }),
		"invalid origin too long":  with(Settle, func(r *Record) { r.Origin = strings.Repeat("a", 33) }),
		"only began":               with(Settle, func(r *Record) { r.PublishBegan = began }),
		"only acked":               with(Settle, func(r *Record) { r.PublishAcked = acked }),
		"acked before began":       with(Settle, func(r *Record) { r.PublishBegan, r.PublishAcked = acked, began }),
		"began non-UTC":            with(Settle, func(r *Record) { r.PublishBegan, r.PublishAcked = began.In(plus2), acked }),
		"acked non-UTC":            with(Settle, func(r *Record) { r.PublishBegan, r.PublishAcked = began, acked.In(plus2) }),
		"began year 0":             with(Settle, func(r *Record) { r.PublishBegan, r.PublishAcked = yearZero, acked }),
		"origin on refund":         with(Refund, func(r *Record) { r.Origin = "sync" }),
		"interval on refund":       with(Refund, func(r *Record) { r.PublishBegan, r.PublishAcked = began, acked }),
		"origin on reap":           with(Reap, func(r *Record) { r.Origin = "sync" }),
		"interval on reap":         with(Reap, func(r *Record) { r.PublishBegan, r.PublishAcked = began, acked }),
	}
	for kind := range one() {
		if kind == Settle {
			continue
		}
		cases["origin on "+string(kind)] = with(kind, func(r *Record) { r.Origin = "sync" })
		cases["began on "+string(kind)] = with(kind, func(r *Record) { r.PublishBegan = began })
		cases["acked on "+string(kind)] = with(kind, func(r *Record) { r.PublishAcked = acked })
	}
	for name, r := range cases {
		if _, err := Encode(r); err == nil {
			t.Errorf("%s: Encode succeeded, want error", name)
		}
		if raw, err := json.Marshal(r); err == nil {
			if _, err := Decode(raw); err == nil {
				t.Errorf("%s: Decode(%s) succeeded, want error", name, raw)
			}
		}
	}

	prefix := `{"v":1,"lease":"L0oJBwYFBAMCAQ0ODw4ODw","epoch":2,"seq":2,"kind":"settle","a":"gwa-1","est":500,` +
		`"charge":640,"sf":140,"digest":"q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s="`
	for name, suffix := range map[string]string{
		"empty origin":     `,"origin":""}`,
		"null origin":      `,"origin":null}`,
		"zero began":       `,"began":"0001-01-01T00:00:00Z","acked":"0001-01-01T00:00:00Z"}`,
		"null began":       `,"began":null,"acked":"2026-10-08T12:00:01Z"}`,
		"began +00:00":     `,"began":"2026-10-08T12:00:00+00:00","acked":"2026-10-08T12:00:01Z"}`,
		"acked +02:00":     `,"began":"2026-10-08T12:00:00Z","acked":"2026-10-08T14:00:01+02:00"}`,
		"wrong case":       `,"Origin":"sync"}`,
		"duplicate origin": `,"origin":"sync","origin":"sync"}`,
	} {
		raw := []byte(prefix + suffix)
		if _, err := Decode(raw); err == nil {
			t.Errorf("%s: Decode(%s) succeeded, want error", name, raw)
		}
	}
	if _, err := Encode(with(Settle, func(r *Record) {
		r.PublishBegan, r.PublishAcked = began.In(time.FixedZone("", 0)), acked
	})); err == nil {
		t.Error("began fixed zero offset: Encode succeeded, want error")
	}
	if !bytes.Equal(digest, bytes.Repeat([]byte{0xab}, DigestSize)) {
		t.Fatal("shared digest fixture mutated")
	}
}
