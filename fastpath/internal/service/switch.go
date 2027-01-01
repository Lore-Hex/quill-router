package service

import (
	"context"
	"errors"
	"log"
	"sync/atomic"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// workspaceSwitch is the node's copy of the fast path's switch,
// tr_fastpath_workspace (docs/design/fast-admission-production-rollout.md,
// W1): the workspaces enabled for the fast path, read every interval. The
// front door routes, and the owner makes a hold, only for a workspace it
// has; each asks it on the request's path, so a copy is read without a
// lock.
// A copy older than three intervals, by the node's clock from the start of
// the read that made it, enables none, so a node that cannot read the
// switch admits for no workspace. The store refuses a grant for a workspace
// turned off, whatever a node's copy says, and a stop revokes its leases.
type workspaceSwitch struct {
	read    func(context.Context) (map[string]bool, time.Time, error)
	every   time.Duration
	attempt time.Duration
	clock   func() time.Time

	copy atomic.Pointer[switchCopy]
}

// switchCopy is what one read found, as of the read's start; never changed
// once made.
type switchCopy struct {
	enabled map[string]bool
	at      time.Time
}

// Enabled says whether the workspace is enabled, by a copy no older than
// three intervals.
func (w *workspaceSwitch) Enabled(workspace string) bool {
	c := w.copy.Load()
	return c != nil && c.enabled[workspace] && w.clock().Sub(c.at) < 3*w.every
}

// refresh reads the switch, and takes what it read as of the read's start.
// With attempt set, the first try runs under that bound inside ctx, and a
// timeout while ctx still has time runs one more try under the rest of ctx.
// One refresh runs at a time: the first before serving, then run's.
func (w *workspaceSwitch) refresh(ctx context.Context) error {
	started := w.clock()
	var got map[string]bool
	var err error
	if w.attempt <= 0 {
		got, _, err = w.read(ctx)
	} else {
		actx, cancel := context.WithTimeout(ctx, w.attempt)
		got, _, err = w.read(actx)
		cancel()
		if err != nil && ctx.Err() == nil &&
			(errors.Is(err, context.DeadlineExceeded) || status.Code(err) == codes.DeadlineExceeded) {
			started = w.clock()
			got, _, err = w.read(ctx)
		}
	}
	if err != nil {
		return err
	}
	w.copy.Store(&switchCopy{enabled: got, at: started})
	return nil
}

// run refreshes the copy every interval until ctx ends; a read that fails
// leaves the copy to age, and is logged.
func (w *workspaceSwitch) run(ctx context.Context) {
	t := time.NewTicker(w.every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			rctx, cancel := context.WithTimeout(ctx, w.every)
			if err := w.refresh(rctx); err != nil && ctx.Err() == nil {
				log.Printf("service: reading the fast path's switch: %v", err)
			}
			cancel()
		}
	}
}
