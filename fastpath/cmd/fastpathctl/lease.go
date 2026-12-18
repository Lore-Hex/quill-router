package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/api/googleapi"
	"google.golang.org/grpc/codes"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// oldWriter is lease-id-backfill's exit code when at least one open
// authorization lacking lease_id at the walk's snapshot carried a non-null
// fastpath_envelope and had its own reservation committed at or after
// -checked-at (or with NULL or unreadable created_at), meaning an old writer
// was still alive and the wait starts again. Those rows are recorded from the
// snapshot before opening the envelope (even if the supplied keys cannot open
// it or the row later settles, receives a lease_id, or disappears) and left
// untouched in dry run and apply alike.
const oldWriter = 4

// utcRFC3339 matches RFC 3339 timestamps with an explicit uppercase Z suffix.
var utcRFC3339 = regexp.MustCompile(`^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$`)

func parseUTCRFC3339(raw string) (time.Time, error) {
	if !utcRFC3339.MatchString(raw) {
		return time.Time{}, errors.New("must be a UTC RFC 3339 timestamp ending in Z")
	}
	at, err := time.Parse(time.RFC3339Nano, raw)
	if err != nil || at.IsZero() {
		return time.Time{}, errors.New("must be a UTC RFC 3339 timestamp ending in Z")
	}
	return at.UTC(), nil
}

func openBackfillEnvelope(keys [][]byte) store.OpenEnvelopeFunc {
	return func(sealed string) (string, string, string, time.Time, bool) {
		env, err := frontdoor.OpenWith(keys, sealed)
		if err != nil {
			return "", "", "", time.Time{}, false
		}
		return env.Workspace, env.Lease, env.Auth, env.EndOfLife, true
	}
}

func leaseIDBackfillCommand(ctx context.Context, s *store.Store, checkedAt time.Time, keys [][]byte,
	yes bool, pageSize int, txnTimeout time.Duration, out io.Writer) (int, error) {
	got, err := s.BackfillLeaseIDs(ctx, store.LeaseIDBackfillOptions{
		CheckedAt:    checkedAt,
		Apply:        yes,
		PageSize:     pageSize,
		TxnTimeout:   txnTimeout,
		OpenEnvelope: openBackfillEnvelope(keys),
	})
	if err != nil {
		return 1, err
	}
	afterCheckedAt := got.AfterCheckedAtIDs
	if afterCheckedAt == nil {
		afterCheckedAt = []string{}
	}
	missingLease := got.MissingLeaseIDs
	if missingLease == nil {
		missingLease = []string{}
	}
	retiredLease := got.RetiredLeaseIDs
	if retiredLease == nil {
		retiredLease = []string{}
	}
	unopenable := got.UnopenableIDs
	if unopenable == nil {
		unopenable = []string{}
	}
	linkageMismatch := got.LinkageMismatchIDs
	if linkageMismatch == nil {
		linkageMismatch = []string{}
	}
	needsReview := len(missingLease) + len(retiredLease) + len(unopenable) + len(linkageMismatch)
	oldWriterAlive := len(afterCheckedAt) > 0
	answer := map[string]any{
		"checked_at":              got.CheckedAt,
		"applied":                 got.Applied,
		"refused":                 got.Refused,
		"pages":                   got.Pages,
		"reservations_scanned":    got.ReservationsScanned,
		"open_authorizations":     got.OpenAuthorizations,
		"already_set":             got.AlreadySet,
		"unleased":                got.Unleased,
		"settled_or_missing":      got.SettledOrMissing,
		"changed_before_write":    got.ChangedBeforeWrite,
		"written":                 got.Written,
		"would_write":             got.WouldWrite,
		"retirements_cleared":     got.RetirementsCleared,
		"would_clear_retirements": got.WouldClearRetirements,
		"after_checked_at":        len(afterCheckedAt),
		"after_checked_at_ids":    afterCheckedAt,
		"old_writer_alive":        oldWriterAlive,
		"missing_lease":           len(missingLease),
		"missing_lease_ids":       missingLease,
		"retired_lease":           len(retiredLease),
		"retired_lease_ids":       retiredLease,
		"unopenable":              len(unopenable),
		"unopenable_ids":          unopenable,
		"linkage_mismatch":        len(linkageMismatch),
		"linkage_mismatch_ids":    linkageMismatch,
		"needs_review":            needsReview,
		"clean":                   !got.Refused && !oldWriterAlive && needsReview == 0,
	}
	if !got.ReadAt.IsZero() {
		answer["read_at"] = got.ReadAt
	}
	if got.Refused {
		answer["reason"] = got.RefusedReason
	}
	if err := json.NewEncoder(out).Encode(answer); err != nil {
		return 1, errors.New("lease-id-backfill: writing output failed")
	}
	switch {
	case got.Refused:
		return refused, fmt.Errorf("lease-id-backfill refused: %s (read_at %s)",
			got.RefusedReason, got.ReadAt.Format(time.RFC3339Nano))
	case oldWriterAlive:
		return oldWriter, nil
	case needsReview > 0:
		return notDone, nil
	default:
		return 0, nil
	}
}

