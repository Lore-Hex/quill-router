package archive

import (
	"cmp"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"hash"
	"hash/crc32"
	"io"
	"math"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	monitoring "cloud.google.com/go/monitoring/apiv3/v2"
	"cloud.google.com/go/monitoring/apiv3/v2/monitoringpb"
	"google.golang.org/api/storage/v1"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
)

// FileMaxDuration is the longest an archive file stays open before Pub/Sub
// finalizes it, matching settle-log's max_duration in infra/fastpath.tf.
const FileMaxDuration = time.Minute

// WindowMargin covers clock differences between Spanner, Pub/Sub, and object
// naming at both ends of the archive read window.
const WindowMargin = 5 * time.Minute

// SampleWindow is how far back Sample queries Cloud Monitoring for the archive
// subscription's oldest unacked message age.
const SampleWindow = 10 * time.Minute

const (
	readWorkers     = 8
	orderingKeyAttr = "ordering_key"
	offsetLayout    = "2006-01-02T15:04:05"
)

// ErrSampleMissing means Cloud Monitoring returned no usable sample for the
// archive subscription's oldest unacked message age.
var ErrSampleMissing = errors.New("archive: oldest_unacked_message_age sample is missing")

var castagnoliTable = crc32.MakeTable(crc32.Castagnoli)

// Window returns the inclusive time range of archive object names that may
// hold messages for a lease granted at grantedAt, given a lag sample taken at
// sampledAt.
func Window(grantedAt, sampledAt time.Time) (from, to time.Time) {
	return grantedAt.UTC().Add(-FileMaxDuration - WindowMargin), sampledAt.UTC().Add(WindowMargin)
}

// Object identifies one listed archive object.
type Object struct {
	Name       string
	Generation int64
	Size       uint64
	CRC32C     string
}

// Bucket lists archive objects in a lexicographical range and opens an object
// at the generation named by the listing.
type Bucket interface {
	List(ctx context.Context, prefix, startOffset, endOffset string) ([]Object, error)
	Open(ctx context.Context, obj Object) (io.ReadCloser, error)
}

// ReadResult is what Read got from the archive for one lease.
type ReadResult struct {
	Messages      []auditor.ArchivedMessage
	Files         int
	TotalMessages int
}

// Read lists objects under prefix whose name's UTC time falls in [from, to],
// decodes every matched file, and returns the messages whose ordering_key
// attribute equals lease in object name order.
func Read(ctx context.Context, bucket Bucket, prefix string, from, to time.Time, lease string) (ReadResult, error) {
	if bucket == nil {
		return ReadResult{}, errors.New("archive: nil bucket")
	}
	if lease == "" {
		return ReadResult{}, errors.New("archive: empty lease")
	}
	if from.IsZero() || to.IsZero() {
		return ReadResult{}, errors.New("archive: from and to times are required")
	}
	from, to = from.UTC(), to.UTC()
	if to.Before(from) {
		return ReadResult{}, fmt.Errorf("archive: window end %s precedes start %s", to.Format(time.RFC3339Nano), from.Format(time.RFC3339Nano))
	}
	endSecond := to.Truncate(time.Second).Add(time.Second)
	if from.Year() < 1 || endSecond.Year() > 9999 {
		return ReadResult{}, fmt.Errorf("archive: window [%s, %s] is outside four-digit years", from.Format(time.RFC3339Nano), to.Format(time.RFC3339Nano))
	}

	// Truncate startOffset down to a whole second with no timezone suffix so
	// both "+00:00" and "Z" names at that second sort at or after startOffset.
	startOffset := prefix + from.Truncate(time.Second).Format(offsetLayout)
	endOffset := prefix + endSecond.Format(offsetLayout)

	listed, err := bucket.List(ctx, prefix, startOffset, endOffset)
	if err != nil {
		return ReadResult{}, fmt.Errorf("archive: list %q [%s, %s): %w", prefix, startOffset, endOffset, err)
	}

	var matched []Object
	for _, obj := range listed {
		t, err := parseObjectTime(prefix, obj.Name)
		if err != nil {
			return ReadResult{}, err
		}
		if t.Before(from) || t.After(to) {
			continue
		}
		matched = append(matched, obj)
	}
	if len(matched) == 0 {
		return ReadResult{}, nil
	}

	slices.SortFunc(matched, func(a, b Object) int {
		return cmp.Compare(a.Name, b.Name)
	})
	for i := 1; i < len(matched); i++ {
		if matched[i].Name == matched[i-1].Name {
			return ReadResult{}, fmt.Errorf("archive: duplicate listed object %q", matched[i].Name)
		}
	}

	readCtx, cancel := context.WithCancel(ctx)
	defer cancel()

	perFile := make([][]auditor.ArchivedMessage, len(matched))
	perFileTotal := make([]int, len(matched))

	var (
		next     atomic.Int64
		errOnce  sync.Once
		firstErr error
		wg       sync.WaitGroup
	)
	fail := func(err error) {
		errOnce.Do(func() {
			firstErr = err
			cancel()
		})
	}

	workers := min(readWorkers, len(matched))
	for range workers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				if readCtx.Err() != nil {
					return
				}
				i := int(next.Add(1) - 1)
				if i >= len(matched) {
					return
				}
				msgs, total, err := readObject(readCtx, bucket, matched[i], lease)
				if err != nil {
					fail(err)
					return
				}
				perFile[i] = msgs
				perFileTotal[i] = total
			}
		}()
	}
	wg.Wait()

	if firstErr != nil {
		return ReadResult{}, firstErr
	}
	if err := ctx.Err(); err != nil {
		return ReadResult{}, err
	}

	res := ReadResult{Files: len(matched)}
	for i := range matched {
		res.TotalMessages += perFileTotal[i]
		res.Messages = append(res.Messages, perFile[i]...)
	}
	return res, nil
}

