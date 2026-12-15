package store

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"slices"
	"time"

	"cloud.google.com/go/spanner"
)

const (
	reservationByExpiryIndex        = "tr_reservation_by_expiry"
	reservationByAuthorizationIndex = "tr_reservation_by_authorization"
	// DefaultBackfillPageSize bounds each reservation page read in
	// BackfillLeaseIDs when LeaseIDBackfillOptions.PageSize is 0. It does not
	// bound run-wide process memory: the walk's identity and hold-tracking maps
	// grow with the total number of open authorizations walked (about 330 MiB
	// per million on 64-bit Go for ordinary rows).
	DefaultBackfillPageSize = 500
	backfillOp              = "lease-id-backfill"
)

var (
	errBackfillAuthChanged  = errors.New("authorization_changed")
	errBackfillLeaseChanged = errors.New("lease_changed")
)

// Reservation page queries over tr_reservation_by_expiry(settled, expires_at).
// expires_at is nullable and the index is not NULL_FILTERED, so NULL values are
// walked first in a contiguous range and non-NULL values second. created_at is
// the reservation's Spanner commit timestamp, used for the old-writer restart
// check rather than tr_gateway_authorization.created_at (which is sampled on
// the admitting process's clock before admission).
const (
	reservationNullFirstSQL = `SELECT reservation_id, expires_at, authorization_id, created_at, workspace_id, key_hash
	 FROM tr_reservation@{FORCE_INDEX=` + reservationByExpiryIndex + `}
	WHERE settled = FALSE AND expires_at IS NULL
	ORDER BY reservation_id LIMIT @limit`
	reservationNullAfterSQL = `SELECT reservation_id, expires_at, authorization_id, created_at, workspace_id, key_hash
	 FROM tr_reservation@{FORCE_INDEX=` + reservationByExpiryIndex + `}
	WHERE settled = FALSE AND expires_at IS NULL AND reservation_id > @r
	ORDER BY reservation_id LIMIT @limit`
	reservationTimedFirstSQL = `SELECT reservation_id, expires_at, authorization_id, created_at, workspace_id, key_hash
	 FROM tr_reservation@{FORCE_INDEX=` + reservationByExpiryIndex + `}
	WHERE settled = FALSE AND expires_at IS NOT NULL
	ORDER BY expires_at, reservation_id LIMIT @limit`
	reservationTimedAfterSQL = `SELECT reservation_id, expires_at, authorization_id, created_at, workspace_id, key_hash
	 FROM tr_reservation@{FORCE_INDEX=` + reservationByExpiryIndex + `}
	WHERE settled = FALSE AND expires_at IS NOT NULL
	  AND (expires_at > @e OR (expires_at = @e AND reservation_id > @r))
	ORDER BY expires_at, reservation_id LIMIT @limit`
)

// OpenEnvelopeFunc verifies a sealed fastpath envelope with the front door's
// current and accepted keys and returns its workspace id, lease id, owner hold
// authorization id (env.Auth), and authenticated end-of-life instant, or ok
// false when no key opens it.
type OpenEnvelopeFunc func(sealed string) (workspace, leaseID, authID string, endOfLife time.Time, ok bool)

// LeaseIDBackfillOptions configures BackfillLeaseIDs
// (docs/design/fast-admission-terminals.md, section 4.1, item 3).
type LeaseIDBackfillOptions struct {
	// CheckedAt is the end of the verified old-writer check window. Any open
	// authorization lacking lease_id at the walk's snapshot whose payload holds
	// a non-null fastpath_envelope and whose own reservation committed at or
	// after CheckedAt (or whose reservation created_at is NULL or unreadable)
	// is recorded in AfterCheckedAtIDs from the snapshot before opening the
	// envelope or running the fresh per-row check, even if the supplied keys
	// cannot open the envelope or the fresh check later finds the row settled,
	// given a lease_id, or gone, and is left untouched. CheckedAt later than
	// the walk's Spanner read timestamp is refused without writing.
	CheckedAt time.Time
	// Apply writes lease_id (and clears retire_at on a retired-not-deleted
	// lease) for eligible rows committed strictly before CheckedAt when true.
	// Late rows are never written in either mode. When false, nothing is written.
	Apply bool
	// PageSize bounds each reservation page read; 0 uses DefaultBackfillPageSize.
	// It does not bound the run-wide identity maps, which grow with the number
	// of open authorizations walked (about 330 MiB per million).
	PageSize int
	// TxnTimeout bounds each page read and each per-row transaction inside the
	// caller's context deadline; 0 uses DefaultTxnTimeout.
	TxnTimeout time.Duration
	// OpenEnvelope opens a row's sealed fastpath_envelope.
	OpenEnvelope OpenEnvelopeFunc
}

// LeaseIDBackfillResult summarizes a BackfillLeaseIDs pass. ID slices are
// sorted and never nil. AfterCheckedAtIDs, MissingLeaseIDs, RetiredLeaseIDs,
// and UnopenableIDs contain authorization ids only. RetiredLeaseIDs lists open
// authorizations whose lease_id is already set (or was filled concurrently) and
// matches its envelope, while the matching tr_lease row has retire_at set
// (left untouched by the reported row's own action rather than counted as
// AlreadySet or cleared; an eligible early sibling on the same lease can still
// clear retire_at when repaired during the pass). UnopenableIDs includes open
// rows with an unreadable payload, a fastpath_end_of_life marker while
// fastpath_envelope is missing or null, or an envelope that fails opening or
// workspace/LeaseOfAuthorization verification. LinkageMismatchIDs contains
// authorization ids (including all distinct open gateway authorizations that
// share a verified owner hold identity env.Auth across snapshot, fresh, or
// replacement reads, open unleased rows whose present payload identity fields
// contradict the typed columns, and open leased rows whose present
// fastpath_end_of_life disagrees with the envelope's signed EndOfLife at
// microsecond precision), or the reservation id when an
// open reservation has a NULL or empty authorization_id or names an absent
// authorization, or when a candidate authorization disappears before its fresh
// read while the walked reservation remains open (whatever its authorization_id
// says, unless it names an open authorization whose own pairing verifies).
type LeaseIDBackfillResult struct {
	CheckedAt             time.Time
	ReadAt                time.Time
	Applied               bool
	Refused               bool
	RefusedReason         string
	Pages                 int
	ReservationsScanned   int
	OpenAuthorizations    int
	AlreadySet            int
	Unleased              int
	SettledOrMissing      int
	ChangedBeforeWrite    int
	Written               int
	WouldWrite            int
	RetirementsCleared    int
	WouldClearRetirements int
	AfterCheckedAtIDs     []string
	MissingLeaseIDs       []string
	RetiredLeaseIDs       []string
	UnopenableIDs         []string
	LinkageMismatchIDs    []string
}

type openReservation struct {
	reservationID   string
	expiresAt       spanner.NullTime
	authorizationID spanner.NullString
	createdAt       spanner.NullTime
	createdAtBad    bool
	workspaceID     spanner.NullString
	keyHash         spanner.NullString
}

type walkedAuth struct {
	authorizationID string
	workspaceID     string
	keyHash         string
	reservationID   spanner.NullString
	settled         bool
	leaseID         spanner.NullString
	payload         spanner.NullString
}

type authReservationLink struct {
	count  int
	single string
}

type verifiedEnvelope struct {
	workspace string
	lease     string
	auth      string
	endOfLife time.Time
}

func sameVerifiedEnvelope(a, b verifiedEnvelope) bool {
	return a.workspace == b.workspace && a.lease == b.lease && a.auth == b.auth && a.endOfLife.Equal(b.endOfLife)
}

type openReservationPage struct {
	rows         []openReservation
	auths        map[string]walkedAuth
	resLinks     map[string]authReservationLink
	leaseRetired map[LeaseRef]bool
	readTS       time.Time
	refused      bool
}

type freshHoldClaim struct {
	authID       string
	replacedAuth string // non-empty only for a verified replacement of replacedAuth
}

type replacementHoldClaim struct {
	resID    string
	reverted bool
}

