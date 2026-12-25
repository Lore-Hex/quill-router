// Command fastpathctl turns the fast path on or off for a workspace, and
// says whether one turned off is done (docs/design/fast-admission-
// production-rollout.md, W1 and W2).
//
//	fastpathctl -database projects/P/instances/I/databases/D enable WORKSPACE
//	fastpathctl -database projects/P/instances/I/databases/D disable WORKSPACE
//	fastpathctl -database projects/P/instances/I/databases/D status WORKSPACE
//	fastpathctl -database projects/P/instances/I/databases/D disable-all
//	fastpathctl -database projects/P/instances/I/databases/D node ADDRESS
//	fastpathctl -database projects/P/instances/I/databases/D [-funded MICRO] audit WORKSPACE
//	fastpathctl -database projects/P/instances/I/databases/D decide on|off|status WORKSPACE [-cloud gcp] [-region us-central1]
//	fastpathctl -database D decide delete WORKSPACE [-cloud gcp] [-region us-central1] [-follow-wildcard]
//	fastpathctl -database D decide wildcard on|off|status [-cloud gcp] [-region us-central1]
//	fastpathctl -database projects/P/instances/I/databases/D decide-off-all
//	fastpathctl -database projects/P/instances/I/databases/D decide-restore -at TS
//	fastpathctl -database projects/P/instances/I/databases/D ready WORKSPACE [-required-tier N] [-floor F] [-allowance-tier2 A2] [-allowance-tier1 A1]
//	fastpathctl -database projects/P/instances/I/databases/D release WORKSPACE
//	fastpathctl -database projects/P/instances/I/databases/D release-all
//	fastpathctl -database projects/P/instances/I/databases/D enabler pause|resume|arm
//	fastpathctl -database projects/P/instances/I/databases/D release-stamped TS [-yes]
//	fastpathctl -database projects/P/instances/I/databases/D hold-backfill
//	fastpathctl -database projects/P/instances/I/databases/D holds
//	fastpathctl -database projects/P/instances/I/databases/D lease-id-backfill -checked-at TS (-key FILE | -key-secret V [-accept-key-secrets V,...]) [-yes]
//	fastpathctl -database projects/P/instances/I/databases/D lease-census -t TS [-yes]
//	fastpathctl -database projects/P/instances/I/databases/D refill WORKSPACE LEASE
//
// disable revokes the workspace's open leases with the switch, and
// disable-all turns every workspace off and revokes every open lease, the one
// switch that empties the allow-list. Each holds what it stops, in the same
// transaction (docs/design/fast-admission-widening.md, section 5.6), so the
// enabler never turns it on again: disable holds the workspace, reason
// operator, and disable-all writes the fleet hold '*' and a kill row whose
// time, the at it prints, is the changed_at of every row it turned off.
// enable removes the workspace's hold with the switch. status reads
// the workspace's rows by its keys, read only, and exits 0 once it is off
// with no lease open or draining, no closed lease not yet retired, nothing
// its leases' donors hold, no pack's work pending and no staged record, and
// 3 until then: turning a workspace off waits on it before any node stops
// (W2). When a closed lease is not yet retired, status lists it and the
// authorization id of an open row that keeps it, if any. node reads a node's row and the
// open leases it owns, and exits 0 once it is marked leaving and owns none,
// so a deploy may stop it, and 3 until then (W8). audit reads a workspace's
// rows in one snapshot and holds them to the design's identity (§4.7: each
// credit shard's reservation is its live leases' donors' remaining
// allocation, each lease's allocation and consumption its donors' sums, and
// the debt marks as the headroom has them), to each shard's usage not below
// what the retained leases booked on it, to each lease's retained packs: one winner
// per authorization, their charges summing to what the lease booked, and to its
// open holds: each one the auditor can reap (Store.CheckHolds); read
// only, with the
// workspace's status and sums (credits, usage, reservations, leases by state,
// what the leases booked) beside: exit 0 when the rows keep them, 3 with each
// way they do not, after every run of the load (rollout P1). One thing no
// row says is the operator's to assert: -funded MICRO holds the credit rows'
// total credits to what funded the workspace. A command whose answer cannot
// be written exits 1.
//
// decide sets or reads who decides the workspace's authorizations at the
// edge (tr_fastpath_edge_decide): on, its edge nodes of the cloud answer
// them for the region themselves, off they pass them on. A workspace with
// no row of its own follows the wildcard row of the cloud and region, and
// with no wildcard row there decides nowhere; its own row, on or off, wins
// over the wildcard (docs/design/fast-admission-widening.md section 6), so
// decide off is an override that holds under the wildcard. The cloud is gcp
// and the region us-central1 unless -cloud or -region, before the command
// or after the workspace, say otherwise, except that without -region, gcp's
// decide off, decide wildcard off and both statuses cover every region the
// wildcard may name (us-central1, us-east4, europe-west4, us-west1): the
// stop is
// whole and status reads the worst case. decide status reports the
// workspace's effective answer, by its own row or the wildcard, with via
// (own, wildcard or none) and every row of the workspace's beside, in the
// first region where it decides, and each region's decision under regions:
// exit 0 while it decides in none of them and 3 while it decides in any.
// decide delete removes the workspace's row for the cloud and region, exit 0
// when there was one and 3 when there was none, and only ever stops one
// deciding: it refuses, exit 2 and nothing written, to remove an off row
// while the wildcard there is on, since the workspace would then decide,
// unless -follow-wildcard, which removes it and says so. decide delete '*'
// removes the wildcard row itself, so every workspace without a row of its
// own stops deciding there. decide wildcard on, off and status set and read
// the wildcard row (status exits 3 while it is on); on and off write only
// gcp in us-central1, us-east4, europe-west4 and us-west1, the cloud and
// regions the widening covers, and refuse any other, exit 2; decide wildcard off is the same stop as deleting it
// and keeps the row for decide-restore.
// decide-off-all turns every row off, the wildcard's too, and prints the
// commit timestamp they all keep; decide-restore -at that timestamp turns
// back on exactly the rows whose changed_at it is and that are off, exit 3
// when there were none, so an override turned off before the kill stays
// off. None of them touches the switch or the leases: disable is still what
// turns a workspace off.
//
// ready asks the store whether a grant could reach the workspace with the
// fleet's money settings (docs/design/fast-admission-widening.md, (b) and
// section 8.2), read only and by the grant's own check
// (store.GrantReadiness): enabled, not in debt, not paused, every credit
// shard at -required-tier or above and not latched, the workspace's tier
// one with an allowance, and headroom above -floor. Each defaults to the
// node's own default, today's values, and is held to the node's bounds. It
// exits 0 when a grant could reach the workspace, 3 when one would be
// refused, with the refusal beside, and 2 for a setting out of bounds,
// before the store is opened. Only a grant weighs an allowance against a
// lease's amount, so ready asks only whether the workspace's tier has one:
// tier 3's always does, and -allowance-tier2 and -allowance-tier1, the
// node's, say whether tiers 2 and 1 do (0, the default, is none).
//
// Holds are what the enabler reads before each of its writes (section 5.6).
// release removes a workspace's hold without enabling it, exit 0, or 3 when
// it had none; it refuses, exit 2 and nothing written, while the enabler is
// paused ("resume first"). release-all removes the fleet hold and every kill
// row in one transaction, exit 0, or 3 when there was neither, and refuses
// in the same way under a pause. enabler pause holds the enabler, so it
// writes nothing until resumed; pausing while paused keeps the first pause's
// time. enabler resume removes the pause only in the same transaction as a
// backfill since it: every row turned off at or after the pause with no hold
// of its own is held, reason paused, but those a kill stopped, which stay the
// kill's; it prints its window [from, until), and how many rows it held, how
// many it left to a kill and how many already had a hold. It exits 3 when
// there is no pause, and refuses, exit 2 and nothing written, while any row
// is enabled with a hold of its own, printing them: enable or disable each
// first. enabler arm lets the enabler write, and refuses, exit 2, unless every
// row turned off has a hold of its own, printing those that do not.
// release-stamped TS prints the holds of reason paused on rows whose
// changed_at is exactly TS, as an older release's disable-all stamped them,
// and removes them only with -yes; exit 3 when there are none. It refuses to
// write under a pause, as release does. hold-backfill holds, reason backfill,
// every row turned off with no hold of its own, and refuses, exit 2, once
// the enabler is armed. holds prints the hold table, the kills, the rows
// enabled and held, and every row turned off with no hold of its own
// (unheld_disabled, under_kill and other as the enabler's report has them),
// read only: exit 0 when there is none of the last, 3 while there is.
//
// lease-id-backfill walks every open reservation through
// tr_reservation_by_expiry (settled = false) in bounded pages. The first page
// read fixes a Spanner read timestamp, and every later page in both phases
// reads at that exact timestamp so each reservation is counted once; rows
// inserted after it are new writers' rows once the old-writer wait passed. It
// refuses, exit 2 and nothing written, when -checked-at is later than the
// walk's read timestamp. For each walked open reservation, a NULL or empty authorization_id or an
// authorization_id absent from tr_gateway_authorization fails closed into
// linkage_mismatch_ids by reservation id. For each found authorization, it
// checks tr_gateway_authorization.reservation_id,
// tr_gateway_authorization.key_hash, tr_reservation.workspace_id,
// tr_reservation.key_hash, and (for open authorizations)
// tr_reservation_by_authorization at that snapshot to confirm the walked
// reservation is its own, shares its workspace_id and key_hash, and is the only
// reservation pointing at it, and requires payload.id, payload.workspace_id,
// payload.key_hash, and payload.credit_reservation_id to equal the
// authorization id, typed authorization and reservation workspace_id, typed
// authorization and reservation key_hash, typed reservation_id, and walked
// reservation id (all four required on a leased payload with non-null
// fastpath_envelope; on an unleased payload every present identity field must
// match while genuinely absent legacy fields stay compatible). For an open authorization whose lease_id is already set, it
// also opens payload.fastpath_envelope (checking workspace and
// store.LeaseOfAuthorization(env.Auth)), requires lease_id to equal the
// envelope's lease and any present payload.fastpath_end_of_life to match the
// envelope's signed EndOfLife at microsecond precision (matching the writers'
// truncation), and reads tr_lease by primary key (once per distinct
// (workspace_id, lease_id) per page snapshot) to verify the lease exists with
// retire_at IS NULL; unreadable payloads or unopenable envelopes go to
// unopenable_ids, unleased payloads or disagreeing lease_id values go to
// linkage_mismatch_ids, missing lease rows go to missing_lease_ids, and leases
// with retire_at set go to retired_lease_ids (never rewritten, and the reported
// row's own action does not clear retire_at) rather than already_set. A payload
// carrying fastpath_end_of_life while fastpath_envelope is missing or null goes
// to unopenable_ids (early or late, in snapshot or candidate transaction; not
// unleased, and excluded from after_checked_at only when fastpath_envelope is
// absent or null at the snapshot). Every verified owner hold identity (env.Auth)
// opened in any phase (snapshot including already-set and otherwise ineligible
// rows, fresh candidate reads, and replacement checks whether valid or rejected)
// is recorded across all pages of one run with all claimants kept (never
// overwritten or dropped; a valid replacement adds its own observation without
// erasing the snapshot claimant); if distinct open gateway authorizations share
// one hold, every colliding gateway authorization id (never env.Auth) goes to
// linkage_mismatch_ids and the later row is not written or counted in
// already_set (an earlier row's already_set count or a prior replacement's
// changed_before_write count is also removed), while distinct holds on one lease
// stay valid. Rows with
// missing or inconsistent linkage are listed in linkage_mismatch_ids and never
// written. Stated limit:
// because tr_gateway_authorization has no index enumerating open rows lacking
// lease_id and a full table scan is not allowed, an open leased authorization
// whose reservation is already settled or instead points to another
// authorization pointing back to that reservation is not reachable by this
// walk; from consistent rows, no production writer (including a crash between
// the two commits of the two-commit fallback or the leased settle path) can
// produce them. Starting from a hand-made payload_only inconsistency, the
// Python refund path can settle one authorization together with another's
// reservation; that state is likewise outside the walk. Those states are
// reachable only by a hand-made inconsistency, are not enumerable without a
// full table scan, and are invisible to every existing reservation-driven
// reaper too. For each open authorization missing
// lease_id at the walk's snapshot whose payload holds a non-null
// fastpath_envelope, if its own reservation committed at or after -checked-at
// (or tr_reservation.created_at is NULL or unreadable), its authorization id is
// recorded in after_checked_at_ids directly from the snapshot regardless of
// payload binding or opening the envelope (so an unopenable envelope can appear
// in both after_checked_at_ids and unopenable_ids, and a mismatched leased row
// in both after_checked_at_ids and linkage_mismatch_ids) and whatever the fresh
// per-row transaction later finds (settled, given a lease_id, or gone), and it
// is left untouched in dry run and apply alike, so a rerun or lost commit reply
// can never turn it into already_set. It opens payload.fastpath_envelope using
// the front door's current and accepted keys (-key, development only, or
// -key-secret with optional -accept-key-secrets, pinned versions only) and
// verifies that its workspace matches the row, its lease matches
// store.LeaseOfAuthorization(env.Auth), and any present fastpath_end_of_life
// matches the envelope's signed EndOfLife at microsecond precision. Otherwise, with -yes, one
// LOW-priority read-write transaction per row (bounded by store.DefaultTxnTimeout
// inside -timeout) re-reads the authorization (if gone, reading the walked
// reservation by primary key and listing that reservation id in
// linkage_mismatch_ids whenever it is still open, whatever its authorization_id
// says, unless it names an open authorization whose own pairing and lease/hold
// checks verify), its reservation by primary key (checking settled, created_at,
// workspace_id, key_hash and authorization_id against the snapshot), index
// uniqueness, payload binding (including key_hash, and present fields on
// unleased payloads), and its lease. A still-open candidate must retain its
// snapshot-verified envelope identity (losing fastpath_envelope, changing
// fastpath_end_of_life away from the signed instant, or opening to another
// lease, hold authorization, or end-of-life goes to linkage_mismatch_ids and is
// never written; a concurrent settlement
// still counts as changed_before_write). If lease_id was filled concurrently on
// an open row with the matching lease, a missing or retired tr_lease row goes
// to missing_lease_ids or retired_lease_ids (without clearing retire_at) rather
// than changed_before_write. Otherwise it writes lease_id, and clears
// retire_at if the lease was retired but not yet deleted. Without -yes it
// writes nothing and reports what it would write. Rows whose lease is already
// gone, already-set or concurrently filled rows whose lease has retire_at set,
// rows whose reservation linkage or payload binding is missing or inconsistent,
// or whose envelope cannot be opened or fails the workspace/lease check are
// listed by authorization id alone (or reservation id when an open reservation
// has no authorization_id or names an absent authorization). It exits 0 when
// clean, 4 when any late row exists (winning over 3 and 0), 3 when any row is
// listed for a person (and no late row exists), 2 on invalid arguments or
// refusal, and 1 on a read or write error (sanitized to omit workspace ids,
// keys and raw row keys). -checked-at and lease-census's -t require UTC RFC
// 3339 timestamps ending in Z.
//
// lease-census checks whether any open leased authorization row was created
// before T plus one minute (docs/design/fast-admission-terminals.md, section
// 4.1). It refuses, exit 2, earlier than an hour after T. One read-only
// transaction lists every unretired lease via tr_lease_by_retirement, one state
// at a time. Then for each listed lease, with -yes, one LOW-priority read-write
// transaction (bounded by store.DefaultTxnTimeout inside -timeout) skips a
// lease retired since, raises admit_floor to the cutoff (never lowers it), and
// reads tr_gateway_authorization_by_lease by the full (lease_id, false) prefix
// with no limit, stopping at the first open row with created_at < cutoff.
// Without -yes it reads only and raises no floor. Because
// tr_gateway_authorization_by_lease stores only created_at (not payload) and
// lease-census takes no envelope keys, it cannot verify fastpath_envelope
// against lease_id or check retired leases; run lease-id-backfill -yes to exit
// 0 beforehand. Both lease-id-backfill and
// lease-census refuse (exit 2) before loading keys or opening Spanner when
// debug logging variables (GOOGLE_SDK_GO_LOGGING_LEVEL, GODEBUG with
// http2debug=1 or http2debug=2, or GRPC_GO_LOG_*) are set, or when -timeout
// exceeds 6 hours. It exits 0 when no listed lease's seek found a row, 3
// listing the matching lease ids, 2 on invalid arguments or refusal, and 1 on
// a read or write error (sanitized to omit workspace ids, keys and raw row
// keys).
//
// refill replays a draining lease stopped at a gap from the settle log's Cloud
// Storage archive (docs/design/fast-admission-and-batched-settlement.md,
// section 4.8). The archive's bucket (tr-fastpath-archive-settle-log-P) and
// subscription (settle-log-archive) follow from the project P in -database and
// the lease's region, which their names have too (settlelog.Archive) unless it
// is the first; the prefix is settle-log/. It reads the lease's granted_at,
// samples the subscription's oldest_unacked_message_age before listing and
// reading the archive over the lease's window, and runs auditor.Refill with a
// tick later than any node's skew allowance asks for (store.MaxSkew). Before anything is
// written, it prints the read counts, timestamps and the design's two trust
// questions to standard error and reads one line from standard input; only a
// whole line that is yes proceeds, and -yes is refused. It prints one JSON
// object to standard output and exits 0 when done, 3 when a
// completeness check or the operator declines, 2 on invalid arguments, and 1 on
// any other error. -timeout covers the whole command, waiting for the
// operator's answer included; its 30s default is short for refill.
//
// Flags go before the command, except that decide and ready also accept their
// flags after the workspace, decide-restore, lease-id-backfill and lease-census
// accept their flags after the command, and release-stamped accepts -yes after
// TS: Go's flags end at the command, so a word after it is the workspace or
// address however it looks. A WORKSPACE is a workspace's id as the routing
// snapshot takes one, beginning with a letter or digit, and an ADDRESS a
// node's host:port; anything else, a flag such as -h among them, is refused
// with the usage, exit 2, before the store is opened. decide delete alone
// takes any workspace the table can hold, so a row written under a malformed
// one can be removed, and '*', the wildcard row. -follow-wildcard is decide
// delete's alone, -at decide-restore's, -yes belongs to release-stamped,
// lease-id-backfill and lease-census, -checked-at, -key, -key-secret and
// -accept-key-secrets belong to lease-id-backfill, and -t is lease-census's
// alone. enable and release take a workspace's id alone, so never '*', '#pause'
// or '#armed', the hold table's own rows. With SPANNER_EMULATOR_HOST set, the
// client reaches the emulator instead.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"regexp"
	"slices"
	"strings"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/option"

	"github.com/Lore-Hex/quill-router/fastpath/internal/archive"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// notDone is status's exit code for a workspace turned off with something of