func readObject(ctx context.Context, bucket Bucket, obj Object, lease string) ([]auditor.ArchivedMessage, int, error) {
	rc, err := bucket.Open(ctx, obj)
	if err != nil {
		return nil, 0, fmt.Errorf("archive: open %s (generation %d): %w", obj.Name, obj.Generation, err)
	}
	closed := false
	defer func() {
		if !closed {
			_ = rc.Close()
		}
	}()

	dec, err := NewDecoder(rc)
	if err != nil {
		return nil, 0, fmt.Errorf("archive: %s: %w", obj.Name, err)
	}

	var (
		msgs  []auditor.ArchivedMessage
		total int
	)
	for {
		msg, err := dec.Next()
		if err == io.EOF { //nolint:errorlint // a wrapped one is a fault inside the file
			break
		}
		if err != nil {
			return nil, 0, fmt.Errorf("archive: %s: %w", obj.Name, err)
		}
		total++
		key, ok := msg.Attributes[orderingKeyAttr]
		if !ok || key == "" {
			keys := make([]string, 0, len(msg.Attributes))
			for k := range msg.Attributes {
				keys = append(keys, k)
			}
			slices.Sort(keys)
			return nil, 0, fmt.Errorf("archive: %s: message %q has no %s attribute (saw attributes %v)",
				obj.Name, msg.MessageID, orderingKeyAttr, keys)
		}
		if key != lease {
			continue
		}
		msgs = append(msgs, auditor.ArchivedMessage{
			Data:      msg.Data,
			Published: msg.PublishTime,
		})
	}

	closed = true
	if err := rc.Close(); err != nil {
		return nil, 0, fmt.Errorf("archive: close %s: %w", obj.Name, err)
	}
	return msgs, total, nil
}

func parseObjectTime(prefix, name string) (time.Time, error) {
	rest, ok := strings.CutPrefix(name, prefix)
	if !ok {
		return time.Time{}, fmt.Errorf("archive: object %q does not start with prefix %q", name, prefix)
	}
	tsStr, suffix, ok := strings.Cut(rest, "_")
	if !ok || tsStr == "" || strings.TrimSuffix(suffix, ".avro") == "" || strings.Contains(suffix, "/") {
		return time.Time{}, fmt.Errorf("archive: object %q does not name a UTC start time and suffix", name)
	}
	if !strings.HasSuffix(tsStr, "Z") && !strings.HasSuffix(tsStr, "+00:00") {
		return time.Time{}, fmt.Errorf("archive: object %q timestamp %q is not UTC", name, tsStr)
	}
	t, err := time.Parse(time.RFC3339Nano, tsStr)
	if err != nil {
		return time.Time{}, fmt.Errorf("archive: object %q timestamp %q: %w", name, tsStr, err)
	}
	if _, offset := t.Zone(); offset != 0 {
		return time.Time{}, fmt.Errorf("archive: object %q timestamp %q is not UTC", name, tsStr)
	}
	return t.UTC(), nil
}

// GCSBucket reads archive objects from Cloud Storage via storage/v1, following
// every listing page and verifying downloaded size and Castagnoli CRC32C.
type GCSBucket struct {
	svc  *storage.Service
	name string
}

// NewGCSBucket returns a Bucket backed by a Cloud Storage bucket.
func NewGCSBucket(svc *storage.Service, name string) (*GCSBucket, error) {
	if svc == nil {
		return nil, errors.New("archive: nil storage service")
	}
	if name == "" {
		return nil, errors.New("archive: empty bucket name")
	}
	return &GCSBucket{svc: svc, name: name}, nil
}