type backfillState struct {
	checkedAt            time.Time
	open                 OpenEnvelopeFunc
	out                  LeaseIDBackfillResult
	seenSettledOrMissing map[string]struct{}
	countedOpen          map[string]struct{}
	seenOwn              map[string]struct{}
	seenLate             map[string]struct{}
	seenMissingLease     map[string]struct{}
	seenRetiredLease     map[string]struct{}
	seenUnopenable       map[string]struct{}
	seenLinkageMismatch  map[string]struct{}
	countedAlreadySet    map[string]struct{}
	seenHolds            map[string]string
	extraSnapHolds       map[string][]string
	freshHolds           map[string][]freshHoldClaim
	replacementClaims    map[string][]replacementHoldClaim
	wouldClearLeases     map[LeaseRef]struct{}
}

func newBackfillState(checkedAt time.Time, apply bool, open OpenEnvelopeFunc) *backfillState {
	return &backfillState{
		checkedAt: checkedAt,
		open:      open,
		out: LeaseIDBackfillResult{
			CheckedAt:          checkedAt,
			Applied:            apply,
			AfterCheckedAtIDs:  []string{},
			MissingLeaseIDs:    []string{},
			RetiredLeaseIDs:    []string{},
			UnopenableIDs:      []string{},
			LinkageMismatchIDs: []string{},
		},
		seenSettledOrMissing: map[string]struct{}{},
		countedOpen:          map[string]struct{}{},
		seenOwn:              map[string]struct{}{},
		seenLate:             map[string]struct{}{},
		seenMissingLease:     map[string]struct{}{},
		seenRetiredLease:     map[string]struct{}{},
		seenUnopenable:       map[string]struct{}{},
		seenLinkageMismatch:  map[string]struct{}{},
		countedAlreadySet:    map[string]struct{}{},
		seenHolds:            map[string]string{},
		wouldClearLeases:     map[LeaseRef]struct{}{},
	}
}

func (b *backfillState) uncountAlreadySet(authID string) {
	if _, was := b.countedAlreadySet[authID]; was {
		delete(b.countedAlreadySet, authID)
		b.out.AlreadySet--
	}
}

func (b *backfillState) addFreshHold(holdAuth string, claim freshHoldClaim) {
	if b.freshHolds == nil {
		b.freshHolds = map[string][]freshHoldClaim{}
	}
	if !slices.Contains(b.freshHolds[holdAuth], claim) {
		b.freshHolds[holdAuth] = append(b.freshHolds[holdAuth], claim)
	}
}

// holdCollides reports whether the accumulated snapshot and fresh claimants for
// holdAuth conflict. It is order-independent over the recorded sets: two
// distinct snapshot claimants always collide, a single snapshot claimant A
// permits only A itself and at most one verified replacement of A, and when no
// snapshot claimant exists only one distinct fresh (authID, replacedAuth) claim
// is permitted.
func (b *backfillState) holdCollides(holdAuth string) bool {
	if len(b.extraSnapHolds[holdAuth]) > 0 {
		return true
	}
	firstSnap := b.seenHolds[holdAuth]
	fresh := b.freshHolds[holdAuth]
	if len(fresh) == 0 {
		return false
	}
	if firstSnap == "" {
		return len(fresh) > 1
	}
	var repAuth string
	for _, f := range fresh {
		if f.authID == firstSnap {
			if f.replacedAuth != "" && f.replacedAuth != firstSnap {
				return true
			}
			continue
		}
		if f.replacedAuth != firstSnap {
			return true
		}
		if repAuth != "" && repAuth != f.authID {
			return true
		}
		repAuth = f.authID
	}
	return false
}

func (b *backfillState) markHoldCollision(holdAuth string) {
	if first := b.seenHolds[holdAuth]; first != "" {
		b.uncountAlreadySet(first)
		addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, first)
	}
	for _, id := range b.extraSnapHolds[holdAuth] {
		b.uncountAlreadySet(id)
		addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, id)
	}
	for _, f := range b.freshHolds[holdAuth] {
		b.uncountAlreadySet(f.authID)
		addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, f.authID)
	}
	for i := range b.replacementClaims[holdAuth] {
		if !b.replacementClaims[holdAuth][i].reverted {
			b.replacementClaims[holdAuth][i].reverted = true
			b.out.ChangedBeforeWrite--
			addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, b.replacementClaims[holdAuth][i].resID)
		}
	}
}

func (b *backfillState) recordSnapshotHold(holdAuth, authID string) bool {
	if holdAuth == "" || authID == "" {
		return true
	}
	if first, ok := b.seenHolds[holdAuth]; !ok {
		b.seenHolds[holdAuth] = authID
	} else if first != authID {
		if b.extraSnapHolds == nil {
			b.extraSnapHolds = map[string][]string{}
		}
		if !slices.Contains(b.extraSnapHolds[holdAuth], authID) {
			b.extraSnapHolds[holdAuth] = append(b.extraSnapHolds[holdAuth], authID)
		}
	}
	if b.holdCollides(holdAuth) {
		b.markHoldCollision(holdAuth)
		return false
	}
	return true
}

func (b *backfillState) recordFreshHold(holdAuth, authID string) bool {
	if holdAuth == "" || authID == "" {
		return true
	}
	b.addFreshHold(holdAuth, freshHoldClaim{authID: authID})
	if b.holdCollides(holdAuth) {
		b.markHoldCollision(holdAuth)
		return false
	}
	return true
}

func (b *backfillState) recordReplacementHold(holdAuth, repAuth, replacedAuth, resID string) bool {
	if holdAuth == "" || repAuth == "" {
		return true
	}
	b.addFreshHold(holdAuth, freshHoldClaim{authID: repAuth, replacedAuth: replacedAuth})
	if b.holdCollides(holdAuth) {
		b.markHoldCollision(holdAuth)
		return false
	}
	if b.replacementClaims == nil {
		b.replacementClaims = map[string][]replacementHoldClaim{}
	}
	b.replacementClaims[holdAuth] = append(b.replacementClaims[holdAuth], replacementHoldClaim{resID: resID})
	return true
}

func (b *backfillState) observePayloadHold(pp parsedPayload, authID string) {
	if !pp.leased || pp.bad {
		return
	}
	if env, ok := openSealedEnvelope(b.open, pp.sealed); ok {
		b.recordSnapshotHold(env.auth, authID)
	}
}

func addUniqueID(seen map[string]struct{}, dst *[]string, id string) {
	if _, dup := seen[id]; dup {
		return
	}
	seen[id] = struct{}{}
	*dst = append(*dst, id)
}

func nullStringValue(ns spanner.NullString) string {
	if !ns.Valid {
		return ""
	}
	return ns.StringVal
}

func typedIdentityMatches(rr openReservation, auth walkedAuth) bool {
	return auth.workspaceID != "" && rr.workspaceID.Valid && rr.workspaceID.StringVal == auth.workspaceID &&
		auth.keyHash != "" && rr.keyHash.Valid && rr.keyHash.StringVal == auth.keyHash
}

func classifyOpenAuth(rr openReservation, auth walkedAuth, link authReservationLink) (parsedPayload, bool) {
	pp := parsePayload(auth.payload)
	linkageOK := link.count == 1 && link.single == rr.reservationID && typedIdentityMatches(rr, auth) &&
		payloadBindingMatches(pp, auth.authorizationID, auth.workspaceID, nullStringValue(rr.workspaceID),
			auth.keyHash, nullStringValue(rr.keyHash), nullStringValue(auth.reservationID), rr.reservationID)
	return pp, linkageOK
}

func checkAlreadySetEnvelope(open OpenEnvelopeFunc, auth walkedAuth, pp parsedPayload) (verifiedEnvelope, backfillOutcome) {
	if pp.bad {
		return verifiedEnvelope{}, backfillUnopenable
	}
	if !pp.leased {
		return verifiedEnvelope{}, backfillLinkageMismatch
	}
	env, opened := openEnvelope(open, pp.sealed, auth.workspaceID)
	if !opened {
		return env, backfillUnopenable
	}
	if env.lease != nullStringValue(auth.leaseID) || !endOfLifeMatches(pp.endOfLife, env.endOfLife) {
		return env, backfillLinkageMismatch
	}
	return env, backfillEligible
}

