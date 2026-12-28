package settlelog

import (
	"context"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

func TestRecordOriginAttribute(t *testing.T) {
	if OriginAttr != "origin" {
		t.Fatalf("OriginAttr = %q, want origin", OriginAttr)
	}
	bubble.Test(t, func(t *testing.T) {
		f := newFakeLog(t, false)
		r, err := OpenRecords(f.client, f.topic, settings)
		if err != nil {
			t.Fatal(err)
		}
		defer r.Stop()

		if err := wait(t, r.PublishWithOrigin("gwa-with", FullRecord, "async_v1", []byte("one"))); err != nil {
			t.Fatal(err)
		}
		if err := wait(t, r.PublishWithOrigin("gwa-empty", FullRecord, "", []byte("two"))); err != nil {
			t.Fatal(err)
		}
		if err := wait(t, r.Publish("gwa-plain", FullRecord, []byte("three"))); err != nil {
			t.Fatal(err)
		}
		if err := wait(t, r.PublishWithOrigin("gwa-bad", FullRecord, "BAD", []byte("four"))); err != nil {
			t.Fatal(err)
		}

		wantAttrs := map[string]map[string]string{
			"gwa-with":  {"authorization": "gwa-with", "kind": "record", "origin": "async_v1"},
			"gwa-empty": {"authorization": "gwa-empty", "kind": "record"},
			"gwa-plain": {"authorization": "gwa-plain", "kind": "record"},
			"gwa-bad":   {"authorization": "gwa-bad", "kind": "record", "origin": "BAD"},
		}
		msgs := f.srv.Messages()
		if len(msgs) != len(wantAttrs) {
			t.Fatalf("got %d messages, want %d", len(msgs), len(wantAttrs))
		}
		for _, m := range msgs {
			auth := m.Attributes[AuthorizationAttr]
			if !reflect.DeepEqual(m.Attributes, wantAttrs[auth]) {
				t.Fatalf("%s: attributes %v, want %v", auth, m.Attributes, wantAttrs[auth])
			}
		}

		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute) // only if a message never comes
		defer cancel()
		var mu sync.Mutex
		got := map[string]string{}
		if err := SubscribeRecords(f.client, f.sub, -1).Receive(ctx, func(_ context.Context, d *RecordDelivery) {
			d.Ack()
			mu.Lock()
			got[d.Authorization] = d.Origin
			done := len(got) == len(wantAttrs)
			mu.Unlock()
			if done {
				cancel()
			}
		}); err != nil {
			t.Fatal(err)
		}
		wantDelivered := map[string]string{
			"gwa-with":  "async_v1",
			"gwa-empty": "",
			"gwa-plain": "",
			"gwa-bad":   "BAD",
		}
		if !reflect.DeepEqual(got, wantDelivered) {
			t.Fatalf("delivered origins %v, want %v", got, wantDelivered)
		}
	})
}