// the fast path left of it, decide status's for a workspace that decides,
// and ready's for a workspace a grant would refuse.
const notDone = 3

// keptLeasesLimit bounds the unretired closed leases status lists.
const keptLeasesLimit = 100

// maxLeaseCommandTimeout caps -timeout for lease-id-backfill and lease-census
// well inside the database's one-day version retention period
// (scripts/deploy/infra.sh) so a fixed read timestamp stays readable. Other
// commands are not capped here.
const maxLeaseCommandTimeout = 6 * time.Hour

func main() {
	code, err := run(context.Background(), os.Args[1:], os.Stdout, open)
	if err != nil {
		fmt.Fprintln(os.Stderr, "fastpathctl:", err)
	}
	os.Exit(code)
}

// open is the store at the database with the configuration, closed by its
// second result.
func open(ctx context.Context, database string, cfg store.Config) (*store.Store, func(), error) {
	client, err := spanner.NewClient(ctx, database)
	if err != nil {
		return nil, nil, err
	}
	s, err := store.New(client, cfg)
	if err != nil {
		client.Close()
		return nil, nil, err
	}
	return s, client.Close, nil
}

// workspaceForm is the routing snapshot's form of a workspace's id
// (internal/routingsnapshot/edgepolicy.go), beginning with a letter or a
// digit, so a flag after the command is not taken for a workspace.
var workspaceForm = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_./:@+\-]{0,63}$`)

// addressForm is a node's address, host:port, its host a name, an IPv4
// address or a bracketed IPv6 one, beginning with a letter, a digit or the
// bracket, so a flag after the command is not taken for an address.
var addressForm = regexp.MustCompile(`^[A-Za-z0-9\[][A-Za-z0-9._:\[\]\-]{0,254}$`)

// The cloud and regions decide wildcard on and off write
// (docs/design/fast-admission-widening.md section 4(c): the AWS and Azure
// planes stay out). The region is the request's (gwauth.ChooseRegion), not
// the deciding node's, which stays us-central1 (fastpath_pilot_regions):
// us-east4, europe-west4 and us-west1 are the enclave regions whose
// requests reach the us-central1 nodes and whose terminals all land in
// us-central1 since 2026-11-04
// (docs/runbooks/control-terminals-us-central1.md). Joseph approved
// us-east4 and europe-west4 2026-11-15, and us-west1, the fourth and last
// enclave region (enclave_regions.py), the same day. status reads any, and decide delete '*'
// removes any, both the stop direction.
const wildcardCloud = "gcp"

var wildcardRegions = []string{"us-central1", "us-east4", "europe-west4", "us-west1"}

// decideStatus is decide status's answer from the whole table and whether
// the workspace decides in the cloud and region by section 6.1's rule
// (store.EffectiveDecide): its own row there, on or off, else the
// wildcard's, else off, with via naming which. For the wildcard itself
// (decide wildcard status) its own row is the wildcard's, via own.
func decideStatus(all []store.DecideRow, read time.Time, workspace, cloud, region string) (map[string]any, bool) {
	rows := []store.DecideRow{}
	var own, wildcard *store.DecideRow
	for i, r := range all {
		if r.Workspace == workspace {
			rows = append(rows, r)
		}
		if r.Cloud != cloud || r.Region != region {
			continue
		}
		switch r.Workspace {
		case workspace:
			own = &all[i]
		case store.DecideWildcard:
			wildcard = &all[i]
		}
	}
	answer := map[string]any{"workspace": workspace, "cloud": cloud, "region": region, "found": own != nil,
		"rows": rows, "wildcard": nil, "read_at": read}
	var ownOn, wildcardOn bool
	if own != nil {
		ownOn = own.Decide
		answer["changed_at"] = own.ChangedAt
	}
	if wildcard != nil {
		wildcardOn = wildcard.Decide
		answer["wildcard"] = map[string]any{"decide": wildcard.Decide, "changed_at": wildcard.ChangedAt}
	}
	decide, via := store.EffectiveDecide(ownOn, own != nil, wildcardOn, wildcard != nil)
	answer["decide"], answer["via"] = decide, via
	return answer, decide
}

// runEnv holds the clock, environment reader, Secret Manager options, page
// size, and per-transaction timeout overrides used by (runEnv).run in tests;
// production defaults are set by run.
type runEnv struct {
	now              func() time.Time
	getenv           func(string) string
	in               io.Reader
	errOut           io.Writer
	openBucket       func(ctx context.Context, name string) (archive.Bucket, error)
	sampleMetric     func(ctx context.Context, project, subscription string, now time.Time) (time.Time, time.Duration, error)
	secretOpts       []option.ClientOption
	backfillPageSize int
	censusPageSize   int
	txnTimeout       time.Duration
}

// run is the command, its exit code and what went wrong.
func run(ctx context.Context, args []string, out io.Writer,
	open func(context.Context, string, store.Config) (*store.Store, func(), error)) (int, error) {
	return runEnv{now: time.Now, getenv: os.Getenv}.run(ctx, args, out, open)
}

func (e runEnv) run(ctx context.Context, args []string, out io.Writer,
	open func(context.Context, string, store.Config) (*store.Store, func(), error)) (int, error) {
	if e.now == nil {
		e.now = time.Now
	}
	if e.getenv == nil {
		e.getenv = os.Getenv
	}
	if e.in == nil {
		e.in = os.Stdin
	}
	if e.errOut == nil {
		e.errOut = os.Stderr
	}
	if e.openBucket == nil {
		e.openBucket = openArchiveBucket
	}
	if e.sampleMetric == nil {
		e.sampleMetric = sampleArchiveMetric
	}
	fs := flag.NewFlagSet("fastpathctl", flag.ContinueOnError)
	database := fs.String("database", "", "the database: projects/P/instances/I/databases/D")
	timeout := fs.Duration("timeout", 30*time.Second, "how long the command may take (its default is short for refill, which reads the archive and waits for the operator)")
	funded := fs.Int64("funded", -1, "audit: the micro-credits that funded the workspace, which its credit rows must sum to")
	cloud := fs.String("cloud", "gcp", "decide: the edge plane's cloud")
	region := fs.String("region", "us-central1", "decide: the region of the authorizations")
	followWildcard := fs.Bool("follow-wildcard", false,
		"decide delete: remove an off row though the wildcard is on, so the workspace follows it")
	restoreAt := fs.String("at", "", "decide-restore: the commit timestamp decide-off-all printed (RFC 3339)")
	yes := fs.Bool("yes", false, "release-stamped, lease-id-backfill, lease-census: write changes rather than only report what would change")
	checkedAtFlag := fs.String("checked-at", "",
		"lease-id-backfill: end of the verified old-writer check window (UTC RFC 3339, ending in Z)")
	censusTFlag := fs.String("t", "",
		"lease-census: anchor timestamp T; the cutoff is T plus one minute (UTC RFC 3339, ending in Z)")
	keyPath := fs.String("key", "",
		"lease-id-backfill: development only: a file with the fleet's envelope key, at least 32 bytes")
	keySecret := fs.String("key-secret", "",
		"lease-id-backfill: the fleet's envelope key as a Secret Manager version pinned by its number: projects/P/secrets/S/versions/N")
	acceptSecrets := fs.String("accept-key-secrets", "",
		"lease-id-backfill: keys also accepted when opening envelopes, as comma-separated full pinned secret versions: projects/P/secrets/S/versions/N")
	cfg := service.Defaults()
	fs.Var(service.Money{P: &cfg.Store.RequiredTier}, "required-tier",
		"ready: the trust tier the fleet's leases need (the node's -required-tier)")
	fs.Var(service.Money{P: &cfg.Store.Floor}, "floor",
		"ready: the headroom the fleet's grants leave outside leases, in microdollars (the node's -floor)")
	fs.Var(service.Money{P: &cfg.Store.AllowanceTier2}, "allowance-tier2",
		"ready: a tier-2 workspace's allowance, in microdollars, 0 for none (the node's -allowance-tier2)")
	fs.Var(service.Money{P: &cfg.Store.AllowanceTier1}, "allowance-tier1",
		"ready: a tier-1 workspace's allowance, in microdollars, 0 for none (the node's -allowance-tier1)")
	fs.Usage = func() {
		w := fs.Output()
		fmt.Fprintln(w, "Usage of fastpathctl:")
		fs.PrintDefaults()
		fmt.Fprintln(w, "lease-id-backfill limit: walks open rows of tr_reservation (settled = false) without scanning tr_gateway_authorization. An open leased authorization whose reservation is settled, or whose open reservation instead points to another authorization pointing back to that reservation, is not visited. Starting from a hand-made payload_only inconsistency, the Python refund path can settle one authorization together with another's reservation; that state is likewise outside the walk. Those states are reachable only by a hand-made inconsistency, not enumerable without a full table scan, and invisible to every existing reservation-driven reaper too.")
		fmt.Fprintln(w, "lease-id-backfill live-lease check: an open authorization whose lease_id is already set (or filled concurrently) and matches its envelope is read against tr_lease by primary key (workspace_id, lease_id). If the lease row is missing it is listed in missing_lease_ids, and if retire_at is set it is listed in retired_lease_ids (left untouched, not counted in already_set or changed_before_write), both contributing to needs_review and exiting 3 when no late row exists.")
		fmt.Fprintln(w, "refill note: -timeout covers the whole command, the operator's answer included; its 30s default is short for refill.")
	}
	if err := fs.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0, nil
		}
		return 2, err
	}
	usage := errors.New("usage: fastpathctl -database D enable|disable|status|audit WORKSPACE, node|leave|closed ADDRESS, " +
		"decide on|off|status WORKSPACE [-cloud C] [-region R], decide delete WORKSPACE [-cloud C] [-region R] " +
		"[-follow-wildcard], decide wildcard on|off|status [-cloud C] [-region R], " +
		"ready WORKSPACE [-required-tier N] [-floor F] [-allowance-tier2 A2] [-allowance-tier1 A1], " +
		"release WORKSPACE, enabler pause|resume|arm, " +
		"release-stamped TS [-yes], lease-id-backfill -checked-at TS (-key FILE | -key-secret V [-accept-key-secrets V,...]) [-yes], " +
		"lease-census -t TS [-yes], refill WORKSPACE LEASE, disable-all, release-all, hold-backfill, holds, decide-off-all or decide-restore -at TS " +
		"(note: -timeout covers the whole command, including refill's operator confirmation, and its 30s default is short for refill)")
	if *database == "" || fs.NArg() < 1 {
		return 2, usage
	}
	command, workspace := fs.Arg(0), fs.Arg(1)
	verb, wildcardVerb := "", ""
	if command == "decide" {
		if fs.NArg() < 3 {
			return 2, usage
		}
		verb, workspace = fs.Arg(1), fs.Arg(2)
		if verb == "wildcard" {
			// decide wildcard on|off|status: the row of no workspace.
			wildcardVerb, workspace = fs.Arg(2), store.DecideWildcard
		}
		// -cloud, -region and -follow-wildcard may follow the workspace.
		if err := fs.Parse(fs.Args()[3:]); err != nil {
			return 2, err
		}
		if fs.NArg() != 0 {
			return 2, usage
		}
	}
	if command == "decide-restore" || command == "lease-id-backfill" || command == "lease-census" {
		// Flags follow the command.
		if err := fs.Parse(fs.Args()[1:]); err != nil {
			return 2, err
		}
		if fs.NArg() != 0 {
			return 2, usage
		}
	}
	var stamp time.Time
	if command == "release-stamped" {
		if fs.NArg() < 2 {
			return 2, usage
		}
		at, err := time.Parse(time.RFC3339Nano, fs.Arg(1))
		if err != nil || at.IsZero() {
			return 2, fmt.Errorf("release-stamped %q is not a disable-all's printed at: %w", fs.Arg(1), usage)
		}
		stamp = at
		// -yes follows the stamp.
		if err := fs.Parse(fs.Args()[2:]); err != nil {
			return 2, err
		}
		if fs.NArg() != 0 {
			return 2, usage
		}
	}
	if command == "ready" {
		if fs.NArg() < 2 {
			return 2, usage
		}
		// The money settings may follow the workspace.
		if err := fs.Parse(fs.Args()[2:]); err != nil {
			return 2, err
		}
		if fs.NArg() != 0 {
			return 2, usage
		}
	}
	// Without -region, the stop direction (decide off, decide wildcard off)
	// and status cover every region the wildcard may name, so an operator's
	// first stop is whole once the wildcard decides beyond us-central1; on,
	// delete and an explicit -region name one region. Visit sees the flags
	// either parse set.
	seen := map[string]bool{}
	fs.Visit(func(f *flag.Flag) {
		seen[f.Name] = true
	})
	regionGiven := seen["region"]
	// -follow-wildcard is decide delete's and -at decide-restore's: on any
	// other command each would be ignored, which an operator could misread.
	if *followWildcard && (command != "decide" || verb != "delete") {
		return 2, fmt.Errorf("-follow-wildcard is decide delete's alone: %w", usage)
	}
	var restore time.Time
	if command == "decide-restore" {
		at, err := time.Parse(time.RFC3339Nano, *restoreAt)
		if err != nil || at.IsZero() {
			return 2, fmt.Errorf("decide-restore -at %q is not decide-off-all's printed at: %w", *restoreAt, usage)
		}
		restore = at
	} else if *restoreAt != "" {
		return 2, fmt.Errorf("-at is decide-restore's alone: %w", usage)
	}
	// -yes belongs to release-stamped, lease-id-backfill and lease-census alone.
	if *yes && command != "release-stamped" && command != "lease-id-backfill" && command != "lease-census" {
		return 2, fmt.Errorf("-yes is release-stamped's, lease-id-backfill's or lease-census's alone: %w", usage)
	}
	if command != "lease-id-backfill" {
		for _, name := range []string{"checked-at", "key", "key-secret", "accept-key-secrets"} {
			if seen[name] {
				return 2, fmt.Errorf("-%s is lease-id-backfill's alone: %w", name, usage)
			}
		}
	}
	if command != "lease-census" && seen["t"] {
		return 2, fmt.Errorf("-t is lease-census's alone: %w", usage)
	}
	var checkedAt time.Time
	if command == "lease-id-backfill" {
		at, err := parseUTCRFC3339(*checkedAtFlag)
		if err != nil {
			return 2, fmt.Errorf("lease-id-backfill -checked-at %q %w: %w", *checkedAtFlag, err, usage)
		}
		checkedAt = at
		if *keyPath == "" && *keySecret == "" {
			return 2, fmt.Errorf("lease-id-backfill needs -key or -key-secret: %w", usage)
		}
		if err := frontdoor.CheckKeySources(*keyPath, *keySecret, *acceptSecrets); err != nil {
			return 2, fmt.Errorf("lease-id-backfill: %w", err)
		}
	}
	var censusT time.Time
	if command == "lease-census" {
		at, err := parseUTCRFC3339(*censusTFlag)
		if err != nil {
			return 2, fmt.Errorf("lease-census -t %q %w: %w", *censusTFlag, err, usage)
		}
		censusT = at
	}
	// The money settings are ready's, and held to the node's bounds whatever
	// the command, so none opens a store the node would refuse.
	if err := service.CheckMoney(cfg); err != nil {
		return 2, err
	}
	if (command == "lease-id-backfill" || command == "lease-census") && *timeout > maxLeaseCommandTimeout {
		return 2, fmt.Errorf("%s: -timeout %v exceeds maximum %v", command, *timeout, maxLeaseCommandTimeout)
	}
	var refillProject, refillLease string
	switch {
	case command == "disable-all" || command == "decide-off-all" || command == "release-all" ||
		command == "hold-backfill" || command == "holds":
		if fs.NArg() != 1 {
			return 2, usage
		}
	case command == "refill":
		if fs.NArg() != 3 {
			return 2, usage
		}
		refillLease = fs.Arg(2)
		if !workspaceForm.MatchString(workspace) {
			return 2, fmt.Errorf("%q is not a workspace's id: %w", workspace, usage)
		}
		if !isLeaseID(refillLease) {
			return 2, fmt.Errorf("%q is not a lease's id: %w", refillLease, usage)
		}
		var err error
		refillProject, err = databaseProject(*database)
		if err != nil {
			return 2, fmt.Errorf("refill: %w: %w", err, usage)
		}
	case command == "enabler":
		if fs.NArg() != 2 || fs.Arg(1) != "pause" && fs.Arg(1) != "resume" && fs.Arg(1) != "arm" {
			return 2, fmt.Errorf("enabler takes pause, resume or arm: %w", usage)
		}
	case command == "decide-restore" || command == "release-stamped" || command == "lease-id-backfill" ||
		command == "lease-census":
	case command == "decide" && verb == "wildcard":
		if wildcardVerb != "on" && wildcardVerb != "off" && wildcardVerb != "status" {
			return 2, fmt.Errorf("decide wildcard %q is not on, off or status: %w", wildcardVerb, usage)
		}
		if wildcardVerb != "status" && (*cloud != wildcardCloud || !slices.Contains(wildcardRegions, *region)) {
			return 2, fmt.Errorf("decide wildcard %s: the wildcard row names only %s in %s, not %s/%s", wildcardVerb,
				wildcardCloud, strings.Join(wildcardRegions, ", "), *cloud, *region)
		}
		if err := store.CheckDecideKey(workspace, *cloud, *region); err != nil {
			return 2, err
		}
	case command == "decide":
		if verb != "on" && verb != "off" && verb != "status" && verb != "delete" {
			return 2, fmt.Errorf("decide %q is not on, off, status, delete or wildcard", verb)
		}
		if verb != "delete" && !workspaceForm.MatchString(workspace) {
			return 2, fmt.Errorf("%q is not a workspace's id: %w", workspace, usage)
		}
		if err := store.CheckDecideKey(workspace, *cloud, *region); err != nil {
			return 2, err
		}
	case command == "ready":
		if !workspaceForm.MatchString(workspace) {
			return 2, fmt.Errorf("%q is not a workspace's id: %w", workspace, usage)
		}
	case command != "enable" && command != "disable" && command != "status" && command != "node" && command != "leave" &&
		command != "closed" && command != "audit" && command != "release":
		return 2, fmt.Errorf("%q is not enable, disable, release, status, audit, node, leave, closed, decide, ready, "+
			"enabler, release-stamped, lease-id-backfill, lease-census, refill, disable-all, release-all, hold-backfill, holds, decide-off-all or decide-restore",
			command)
	case fs.NArg() != 2 || workspace == "":
		return 2, usage
	case (command == "node" || command == "leave" || command == "closed") && !addressForm.MatchString(workspace):
		return 2, fmt.Errorf("%q is not a node's address: %w", workspace, usage)
	case command != "node" && command != "leave" && command != "closed" && !workspaceForm.MatchString(workspace):
		return 2, fmt.Errorf("%q is not a workspace's id: %w", workspace, usage)
	}
	if command == "lease-id-backfill" || command == "lease-census" {
		if why := disallowedLoggingEnv(e.getenv); why != "" {
			return 2, errors.New(why)
		}
	}
	ctx, cancel := context.WithTimeout(ctx, *timeout)
	defer cancel()
	var envelopeKeys [][]byte
	if command == "lease-id-backfill" {
		key, accepted, err := frontdoor.LoadKeys(ctx, *keyPath, *keySecret, *acceptSecrets,
			service.StartDeadline, e.secretOpts...)
		if err != nil {
			return 1, sanitizeKeyLoadErr(err)
		}
		if err := frontdoor.CheckKeys(key, accepted); err != nil {
			return 2, err
		}
		envelopeKeys = append([][]byte{key}, accepted...)
	}
	var censusNow time.Time
	if command == "lease-census" {
		censusNow = e.now().UTC()
		earliest := censusT.Add(store.CensusMinDelay)
		if censusNow.Before(earliest) {
			return writeCensusResult(out, store.LeaseCensusResult{
				T:             censusT,
				Cutoff:        censusT.Add(store.CensusCutoffSkew),
				Earliest:      earliest,
				Applied:       *yes,
				Refused:       true,
				RefusedReason: "earlier than one hour after T",
				FoundLeaseIDs: []string{},
			})
		}
	}
	s, closeStore, err := open(ctx, *database, cfg.Store)
	if err != nil {
		if command == "lease-id-backfill" || command == "lease-census" {
			return 1, sanitizeOpenErr(command, err)
		}
		return 1, err
	}
	defer closeStore()
	var answer map[string]any
	code := 0
	switch command {
	case "disable-all":
		off, revoked, at, err := s.DisableAll(ctx)
		if err != nil {
			return 1, err
		}
		// The kill's row is at, the changed_at of every row it turned off.
		answer = map[string]any{"workspaces_turned_off": off, "revoked_leases": revoked, "fleet_hold": true,
			"kill_at": at, "at": at}
	case "release", "release-all", "enabler", "release-stamped", "hold-backfill", "holds":
		return holdCommand(ctx, s, command, fs.Arg(1), stamp, *yes, out)
	case "lease-id-backfill":
		return leaseIDBackfillCommand(ctx, s, checkedAt, envelopeKeys, *yes, e.backfillPageSize, e.txnTimeout, out)
	case "lease-census":
		return leaseCensusCommand(ctx, s, censusT, censusNow, *yes, e.censusPageSize, e.txnTimeout, out)
	case "refill":
		return refillCommand(ctx, s, store.LeaseRef{Workspace: workspace, LeaseID: refillLease},
			refillProject, e, out)
	case "decide-off-all":
		off, at, err := s.DecideOffAll(ctx)
		if err != nil {
			return 1, err
		}
		answer = map[string]any{"rows_turned_off": off, "at": at}
	case "decide-restore":
		on, at, err := s.DecideRestore(ctx, restore)
		if err != nil {
			return 1, err
		}
		answer = map[string]any{"rows_turned_on": on, "restored": restore, "at": at}
		if on == 0 {
			code = notDone
		}
	case "decide":
		if verb == "delete" {
			got, err := s.DeleteDecide(ctx, workspace, *cloud, *region, *followWildcard)
			if err != nil {
				return 1, err
			}
			answer = map[string]any{"workspace": workspace, "cloud": *cloud, "region": *region, "deleted": got.Deleted,
				"wildcard": got.Wildcard, "follows_wildcard": got.FollowsWildcard, "refused": got.Refused, "at": got.At}
			switch {
			case got.Refused:
				// Written before the refusal, so the caller sees what was
				// left; nothing was removed.
				if err := json.NewEncoder(out).Encode(answer); err != nil {
					return 1, err
				}
				return 2, fmt.Errorf("the wildcard for %s/%s is on: removing %s's off row would make it decide; "+
					"-follow-wildcard removes it anyway", *cloud, *region, workspace)
			case !got.Found:
				code = notDone
			}
			break
		}
		everyRegion := !regionGiven && *cloud == wildcardCloud
		if verb == "wildcard" && wildcardVerb != "status" || verb == "on" || verb == "off" {
			decide := verb == "on" || wildcardVerb == "on"
			regions := []string{*region}
			if !decide && everyRegion {
				regions = wildcardRegions
			}
			var at time.Time
			for _, r := range regions {
				if at, err = s.SetDecide(ctx, workspace, *cloud, r, decide); err != nil {
					return 1, fmt.Errorf("decide %s in %s/%s (the regions before it in %v are written): %w",
						verb, *cloud, r, regions, err)
				}
			}
			answer = map[string]any{"workspace": workspace, "wildcard": verb == "wildcard", "cloud": *cloud,
				"region": regions[0], "regions": regions, "decide": decide, "at": at}
			break
		}
		all, read, err := s.ReadDecide(ctx)
		if err != nil {
			return 1, err
		}
		regions := []string{*region}
		if everyRegion {
			regions = wildcardRegions
		}
		// The answer is the first region where the workspace decides (the
		// first region's when none does), with each region's decision
		// beside it under regions; exit 3 while it decides in any.
		byRegion := map[string]any{}
		for _, r := range regions {
			got, decide := decideStatus(all, read, workspace, *cloud, r)
			byRegion[r] = decide
			if answer == nil || decide && code == 0 {
				answer = got
			}
			if decide {
				code = notDone
			}
		}
		answer["regions"] = byRegion
	case "ready":
		why, err := s.GrantReadiness(ctx, workspace)
		if err != nil {
			return 1, err
		}
		answer = map[string]any{"workspace": workspace, "ready": why == "", "refused": string(why),
			"required_tier": cfg.Store.RequiredTier, "floor": cfg.Store.Floor,
			"allowance_tier2": cfg.Store.AllowanceTier2, "allowance_tier1": cfg.Store.AllowanceTier1}
		if why != "" {
			code = notDone
		}
	case "enable", "disable":
		// disable holds the workspace, an operator's stop; enable removes
		// its hold.
		var reason store.Reason
		if command == "disable" {
			reason = store.Reason{Kind: store.HoldOperator}
		}
		revoked, at, err := s.SetWorkspace(ctx, workspace, command == "enable", reason)
		if err != nil {
			return 1, err
		}
		answer = map[string]any{"workspace": workspace, "enabled": command == "enable", "revoked_leases": revoked,
			"at": at}
	case "leave":
		// The forced exit's fence: a node that stopped before it was marked
		// leaving is marked so, at whatever epoch, so no grant lands after.
		found, err := s.Leave(ctx, workspace)
		if err != nil {
			return 1, err
		}
		answer = map[string]any{"address": workspace, "found": found}
		if !found {
			code = notDone
		}
	case "node", "closed":
		// node is the planned replacement's check, closed the forced exit's:
		// whether anything of the node's is left to the auditor.
		st, err := s.NodeStatus(ctx, workspace)
		if err != nil {
			return 1, err
		}
		done, why := st.Done()
		if command == "closed" {
			done, why = st.Closed()
		}
		answer = map[string]any{"node": st, "done": done, "why_not": why}
		if !done {
			code = notDone
		}
	case "audit":
		problems, err := s.CheckIdentity(ctx, workspace)
		if err != nil {
			return 1, err
		}
		st, err := s.WorkspaceStatus(ctx, workspace)
		if err != nil {
			return 1, err
		}
		sums, err := s.AuditSums(ctx, workspace)
		if err != nil {
			return 1, err
		}
		twice, err := s.CheckWinners(ctx, workspace)
		if err != nil {
			return 1, err
		}
		problems = append(problems, twice...)
		// The leases' rows retire, so usage is not held equal to what they
		// booked; each shard's is never below what the retained ones booked
		// on it.
		below, err := s.CheckBookedUsage(ctx, workspace)
		if err != nil {
			return 1, err
		}
		problems = append(problems, below...)
		holds, err := s.CheckHolds(ctx, workspace)
		if err != nil {
			return 1, err
		}
		problems = append(problems, holds...)
		if *funded >= 0 && sums.Credits != *funded {
			problems = append(problems, fmt.Sprintf("the credit rows hold %d credits, and the workspace was funded %d",
				sums.Credits, *funded))
		}
		if problems == nil {
			problems = []string{}
		}
		answer = map[string]any{"workspace": workspace, "problems": problems, "status": st, "sums": sums}
		if len(problems) > 0 {
			code = notDone
		}
	default:
		st, err := s.WorkspaceStatus(ctx, workspace)
		if err != nil {
			return 1, err
		}
		done, why := st.Done()
		var kept []store.KeptLease
		if st.ClosedUnretired > 0 {
			var more bool
			kept, more, err = s.WorkspaceKeptLeasesAt(ctx, workspace, keptLeasesLimit, st.ReadTS)
			if err != nil {
				return 1, err
			}
			for _, k := range kept {
				if k.OpenAuthorizationID != "" {
					why = append(why, fmt.Sprintf("closed lease %s is kept by open row %s", k.LeaseID, k.OpenAuthorizationID))
				}
			}
			if more {
				why = append(why, fmt.Sprintf("and more than %d closed leases are not retired", keptLeasesLimit))
			}
		}
		answer = map[string]any{"status": st, "done": done, "why_not": why}
		if len(kept) > 0 {
			answer["kept_leases"] = kept
		}
		if !done {
			code = notDone
		}
	}
	// An answer not written is a failure, whatever was done: the caller
	// cannot tell what happened.
	if err := json.NewEncoder(out).Encode(answer); err != nil {
		return 1, err
	}
	return code, nil
}
