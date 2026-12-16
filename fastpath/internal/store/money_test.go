package store

import (
	"errors"
	"fmt"
	"math"
	"math/rand"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/Lore-Hex/quill-router/fastpath/internal/creditdebt"
)

func lease(donors ...donorMoney) leaseMoney {
	var m leaseMoney
	for _, d := range donors {
		m.Allocation += d.Allocation
		m.Consumed += d.Consumed
	}
	m.Donors = donors
	return m
}

func TestApplyMoneyBooksFirstDonorFirst(t *testing.T) {
	cases := []struct {
		name     string
		before   leaseMoney
		ops      []MoneyOp
		donors   []donorMoney
		shards   map[int64]shardMoney
		releases []creditRelease
		faults   []int64
		total    int64
	}{
		{"within the first donor", lease(donorMoney{0, 50, 0}, donorMoney{1, 20, 0}), []MoneyOp{Book(30, 0)},
			[]donorMoney{{0, 50, 30}, {1, 20, 0}}, map[int64]shardMoney{0: {-30, 30}}, nil, nil, 0},
		{"across donors", lease(donorMoney{0, 50, 40}, donorMoney{1, 20, 0}), []MoneyOp{Book(25, 0)},
			[]donorMoney{{0, 50, 50}, {1, 20, 15}}, map[int64]shardMoney{0: {-10, 10}, 1: {-15, 15}}, nil, nil, 0},
		{"the shortfall raised first", lease(donorMoney{0, 50, 50}, donorMoney{1, 20, 20}), []MoneyOp{Book(8, 8)},
			[]donorMoney{{0, 58, 58}, {1, 20, 20}}, map[int64]shardMoney{0: {0, 8}}, nil, nil, 8},
		{"a fault beyond every donor", lease(donorMoney{0, 10, 10}, donorMoney{1, 5, 3}), []MoneyOp{Book(6, 0)},
			[]donorMoney{{0, 10, 10}, {1, 5, 5}}, map[int64]shardMoney{0: {0, 4}, 1: {-2, 2}}, nil, []int64{4}, 0},
		{"a return from the last donor first", lease(donorMoney{0, 50, 10}, donorMoney{1, 20, 5}), []MoneyOp{Return(25)},
			[]donorMoney{{0, 40, 10}, {1, 5, 5}}, map[int64]shardMoney{}, []creditRelease{{1, 15}, {0, 10}}, nil, 0},
		{"a booking after a return", lease(donorMoney{0, 30, 0}), []MoneyOp{Return(20), Book(15, 5)},
			[]donorMoney{{0, 15, 15}}, map[int64]shardMoney{0: {5 - 15, 15}}, []creditRelease{{0, 20}}, nil, 5},
		{"a lower total raises nothing", leaseMoney{Allocation: 30, ShortfallTotal: 7, Donors: []donorMoney{{0, 30, 0}}},
			[]MoneyOp{Book(5, 3)}, []donorMoney{{0, 30, 5}}, map[int64]shardMoney{0: {-5, 5}}, nil, nil, 7},
	}
	for _, c := range cases {
		got, err := applyMoney(c.before, c.ops)
		if err != nil {
			t.Errorf("%s: %v", c.name, err)
			continue
		}
		if !reflect.DeepEqual(got.After.Donors, c.donors) || !reflect.DeepEqual(got.Shards, c.shards) ||
			!reflect.DeepEqual(got.Releases, c.releases) || !reflect.DeepEqual(got.Faults, c.faults) ||
			got.After.ShortfallTotal != c.total {
			t.Errorf("%s: got %+v", c.name, got)
		}
		// The lease's totals are its donors' sums, and its accounting holds.
		var allocation, consumed int64
		for _, d := range got.After.Donors {
			allocation += d.Allocation
			consumed += d.Consumed
		}
		a := got.After
		if a.Allocation != allocation || a.Consumed != consumed ||
			a.Allocation-c.before.Allocation != (a.ShortfallTotal-c.before.ShortfallTotal)-(a.Returned-c.before.Returned) {
			t.Errorf("%s: totals %+v, donors' %d and %d", c.name, a, allocation, consumed)
		}
	}
}