func (b *backfillState) processPage(resRows []openReservation, auths map[string]walkedAuth,
	resLinks map[string]authReservationLink, leaseRetired map[LeaseRef]bool,
	handle func(auth walkedAuth, res openReservation, env verifiedEnvelope, late bool) error) error {
	b.out.Pages++
	b.out.ReservationsScanned += len(resRows)
	for _, rr := range resRows {
		if !rr.authorizationID.Valid || rr.authorizationID.StringVal == "" {
			addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, rr.reservationID)
			continue
		}
		authID := rr.authorizationID.StringVal
		auth, ok := auths[authID]
		if !ok {
			addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, rr.reservationID)
			continue
		}
		hasOwnRes := auth.reservationID.Valid && auth.reservationID.StringVal != ""
		if auth.settled {
			if !hasOwnRes || auth.reservationID.StringVal != rr.reservationID || !typedIdentityMatches(rr, auth) {
				addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, authID)
				continue
			}
			if _, dup := b.seenSettledOrMissing[authID]; !dup {
				b.seenSettledOrMissing[authID] = struct{}{}
				b.out.SettledOrMissing++
			}
			continue
		}
		if _, counted := b.countedOpen[authID]; !counted {
			b.countedOpen[authID] = struct{}{}
			b.out.OpenAuthorizations++
		}
		// Establish that the walked reservation is the authorization's own
		// reservation before deduplicating, judging lateness, or writing.
		if !hasOwnRes || auth.reservationID.StringVal != rr.reservationID {
			addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, authID)
			b.observePayloadHold(parsePayload(auth.payload), authID)
			continue
		}
		if _, dup := b.seenOwn[authID]; dup {
			continue
		}
		b.seenOwn[authID] = struct{}{}

		pp, linkageOK := classifyOpenAuth(rr, auth, resLinks[authID])
		if !linkageOK {
			addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, authID)
		}
		if auth.leaseID.Valid && auth.leaseID.StringVal != "" {
			if !linkageOK {
				b.observePayloadHold(pp, authID)
				continue
			}
			env, outcome := checkAlreadySetEnvelope(b.open, auth, pp)
			holdOK := true
			if env.auth != "" {
				holdOK = b.recordSnapshotHold(env.auth, authID)
			}
			switch outcome {
			case backfillUnopenable:
				addUniqueID(b.seenUnopenable, &b.out.UnopenableIDs, authID)
			case backfillLinkageMismatch:
				addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, authID)
			default:
				retired, exists := leaseRetired[LeaseRef{Workspace: auth.workspaceID, LeaseID: env.lease}]
				switch {
				case !exists:
					addUniqueID(b.seenMissingLease, &b.out.MissingLeaseIDs, authID)
				case retired:
					addUniqueID(b.seenRetiredLease, &b.out.RetiredLeaseIDs, authID)
				case holdOK:
					b.countedAlreadySet[authID] = struct{}{}
					b.out.AlreadySet++
				}
			}
			continue
		}
		if !pp.leased && !pp.bad {
			if linkageOK {
				b.out.Unleased++
			}
			continue
		}
		// Record late evidence from the snapshot immediately once a non-null
		// envelope is present on an open row lacking lease_id, using the
		// authorization's own reservation, regardless of payload binding,
		// workspace or key match, whether the supplied keys open the envelope,
		// whether extra reservations point at it, or whether a later settle,
		// lease_id write, or deletion changes the row.
		late := pp.leased && reservationLate(rr, b.checkedAt)
		if late {
			addUniqueID(b.seenLate, &b.out.AfterCheckedAtIDs, authID)
		}
		if !linkageOK {
			b.observePayloadHold(pp, authID)
			continue
		}
		if pp.bad {
			addUniqueID(b.seenUnopenable, &b.out.UnopenableIDs, authID)
			continue
		}
		env, opened := openEnvelope(b.open, pp.sealed, auth.workspaceID)
		holdOK := true
		if env.auth != "" {
			holdOK = b.recordSnapshotHold(env.auth, authID)
		}
		if !opened {
			addUniqueID(b.seenUnopenable, &b.out.UnopenableIDs, authID)
			continue
		}
		if !endOfLifeMatches(pp.endOfLife, env.endOfLife) {
			addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, authID)
			continue
		}
		if !holdOK {
			continue
		}
		if err := handle(auth, rr, env, late); err != nil {
			return err
		}
	}
	return nil
}

func (b *backfillState) recordResolution(authID, resID string, got backfillResolution, apply, late, cleared bool) {
	if got.observedHold != "" && got.observedAuth != "" {
		b.recordFreshHold(got.observedHold, got.observedAuth)
	}
	switch got.outcome {
	case backfillChanged:
		if got.replacementHold != "" {
			if !b.recordReplacementHold(got.replacementHold, got.replacementAuth, authID, resID) {
				addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, resID)
				return
			}
		}
		b.out.ChangedBeforeWrite++
	case backfillUnopenable:
		addUniqueID(b.seenUnopenable, &b.out.UnopenableIDs, authID)
	case backfillMissingLease:
		addUniqueID(b.seenMissingLease, &b.out.MissingLeaseIDs, authID)
	case backfillRetiredLease:
		addUniqueID(b.seenRetiredLease, &b.out.RetiredLeaseIDs, authID)
	case backfillLinkageMismatch:
		addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, authID)
	case backfillOrphanReservation:
		addUniqueID(b.seenLinkageMismatch, &b.out.LinkageMismatchIDs, resID)
	case backfillEligible:
		if late {
			return
		}
		if !apply {
			b.out.WouldWrite++
			if got.wasRetired {
				if _, counted := b.wouldClearLeases[got.ref]; !counted {
					b.wouldClearLeases[got.ref] = struct{}{}
					b.out.WouldClearRetirements++
				}
			}
			return
		}
		b.out.Written++
		if cleared {
			b.out.RetirementsCleared++
		}
	}
}

func (b *backfillState) finish() LeaseIDBackfillResult {
	slices.Sort(b.out.AfterCheckedAtIDs)
	slices.Sort(b.out.MissingLeaseIDs)
	slices.Sort(b.out.RetiredLeaseIDs)
	slices.Sort(b.out.UnopenableIDs)
	slices.Sort(b.out.LinkageMismatchIDs)
	return b.out
}

