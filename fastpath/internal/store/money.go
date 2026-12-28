package store

import (
	"errors"
	"fmt"
)

// errCommitMoney marks a per-lease money operation rejected by applyMoney or
// returned. Call sites wrap it in LocalError.
var errCommitMoney = errors.New("store: invalid commit money")

// errMoneyRange refuses a commit whose money would pass int64's range. No
// lease's real figures come near it, and a sum that wrapped would read as
// credit (§4.7), so the whole commit is refused instead.
var errMoneyRange = errors.New("store: a commit's money passes int64's range")

// plus is a + b, or errMoneyRange where that passes int64's range.
func plus(a, b int64) (int64, error) {
	c := a + b
	if (c > a) != (b > 0) {
		return 0, errMoneyRange
	}
	return c, nil
}

// MoneyOp is one money record an auditor's commit applies, in the lease's
// log order: a terminal's booking, a return of allocation, or a
// checkpoint's.
type MoneyOp struct {
	// Book is a booking of Charge, after the stored shortfall total is
	// raised to ShortfallTotal, the total the terminal's record carries.
	Book           bool
	Charge         int64
	ShortfallTotal int64
	// Amount is a return's, or a checkpoint's return.
	Amount int64
	// Check is a checkpoint's (§4.2), its sequence number Seq: its return
	// of Amount, then its audit, that the allocation less the consumption
	// booked covers OpenSum, its owner's open holds. A return past what the
	// lease holds, or holds it does not cover, is the checkpoint's fault.
	Check   bool
	Seq     int64
	OpenSum int64
}

// Book is a terminal's booking: its charge, and the shortfall total its
// record carries.
func Book(charge, shortfallTotal int64) MoneyOp {
	return MoneyOp{Book: true, Charge: charge, ShortfallTotal: shortfallTotal}
}

// Return is a return of amount of a lease's allocation.
func Return(amount int64) MoneyOp {
	return MoneyOp{Amount: amount}
}

// Checkpoint is a checkpoint's money: its return, and the open holds its
// audit must find covered.
func Checkpoint(seq, ret, openSum int64) MoneyOp {
	return MoneyOp{Check: true, Seq: seq, Amount: ret, OpenSum: openSum}
}

// ClassifyMoneyOp classifies a money operation for the commit-size estimator,
// applyMoney, and the auditor's incremental counters so they cannot drift.
// Check takes precedence over Book even on an unvalidated struct;
// CommitRequest.validate rejects ops with both flags set.
func ClassifyMoneyOp(op MoneyOp) (isReturn, isBooking bool) {
	isReturn = (op.Check || !op.Book) && op.Amount > 0
	isBooking = !op.Check && op.Book && (op.Charge > 0 || op.ShortfallTotal > 0)
	return isReturn, isBooking
}

// donorMoney is a donor's allocation and what is booked against it.
type donorMoney struct {
	Shard      int64
	Allocation int64
	Consumed   int64
}

// leaseMoney is a lease's money as a commit reads it: the row's totals, and
// its donors in ascending shard order.
type leaseMoney struct {
	Allocation     int64
	Consumed       int64
	ShortfallTotal int64
	Returned       int64
	FaultUsage     int64
	Donors         []donorMoney
}

// shardMoney is a change to a credit row: of its reservation and its usage.
type shardMoney struct {
	Reserved int64
	Usage    int64
}

// creditRelease is a return's money, freed on a donor's credit shard.
type creditRelease struct {
	Shard  int64
	Amount int64
}

// moneyEffect is what a commit's money records do: the lease after, each
// credit shard's change, the returns to release, in order, each fault, the
// part of a booking beyond the allocation, the sequence number of the first
// checkpoint whose audit failed, or 0, and how many operations actually
// emitted at least one credit release.
type moneyEffect struct {
	After           leaseMoney
	Shards          map[int64]shardMoney
	Releases        []creditRelease
	Faults          []int64
	AuditFault      int64
	ExecutedReturns int
}