func TestApplyMoneyRefusesWhatIsNoRecord(t *testing.T) {
	for name, ops := range map[string][]MoneyOp{
		"a negative charge":            {Book(-1, 0)},
		"a negative total":             {Book(1, -1)},
		"a negative return":            {Return(-1)},
		"more returned than is held":   {Return(41)},
		"a return of what is consumed": {Book(30, 0), Return(11)},
	} {
		if _, err := applyMoney(lease(donorMoney{0, 40, 0}), ops); err == nil {
			t.Errorf("%s is applied", name)
		}
	}
	if _, err := applyMoney(leaseMoney{}, []MoneyOp{Book(1, 0)}); err == nil {
		t.Error("a lease without donors is booked")
	}
}

// TestApplyMoneyRefusesSumsPastInt64: a sum that would pass int64's range
// is an error, never a figure that wrapped.
func TestApplyMoneyRefusesSumsPastInt64(t *testing.T) {
	for name, c := range map[string]struct {
		before leaseMoney
		ops    []MoneyOp
	}{
		"a shard's usage":               {lease(donorMoney{0, 30, 0}), []MoneyOp{Book(math.MaxInt64, 0), Book(1, 0)}},
		"the lease's faults":            {lease(donorMoney{0, 30, 0}), []MoneyOp{Book(math.MaxInt64, 0), Book(200, 0)}},
		"a rise":                        {lease(donorMoney{0, 30, 0}), []MoneyOp{Book(0, math.MaxInt64)}},
		"what is returned":              {leaseMoney{Allocation: 30, Returned: math.MaxInt64, Donors: []donorMoney{{0, 30, 0}}}, []MoneyOp{Return(1)}},
		"a rise past a full allocation": {lease(donorMoney{0, math.MaxInt64, 0}), []MoneyOp{Book(math.MaxInt64, 0), Book(0, math.MaxInt64)}},
	} {
		if got, err := applyMoney(c.before, c.ops); !errors.Is(err, errMoneyRange) {
			t.Errorf("%s: %+v %v", name, got, err)
		}
	}
}

// TestApplyMoneyKeepsItsAccountsOnRandomRecords: on random leases and
// records, every donor keeps 0 <= consumed <= allocation, the lease's totals
// are its donors' sums, the allocation moves only by shortfall rises and
// returns, and the credit shards' changes add up to the lease's.
func TestApplyMoneyKeepsItsAccountsOnRandomRecords(t *testing.T) {
	rng := rand.New(rand.NewSource(1587))
	for range 5000 {
		var before leaseMoney
		for shard := range 1 + rng.Intn(3) {
			a := rng.Int63n(50)
			d := donorMoney{Shard: int64(shard), Allocation: a, Consumed: rng.Int63n(a + 1)}
			before.Donors = append(before.Donors, d)
			before.Allocation += d.Allocation
			before.Consumed += d.Consumed
		}
		before.ShortfallTotal = rng.Int63n(10)
		var ops []MoneyOp
		for range rng.Intn(6) {
			if rng.Intn(3) == 0 {
				ops = append(ops, Return(rng.Int63n(5)))
			} else {
				ops = append(ops, Book(rng.Int63n(30), rng.Int63n(20)))
			}
		}
		eff, err := applyMoney(before, ops)
		if err != nil {
			continue // a return of more than is held
		}
		a := eff.After
		var allocation, consumed, reservedDelta, usageDelta, released, faults int64
		for _, d := range a.Donors {
			if d.Consumed < 0 || d.Consumed > d.Allocation {
				t.Fatalf("donor %+v after %v on %+v", d, ops, before)
			}
			allocation += d.Allocation
			consumed += d.Consumed
		}
		for _, sm := range eff.Shards {
			reservedDelta += sm.Reserved
			usageDelta += sm.Usage
		}
		for _, r := range eff.Releases {
			released += r.Amount
		}
		for _, f := range eff.Faults {
			faults += f
		}
		rises := a.ShortfallTotal - before.ShortfallTotal
		booked := a.Consumed - before.Consumed
		if a.Allocation != allocation || a.Consumed != consumed ||
			a.Allocation-before.Allocation != rises-(a.Returned-before.Returned) ||
			reservedDelta != rises-booked || usageDelta != booked+faults || released != a.Returned-before.Returned ||
			a.FaultUsage-before.FaultUsage != faults {
			t.Fatalf("the accounts after %v on %+v: %+v", ops, before, eff)
		}
	}
}