// BackfillLeaseIDs walks every open reservation through tr_reservation_by_expiry
// with settled = false in bounded pages (no limit on the total). The first page
// read fixes a Spanner read timestamp, and every later page in both phases
// reads at that exact timestamp (spanner.ReadTimestamp), so each open
// reservation at that snapshot is visited and counted once even if heartbeats
// extend expires_at mid-walk. Rows inserted after that snapshot timestamp are
// new writers' rows and carry lease_id by construction once the old-writer wait
// passed. If opts.CheckedAt is later than the walk's read timestamp, the pass
// is refused and writes nothing.
//
// For each walked open reservation, a NULL or empty authorization_id or an
// authorization_id absent from tr_gateway_authorization fails closed into
// LinkageMismatchIDs by reservation id. For each found authorization, it reads
// tr_gateway_authorization.reservation_id, tr_gateway_authorization.key_hash,
// tr_reservation.workspace_id, tr_reservation.key_hash, and
// (for open authorizations) tr_reservation_by_authorization at snapshotTS to
// establish that the walked reservation is that authorization's own
// reservation, shares its workspace_id and key_hash, and is the only
// reservation pointing at it, and requires the payload's id, workspace_id,
// key_hash, and credit_reservation_id to equal the authorization id, typed
// authorization and reservation workspace_id, typed authorization and
// reservation key_hash, and typed reservation_id and walked reservation id
// (matching Python's read_gateway_authorization decoding): all four are
// required on a leased payload (non-null fastpath_envelope), while on an
// unleased payload every present identity field must be a matching string and
// genuinely absent legacy fields remain compatible. For an open authorization that
// already carries a non-empty lease_id, it also opens payload.fastpath_envelope
// (with the same workspace and LeaseOfAuthorization check), requires
// lease_id to equal the envelope's lease and any present fastpath_end_of_life
// to equal the envelope's signed EndOfLife at microsecond precision (matching
// the writers' truncation), and reads tr_lease by primary key
// (once per distinct (workspace_id, lease_id) per page snapshot) to verify the
// lease exists with retire_at IS NULL; if the payload is unreadable or the
// envelope does not open, it is listed in UnopenableIDs, if the payload is
// unleased or the opened lease differs from lease_id, it is listed in
// LinkageMismatchIDs, if the lease row is absent, it is listed in
// MissingLeaseIDs, and if the lease row has retire_at set, it is listed in
// RetiredLeaseIDs (never rewritten, and not cleared by that row) rather than
// counted in AlreadySet. Rows
// with missing or inconsistent linkage are listed in LinkageMismatchIDs and
// never written. Stated limit:
// because tr_gateway_authorization has no index enumerating open rows lacking
// lease_id and a full table scan is forbidden, an open leased authorization
// whose reservation is already settled or instead points to another
// authorization that points back to it is not visited; from consistent rows, no
// production writer (including a crash between the two commits of the
// two-commit fallback or the leased settle path) can create those states.
// Starting from a hand-made payload_only inconsistency, the Python refund path
// can settle one authorization together with another's reservation; that state
// is likewise outside the walk. Those states are reachable only by a hand-made
// inconsistency and are equally invisible to every existing reservation-driven
// reaper. For each open row
// lacking lease_id whose payload holds a non-null fastpath_envelope, if its own
// reservation committed at or after opts.CheckedAt (or created_at is NULL or
// unreadable), its authorization id is recorded in AfterCheckedAtIDs directly
// from the snapshot regardless of payload binding or opening the envelope (so
// an unopenable envelope can appear in both AfterCheckedAtIDs and
// UnopenableIDs, and a mismatched leased row in both AfterCheckedAtIDs and
// LinkageMismatchIDs) and whatever the fresh per-row transaction later finds
// (settled, given a lease_id, or gone), and it is left untouched in dry run
// and apply alike so a rerun, lost commit reply, or SDK retry can never turn
// it into AlreadySet. It then opens payload.fastpath_envelope with
// opts.OpenEnvelope and checks that the envelope's workspace matches the row,
// its lease agrees with LeaseOfAuthorization(env.Auth), and any present
// payload.fastpath_end_of_life agrees with the envelope's signed EndOfLife at
// microsecond precision (truncating sub-microsecond nanoseconds).
// Each verified owner hold identity (env.Auth) opened in any phase (snapshot,
// including already-set and otherwise mismatched or ineligible rows, fresh
// candidate resolution, and replacement checks, whether valid or rejected) is
// recorded across all pages of both phases; all claimants are kept and never
// overwritten or dropped (a valid replacement adds its own fresh observation
// without erasing the snapshot claimant). If distinct open gateway
// authorizations share one owner hold, every colliding authorization id (never
// env.Auth) is added to LinkageMismatchIDs, the later row is not written or
// counted in AlreadySet (and an earlier row's AlreadySet count or a prior
// replacement's ChangedBeforeWrite count is removed; in a
// single-pass apply run an earlier unwritten row visited before the collision
// may already have been written with its own envelope's lease), while distinct
// holds on one lease remain legitimate. A payload carrying fastpath_end_of_life
// while fastpath_envelope is missing or null is listed in UnopenableIDs rather
// than counted as Unleased (in the snapshot and candidate transaction, early or
// late); it is excluded from AfterCheckedAtIDs only when fastpath_envelope is
// missing or null at the snapshot (a late candidate that loses its envelope
// before its fresh candidate transaction appears in both AfterCheckedAtIDs and
// UnopenableIDs). Each candidate is then re-read fresh in its own transaction bounded by
// opts.TxnTimeout (default DefaultTxnTimeout) at LOW priority (including
// commits). If the authorization row is gone, it reads the walked reservation
// by primary key and lists that reservation id in LinkageMismatchIDs whenever
// the reservation is still open (whether its authorization_id is NULL, empty,
// the vanished id, or another id), unless that other id names an open
// authorization whose own pairing verifies (pointing back, unique in
// tr_reservation_by_authorization, matching non-empty workspace_id and key_hash,
// valid payload without a stray fastpath_end_of_life, and either unleased or
// carrying a matching lease_id whose opened envelope verifies against an
// existing tr_lease with retire_at IS NULL and does not collide with another
// open authorization's owner hold), in which case it counts ChangedBeforeWrite.
// Otherwise it reads tr_reservation by
// primary key checking settled, created_at, workspace_id, key_hash, and
// authorization_id against the snapshot and re-checks payload binding
// (including key_hash, and present fields on unleased payloads) and index uniqueness. A still-open candidate must retain
// its snapshot-verified envelope identity (losing fastpath_envelope, changing
// fastpath_end_of_life to disagree with the signed instant, or opening
// to a different lease, hold authorization, or end-of-life is reported in LinkageMismatchIDs,
// or UnopenableIDs when fastpath_end_of_life remains without a non-null
// fastpath_envelope, and never written; a concurrent settlement still counts as
// ChangedBeforeWrite). When lease_id was filled concurrently on an open row
// with the matching lease, it reads tr_lease by primary key: a missing lease is
// listed in MissingLeaseIDs, a retired lease is listed in RetiredLeaseIDs
// (without clearing retire_at for that row), and ChangedBeforeWrite is counted
// only when the lease exists with retire_at IS NULL (missing or retired
// concurrent fills do not increment ChangedBeforeWrite), while preserving the
// snapshot's late evidence. When
// opts.Apply is true and the row is not late, one read-write transaction
// writes lease_id and clears retire_at when the lease was retired but not yet
// deleted. Rows whose lease is already gone or whose envelope cannot be opened
// (or disagrees with workspace_id or LeaseOfAuthorization, or whose payload
// cannot be parsed) are listed by authorization id and never written.
// Operational errors are sanitized to carry only a short code and, for per-row
// failures, the authorization id.
func (s *Store) BackfillLeaseIDs(ctx context.Context, opts LeaseIDBackfillOptions) (LeaseIDBackfillResult, error) {
	if opts.CheckedAt.IsZero() {
		return LeaseIDBackfillResult{}, errors.New("store: checked-at timestamp is required")
	}
	if opts.OpenEnvelope == nil {
		return LeaseIDBackfillResult{}, errors.New("store: envelope opener is required")
	}
	if opts.PageSize < 0 {
		return LeaseIDBackfillResult{}, errors.New("store: page size must be positive")
	}
	if opts.TxnTimeout < 0 {
		return LeaseIDBackfillResult{}, errors.New("store: transaction timeout must not be negative")
	}
	pageSize := opts.PageSize
	if pageSize == 0 {
		pageSize = DefaultBackfillPageSize
	}
	txnTimeout := opts.TxnTimeout
	if txnTimeout == 0 {
		txnTimeout = DefaultTxnTimeout
	}
	checkedAt := opts.CheckedAt.UTC()
	state := newBackfillState(checkedAt, opts.Apply, opts.OpenEnvelope)
	var snapshotTS time.Time

	handleCandidate := func(auth walkedAuth, walkedRes openReservation, env verifiedEnvelope, late bool) error {
		authID := auth.authorizationID
		if s.backfillBeforeWrite != nil {
			s.backfillBeforeWrite(authID)
		}
		// Late rows are never written (nor is their lease's retire_at
		// cleared), in dry run and apply alike, so a rerun, lost commit
		// reply, or SDK callback retry can never turn them into AlreadySet.
		// The fresh transaction only decides what may be written.
		var (
			got     backfillResolution
			cleared bool
			err     error
		)
		if !opts.Apply || late {
			got, err = s.checkBackfillCandidate(ctx, auth, walkedRes, env, opts.OpenEnvelope, txnTimeout)
		} else {
			got, cleared, err = s.applyBackfillCandidate(ctx, auth, walkedRes, env, opts.OpenEnvelope, txnTimeout)
		}
		if err != nil {
			return err
		}
		state.recordResolution(authID, walkedRes.reservationID, got, opts.Apply, late, cleared)
		return nil
	}

	// Phase 1: open reservations with expires_at IS NULL.
	var afterID string
	started := false
	for {
		stmt := spanner.Statement{
			SQL:    reservationNullFirstSQL,
			Params: map[string]any{"limit": int64(pageSize)},
		}
		if started {
			stmt.SQL = reservationNullAfterSQL
			stmt.Params["r"] = afterID
		}
		page, err := s.readOpenReservationPage(ctx, stmt, snapshotTS, checkedAt, opts.OpenEnvelope, txnTimeout)
		if err != nil {
			return LeaseIDBackfillResult{}, err
		}
		if snapshotTS.IsZero() {
			snapshotTS = page.readTS
			state.out.ReadAt = page.readTS
		}
		if page.refused {
			state.out.Refused = true
			state.out.RefusedReason = "checked-at is later than the walk's Spanner read timestamp"
			return state.finish(), nil
		}
		if len(page.rows) == 0 {
			break
		}
		if err := state.processPage(page.rows, page.auths, page.resLinks, page.leaseRetired, handleCandidate); err != nil {
			return LeaseIDBackfillResult{}, err
		}
		if s.backfillAfterPage != nil {
			s.backfillAfterPage(state.out.Pages)
		}
		if len(page.rows) < pageSize {
			break
		}
		afterID = page.rows[len(page.rows)-1].reservationID
		started = true
	}

	// Phase 2: open reservations with expires_at IS NOT NULL, at the exact same
	// snapshotTS pinned on phase 1's first read.
	var afterExp time.Time
	afterID = ""
	started = false
	for {
		stmt := spanner.Statement{
			SQL:    reservationTimedFirstSQL,
			Params: map[string]any{"limit": int64(pageSize)},
		}
		if started {
			stmt.SQL = reservationTimedAfterSQL
			stmt.Params["e"] = afterExp
			stmt.Params["r"] = afterID
		}
		page, err := s.readOpenReservationPage(ctx, stmt, snapshotTS, checkedAt, opts.OpenEnvelope, txnTimeout)
		if err != nil {
			return LeaseIDBackfillResult{}, err
		}
		if len(page.rows) == 0 {
			break
		}
		if err := state.processPage(page.rows, page.auths, page.resLinks, page.leaseRetired, handleCandidate); err != nil {
			return LeaseIDBackfillResult{}, err
		}
		if s.backfillAfterPage != nil {
			s.backfillAfterPage(state.out.Pages)
		}
		if len(page.rows) < pageSize {
			break
		}
		last := page.rows[len(page.rows)-1]
		afterExp = last.expiresAt.Time
		afterID = last.reservationID
		started = true
	}

	return state.finish(), nil
}