// List follows every page of objects in the bucket matching prefix and offsets.
// It asks for old versions too: a bucket that keeps them lets go of a file that
// its retention rule holds, and one missing from the archive must not pass.
func (b *GCSBucket) List(ctx context.Context, prefix, startOffset, endOffset string) ([]Object, error) {
	call := b.svc.Objects.List(b.name).
		Prefix(prefix).
		Versions(true).
		Fields("nextPageToken", "items(name,generation,size,crc32c,timeDeleted)")
	if startOffset != "" {
		call = call.StartOffset(startOffset)
	}
	if endOffset != "" {
		call = call.EndOffset(endOffset)
	}
	var out []Object
	err := call.Pages(ctx, func(page *storage.Objects) error {
		for _, item := range page.Items {
			if item.Name == "" {
				return errors.New("archive: storage list returned object with empty name")
			}
			if item.TimeDeleted != "" {
				return fmt.Errorf("archive: object %q was deleted or replaced at %s", item.Name, item.TimeDeleted)
			}
			if item.Generation <= 0 {
				return fmt.Errorf("archive: object %q has invalid generation %d", item.Name, item.Generation)
			}
			if !validCRC32C(item.Crc32c) {
				return fmt.Errorf("archive: object %q has invalid crc32c %q", item.Name, item.Crc32c)
			}
			out = append(out, Object{
				Name:       item.Name,
				Generation: item.Generation,
				Size:       item.Size,
				CRC32C:     item.Crc32c,
			})
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

// Open downloads obj at its listed generation and verifies that the streamed
// bytes match obj.Size and obj.CRC32C before returning io.EOF.
func (b *GCSBucket) Open(ctx context.Context, obj Object) (io.ReadCloser, error) {
	if obj.Name == "" {
		return nil, errors.New("archive: empty object name")
	}
	if obj.Generation <= 0 {
		return nil, fmt.Errorf("archive: object %q has invalid generation %d", obj.Name, obj.Generation)
	}
	if !validCRC32C(obj.CRC32C) {
		return nil, fmt.Errorf("archive: object %q has invalid crc32c %q", obj.Name, obj.CRC32C)
	}
	call := b.svc.Objects.Get(b.name, obj.Name).Generation(obj.Generation).Context(ctx)
	resp, err := call.Download()
	if err != nil {
		return nil, err
	}
	return &verifiedReader{
		body:     resp.Body,
		name:     obj.Name,
		wantSize: obj.Size,
		wantCRC:  obj.CRC32C,
		crc:      crc32.New(castagnoliTable),
	}, nil
}

func validCRC32C(encoded string) bool {
	b, err := base64.StdEncoding.DecodeString(encoded)
	return err == nil && len(b) == 4 && base64.StdEncoding.EncodeToString(b) == encoded
}

type verifiedReader struct {
	body     io.ReadCloser
	name     string
	wantSize uint64
	wantCRC  string
	crc      hash.Hash32
	read     uint64
	verified bool
	err      error
}

func (v *verifiedReader) Read(p []byte) (int, error) {
	if v.err != nil {
		return 0, v.err
	}
	if v.verified {
		return 0, io.EOF
	}
	n, err := v.body.Read(p)
	if n > 0 {
		if uint64(n) > v.wantSize-v.read {
			v.err = fmt.Errorf("archive: %s: downloaded more than listed size %d", v.name, v.wantSize)
			return 0, v.err
		}
		v.read += uint64(n)
		_, _ = v.crc.Write(p[:n])
	}
	if errors.Is(err, io.EOF) {
		if v.read != v.wantSize {
			v.err = fmt.Errorf("archive: %s: downloaded %d bytes, listed size %d", v.name, v.read, v.wantSize)
			return 0, v.err
		}
		gotCRC := base64.StdEncoding.EncodeToString(v.crc.Sum(nil))
		if gotCRC != v.wantCRC {
			v.err = fmt.Errorf("archive: %s: crc32c %q does not match listed %q", v.name, gotCRC, v.wantCRC)
			return 0, v.err
		}
		v.verified = true
		return n, io.EOF
	}
	if err != nil {
		v.err = err
	}
	return n, err
}

func (v *verifiedReader) Close() error {
	return v.body.Close()
}

// Sample reads the newest point of pubsub.googleapis.com/subscription/oldest_unacked_message_age
// for project's subscription over the SampleWindow before now, and returns its sample time and age.
func Sample(ctx context.Context, client *monitoring.MetricClient, project, subscription string, now time.Time) (time.Time, time.Duration, error) {
	if client == nil {
		return time.Time{}, 0, errors.New("archive: nil monitoring client")
	}
	if project == "" || subscription == "" {
		return time.Time{}, 0, errors.New("archive: project and subscription are required")
	}

	// A project can also watch others' metrics, and each has a subscription of
	// this name.
	filter := fmt.Sprintf(`resource.type = "pubsub_subscription" AND resource.labels.project_id = %q AND `+
		`resource.labels.subscription_id = %q AND `+
		`metric.type = "pubsub.googleapis.com/subscription/oldest_unacked_message_age"`, project, subscription)
	it := client.ListTimeSeries(ctx, &monitoringpb.ListTimeSeriesRequest{
		Name:   "projects/" + project,
		Filter: filter,
		Interval: &monitoringpb.TimeInterval{
			StartTime: timestamppb.New(now.Add(-SampleWindow)),
			EndTime:   timestamppb.New(now),
		},
		View: monitoringpb.ListTimeSeriesRequest_FULL,
	})

	const maxSeconds = math.MaxInt64 / int64(time.Second)

	var (
		seriesCount int
		hasPoint    bool
		newestAt    time.Time
		newestVal   int64
	)

	// Fetch a page at a time so execution errors on an empty page are never skipped.
	token := ""
	for {
		page, next, err := it.InternalFetch(1000, token)
		if err != nil {
			return time.Time{}, 0, fmt.Errorf("archive: read oldest_unacked_message_age for %s: %w", subscription, err)
		}
		token = next
		if resp, ok := it.Response.(*monitoringpb.ListTimeSeriesResponse); ok && len(resp.GetExecutionErrors()) > 0 {
			return time.Time{}, 0, fmt.Errorf("%w: incomplete monitoring answer for %s: %s",
				ErrSampleMissing, subscription, resp.GetExecutionErrors()[0].GetMessage())
		}
		if resp, ok := it.Response.(*monitoringpb.ListTimeSeriesResponse); ok && resp.GetUnit() != "" && resp.GetUnit() != "s" {
			return time.Time{}, 0, fmt.Errorf("%w: the points for %s are in %q, want seconds",
				ErrSampleMissing, subscription, resp.GetUnit())
		}
		seriesCount += len(page)
		if seriesCount > 1 {
			return time.Time{}, 0, fmt.Errorf("%w: saw %d series for %s, want 1",
				ErrSampleMissing, seriesCount, subscription)
		}
		for _, series := range page {
			if of := series.GetResource().GetLabels(); of["project_id"] != project || of["subscription_id"] != subscription {
				return time.Time{}, 0, fmt.Errorf("%w: got a series of %q in project %q, want %s in %s",
					ErrSampleMissing, of["subscription_id"], of["project_id"], subscription, project)
			}
			if unit := series.GetUnit(); unit != "" && unit != "s" {
				return time.Time{}, 0, fmt.Errorf("%w: the series for %s is in %q, want seconds",
					ErrSampleMissing, subscription, unit)
			}
			for _, p := range series.GetPoints() {
				endPB := p.GetInterval().GetEndTime()
				if endPB == nil || !endPB.IsValid() || endPB.AsTime().IsZero() {
					return time.Time{}, 0, fmt.Errorf("%w: point for %s has no timestamp",
						ErrSampleMissing, subscription)
				}
				v, ok := p.GetValue().GetValue().(*monitoringpb.TypedValue_Int64Value)
				if !ok {
					return time.Time{}, 0, fmt.Errorf("%w: point for %s has value type %T, want INT64",
						ErrSampleMissing, subscription, p.GetValue().GetValue())
				}
				if v.Int64Value < 0 {
					return time.Time{}, 0, fmt.Errorf("%w: point for %s has negative value %d",
						ErrSampleMissing, subscription, v.Int64Value)
				}
				if v.Int64Value > maxSeconds {
					return time.Time{}, 0, fmt.Errorf("%w: point for %s value %d overflows duration",
						ErrSampleMissing, subscription, v.Int64Value)
				}
				end := endPB.AsTime().UTC()
				if end.After(now) || !end.After(now.Add(-SampleWindow)) {
					return time.Time{}, 0, fmt.Errorf("%w: point for %s is of %s, outside the %v before %s", ErrSampleMissing,
						subscription, end.Format(time.RFC3339Nano), SampleWindow, now.UTC().Format(time.RFC3339Nano))
				}
				if !hasPoint || end.After(newestAt) {
					hasPoint = true
					newestAt = end
					newestVal = v.Int64Value
				} else if end.Equal(newestAt) && v.Int64Value != newestVal {
					return time.Time{}, 0, fmt.Errorf("%w: conflicting values %d and %d at %s for %s",
						ErrSampleMissing, newestVal, v.Int64Value, end.Format(time.RFC3339Nano), subscription)
				}
			}
		}
		if token == "" {
			break
		}
	}

	if seriesCount == 0 {
		return time.Time{}, 0, fmt.Errorf("%w: no series for %s in the last %v",
			ErrSampleMissing, subscription, SampleWindow)
	}
	if !hasPoint {
		return time.Time{}, 0, fmt.Errorf("%w: no points for %s in the last %v",
			ErrSampleMissing, subscription, SampleWindow)
	}
	return newestAt, time.Duration(newestVal) * time.Second, nil
}