// applyMoney runs a commit's money records against the lease as the commit
// read it, in log order (§4.2, §4.7):
//
//   - A booking first raises the stored shortfall total to its record's, the
//     larger of the two, and adds what it rose by to the allocation and to
//     the first donor's, which reserves it on that donor's shard. It then
//     books the charge first donor first, each donor up to its room, as a
//     matched booking: the shard's reservation goes down and its usage up by
//     the same amount. What no donor has room for is a fault, booked as usage
//     on the first donor's shard.
//   - A return takes allocation from the last donor first, never below what
//     that donor has booked, and frees it on the donor's shard.
//   - A checkpoint returns as a return does, but one past what the lease
//     holds returns nothing and is the checkpoint's fault; then, if the
//     allocation less the consumption booked does not cover its open holds,
//     that is its fault (§4.2). Each is judged on the row as the commit reads
//     it, so a raise an owner or a front door made since the member loaded
//     the lease counts.
func applyMoney(before leaseMoney, ops []MoneyOp) (moneyEffect, error) {
	if len(before.Donors) == 0 {
		return moneyEffect{}, LocalError{Err: fmt.Errorf("%w: a lease has at least one donor", errCommitMoney)}
	}
	m := before
	m.Donors = append([]donorMoney(nil), before.Donors...)
	eff := moneyEffect{Shards: map[int64]shardMoney{}}
	// Every sum is checked: the first to pass int64's range is the error.
	var err error
	add := func(to *int64, v int64) {
		if err == nil {
			var sum int64
			sum, err = plus(*to, v)
			if err != nil {
				err = LocalError{Err: err}
				return
			}
			*to = sum
		}
	}
	addShard := func(shard, reserved, usage int64) {
		s := eff.Shards[shard]
		add(&s.Reserved, reserved)
		add(&s.Usage, usage)
		eff.Shards[shard] = s
	}
	fault := func(seq int64) {
		if eff.AuditFault == 0 {
			eff.AuditFault = seq
		}
	}
	for _, op := range ops {
		isReturn, isBooking := ClassifyMoneyOp(op)
		if op.Check {
			if op.Amount < 0 || op.OpenSum < 0 || op.Seq < 1 {
				return moneyEffect{}, LocalError{Err: fmt.Errorf("%w: checkpoint %d returning %d with %d open",
					errCommitMoney, op.Seq, op.Amount, op.OpenSum)}
			}
			if op.Amount > m.Allocation-m.Consumed {
				fault(op.Seq)
			} else if isReturn {
				beforeReleases := len(eff.Releases)
				m, eff, err = returned(m, eff, op.Amount)
				if err != nil {
					return moneyEffect{}, err
				}
				if len(eff.Releases) > beforeReleases {
					eff.ExecutedReturns++
				}
			}
			if m.Allocation-m.Consumed < op.OpenSum {
				fault(op.Seq)
			}
			continue
		}
		if !op.Book {
			if op.Amount < 0 {
				return moneyEffect{}, LocalError{Err: fmt.Errorf("%w: a return of %d", errCommitMoney, op.Amount)}
			}
			if !isReturn {
				continue
			}
			beforeReleases := len(eff.Releases)
			left := op.Amount
			for i := len(m.Donors) - 1; i >= 0 && left > 0; i-- {
				z := min(m.Donors[i].Allocation-m.Donors[i].Consumed, left)
				if z <= 0 {
					continue
				}
				m.Donors[i].Allocation -= z
				m.Allocation -= z
				add(&m.Returned, z)
				eff.Releases = append(eff.Releases, creditRelease{m.Donors[i].Shard, z})
				left -= z
			}
			if err != nil {
				return moneyEffect{}, err
			}
			if left > 0 {
				return moneyEffect{}, LocalError{Err: fmt.Errorf("%w: a return of %d is %d more than the lease holds",
					errCommitMoney, op.Amount, left)}
			}
			if len(eff.Releases) > beforeReleases {
				eff.ExecutedReturns++
			}
			continue
		}
		if op.Charge < 0 || op.ShortfallTotal < 0 {
			return moneyEffect{}, LocalError{Err: fmt.Errorf("%w: a booking of %d with a shortfall total of %d",
				errCommitMoney, op.Charge, op.ShortfallTotal)}
		}
		if !isBooking {
			continue
		}
		if rise := op.ShortfallTotal - m.ShortfallTotal; rise > 0 {
			m.ShortfallTotal = op.ShortfallTotal
			add(&m.Allocation, rise)
			add(&m.Donors[0].Allocation, rise)
			addShard(m.Donors[0].Shard, rise, 0)
		}
		left := op.Charge
		for i := range m.Donors {
			x := min(m.Donors[i].Allocation-m.Donors[i].Consumed, left)
			if x <= 0 {
				continue
			}
			m.Donors[i].Consumed += x
			add(&m.Consumed, x)
			addShard(m.Donors[i].Shard, -x, x)
			left -= x
		}
		if left > 0 {
			add(&m.FaultUsage, left)
			addShard(m.Donors[0].Shard, 0, left)
			eff.Faults = append(eff.Faults, left)
		}
		if err != nil {
			return moneyEffect{}, err
		}
	}
	eff.After = m
	return eff, nil
}

// returned is a return of amount, which the lease holds, from the last
// donor first, each down to what it has booked.
func returned(m leaseMoney, eff moneyEffect, amount int64) (leaseMoney, moneyEffect, error) {
	left := amount
	for i := len(m.Donors) - 1; i >= 0 && left > 0; i-- {
		z := min(m.Donors[i].Allocation-m.Donors[i].Consumed, left)
		if z <= 0 {
			continue
		}
		m.Donors[i].Allocation -= z
		m.Allocation -= z
		r, err := plus(m.Returned, z)
		if err != nil {
			return m, eff, LocalError{Err: err}
		}
		m.Returned = r
		eff.Releases = append(eff.Releases, creditRelease{m.Donors[i].Shard, z})
		left -= z
	}
	if left > 0 {
		return m, eff, LocalError{Err: fmt.Errorf("%w: a return of %d is %d more than the lease's donors hold",
			errCommitMoney, amount, left)}
	}
	return m, eff, nil
}