func scanOpenReservation(row *spanner.Row) (openReservation, error) {
	var r openReservation
	if err := row.Column(0, &r.reservationID); err != nil {
		return openReservation{}, err
	}
	if err := row.Column(1, &r.expiresAt); err != nil {
		return openReservation{}, err
	}
	if err := row.Column(2, &r.authorizationID); err != nil {
		return openReservation{}, err
	}
	if err := row.Column(3, &r.createdAt); err != nil {
		r.createdAt = spanner.NullTime{}
		r.createdAtBad = true
	}
	if err := row.Column(4, &r.workspaceID); err != nil {
		return openReservation{}, err
	}
	if err := row.Column(5, &r.keyHash); err != nil {
		return openReservation{}, err
	}
	return r, nil
}

func reservationLate(r openReservation, checkedAt time.Time) bool {
	if r.createdAtBad || !r.createdAt.Valid {
		return true
	}
	return !r.createdAt.Time.UTC().Before(checkedAt)
}

// openSealedEnvelope checks an envelope's seal, required non-empty fields, and
// LeaseOfAuthorization(auth) == lease without filtering by workspace so callers
// can retain the verified owner hold even when the row's workspace differs.
func openSealedEnvelope(open OpenEnvelopeFunc, sealed string) (verifiedEnvelope, bool) {
	envWS, envLease, envAuth, envEOL, opened := open(sealed)
	if !opened || envWS == "" || envLease == "" || envEOL.IsZero() {
		return verifiedEnvelope{}, false
	}
	authLease, err := LeaseOfAuthorization(envAuth)
	if err != nil || authLease != envLease {
		return verifiedEnvelope{}, false
	}
	return verifiedEnvelope{
		workspace: envWS,
		lease:     envLease,
		auth:      envAuth,
		endOfLife: envEOL.UTC().Round(0),
	}, true
}

// openEnvelope calls openSealedEnvelope and requires the envelope's workspace
// to match wantWS. On a workspace mismatch it still returns the opened
// verifiedEnvelope alongside false so callers record its verified owner hold.
func openEnvelope(open OpenEnvelopeFunc, sealed, wantWS string) (verifiedEnvelope, bool) {
	env, ok := openSealedEnvelope(open, sealed)
	if !ok {
		return verifiedEnvelope{}, false
	}
	if wantWS == "" || env.workspace != wantWS {
		return env, false
	}
	return env, true
}

func (s *Store) readOpenReservationPage(ctx context.Context, stmt spanner.Statement, snapshotTS, maxCheckedAt time.Time,
	open OpenEnvelopeFunc, txnTimeout time.Duration) (openReservationPage, error) {
	pageCtx, cancel := context.WithTimeout(ctx, txnTimeout)
	defer cancel()
	ro := s.client.ReadOnlyTransaction()
	if !snapshotTS.IsZero() {
		ro = ro.WithTimestampBound(spanner.ReadTimestamp(snapshotTS))
	}
	defer ro.Close()
	var rows []openReservation
	seen := map[string]struct{}{}
	var keys []spanner.KeySet
	err := ro.QueryWithOptions(pageCtx, stmt, lowPriority(backfillOp)).Do(func(row *spanner.Row) error {
		r, err := scanOpenReservation(row)
		if err != nil {
			return err
		}
		rows = append(rows, r)
		if r.authorizationID.Valid && r.authorizationID.StringVal != "" {
			if _, ok := seen[r.authorizationID.StringVal]; !ok {
				seen[r.authorizationID.StringVal] = struct{}{}
				keys = append(keys, spanner.Key{r.authorizationID.StringVal})
			}
		}
		return nil
	})
	if err != nil {
		return openReservationPage{}, sanitizeOpErr(backfillOp, "", "", err)
	}
	readTS := snapshotTS
	if readTS.IsZero() {
		ts, err := readTimestamp(ro)
		if err != nil {
			return openReservationPage{}, sanitizeOpErr(backfillOp, "", "", err)
		}
		if ts.IsZero() {
			return openReservationPage{}, opCodeError(backfillOp, "", "", "missing_read_timestamp")
		}
		readTS = ts
		if !maxCheckedAt.IsZero() && maxCheckedAt.After(readTS) {
			return openReservationPage{readTS: readTS, refused: true}, nil
		}
	}
	page := openReservationPage{
		rows:     rows,
		auths:    make(map[string]walkedAuth, len(keys)),
		resLinks: make(map[string]authReservationLink, len(keys)),
		readTS:   readTS,
	}
	if len(keys) == 0 {
		return page, nil
	}
	var openAuthPrefixes []spanner.KeySet
	err = ro.ReadWithOptions(pageCtx, "tr_gateway_authorization", spanner.KeySets(keys...),
		[]string{"authorization_id", "workspace_id", "key_hash", "reservation_id", "settled", "lease_id", "payload"},
		lowPriorityRead(backfillOp)).Do(func(row *spanner.Row) error {
		var a walkedAuth
		if err := row.Columns(&a.authorizationID, &a.workspaceID, &a.keyHash, &a.reservationID, &a.settled, &a.leaseID, &a.payload); err != nil {
			return err
		}
		page.auths[a.authorizationID] = a
		if !a.settled {
			openAuthPrefixes = append(openAuthPrefixes, spanner.Key{a.authorizationID}.AsPrefix())
		}
		return nil
	})
	if err != nil {
		return openReservationPage{}, sanitizeOpErr(backfillOp, "", "", err)
	}
	if len(openAuthPrefixes) > 0 {
		// Index-only batch read at the same snapshotTS so an authorization with
		// several pointing reservations (even across phases or settled) is
		// detected before writing anything on its first encounter.
		idxOpts := lowPriorityRead(backfillOp)
		idxOpts.Index = reservationByAuthorizationIndex
		err = ro.ReadWithOptions(pageCtx, "tr_reservation", spanner.KeySets(openAuthPrefixes...),
			[]string{"authorization_id", "reservation_id"}, idxOpts).Do(func(row *spanner.Row) error {
			var aid, rid string
			if err := row.Columns(&aid, &rid); err != nil {
				return err
			}
			link := page.resLinks[aid]
			link.count++
			if link.count == 1 {
				link.single = rid
			}
			page.resLinks[aid] = link
			return nil
		})
		if err != nil {
			return openReservationPage{}, sanitizeOpErr(backfillOp, "", "", err)
		}
	}
	// Read tr_lease once per distinct (workspace_id, lease_id) on this page
	// snapshot for already-set open authorizations whose lease_id matches their
	// verified envelope, so missing or retired leases fail review instead of
	// counting as AlreadySet.
	seenLeases := map[LeaseRef]struct{}{}
	var leaseKeys []spanner.KeySet
	for _, rr := range rows {
		if !rr.authorizationID.Valid || rr.authorizationID.StringVal == "" {
			continue
		}
		auth, ok := page.auths[rr.authorizationID.StringVal]
		if !ok || auth.settled || !auth.leaseID.Valid || auth.leaseID.StringVal == "" ||
			!auth.reservationID.Valid || auth.reservationID.StringVal == "" ||
			auth.reservationID.StringVal != rr.reservationID {
			continue
		}
		pp, linkageOK := classifyOpenAuth(rr, auth, page.resLinks[auth.authorizationID])
		if !linkageOK {
			continue
		}
		if env, outcome := checkAlreadySetEnvelope(open, auth, pp); outcome == backfillEligible {
			ref := LeaseRef{Workspace: auth.workspaceID, LeaseID: env.lease}
			if _, dup := seenLeases[ref]; !dup {
				seenLeases[ref] = struct{}{}
				leaseKeys = append(leaseKeys, ref.key())
			}
		}
	}
	if len(leaseKeys) > 0 {
		page.leaseRetired = make(map[LeaseRef]bool, len(leaseKeys))
		err = ro.ReadWithOptions(pageCtx, "tr_lease", spanner.KeySets(leaseKeys...),
			[]string{"workspace_id", "lease_id", "retire_at"}, lowPriorityRead(backfillOp)).Do(func(row *spanner.Row) error {
			var ref LeaseRef
			var retireAt spanner.NullTime
			if err := row.Columns(&ref.Workspace, &ref.LeaseID, &retireAt); err != nil {
				return err
			}
			page.leaseRetired[ref] = retireAt.Valid
			return nil
		})
		if err != nil {
			return openReservationPage{}, sanitizeOpErr(backfillOp, "", "", err)
		}
	}
	return page, nil
}

