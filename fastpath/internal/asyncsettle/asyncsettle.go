// Package asyncsettle makes of a gateway's async-v1 settle what the router makes of it
// (src/trusted_router/services/async_settle_handler.py): its price, the record that its
// lease is asked with, and the answer. What it cannot make it names, and the settle is
// Python's to answer (docs/design/fast-admission-terminals.md, section 5.1).
package asyncsettle

import "github.com/Lore-Hex/quill-router/fastpath/internal/billingv1"

// Settle is what a settle's body and its ticket say, once they are checked and priced.
type Settle struct {
	AuthorizationID, GenerationID, WorkspaceID, KeyHash, ReservationID, InvocationNonce string
	// Endpoint, Model and Provider are the selected candidate's of the billing snapshot.
	Endpoint, Model, Provider string
	RouteType                 string
	Streamed                  bool
	Usage                     billingv1.NormalizedUsage
	Charge                    int64
	// PayloadHash is the terminal's canonical hash, which the answer tells.
	PayloadHash string
	// Expires is when the ticket ends, in seconds since 1970.
	Expires int64
	// Activity is nil when the settle says none.
	Activity *Activity
}
