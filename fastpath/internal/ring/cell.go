package ring

import (
	"context"
	"net/netip"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// Cell is a membership whose members are one region's alone
// (docs/design/fast-admission-regions.md, section 5): the member table has
// no region, so a node is told its region's address range and does not see
// a member outside it. Owners, front doors, auditors and the whole
// database's jobs then pick among the region's own.
type Cell struct {
	Membership
	Range netip.Prefix
}

// Members are the members whose address is in the range.
func (c Cell) Members(ctx context.Context) ([]store.Member, time.Time, error) {
	all, at, err := c.Membership.Members(ctx)
	if err != nil {
		return nil, time.Time{}, err
	}
	var own []store.Member
	for _, m := range all {
		if Within(c.Range, m.Address) {
			own = append(own, m)
		}
	}
	return own, at, nil
}

// Within says whether a member's address, an IP address and a port, is in
// the range; an IPv4 address written as an IPv6 one is the IPv4 one it
// is, and a range of IPv4 addresses is written as one. A member of any
// other name is in none.
func Within(r netip.Prefix, address string) bool {
	at, err := netip.ParseAddrPort(address)
	return err == nil && r.Contains(at.Addr().Unmap())
}
