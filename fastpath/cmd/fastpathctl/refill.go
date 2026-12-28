package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"strings"
	"time"

	monitoring "cloud.google.com/go/monitoring/apiv3/v2"
	"google.golang.org/api/storage/v1"

	"github.com/Lore-Hex/quill-router/fastpath/internal/archive"
	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

const (
	archivePrefix       = "settle-log/"
	leaseIDLength       = 22
	maxConfirmLineBytes = 1024
)

var (
	errOperatorDeclined = errors.New("refill declined by operator")
	databasePartForm    = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]*$`)
)

// isLeaseID reports whether s has the form minted by store.NewLeaseID: 16
// bytes in unpadded base64url (22 characters), matching store/ids.go.
func isLeaseID(s string) bool {
	if len(s) != leaseIDLength {
		return false
	}
	b, err := base64.RawURLEncoding.DecodeString(s)
	return err == nil && len(b) == 16
}

// databaseProject extracts P from projects/P/instances/I/databases/D.
func databaseProject(db string) (string, error) {
	parts := strings.Split(db, "/")
	if len(parts) != 6 || parts[0] != "projects" || parts[2] != "instances" || parts[4] != "databases" ||
		!databasePartForm.MatchString(parts[1]) || !databasePartForm.MatchString(parts[3]) || !databasePartForm.MatchString(parts[5]) {
		return "", fmt.Errorf("database %q must have the form projects/P/instances/I/databases/D", db)
	}
	return parts[1], nil
}

func openArchiveBucket(ctx context.Context, name string) (archive.Bucket, error) {
	svc, err := storage.NewService(ctx)
	if err != nil {
		return nil, fmt.Errorf("refill: open storage client: %w", err)
	}
	return archive.NewGCSBucket(svc, name)
}

func sampleArchiveMetric(ctx context.Context, project, subscription string, now time.Time) (time.Time, time.Duration, error) {
	client, err := monitoring.NewMetricClient(ctx)
	if err != nil {
		return time.Time{}, 0, fmt.Errorf("refill: open monitoring client: %w", err)
	}
	defer client.Close()
	return archive.Sample(ctx, client, project, subscription, now)
}

// refillStore is what a refill reads and writes, and the lease's region.
type refillStore interface {
	auditor.RefillStore
	ReadLease(ctx context.Context, ref store.LeaseRef) (store.Lease, time.Time, error)
}

// refillCommand refills ref from the archive of its own region, in project. It
// takes a tick store.MaxSkew after the fence, since it does not know the skew
// allowance that the nodes run with. More than theirs is safe: a later tick
// comes after the same records.
func refillCommand(ctx context.Context, s refillStore, ref store.LeaseRef, project string,
	e runEnv, out io.Writer) (int, error) {
	lease, _, err := s.ReadLease(ctx, ref)
	if err != nil {
		return 1, err
	}
	archiveSubscription, archiveBucket := settlelog.Archive(lease.Region, project)
	grantedAt, ok, err := s.GrantedAt(ctx, ref)
	if err != nil {
		return 1, err
	}
	if !ok {
		return writeRefillAnswer(out, ref, auditor.RefillResult{}, false, auditor.ErrRefillNoGrantedAt.Error())
	}
	grantedAt = grantedAt.UTC()

	// Take the lag sample before listing the archive so every object finalized
	// before the sample appears in the listing.
	sampledAt, oldestUnacked, err := e.sampleMetric(ctx, project, archiveSubscription, e.now().UTC())
	if err != nil {
		if errors.Is(err, archive.ErrSampleMissing) {
			return writeRefillAnswer(out, ref, auditor.RefillResult{}, false, err.Error())
		}
		return 1, err
	}
	sampledAt = sampledAt.UTC()

	bucket, err := e.openBucket(ctx, archiveBucket)
	if err != nil {
		return 1, err
	}
	from, to := archive.Window(grantedAt, sampledAt)
	read, err := archive.Read(ctx, bucket, archivePrefix, from, to, ref.LeaseID)
	if err != nil {
		return 1, err
	}
	readEndedAt := e.now().UTC()

	confirm := func(confirmCtx context.Context) error {
		return confirmRefill(confirmCtx, e.in, e.errOut, ref, grantedAt, sampledAt, readEndedAt,
			read.Files, read.TotalMessages, len(read.Messages))
	}

	res, err := auditor.Refill(ctx, s, ref, auditor.Archive{
		Messages:      read.Messages,
		SampledAt:     sampledAt,
		OldestUnacked: oldestUnacked,
	}, store.MaxSkew, confirm)
	if err != nil {
		if isRefillNotDone(err) {
			return writeRefillAnswer(out, ref, res, false, err.Error())
		}
		return 1, err
	}
	return writeRefillAnswer(out, ref, res, true, "")
}

func confirmRefill(ctx context.Context, in io.Reader, errOut io.Writer, ref store.LeaseRef,
	grantedAt, sampledAt, readEndedAt time.Time, files, totalMessages, leaseMessages int) error {
	grantTS := grantedAt.UTC().Format(time.RFC3339Nano)
	sampleTS := sampledAt.UTC().Format(time.RFC3339Nano)
	readEndTS := readEndedAt.UTC().Format(time.RFC3339Nano)

	if _, err := fmt.Fprintf(errOut,
		"Refill workspace %s lease %s.\n"+
			"Read %d files and %d messages (%d for this lease).\n"+
			"Granted at: %s\n"+
			"Sampled at: %s\n"+
			"Reading ended at: %s\n"+
			"1. Can you confirm that from the lease's grant (%s) to the sample (%s), nobody changed the settle log's topic or its archive subscription?\n"+
			"2. Can you confirm that from the lease's grant (%s) to the end of the reading (%s), nobody deleted or replaced an object of the archive?\n"+
			"Type yes to commit the refill: ",
		ref.Workspace, ref.LeaseID,
		files, totalMessages, leaseMessages,
		grantTS, sampleTS, readEndTS,
		grantTS, sampleTS,
		grantTS, readEndTS,
	); err != nil {
		return err
	}

	line, err := readLineContext(ctx, in)
	if err != nil {
		return err
	}
	if strings.TrimSuffix(line, "\r") != "yes" {
		return errOperatorDeclined
	}
	return nil
}

// readLineContext reads one whole line, without its newline. An input that ends
// before the newline has no answer, and gives an empty one.
func readLineContext(ctx context.Context, r io.Reader) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	type result struct {
		line string
		err  error
	}
	ch := make(chan result, 1)
	go func() {
		var buf []byte
		var one [1]byte
		for {
			n, err := r.Read(one[:])
			if n > 0 {
				if one[0] == '\n' {
					ch <- result{line: string(buf)}
					return
				}
				buf = append(buf, one[0])
				if len(buf) > maxConfirmLineBytes {
					ch <- result{line: string(buf)}
					return
				}
			}
			if err != nil {
				ch <- result{line: string(buf), err: err}
				return
			}
		}
	}()
	select {
	case <-ctx.Done():
		return "", ctx.Err()
	case res := <-ch:
		if err := ctx.Err(); err != nil {
			return "", err
		}
		if errors.Is(res.err, io.EOF) {
			// The input ended inside the line, so what is there may be the
			// beginning of another answer.
			return "", nil
		}
		return res.line, res.err
	}
}

func isRefillNotDone(err error) bool {
	for _, target := range []error{
		errOperatorDeclined,
		auditor.ErrRefillNoGap,
		auditor.ErrRefillNotDraining,
		auditor.ErrRefillHasBoundary,
		auditor.ErrRefillNoGrantedAt,
		auditor.ErrRefillNoSample,
		auditor.ErrRefillExpired,
		auditor.ErrRefillUndecodable,
		auditor.ErrRefillWrongLease,
		auditor.ErrRefillConflictingCopy,
		auditor.ErrRefillNoFenceTick,
		auditor.ErrRefillArchiveIncomplete,
		auditor.ErrRefillBelowGap,
		auditor.ErrRefillMissingRecord,
		auditor.ErrRefillChanged,
	} {
		if errors.Is(err, target) {
			return true
		}
	}
	return false
}

func writeRefillAnswer(out io.Writer, ref store.LeaseRef, res auditor.RefillResult, done bool, whyNot string) (int, error) {
	answer := map[string]any{
		"workspace":   ref.Workspace,
		"lease":       ref.LeaseID,
		"done":        done,
		"from_seq":    res.FromSeq,
		"to_seq":      res.ToSeq,
		"s":           res.Boundary.S,
		"tick_number": res.TickNumber,
		"booked":      res.Booked,
		"winners":     res.Winners,
		"commits":     res.Commits,
	}
	if !done {
		answer["why_not"] = whyNot
	}
	if err := json.NewEncoder(out).Encode(answer); err != nil {
		return 1, err
	}
	if !done {
		return notDone, nil
	}
	return 0, nil
}