func writeCensusResult(out io.Writer, got store.LeaseCensusResult) (int, error) {
	found := got.FoundLeaseIDs
	if found == nil {
		found = []string{}
	}
	answer := map[string]any{
		"t":                          got.T,
		"cutoff":                     got.Cutoff,
		"earliest":                   got.Earliest,
		"applied":                    got.Applied,
		"refused":                    got.Refused,
		"leases_listed":              got.LeasesListed,
		"leases_checked":             got.LeasesChecked,
		"leases_skipped_retired":     got.LeasesSkippedRetired,
		"floors_raised":              got.FloorsRaised,
		"would_raise_floors":         got.WouldRaiseFloors,
		"floors_already_at_or_above": got.FloorsAlreadyAtOrAbove,
		"leases_found_count":         len(found),
		"leases_found":               found,
		"passed":                     !got.Refused && len(found) == 0,
	}
	if !got.ReadAt.IsZero() {
		answer["read_at"] = got.ReadAt
	}
	if got.Refused {
		answer["reason"] = got.RefusedReason
	}
	if err := json.NewEncoder(out).Encode(answer); err != nil {
		return 1, errors.New("lease-census: writing output failed")
	}
	switch {
	case got.Refused:
		return refused, fmt.Errorf("lease-census refused: %s (earliest %s)",
			got.RefusedReason, got.Earliest.Format(time.RFC3339Nano))
	case len(found) > 0:
		return notDone, nil
	default:
		return 0, nil
	}
}

func leaseCensusCommand(ctx context.Context, s *store.Store, t, now time.Time, yes bool, pageSize int,
	txnTimeout time.Duration, out io.Writer) (int, error) {
	got, err := s.LeaseCensus(ctx, store.LeaseCensusOptions{
		T:          t,
		Now:        now,
		Apply:      yes,
		PageSize:   pageSize,
		TxnTimeout: txnTimeout,
	})
	if err != nil {
		return 1, err
	}
	return writeCensusResult(out, got)
}

// disallowedLoggingEnv reports why getenv would emit Google SDK, gRPC, or
// HTTP/2 debug logs that can disclose keys, credentials, or workspace ids. It
// keeps frontdoor.PrintsSecrets's node guard unchanged and adds GRPC_GO_LOG_*
// checks for lease-id-backfill and lease-census.
func disallowedLoggingEnv(getenv func(string) string) string {
	if why := frontdoor.PrintsSecrets(getenv); why != "" {
		return why
	}
	for _, name := range []string{"GRPC_GO_LOG_SEVERITY_LEVEL", "GRPC_GO_LOG_VERBOSITY_LEVEL", "GRPC_GO_LOG_FORMATTER"} {
		if v := getenv(name); v != "" {
			return fmt.Sprintf("%s=%s enables gRPC library logging; unset it", name, v)
		}
	}
	return ""
}

func sanitizeKeyLoadErr(err error) error {
	code := "error"
	var apiErr *googleapi.Error
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		code = codes.DeadlineExceeded.String()
	case errors.Is(err, context.Canceled):
		code = codes.Canceled.String()
	case errors.Is(err, os.ErrNotExist):
		code = codes.NotFound.String()
	case errors.Is(err, os.ErrPermission):
		code = codes.PermissionDenied.String()
	case errors.As(err, &apiErr):
		code = fmt.Sprintf("HTTP%d", apiErr.Code)
	}
	return fmt.Errorf("lease-id-backfill: loading keys failed (%s)", code)
}

func sanitizeOpenErr(command string, err error) error {
	code := codes.Unknown.String()
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		code = codes.DeadlineExceeded.String()
	case errors.Is(err, context.Canceled):
		code = codes.Canceled.String()
	default:
		if c := spanner.ErrCode(err); c != codes.Unknown && c != codes.OK {
			code = c.String()
		}
	}
	return fmt.Errorf("%s: opening store failed (%s)", command, code)
}
