package edge

import (
	"context"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/keycap"
	"github.com/Lore-Hex/quill-router/fastpath/internal/keywindow"
)

// The soft cap check of a key with a lifetime cap (docs/design/
// fast-admission-e2-soft-caps.md sections 4.1 to 4.5): Decide composes the
// key's decision with its cached cap and shard count (Decision.Cap); the
// decide path, and the shadow off the request path, read the key's
// tr_key_limit rows once and compute the room Python's own reserve would
// find on each. Only a room of at least keycap.Factor holds on every row,
// and in the decide path what the node itself answered on the key lately on
// top (cappending.go), admits; anything else passes to Python, which takes
// its own key hold or answers the 402. The edge writes nothing to the rows,
// at authorize or later: Python's settle of the leased authorization books
// the charge.
//
// A key with a cap and enforcing windows is checked for both on the one
// read, the cap first.

// KeyCapReader reads every tr_key_limit row of a key, in shard order, with
// the cap's columns and the windows' (store.Store.ReadKeyCap): not the
// shards the cached count names, so a key whose shards changed since is
// refused (key_cap.rows).
type KeyCapReader interface {
	ReadKeyCap(ctx context.Context, keyHash string) ([]keycap.Row, error)
}

// capRead is one cap check: its verdict, whether the read was made (no
// reader makes none) and how long it took, the rows it read; and, for a key
// whose windows Python's authorize also enforces, the window check over the
// same rows (nil for a key with none, or when the read failed: the cap's
// verdict passes it first).
type capRead struct {
	verdict keycap.Verdict
	made    bool
	took    time.Duration
	rows    []keycap.Row
	windows *windowRead
}

// admits reports that the edge may answer on this check: the cap's verdict
// admits, and the windows' where the key has them. It is the gate, not the
// reason: a check that names no reason and does not admit is passed.
func (c capRead) admits() bool {
	return c.verdict.Admit() && (c.windows == nil || c.windows.verdict.Admit())
}

// pass is the reason the check passes the request with, "" when the edge
// may admit: the cap's, else the windows', and key_cap.unread for a check
// that does not admit and names none.
func (c capRead) pass() string {
	var reason string
	switch {
	case c.admits():
		return ""
	case !c.verdict.Admit():
		reason = c.verdict.Pass
	default:
		reason = c.windows.verdict.Pass
	}
	if reason == "" {
		return keycap.PassUnread
	}
	return reason
}

// readCap checks a capped key's decision: one read of its rows, ending at
// deadline or WindowReadBudget from now, whichever comes first, the room
// against the decision's estimate (Python's key hold is the estimate, never
// the reservation) with nothing pending, and the windows, if the key has
// enforcing ones, evaluated at at, the request's one clock reading. A read
// that fails or runs past its deadline, or no reader, is key_cap.unread.
//
// Nothing pending is the shadow's whole check (it answers nothing); the
// decide path puts a check that admits to its pending sum for the key
// (decider.checkCap).
func readCap(ctx context.Context, reader KeyCapReader, d *Decision, at, deadline time.Time) capRead {
	if reader == nil {
		return capRead{verdict: keycap.Verdict{Pass: keycap.PassUnread}}
	}
	if late := time.Now().Add(WindowReadBudget); late.Before(deadline) {
		deadline = late
	}
	readCtx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	start := time.Now()
	rows, err := reader.ReadKeyCap(readCtx, d.KeyHash)
	c := capRead{made: true, took: time.Since(start)}
	if err != nil {
		c.verdict = keycap.Verdict{Pass: keycap.PassUnread}
		return c
	}
	c.rows = rows
	c.verdict = keycap.Check(d.Cap.Limit, d.Cap.Shards, rows, d.Estimate, 0)
	if d.Windows != nil {
		windows := make([]keywindow.Row, len(rows))
		for i, r := range rows {
			windows[i] = r.Windows
		}
		c.windows = &windowRead{made: true, took: c.took, rows: windows, at: at,
			verdict: keywindow.Evaluate(d.Windows.Limits, d.Windows.Shards, windows, d.Estimate, at)}
	}
	return c
}

// capOutcome is a cap check's verdict as the counts name it: admit, or its
// key_cap.* reason (key_cap.unread for a verdict that names none).
func capOutcome(v keycap.Verdict) string {
	switch {
	case v.Admit():
		return "verdict.admit"
	case v.Pass == "":
		return "verdict." + keycap.PassUnread
	}
	return "verdict." + v.Pass
}