// TestACheckpointReturnsThenAudits: a checkpoint's return comes from the
// last donor first; one past what the lease holds returns nothing and is
// the checkpoint's fault; then the allocation less the consumption booked
// must cover its open holds, or that is its fault. The first fault stands.
func TestACheckpointReturnsThenAudits(t *testing.T) {
	cases := []struct {
		name     string
		ops      []MoneyOp
		alloc    int64
		releases []creditRelease
		fault    int64
	}{
		{"covered", []MoneyOp{Book(150, 0), Checkpoint(2, 0, 50)}, 200, nil, 0},
		{"short of its holds", []MoneyOp{Book(150, 0), Checkpoint(2, 0, 51)}, 200, nil, 2},
		{"covered once the shortfall is raised", []MoneyOp{Book(150, 1), Checkpoint(2, 0, 51)}, 201, nil, 0},
		{"a return, then the audit", []MoneyOp{Checkpoint(1, 120, 80)}, 80,
			[]creditRelease{{1, 100}, {0, 20}}, 0},
		{"a return its holds needed", []MoneyOp{Checkpoint(1, 121, 80)}, 79,
			[]creditRelease{{1, 100}, {0, 21}}, 1},
		{"a return past what the lease holds", []MoneyOp{Book(10, 0), Checkpoint(3, 191, 0)}, 200, nil, 3},
		{"the first fault stands", []MoneyOp{Checkpoint(4, 0, 201), Book(1, 0), Checkpoint(6, 0, 300)}, 200, nil, 4},
	}
	for _, c := range cases {
		got, err := applyMoney(lease(donorMoney{0, 100, 0}, donorMoney{1, 100, 0}), c.ops)
		if err != nil || got.After.Allocation != c.alloc || !reflect.DeepEqual(got.Releases, c.releases) ||
			got.AuditFault != c.fault {
			t.Errorf("%s: allocation %d, releases %v, fault %d, %v", c.name, got.After.Allocation, got.Releases,
				got.AuditFault, err)
		}
	}
	for _, op := range []MoneyOp{Checkpoint(0, 0, 1), Checkpoint(1, -1, 0), Checkpoint(1, 0, -1)} {
		if _, err := applyMoney(lease(donorMoney{0, 100, 0}), []MoneyOp{op}); err == nil {
			t.Errorf("a checkpoint %+v", op)
		}
	}
}

func donorsOfCount(n int, alloc int64) []donorMoney {
	out := make([]donorMoney, n)
	for i := range out {
		out[i] = donorMoney{Shard: int64(i), Allocation: alloc}
	}
	return out
}

