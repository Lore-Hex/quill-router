package owner

import (
	"bytes"
	"context"
	"slices"
	"strings"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

func TestOwnerRecordOriginSwitch(t *testing.T) {
	ctx := context.Background()
	began := time.Date(2026, 10, 8, 12, 0, 1, 125_000_000, time.UTC)
	acked := time.Date(2026, 10, 8, 12, 0, 1, 375_000_000, time.UTC)
	digest := bytes.Repeat([]byte{0xab}, record.DigestSize)
	const digestB64 = "q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s="

	lastRaw := func(f *fixture) string {
		f.log.mu.Lock()
		defer f.log.mu.Unlock()
		all := f.log.stored["lease-1"]
		if len(all) == 0 {
			return ""
		}
		return string(all[len(all)-1])
	}

	origin := record.SettleOrigin{Origin: "async_v1", PublishBegan: began, PublishAcked: acked}

	for _, tc := range []struct {
		name     string
		recordOn bool
		want     string
	}{
		{
			name:     "direct_off",
			recordOn: false,
			want:     `{"v":1,"lease":"lease-1","epoch":3,"seq":1,"kind":"settle","a":"gwa-lease-1-1","est":100,"charge":40,"digest":"` + digestB64 + `"}`,
		},
		{
			name:     "direct_on",
			recordOn: true,
			want: `{"v":1,"lease":"lease-1","epoch":3,"seq":1,"kind":"settle","a":"gwa-lease-1-1","est":100,"charge":40,"digest":"` + digestB64 + `",` +
				`"origin":"async_v1","began":"2026-10-08T12:00:01.125Z","acked":"2026-10-08T12:00:01.375Z"}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newFixture(t, 1000, nil, func(c *Config) { c.RecordOrigin = tc.recordOn })
			a := f.admit(t, 100, false)
			if _, err := f.lease.SettleWith(ctx, a, 40, digest, origin); err != nil {
				t.Fatal(err)
			}
			if got := lastRaw(f); got != tc.want {
				t.Fatalf("got  %s\nwant %s", got, tc.want)
			}
		})
	}

	for _, tc := range []struct {
		name     string
		recordOn bool
		want     string
	}{
		{
			name:     "adopted_off",
			recordOn: false,
			want:     `{"v":1,"lease":"lease-1","epoch":3,"seq":1,"kind":"settle","a":"gwa-lease-1-1","est":100,"charge":40,"digest":"` + digestB64 + `","drain":"d1"}`,
		},
		{
			name:     "adopted_on",
			recordOn: true,
			want: `{"v":1,"lease":"lease-1","epoch":3,"seq":1,"kind":"settle","a":"gwa-lease-1-1","est":100,"charge":40,"digest":"` + digestB64 + `","drain":"d1",` +
				`"origin":"edge","began":"2026-10-08T12:00:01.125Z","acked":"2026-10-08T12:00:01.375Z"}`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f, sp, _ := adoptFixture(t, func(c *Config) { c.RecordOrigin = tc.recordOn })
			a := f.admit(t, 100, false)
			sp.appendRow("lease-1", store.DrainRow{
				AuthorizationID: a, RecordID: "d1", Kind: "settle", Charge: 40, Estimate: 100, Digest: digest,
				Origin:       spanner.NullString{StringVal: "edge", Valid: true},
				PublishBegan: spanner.NullTime{Time: began.In(time.FixedZone("UTC+2", 2*3600)), Valid: true},
				PublishAcked: spanner.NullTime{Time: acked.In(time.FixedZone("UTC-5", -5*3600)), Valid: true},
			}, start.Add(time.Second))
			renew(t, f)
			r := lastTerminal(t, f)
			raw, err := record.Encode(r)
			if err != nil {
				t.Fatal(err)
			}
			if string(raw) != tc.want {
				t.Fatalf("got  %s\nwant %s", raw, tc.want)
			}
		})
	}

	// What no writer could have stated is dropped, and the rows after it are
	// still read.
	t.Run("adopted_malformed", func(t *testing.T) {
		f, sp, _ := adoptFixture(t, func(c *Config) { c.RecordOrigin = true })
		bad, good := f.admit(t, 100, false), f.admit(t, 100, false)
		sp.appendRow("lease-1", store.DrainRow{
			AuthorizationID: bad, RecordID: "d1", Kind: "settle", Charge: 40, Estimate: 100, Digest: digest,
			Origin:       spanner.NullString{StringVal: "edge", Valid: true},
			PublishAcked: spanner.NullTime{Time: acked, Valid: true},
		}, start.Add(time.Second))
		sp.appendRow("lease-1", store.DrainRow{
			AuthorizationID: good, RecordID: "d2", Kind: "settle", Charge: 50, Estimate: 100, Digest: digest,
			Origin: spanner.NullString{StringVal: "edge", Valid: true},
		}, start.Add(2*time.Second))
		renew(t, f)
		f.log.mu.Lock()
		defer f.log.mu.Unlock()
		var got []string
		for _, raw := range f.log.stored["lease-1"] {
			if bytes.Contains(raw, []byte(`"kind":"settle"`)) {
				got = append(got, string(raw))
			}
		}
		want := []string{
			`{"v":1,"lease":"lease-1","epoch":3,"seq":1,"kind":"settle","a":"` + bad + `","est":100,"charge":40,"digest":"` + digestB64 + `","drain":"d1"}`,
			`{"v":1,"lease":"lease-1","epoch":3,"seq":2,"kind":"settle","a":"` + good + `","est":100,"charge":50,"digest":"` + digestB64 + `","drain":"d2","origin":"edge"}`,
		}
		if !slices.Equal(got, want) {
			t.Fatalf("got  %s\nwant %s", got, want)
		}
	})

	// Refund and reap carry no origin or interval even with RecordOrigin on,
	// and an adopted refund row carrying them does not forward them.
	f, sp, _ := adoptFixture(t, func(c *Config) { c.RecordOrigin = true })
	aRef := f.admit(t, 100, false)
	sp.appendRow("lease-1", store.DrainRow{
		AuthorizationID: aRef, RecordID: "dr1", Kind: "refund", Estimate: 100,
		Origin:       spanner.NullString{StringVal: "sync", Valid: true},
		PublishBegan: spanner.NullTime{Time: began, Valid: true},
		PublishAcked: spanner.NullTime{Time: acked, Valid: true},
	}, start.Add(time.Second))
	renew(t, f)
	if r := lastTerminal(t, f); r.Kind != record.Refund || r.Origin != "" || !r.PublishBegan.IsZero() || !r.PublishAcked.IsZero() {
		t.Fatalf("adopted refund carried origin: %+v", r)
	}

	aReap := f.admit(t, 100, true)
	if _, err := f.lease.Heartbeat(ctx, aReap, HeartbeatOf{
		GatewaySeq: 1, Hash: sum("h1"), Usage: 5, Running: 20, Basis: []byte("terms"),
	}); err != nil {
		t.Fatal(err)
	}
	f.clock.advance(2 * time.Minute)
	renewAndReap(t, f)
	if r := lastTerminal(t, f); r.Kind != record.Reap || r.Origin != "" || !r.PublishBegan.IsZero() || !r.PublishAcked.IsZero() {
		t.Fatalf("reap carried origin: %+v", r)
	}

	// Invalid origin or interval is rejected even with RecordOrigin off.
	fOff := newFixture(t, 1000, nil)
	aBad := fOff.admit(t, 100, false)
	plus2 := time.FixedZone("UTC+2", 2*3600)
	for name, bad := range map[string]record.SettleOrigin{
		"bad origin":    {Origin: "BAD"},
		"long origin":   {Origin: strings.Repeat("a", 33)},
		"only began":    {PublishBegan: began},
		"only acked":    {PublishAcked: acked},
		"acked < began": {PublishBegan: acked, PublishAcked: began},
		"non-UTC":       {PublishBegan: began.In(plus2), PublishAcked: acked},
	} {
		if _, err := fOff.lease.SettleWith(ctx, aBad, 10, digest, bad); err == nil {
			t.Errorf("%s: SettleWith succeeded, want error", name)
		}
	}
}