type payloadStringField struct {
	present bool
	valid   bool
	value   string
}

type parsedPayload struct {
	sealed      string
	leased      bool
	bad         bool
	authID      payloadStringField
	workspaceID payloadStringField
	keyHash     payloadStringField
	resID       payloadStringField
	endOfLife   payloadStringField
}

func isJSONNull(raw json.RawMessage) bool {
	return bytes.Equal(bytes.TrimSpace(raw), []byte("null"))
}

func parsePayloadField(obj map[string]json.RawMessage, key string) payloadStringField {
	raw, ok := obj[key]
	if !ok {
		return payloadStringField{}
	}
	if isJSONNull(raw) {
		return payloadStringField{present: true}
	}
	var s string
	if err := json.Unmarshal(raw, &s); err != nil {
		return payloadStringField{present: true}
	}
	return payloadStringField{present: true, valid: true, value: s}
}

// parsePayload decodes payload.fastpath_envelope, payload.fastpath_end_of_life,
// and the payload's identity fields (id, workspace_id, key_hash,
// credit_reservation_id) using exact-key, last-key-wins JSON object
// decoding, matching Python's read_gateway_authorization. A NULL or empty
// payload, or a JSON object where fastpath_envelope is absent or null and
// fastpath_end_of_life is absent, is unleased. A non-empty payload that is not
// a JSON object, a JSON object carrying fastpath_end_of_life while
// fastpath_envelope is absent or null, or a non-null fastpath_envelope that is
// not a non-empty string reports bad so the caller lists the row for a person
// rather than guessing.
func parsePayload(payload spanner.NullString) parsedPayload {
	if !payload.Valid || payload.StringVal == "" {
		return parsedPayload{}
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal([]byte(payload.StringVal), &obj); err != nil || obj == nil {
		return parsedPayload{bad: true}
	}
	var out parsedPayload
	out.authID = parsePayloadField(obj, "id")
	out.workspaceID = parsePayloadField(obj, "workspace_id")
	out.keyHash = parsePayloadField(obj, "key_hash")
	out.resID = parsePayloadField(obj, "credit_reservation_id")
	out.endOfLife = parsePayloadField(obj, "fastpath_end_of_life")
	raw, ok := obj["fastpath_envelope"]
	if !ok || isJSONNull(raw) {
		if out.endOfLife.present {
			out.bad = true
		}
		return out
	}
	out.leased = true
	if err := json.Unmarshal(raw, &out.sealed); err != nil || out.sealed == "" {
		out.sealed = ""
		out.bad = true
	}
	return out
}

func payloadFieldMatches(f payloadStringField, want string, required bool) bool {
	if !f.present {
		return !required
	}
	return f.valid && f.value == want
}

func payloadBindingMatches(pp parsedPayload, authID, typedWS, resWS, typedKH, resKH, typedResID, walkedResID string) bool {
	if authID == "" || typedWS == "" || resWS == "" || typedKH == "" || resKH == "" ||
		typedResID == "" || walkedResID == "" ||
		typedWS != resWS || typedKH != resKH || typedResID != walkedResID {
		return false
	}
	req := pp.leased
	return payloadFieldMatches(pp.authID, authID, req) &&
		payloadFieldMatches(pp.workspaceID, typedWS, req) &&
		payloadFieldMatches(pp.keyHash, typedKH, req) &&
		payloadFieldMatches(pp.resID, typedResID, req)
}

// endOfLifeMatches verifies that an explicitly present payload
// fastpath_end_of_life equals the envelope's authenticated EndOfLife at
// microsecond precision, matching the truncation performed by both writers
// (gwauth.EndOfLifeText and Python's fastpath_frontdoor._parse_time). A
// genuinely absent field stays compatible; a present null, non-string, empty,
// or unparseable value does not match.
func endOfLifeMatches(f payloadStringField, signed time.Time) bool {
	if !f.present {
		return true
	}
	if !f.valid || signed.IsZero() {
		return false
	}
	parsed, err := time.Parse(time.RFC3339Nano, f.value)
	if err != nil || parsed.IsZero() {
		return false
	}
	return parsed.UTC().Truncate(time.Microsecond).Equal(signed.UTC().Truncate(time.Microsecond))
}

func sameNullTime(a, b spanner.NullTime) bool {
	if a.Valid != b.Valid {
		return false
	}
	return !a.Valid || a.Time.Equal(b.Time)
}

type freshReservation struct {
	settled      bool
	createdAt    spanner.NullTime
	createdAtBad bool
	workspaceID  spanner.NullString
	keyHash      spanner.NullString
	authID       spanner.NullString
}

func readFreshReservation(ctx context.Context, txn rowReader, reservationID string) (bool, freshReservation, error) {
	rrow, err := txn.ReadRowWithOptions(ctx, "tr_reservation", spanner.Key{reservationID},
		[]string{"settled", "created_at", "workspace_id", "key_hash", "authorization_id"}, lowPriorityRead(backfillOp))
	if errors.Is(err, spanner.ErrRowNotFound) {
		return false, freshReservation{}, nil
	}
	if err != nil {
		return false, freshReservation{}, err
	}
	var r freshReservation
	if err := rrow.Column(0, &r.settled); err != nil {
		return false, freshReservation{}, err
	}
	if err := rrow.Column(1, &r.createdAt); err != nil {
		r.createdAt = spanner.NullTime{}
		r.createdAtBad = true
	}
	if err := rrow.Column(2, &r.workspaceID); err != nil {
		return false, freshReservation{}, err
	}
	if err := rrow.Column(3, &r.keyHash); err != nil {
		return false, freshReservation{}, err
	}
	if err := rrow.Column(4, &r.authID); err != nil {
		return false, freshReservation{}, err
	}
	return true, r, nil
}

// freshReservationMatches checks that the reservation read by primary key in
// the candidate transaction still matches the walked snapshot and the fresh
// authorization's workspace and key hash. A normal concurrent settle marks both
// rows settled in one transaction (classified as backfillChanged by the caller);
// only the reservation flipping to settled while the authorization remains open
// is a linkage mismatch.
func freshReservationMatches(walked walkedAuth, walkedRes openReservation, freshWS, freshKH string,
	freshSettled bool, res freshReservation) bool {
	if freshWS == "" || freshWS != walked.workspaceID {
		return false
	}
	if freshKH == "" || freshKH != walked.keyHash {
		return false
	}
	if !res.authID.Valid || res.authID.StringVal != walked.authorizationID {
		return false
	}
	if !res.workspaceID.Valid || res.workspaceID.StringVal != freshWS || res.workspaceID != walkedRes.workspaceID {
		return false
	}
	if !res.keyHash.Valid || res.keyHash.StringVal != freshKH || res.keyHash != walkedRes.keyHash {
		return false
	}
	if res.createdAtBad || walkedRes.createdAtBad || !sameNullTime(res.createdAt, walkedRes.createdAt) {
		return false
	}
	if res.settled && !freshSettled {
		return false
	}
	return true
}

type backfillOutcome int

const (
	backfillEligible backfillOutcome = iota
	backfillChanged
	backfillUnopenable
	backfillMissingLease
	backfillRetiredLease
	backfillLinkageMismatch
	backfillOrphanReservation
)

type backfillResolution struct {
	outcome         backfillOutcome
	ref             LeaseRef
	wasRetired      bool
	replacementAuth string
	replacementHold string
	observedAuth    string
	observedHold    string
}

type backfillReader interface {
	readAuth(ctx context.Context, authID string) (bool, walkedAuth, error)
	readReservation(ctx context.Context, reservationID string) (bool, freshReservation, error)
	readSingleReservationLink(ctx context.Context, authID, wantResID string) (bool, error)
	readLeaseRetired(ctx context.Context, ref LeaseRef) (bool, bool, error)
}

type spannerBackfillReader struct {
	txn rowReader
}

func (r spannerBackfillReader) readAuth(ctx context.Context, authID string) (bool, walkedAuth, error) {
	return readFreshAuth(ctx, r.txn, authID)
}

func (r spannerBackfillReader) readReservation(ctx context.Context, reservationID string) (bool, freshReservation, error) {
	return readFreshReservation(ctx, r.txn, reservationID)
}

func (r spannerBackfillReader) readSingleReservationLink(ctx context.Context, authID, wantResID string) (bool, error) {
	return readSingleReservationLink(ctx, r.txn, authID, wantResID)
}

func (r spannerBackfillReader) readLeaseRetired(ctx context.Context, ref LeaseRef) (bool, bool, error) {
	return readLeaseRetired(ctx, r.txn, ref)
}

func readFreshAuth(ctx context.Context, txn rowReader, authID string) (bool, walkedAuth, error) {
	row, err := txn.ReadRowWithOptions(ctx, "tr_gateway_authorization", spanner.Key{authID},
		[]string{"workspace_id", "key_hash", "reservation_id", "settled", "lease_id", "payload"}, lowPriorityRead(backfillOp))
	if errors.Is(err, spanner.ErrRowNotFound) {
		return false, walkedAuth{}, nil
	}
	if err != nil {
		return false, walkedAuth{}, err
	}
	a := walkedAuth{authorizationID: authID}
	if err := row.Columns(&a.workspaceID, &a.keyHash, &a.reservationID, &a.settled, &a.leaseID, &a.payload); err != nil {
		return false, walkedAuth{}, err
	}
	return true, a, nil
}

func readSingleReservationLink(ctx context.Context, txn rowReader, authID, wantResID string) (bool, error) {
	idxOpts := lowPriorityRead(backfillOp)
	idxOpts.Index = reservationByAuthorizationIndex
	idxOpts.Limit = 2
	resCount := 0
	matched := false
	err := txn.ReadWithOptions(ctx, "tr_reservation", spanner.Key{authID}.AsPrefix(),
		[]string{"reservation_id"}, idxOpts).Do(func(r *spanner.Row) error {
		var rid string
		if err := r.Column(0, &rid); err != nil {
			return err
		}
		resCount++
		if rid == wantResID {
			matched = true
		}
		return nil
	})
	if err != nil {
		return false, err
	}
	return resCount == 1 && matched, nil
}

func readLeaseRetired(ctx context.Context, txn rowReader, ref LeaseRef) (exists, retired bool, err error) {
	lrow, err := txn.ReadRowWithOptions(ctx, "tr_lease", ref.key(), []string{"retire_at"}, lowPriorityRead(backfillOp))
	if errors.Is(err, spanner.ErrRowNotFound) {
		return false, false, nil
	}
	if err != nil {
		return false, false, err
	}
	var retireAt spanner.NullTime
	if err := lrow.Column(0, &retireAt); err != nil {
		return false, false, err
	}
	return true, retireAt.Valid, nil
}

func verifyReplacementAuth(ctx context.Context, r backfillReader, walkedAuthID, resID string,
	res freshReservation, open OpenEnvelopeFunc) (bool, string, error) {
	if !res.authID.Valid || res.authID.StringVal == "" || res.authID.StringVal == walkedAuthID {
		return false, "", nil
	}
	otherID := res.authID.StringVal
	found, other, err := r.readAuth(ctx, otherID)
	if err != nil || !found || other.settled {
		return false, "", err
	}
	rr := openReservation{
		reservationID:   resID,
		authorizationID: res.authID,
		createdAt:       res.createdAt,
		createdAtBad:    res.createdAtBad,
		workspaceID:     res.workspaceID,
		keyHash:         res.keyHash,
	}
	pp, linkageOK := classifyOpenAuth(rr, other, authReservationLink{count: 1, single: resID})
	var (
		observedHold string
		env          verifiedEnvelope
		envOutcome   backfillOutcome
	)
	if pp.leased && !pp.bad {
		env, envOutcome = checkAlreadySetEnvelope(open, other, pp)
		observedHold = env.auth
	}
	if !other.reservationID.Valid || other.reservationID.StringVal != resID {
		return false, observedHold, nil
	}
	unique, err := r.readSingleReservationLink(ctx, otherID, resID)
	if err != nil {
		return false, "", err
	}
	if !unique || !linkageOK || pp.bad {
		return false, observedHold, nil
	}
	if !other.leaseID.Valid || other.leaseID.StringVal == "" {
		return !pp.leased, observedHold, nil
	}
	if !pp.leased || envOutcome != backfillEligible {
		return false, observedHold, nil
	}
	exists, retired, err := r.readLeaseRetired(ctx, LeaseRef{Workspace: other.workspaceID, LeaseID: env.lease})
	if err != nil {
		return false, "", err
	}
	if !exists || retired {
		return false, observedHold, nil
	}
	return true, env.auth, nil
}

func resolveCandidateInTxn(ctx context.Context, txn rowReader, walked walkedAuth, walkedRes openReservation,
	walkedEnv verifiedEnvelope, open OpenEnvelopeFunc) (backfillResolution, error) {
	return resolveCandidate(ctx, spannerBackfillReader{txn: txn}, walked, walkedRes, walkedEnv, open)
}

func resolveCandidate(ctx context.Context, r backfillReader, walked walkedAuth, walkedRes openReservation,
	walkedEnv verifiedEnvelope, open OpenEnvelopeFunc) (backfillResolution, error) {
	walkedResID := walkedRes.reservationID
	found, fresh, err := r.readAuth(ctx, walked.authorizationID)
	if err != nil {
		return backfillResolution{}, err
	}
	if !found {
		resFound, res, rerr := r.readReservation(ctx, walkedResID)
		if rerr != nil {
			return backfillResolution{}, rerr
		}
		if resFound && !res.settled {
			valid, holdAuth, verr := verifyReplacementAuth(ctx, r, walked.authorizationID, walkedResID, res, open)
			if verr != nil {
				return backfillResolution{}, verr
			}
			if !valid {
				got := backfillResolution{outcome: backfillOrphanReservation}
				if holdAuth != "" && res.authID.Valid {
					got.observedAuth = res.authID.StringVal
					got.observedHold = holdAuth
				}
				return got, nil
			}
			return backfillResolution{
				outcome:         backfillChanged,
				replacementAuth: res.authID.StringVal,
				replacementHold: holdAuth,
			}, nil
		}
		return backfillResolution{outcome: backfillChanged}, nil
	}
	pp := parsePayload(fresh.payload)
	var (
		freshEnv     verifiedEnvelope
		freshEnvOpen bool
		obs          backfillResolution
	)
	if !fresh.settled && pp.leased && !pp.bad {
		if fresh.payload == walked.payload && fresh.workspaceID == walked.workspaceID {
			freshEnv, freshEnvOpen = walkedEnv, true
		} else {
			freshEnv, freshEnvOpen = openEnvelope(open, pp.sealed, fresh.workspaceID)
			if freshEnv.auth != "" {
				obs.observedAuth = walked.authorizationID
				obs.observedHold = freshEnv.auth
			}
		}
	}
	withOutcome := func(o backfillOutcome) backfillResolution {
		out := obs
		out.outcome = o
		return out
	}
	// Check linkage, fresh reservation fields, index uniqueness, and payload
	// binding before returning backfillChanged so a competing update that
	// breaks linkage while setting lease_id or settled is reported as a
	// mismatch (while preserving any verified hold opened above).
	if !fresh.reservationID.Valid || fresh.reservationID.StringVal == "" || fresh.reservationID.StringVal != walkedResID {
		return withOutcome(backfillLinkageMismatch), nil
	}
	resFound, res, err := r.readReservation(ctx, walkedResID)
	if err != nil {
		return backfillResolution{}, err
	}
	if !resFound || !freshReservationMatches(walked, walkedRes, fresh.workspaceID, fresh.keyHash, fresh.settled, res) {
		return withOutcome(backfillLinkageMismatch), nil
	}
	unique, err := r.readSingleReservationLink(ctx, walked.authorizationID, walkedResID)
	if err != nil {
		return backfillResolution{}, err
	}
	if !unique {
		return withOutcome(backfillLinkageMismatch), nil
	}
	if !payloadBindingMatches(pp, walked.authorizationID, fresh.workspaceID, res.workspaceID.StringVal,
		fresh.keyHash, res.keyHash.StringVal, fresh.reservationID.StringVal, walkedResID) {
		return withOutcome(backfillLinkageMismatch), nil
	}
	if fresh.settled {
		if fresh.payload != walked.payload && !endOfLifeMatches(pp.endOfLife, walkedEnv.endOfLife) {
			return withOutcome(backfillLinkageMismatch), nil
		}
		return withOutcome(backfillChanged), nil
	}
	if pp.bad {
		return withOutcome(backfillUnopenable), nil
	}
	// A still-open candidate must keep the envelope identity verified at the
	// snapshot: losing the envelope, changing fastpath_end_of_life away from
	// the signed instant, or opening to a different lease, hold authorization,
	// or end-of-life is a linkage mismatch, never skipped or adopted.
	if !pp.leased {
		return withOutcome(backfillLinkageMismatch), nil
	}
	if !freshEnvOpen {
		return withOutcome(backfillUnopenable), nil
	}
	if !sameVerifiedEnvelope(freshEnv, walkedEnv) || !endOfLifeMatches(pp.endOfLife, freshEnv.endOfLife) {
		return withOutcome(backfillLinkageMismatch), nil
	}
	hasLease := fresh.leaseID.Valid && fresh.leaseID.StringVal != ""
	if hasLease && fresh.leaseID.StringVal != walkedEnv.lease {
		return withOutcome(backfillLinkageMismatch), nil
	}
	ref := LeaseRef{Workspace: fresh.workspaceID, LeaseID: walkedEnv.lease}
	leaseExists, retired, err := r.readLeaseRetired(ctx, ref)
	if err != nil {
		return backfillResolution{}, err
	}
	if !leaseExists {
		out := withOutcome(backfillMissingLease)
		out.ref = ref
		return out, nil
	}
	if hasLease {
		if retired {
			out := withOutcome(backfillRetiredLease)
			out.ref = ref
			out.wasRetired = true
			return out, nil
		}
		return withOutcome(backfillChanged), nil
	}
	out := withOutcome(backfillEligible)
	out.ref = ref
	out.wasRetired = retired
	return out, nil
}

func (s *Store) checkBackfillCandidate(ctx context.Context, walked walkedAuth, walkedRes openReservation,
	walkedEnv verifiedEnvelope, open OpenEnvelopeFunc, txnTimeout time.Duration) (backfillResolution, error) {
	txCtx, cancel := context.WithTimeout(ctx, txnTimeout)
	defer cancel()
	ro := s.client.ReadOnlyTransaction()
	defer ro.Close()
	got, err := resolveCandidateInTxn(txCtx, ro, walked, walkedRes, walkedEnv, open)
	if err != nil {
		return backfillResolution{}, sanitizeOpErr(backfillOp, "authorization_id", walked.authorizationID, err)
	}
	return got, nil
}

func (s *Store) applyBackfillCandidate(ctx context.Context, walked walkedAuth, walkedRes openReservation,
	walkedEnv verifiedEnvelope, open OpenEnvelopeFunc, txnTimeout time.Duration) (backfillResolution, bool, error) {
	txCtx, cancel := context.WithTimeout(ctx, txnTimeout)
	defer cancel()
	var got backfillResolution
	var cleared bool
	_, err := s.client.ReadWriteTransactionWithOptions(txCtx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		got, cleared = backfillResolution{outcome: backfillChanged}, false
		if s.backfillAttempt != nil {
			if err := s.backfillAttempt(walked.authorizationID); err != nil {
				return err
			}
		}
		var err error
		got, err = resolveCandidateInTxn(ctx, txn, walked, walkedRes, walkedEnv, open)
		if err != nil || got.outcome != backfillEligible {
			return err
		}
		n, err := txn.UpdateWithOptions(ctx, spanner.Statement{
			SQL: `UPDATE tr_gateway_authorization SET lease_id = @lease
			       WHERE authorization_id = @a AND workspace_id = @w AND key_hash = @k AND reservation_id = @r
			         AND settled = FALSE AND (lease_id IS NULL OR lease_id = '')`,
			Params: map[string]any{"a": walked.authorizationID, "w": got.ref.Workspace, "k": walked.keyHash, "r": walkedRes.reservationID, "lease": got.ref.LeaseID},
		}, lowPriority(backfillOp))
		if err != nil {
			return err
		}
		if n != 1 {
			return errBackfillAuthChanged
		}
		if got.wasRetired {
			ln, err := txn.UpdateWithOptions(ctx, spanner.Statement{
				SQL: `UPDATE tr_lease SET retire_at = NULL
				       WHERE workspace_id = @w AND lease_id = @l AND retire_at IS NOT NULL`,
				Params: got.ref.params(),
			}, lowPriority(backfillOp))
			if err != nil {
				return err
			}
			if ln != 1 {
				return errBackfillLeaseChanged
			}
			cleared = true
		}
		return nil
	}, lowPriorityTxn(backfillOp))
	if err != nil {
		switch {
		case errors.Is(err, errBackfillAuthChanged):
			return backfillResolution{}, false, opCodeError(backfillOp, "authorization_id", walked.authorizationID, "authorization_changed")
		case errors.Is(err, errBackfillLeaseChanged):
			return backfillResolution{}, false, opCodeError(backfillOp, "authorization_id", walked.authorizationID, "lease_changed")
		default:
			return backfillResolution{}, false, sanitizeOpErr(backfillOp, "authorization_id", walked.authorizationID, err)
		}
	}
	return got, cleared, nil
}