func TestClassifyMoneyOpAndMixedFlags(t *testing.T) {
	cases := []struct {
		name      string
		op        MoneyOp
		wantRet   bool
		wantBook  bool
		validFlag bool
	}{
		{"check+book return wins", MoneyOp{Check: true, Book: true, Seq: 1, Amount: 64, Charge: 10, ShortfallTotal: 5}, true, false, false},
		{"check+book zero amount", MoneyOp{Check: true, Book: true, Seq: 1, Charge: 10, ShortfallTotal: 5}, false, false, false},
		{"check positive return with ignored fields", MoneyOp{Check: true, Seq: 1, Amount: 7, Charge: 99, ShortfallTotal: -5}, true, false, true},
		{"check zero return with open sum and ignored fields", MoneyOp{Check: true, Seq: 1, Amount: 0, OpenSum: 50, Charge: 99, ShortfallTotal: 12}, false, false, true},
		{"book charge with ignored amount", MoneyOp{Book: true, Charge: 5, Amount: 99, Seq: -1, OpenSum: -2}, false, true, true},
		{"book shortfall with ignored amount", MoneyOp{Book: true, ShortfallTotal: 5, Amount: 99}, false, true, true},
		{"book zero with ignored amount", MoneyOp{Book: true, Amount: 99}, false, false, true},
		{"return positive with ignored fields", MoneyOp{Amount: 3, Charge: -7, ShortfallTotal: 11, Seq: -2, OpenSum: -3}, true, false, true},
		{"return zero with ignored fields", MoneyOp{Charge: 7, ShortfallTotal: 11, Seq: 5, OpenSum: 100}, false, false, true},
	}
	ref := LeaseRef{Workspace: "ws", LeaseID: "l"}
	for _, c := range cases {
		gotRet, gotBook := ClassifyMoneyOp(c.op)
		if gotRet != c.wantRet || gotBook != c.wantBook {
			t.Errorf("%s: ClassifyMoneyOp = (%v, %v), want (%v, %v)", c.name, gotRet, gotBook, c.wantRet, c.wantBook)
		}
		err := (CommitRequest{Ref: ref, Money: []MoneyOp{c.op}}).validate()
		if c.validFlag && err != nil {
			t.Errorf("%s: validate rejected accepted shape: %v", c.name, err)
		}
		if !c.validFlag {
			assertLocalSentinel(t, c.name, err, errInvalidCommit)
		}
	}

	// Regression: unvalidated mixed Check && Book op over 64 donors follows
	// Check-over-Book precedence across ClassifyMoneyOp, applyMoney, and WriteMutations.
	mixed := MoneyOp{Check: true, Book: true, Seq: 1, Amount: MaxCreditShards, Charge: 500, ShortfallTotal: 500}
	isRet, isBook := ClassifyMoneyOp(mixed)
	if !isRet || isBook {
		t.Fatalf("mixed 64-donor op classified as (%v, %v), want (true, false)", isRet, isBook)
	}
	eff, err := applyMoney(lease(donorsOfCount(MaxCreditShards, 1)...), []MoneyOp{mixed})
	if err != nil {
		t.Fatalf("applyMoney mixed 64-donor op: %v", err)
	}
	if len(eff.Releases) != MaxCreditShards || eff.ExecutedReturns != 1 || len(eff.Shards) != 0 || eff.AuditFault != 0 {
		t.Fatalf("unexpected mixed 64-donor effect: releases=%d executed=%d shards=%v fault=%d",
			len(eff.Releases), eff.ExecutedReturns, eff.Shards, eff.AuditFault)
	}
	req := CommitRequest{Ref: ref, Money: []MoneyOp{mixed}}
	wantMut := LeaseBaseWriteMutations + 384 + 33 + 4895
	if got := req.WriteMutations(); got != wantMut {
		t.Fatalf("WriteMutations = %d, want %d", got, wantMut)
	}
	actualMut := LeaseBaseWriteMutations + MaxCreditShards*6 + MaxCreditShards*11
	if actualMut > wantMut {
		t.Fatalf("actual mutations %d exceeded estimate %d", actualMut, wantMut)
	}

	// Accepted zero-effect ops with nonzero ignored fields write nothing.
	base := lease(donorMoney{0, 50, 10})
	zeroOps := []MoneyOp{
		{Check: true, Seq: 1, Amount: 0, OpenSum: 99, Charge: 50, ShortfallTotal: 50},
		{Book: true, Charge: 0, ShortfallTotal: 0, Amount: 50, Seq: 2, OpenSum: 99},
		{Amount: 0, Charge: 50, ShortfallTotal: 50, Seq: 3, OpenSum: 99},
	}
	eff, err = applyMoney(base, zeroOps)
	if err != nil {
		t.Fatalf("zero-effect ops: %v", err)
	}
	if len(eff.Shards) != 0 || len(eff.Releases) != 0 || eff.ExecutedReturns != 0 ||
		!slices.Equal(eff.After.Donors, base.Donors) || eff.AuditFault != 1 {
		t.Fatalf("zero-effect ops changed money: %+v", eff)
	}
}

