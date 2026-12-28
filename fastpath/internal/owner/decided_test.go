package owner

import (
	"context"
	"reflect"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// TestAskingWhatWasDecidedDecidesNothing: a hold still open and one the lease
// never had have no outcome, and asking leaves the hold open and the log as it
// was; a decided one has the winner's outcome, as often as it is asked for.
func TestAskingWhatWasDecidedDecidesNothing(t *testing.T) {
	ctx := context.Background()
	f := newFixture(t, 1000, nil)
	auth := f.admit(t, 400, false)
	for _, asked := range []string{auth, "gwa-of-no-hold"} {
		if out, ok := f.lease.Decided(ctx, asked); ok || !reflect.DeepEqual(out, Outcome{}) {
			t.Fatalf("%s: %+v %v, want none", asked, out, ok)
		}
	}
	if got := f.log.records(t, "lease-1"); len(got) != 0 {
		t.Fatalf("asking wrote %d records", len(got))
	}
	want, err := f.lease.Settle(ctx, auth, 250, sum("d"))
	if err != nil || want.Kind != record.Settle || want.Charge != 250 {
		t.Fatalf("the settle after the question: %+v %v", want, err)
	}
	for range 2 {
		if out, ok := f.lease.Decided(ctx, auth); !ok || !reflect.DeepEqual(out, want) {
			t.Fatalf("a settled one: %+v %v, want %+v", out, ok, want)
		}
	}
	if got := f.log.records(t, "lease-1"); len(got) != 1 {
		t.Fatalf("%d records, want the settle's alone", len(got))
	}
	refunded := f.admit(t, 100, false)
	if _, err := f.lease.Refund(ctx, refunded); err != nil {
		t.Fatal(err)
	}
	if out, ok := f.lease.Decided(ctx, refunded); !ok || !reflect.DeepEqual(out, Outcome{Kind: record.Refund}) {
		t.Fatalf("a refunded one: %+v %v", out, ok)
	}
}

// TestADecisionIsToldOnceItsRecordIsAcknowledged: a decision whose record is not
// acknowledged may yet lose to what the drain log has, so who asks waits for
// the acknowledgement, and is told nothing if its own time ends first or if
// the acknowledgement comes past the cutoff.
func TestADecisionIsToldOnceItsRecordIsAcknowledged(t *testing.T) {
	for _, c := range []struct {
		name string
		past time.Duration
		ok   bool
	}{{"before the cutoff", 0, true}, {"past the cutoff", 59 * time.Second, false}} {
		t.Run(c.name, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				f := newFixture(t, 1000, nil)
				auth := f.admit(t, 100, false)
				f.log.hold()
				go func() { _, _ = f.lease.Settle(context.Background(), auth, 80, sum("d")) }()
				synctest.Wait()
				ended, end := context.WithCancel(context.Background())
				end()
				if out, ok := f.lease.Decided(ended, auth); ok {
					t.Fatalf("told before the record was acknowledged: %+v", out)
				}
				type told struct {
					out Outcome
					ok  bool
				}
				got := make(chan told, 1)
				go func() {
					out, ok := f.lease.Decided(context.Background(), auth)
					got <- told{out, ok}
				}()
				synctest.Wait()
				if len(got) != 0 {
					t.Fatalf("told before the record was acknowledged: %+v", <-got)
				}
				f.clock.advance(c.past)
				f.log.letGo()
				a := <-got
				if a.ok != c.ok || (c.ok && !reflect.DeepEqual(a.out, Outcome{Kind: record.Settle, Charge: 80, Digest: sum("d")})) {
					t.Fatalf("told %+v", a)
				}
			})
		})
	}
}