func TestApplyMoneyExecutedReturns(t *testing.T) {
	five := []MoneyOp{
		Return(1),
		Checkpoint(1, 2, 0),
		Return(3),
		Checkpoint(2, 4, 10_000), // executes return before failing OpenSum audit
		Return(5),
	}
	eff, err := applyMoney(lease(donorMoney{0, 100, 0}), five)
	if err != nil || eff.ExecutedReturns != 5 || eff.AuditFault != 2 {
		t.Fatalf("five effective returns: executed=%d fault=%d err=%v", eff.ExecutedReturns, eff.AuditFault, err)
	}
	eff, err = applyMoney(lease(donorMoney{0, 100, 0}), five[:4])
	if err != nil || eff.ExecutedReturns != 4 {
		t.Fatalf("four effective returns: executed=%d err=%v", eff.ExecutedReturns, err)
	}

	// Five rejected checkpoint returns execute 0 returns while WriteMutations
	// still conservatively counts all 5.
	rejected := []MoneyOp{
		Checkpoint(1, 11, 0),
		Checkpoint(2, 12, 0),
		Checkpoint(3, 13, 0),
		Checkpoint(4, 14, 0),
		Checkpoint(5, 15, 0),
	}
	eff, err = applyMoney(lease(donorMoney{0, 10, 0}), rejected)
	if err != nil || eff.ExecutedReturns != 0 || len(eff.Releases) != 0 || eff.AuditFault != 1 {
		t.Fatalf("five rejected checkpoints: executed=%d releases=%d fault=%d err=%v",
			eff.ExecutedReturns, len(eff.Releases), eff.AuditFault, err)
	}
	wantMut := LeaseBaseWriteMutations + 384 + 33*5 + 4895
	if got := (CommitRequest{Ref: LeaseRef{"w", "l"}, Money: rejected}).WriteMutations(); got != wantMut {
		t.Fatalf("rejected checkpoints WriteMutations = %d, want %d", got, wantMut)
	}

	// One return spanning 3 or 64 donors still counts as 1 executed return.
	for _, n := range []int{3, MaxCreditShards} {
		for _, op := range []MoneyOp{Return(int64(n)), Checkpoint(1, int64(n), 0)} {
			eff, err := applyMoney(lease(donorsOfCount(n, 1)...), []MoneyOp{op})
			if err != nil || len(eff.Releases) != n || eff.ExecutedReturns != 1 {
				t.Fatalf("n=%d op=%+v: releases=%d executed=%d err=%v", n, op, len(eff.Releases), eff.ExecutedReturns, err)
			}
		}
	}

	// Zero-amount return and zero-amount checkpoint count as 0.
	eff, err = applyMoney(lease(donorMoney{0, 10, 0}), []MoneyOp{Return(0), Checkpoint(1, 0, 5), Checkpoint(2, 0, 20), Book(5, 0)})
	if err != nil || eff.ExecutedReturns != 0 {
		t.Fatalf("zero returns: executed=%d err=%v", eff.ExecutedReturns, err)
	}
}

func TestApplyMoneyLocalErrorWrapping(t *testing.T) {
	cases := []struct {
		name     string
		before   leaseMoney
		ops      []MoneyOp
		sentinel error
	}{
		{"no donors", leaseMoney{}, []MoneyOp{Book(1, 0)}, errCommitMoney},
		{"checkpoint seq 0", lease(donorMoney{0, 10, 0}), []MoneyOp{Checkpoint(0, 0, 0)}, errCommitMoney},
		{"checkpoint negative return", lease(donorMoney{0, 10, 0}), []MoneyOp{Checkpoint(1, -1, 0)}, errCommitMoney},
		{"checkpoint negative open sum", lease(donorMoney{0, 10, 0}), []MoneyOp{Checkpoint(1, 0, -1)}, errCommitMoney},
		{"negative return", lease(donorMoney{0, 10, 0}), []MoneyOp{Return(-1)}, errCommitMoney},
		{"return past lease room", lease(donorMoney{0, 10, 0}), []MoneyOp{Return(11)}, errCommitMoney},
		{"negative charge", lease(donorMoney{0, 10, 0}), []MoneyOp{Book(-1, 0)}, errCommitMoney},
		{"negative shortfall", lease(donorMoney{0, 10, 0}), []MoneyOp{Book(0, -1)}, errCommitMoney},
		{"checkpoint return past donors room", leaseMoney{Allocation: 100, Donors: []donorMoney{{0, 10, 0}}}, []MoneyOp{Checkpoint(1, 50, 0)}, errCommitMoney},
		{"usage overflow", lease(donorMoney{0, 30, 0}), []MoneyOp{Book(math.MaxInt64, 0), Book(1, 0)}, errMoneyRange},
		{"rise overflow", lease(donorMoney{0, 30, 0}), []MoneyOp{Book(0, math.MaxInt64)}, errMoneyRange},
		{"return overflow", leaseMoney{Allocation: 30, Returned: math.MaxInt64, Donors: []donorMoney{{0, 30, 0}}}, []MoneyOp{Return(1)}, errMoneyRange},
		{"checkpoint returned overflow", leaseMoney{Allocation: 30, Returned: math.MaxInt64, Donors: []donorMoney{{0, 30, 0}}}, []MoneyOp{Checkpoint(1, 1, 0)}, errMoneyRange},
	}
	for _, c := range cases {
		_, err := applyMoney(c.before, c.ops)
		assertLocalSentinel(t, c.name, err, c.sentinel)
	}
}

func assertLocalSentinel(t *testing.T, name string, err, sentinel error) {
	t.Helper()
	if err == nil {
		t.Fatalf("%s: got nil error, want LocalError wrapping %v", name, sentinel)
	}
	for label, candidate := range map[string]error{"bare": err, "wrapped": fmt.Errorf("outer: %w", err)} {
		var local LocalError
		if !errors.As(candidate, &local) {
			t.Errorf("%s (%s): %v does not match LocalError", name, label, candidate)
		}
		if !errors.Is(candidate, sentinel) {
			t.Errorf("%s (%s): %v does not match %v", name, label, candidate, sentinel)
		}
	}
}

func TestApplyMoneyAccountingBoundRandomDomain(t *testing.T) {
	rng := rand.New(rand.NewSource(20261215))
	ref := LeaseRef{Workspace: "ws-random", LeaseID: "lease-random"}
	var succeeded, rejectedExcess int
	for trial := range 3000 {
		numShards := 1 + rng.Intn(MaxCreditShards)
		numDonors := 1 + rng.Intn(numShards)
		var before leaseMoney
		reserved := make([]int64, numShards)
		for shard := range numDonors {
			alloc := rng.Int63n(40)
			consumed := rng.Int63n(alloc + 1)
			before.Donors = append(before.Donors, donorMoney{Shard: int64(shard), Allocation: alloc, Consumed: consumed})
			before.Allocation += alloc
			before.Consumed += consumed
			reserved[shard] = alloc - consumed
		}
		before.ShortfallTotal = rng.Int63n(15)
		headroom := make([]int64, numShards)
		marks := make([]bool, numShards)
		startMarked := rng.Intn(2) == 0
		for s := range numShards {
			if startMarked {
				headroom[s] = rng.Int63n(120) - 90
			} else {
				headroom[s] = rng.Int63n(100) - 20
			}
			marks[s] = startMarked
		}
		var ops []MoneyOp
		hasBookWrite := false
		returnOps := 0
		nOps := rng.Intn(16)
		for i := range nOps {
			var op MoneyOp
			switch rng.Intn(3) {
			case 0: // Checkpoint (Check=true, Book=false) with arbitrary ignored fields
				amt := int64(0)
				if rng.Intn(3) != 0 {
					amt = rng.Int63n(200)
				}
				op = MoneyOp{
					Check:          true,
					Seq:            int64(i + 1),
					Amount:         amt,
					OpenSum:        rng.Int63n(200),
					Charge:         rng.Int63n(200) - 100,
					ShortfallTotal: rng.Int63n(200) - 100,
				}
			case 1: // Book (Check=false, Book=true) with arbitrary ignored fields
				var ch, sf int64
				if rng.Intn(4) != 0 {
					ch = rng.Int63n(60)
				}
				if rng.Intn(4) != 0 {
					sf = rng.Int63n(40)
				}
				op = MoneyOp{
					Book:           true,
					Charge:         ch,
					ShortfallTotal: sf,
					Amount:         rng.Int63n(200) - 100,
					Seq:            rng.Int63n(20) - 10,
					OpenSum:        rng.Int63n(200) - 100,
				}
			case 2: // Plain Return (Check=false, Book=false) with arbitrary ignored fields
				amt := int64(0)
				if rng.Intn(3) != 0 {
					amt = rng.Int63n(100)
				}
				op = MoneyOp{
					Amount:         amt,
					Charge:         rng.Int63n(200) - 100,
					ShortfallTotal: rng.Int63n(200) - 100,
					Seq:            rng.Int63n(20) - 10,
					OpenSum:        rng.Int63n(200) - 100,
				}
			}
			ops = append(ops, op)
			isRet, isBook := ClassifyMoneyOp(op)
			if isRet {
				returnOps++
			}
			if isBook {
				hasBookWrite = true
			}
		}
		req := CommitRequest{Ref: ref, Money: ops}
		if err := req.validate(); err != nil {
			t.Fatalf("trial %d: valid domain rejected: %v", trial, err)
		}
		// Independently predict the sole valid-domain rejection: a plain Return
		// exceeding remaining lease room (allocation - consumed).
		simAlloc, simConsumed, simShortfall := before.Allocation, before.Consumed, before.ShortfallTotal
		var wantExcess bool
		var wantExcessAmt, wantExcessOver int64
		for _, op := range ops {
			switch {
			case op.Check:
				if op.Amount > 0 && op.Amount <= simAlloc-simConsumed {
					simAlloc -= op.Amount
				}
			case !op.Book:
				if op.Amount > simAlloc-simConsumed {
					wantExcess = true
					wantExcessAmt = op.Amount
					wantExcessOver = op.Amount - (simAlloc - simConsumed)
				} else {
					simAlloc -= op.Amount
				}
			default:
				if op.ShortfallTotal > simShortfall {
					simAlloc += op.ShortfallTotal - simShortfall
					simShortfall = op.ShortfallTotal
				}
				simConsumed += min(simAlloc-simConsumed, op.Charge)
			}
			if wantExcess {
				break
			}
		}
		eff, err := applyMoney(before, ops)
		if wantExcess {
			assertLocalSentinel(t, fmt.Sprintf("trial %d excessive plain return", trial), err, errCommitMoney)
			wantMsg := fmt.Sprintf("a return of %d is %d more than the lease holds", wantExcessAmt, wantExcessOver)
			if !strings.Contains(err.Error(), wantMsg) {
				t.Fatalf("trial %d: err = %q, want substring %q", trial, err.Error(), wantMsg)
			}
			rejectedExcess++
			continue
		}
		if err != nil {
			t.Fatalf("trial %d: unexpected applyMoney error: %v (ops=%+v)", trial, err, ops)
		}
		if eff.After.Allocation != simAlloc || eff.After.Consumed != simConsumed || eff.After.ShortfallTotal != simShortfall {
			t.Fatalf("trial %d: after=(%d,%d,%d) want=(%d,%d,%d)",
				trial, eff.After.Allocation, eff.After.Consumed, eff.After.ShortfallTotal, simAlloc, simConsumed, simShortfall)
		}
		succeeded++
		r := len(eff.Releases)
		if returnOps == 0 && (r != 0 || eff.ExecutedReturns != 0) {
			t.Fatalf("trial %d: returnOps=0 but releases=%d executed=%d", trial, r, eff.ExecutedReturns)
		}
		if returnOps >= 1 && r > returnOps+MaxCreditShards-1 {
			t.Fatalf("trial %d: releases=%d > returnOps+63=%d", trial, r, returnOps+MaxCreditShards-1)
		}
		if eff.ExecutedReturns > returnOps {
			t.Fatalf("trial %d: executed=%d > returnOps=%d", trial, eff.ExecutedReturns, returnOps)
		}
		if !hasBookWrite {
			for shard, sm := range eff.Shards {
				if sm != (shardMoney{}) {
					t.Fatalf("trial %d: !hasBookWrite yet shard %d delta %+v", trial, shard, sm)
				}
			}
		}
		changedDonors := 0
		for i, d := range eff.After.Donors {
			if d.Consumed < 0 || d.Consumed > d.Allocation {
				t.Fatalf("trial %d: donor %+v invalid", trial, d)
			}
			if d != before.Donors[i] {
				changedDonors++
			}
		}
		if !hasBookWrite && returnOps == 0 && changedDonors != 0 {
			t.Fatalf("trial %d: zero-effect ops changed %d donors", trial, changedDonors)
		}

		// Simulate settleCreditRows and count exact row updates and mark sweeps.
		aggRows := 0
		negative := false
		for shard, sm := range eff.Shards {
			if sm == (shardMoney{}) {
				continue
			}
			reserved[shard] += sm.Reserved
			headroom[shard] -= sm.Reserved + sm.Usage
			aggRows++
			negative = negative || headroom[shard] < 0
		}
		squareRows := 0
		if negative {
			sq, err := creditdebt.Square(headroom)
			if err != nil {
				t.Fatalf("trial %d: Square: %v", trial, err)
			}
			deltas, err := creditdebt.CreditDeltas(headroom, sq.Headroom)
			if err != nil {
				t.Fatalf("trial %d: CreditDeltas: %v", trial, err)
			}
			for _, d := range deltas {
				if d != 0 {
					squareRows++
				}
			}
			headroom = sq.Headroom
			if slices.Contains(marks, !sq.Marked) {
				squareRows += len(marks)
				for i := range marks {
					marks[i] = sq.Marked
				}
			}
		}
		releaseRows := 0
		releaseSweeps := 0
		for _, rel := range eff.Releases {
			reserved[rel.Shard] -= rel.Amount
			headroom[rel.Shard] += rel.Amount
			releaseRows++
			hasNeg := false
			for _, h := range headroom {
				hasNeg = hasNeg || h < 0
			}
			if !slices.Contains(marks, true) && !hasNeg {
				continue
			}
			without := slices.Clone(headroom)
			without[rel.Shard] -= rel.Amount
			in, err := creditdebt.TakeInflow(without, rel.Amount)
			if err != nil {
				t.Fatalf("trial %d: TakeInflow: %v", trial, err)
			}
			after := slices.Clone(in.Headroom)
			after[rel.Shard] += in.Left
			deltas, err := creditdebt.CreditDeltas(headroom, after)
			if err != nil {
				t.Fatalf("trial %d: CreditDeltas: %v", trial, err)
			}
			for _, d := range deltas {
				if d != 0 {
					releaseRows++
				}
			}
			headroom = after
			if slices.Contains(marks, !in.Marked) {
				releaseSweeps++
				releaseRows += len(marks)
				for i := range marks {
					marks[i] = in.Marked
				}
			}
		}
		if releaseRows > 3*r+256 {
			t.Fatalf("trial %d: releaseRows=%d > 3*R+256=%d (R=%d)", trial, releaseRows, 3*r+256, r)
		}
		if releaseSweeps > 2 {
			t.Fatalf("trial %d: releaseSweeps=%d > 2", trial, releaseSweeps)
		}
		actualMut := LeaseBaseWriteMutations + changedDonors*6 + aggRows*12 + squareRows*11 + releaseRows*11
		if estMut := req.WriteMutations(); actualMut > estMut {
			t.Fatalf("trial %d: actualMut=%d > WriteMutations=%d", trial, actualMut, estMut)
		}
	}
	if succeeded < 500 || rejectedExcess < 100 {
		t.Fatalf("unexpected trial split: succeeded=%d rejectedExcess=%d", succeeded, rejectedExcess)
	}
}
