package archive

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"hash/crc32"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	monitoring "cloud.google.com/go/monitoring/apiv3/v2"
	"cloud.google.com/go/monitoring/apiv3/v2/monitoringpb"
	"google.golang.org/api/option"
	"google.golang.org/api/storage/v1"
	"google.golang.org/genproto/googleapis/api/monitoredres"
	rpcstatus "google.golang.org/genproto/googleapis/rpc/status"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
)

func TestWindowBoundsAndTerraformMaxDuration(t *testing.T) {
	granted := time.Date(2026, 12, 24, 10, 0, 0, 0, time.UTC)
	sampled := time.Date(2026, 12, 24, 10, 30, 0, 0, time.UTC)
	from, to := Window(granted, sampled)
	wantFrom := granted.Add(-time.Minute - 5*time.Minute)
	wantTo := sampled.Add(5 * time.Minute)
	if !from.Equal(wantFrom) || !to.Equal(wantTo) {
		t.Fatalf("Window = [%s, %s], want [%s, %s]", from, to, wantFrom, wantTo)
	}
	if from.Location() != time.UTC || to.Location() != time.UTC {
		t.Fatalf("Window locations = (%v, %v), want UTC", from.Location(), to.Location())
	}

	// Hold FileMaxDuration equal to settle-log's max_duration in infra/fastpath.tf.
	tfPath := filepath.Join("..", "..", "..", "infra", "fastpath.tf")
	raw, err := os.ReadFile(tfPath)
	if err != nil {
		t.Fatalf("read %s: %v", tfPath, err)
	}
	block := extractTerraformResource(t, string(raw), "google_pubsub_subscription", "fastpath_archive")
	if !strings.Contains(block, `"settle-log"`) {
		t.Fatal("fastpath_archive resource does not name settle-log")
	}
	csBlock := extractTerraformSubblock(t, block, "cloud_storage_config")
	matches := regexp.MustCompile(`(?m)^\s*max_duration\s*=\s*"([^"]+)"\s*$`).FindAllStringSubmatch(csBlock, -1)
	if len(matches) != 1 {
		t.Fatalf("expected 1 max_duration in fastpath_archive cloud_storage_config, found %d", len(matches))
	}
	tfDur, err := time.ParseDuration(matches[0][1])
	if err != nil {
		t.Fatalf("parse max_duration %q: %v", matches[0][1], err)
	}
	if FileMaxDuration != tfDur {
		t.Fatalf("FileMaxDuration = %v, infra/fastpath.tf settle-log max_duration = %v", FileMaxDuration, tfDur)
	}
}

func extractTerraformResource(t *testing.T, tf, kind, name string) string {
	t.Helper()
	header := fmt.Sprintf(`resource %q %q {`, kind, name)
	idx := strings.Index(tf, header)
	if idx < 0 {
		t.Fatalf("terraform resource %s.%s not found", kind, name)
	}
	return matchBraceBlock(t, tf[idx:])
}

func extractTerraformSubblock(t *testing.T, block, name string) string {
	t.Helper()
	re := regexp.MustCompile(`(?m)^\s*` + regexp.QuoteMeta(name) + `\s*\{`)
	loc := re.FindStringIndex(block)
	if loc == nil {
		t.Fatalf("terraform subblock %q not found", name)
	}
	return matchBraceBlock(t, block[loc[0]:])
}

func matchBraceBlock(t *testing.T, s string) string {
	t.Helper()
	depth := 0
	for i := range len(s) {
		switch s[i] {
		case '{':
			depth++
		case '}':
			depth--
			if depth == 0 {
				return s[:i+1]
			}
		}
	}
	t.Fatal("unterminated terraform block")
	return ""
}

type memBucket struct {
	mu      sync.Mutex
	objects map[string]memObject
	listErr error
	onList  func(prefix, startOffset, endOffset string)
	onOpen  func(ctx context.Context, obj Object) (io.ReadCloser, error)
}

type memObject struct {
	gen  int64
	data []byte
}

func (b *memBucket) List(_ context.Context, prefix, startOffset, endOffset string) ([]Object, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.onList != nil {
		b.onList(prefix, startOffset, endOffset)
	}
	if b.listErr != nil {
		return nil, b.listErr
	}
	var out []Object
	for name, obj := range b.objects {
		if !strings.HasPrefix(name, prefix) {
			continue
		}
		if startOffset != "" && name < startOffset {
			continue
		}
		if endOffset != "" && name >= endOffset {
			continue
		}
		out = append(out, Object{
			Name:       name,
			Generation: obj.gen,
			Size:       uint64(len(obj.data)),
			CRC32C:     crc32cOf(obj.data),
		})
	}
	// The newest first, so that a reader which goes by the listing's order is seen.
	slices.SortFunc(out, func(a, b Object) int { return strings.Compare(b.Name, a.Name) })
	return out, nil
}

func (b *memBucket) Open(ctx context.Context, obj Object) (io.ReadCloser, error) {
	if b.onOpen != nil {
		return b.onOpen(ctx, obj)
	}
	b.mu.Lock()
	stored, ok := b.objects[obj.Name]
	b.mu.Unlock()
	if !ok {
		return nil, fmt.Errorf("object %q not found", obj.Name)
	}
	if stored.gen != obj.Generation {
		return nil, fmt.Errorf("object %q generation %d != %d", obj.Name, obj.Generation, stored.gen)
	}
	return io.NopCloser(bytes.NewReader(stored.data)), nil
}

func crc32cOf(data []byte) string {
	var sum [4]byte
	binary.BigEndian.PutUint32(sum[:], crc32.Checksum(data, castagnoliTable))
	return base64.StdEncoding.EncodeToString(sum[:])
}

func TestReadFiltersWindowCountsAndOrdersByObjectName(t *testing.T) {
	from := time.Date(2026, 12, 24, 22, 1, 0, 500_000_000, time.UTC)
	to := time.Date(2026, 12, 24, 22, 3, 0, 500_000_000, time.UTC)
	lease := "lease-target"

	pub1 := time.Date(2026, 12, 24, 22, 1, 1, 0, time.UTC)
	pub2 := time.Date(2026, 12, 24, 22, 2, 1, 0, time.UTC)
	pub3 := time.Date(2026, 12, 24, 22, 3, 0, 0, time.UTC)

	msg := func(id, key, payload string, pub time.Time) Message {
		return Message{
			SubscriptionName: "projects/p/subscriptions/settle-log-archive",
			MessageID:        id,
			PublishTime:      pub,
			Attributes:       map[string]string{"ordering_key": key},
			Data:             []byte(payload),
		}
	}

	optsDeflate := defaultEncodeOpts()
	optsDeflate.codec = "deflate"

	nameBeforeExact := "settle-log/2026-12-24T22:01:00+00:00_before"   // same second as from, but 500ms before
	nameAtFrom := "settle-log/2026-12-24T22:01:00.500+00:00_first"     // exact from (included)
	nameMid := "settle-log/2026-12-24T22:02:00Z_mid.avro"              // Z suffix and .avro
	nameAtTo := "settle-log/2026-12-24T22:03:00.500+00:00_last"        // exact to (included)
	nameAfterExact := "settle-log/2026-12-24T22:03:00.600+00:00_after" // same second as to, 100ms after
	nameWayOutside := "settle-log/2026-12-24T22:05:00+00:00_outside"   // past endOffset

	b := &memBucket{
		objects: map[string]memObject{
			nameBeforeExact: {gen: 1, data: []byte("must not be opened")},
			nameAtFrom: {gen: 11, data: encodeFile(t, defaultEncodeOpts(), [][]Message{{
				msg("1", lease, "m1", pub1),
				msg("2", "other-lease", "drop1", pub1),
			}})},
			nameMid: {gen: 22, data: encodeFile(t, optsDeflate, [][]Message{{
				msg("3", "other-lease", "drop2", pub2),
				msg("4", lease, "m2", pub2),
			}})},
			nameAtTo: {gen: 33, data: encodeFile(t, defaultEncodeOpts(), [][]Message{{
				msg("5", lease, "m3", pub3),
			}})},
			nameAfterExact: {gen: 2, data: []byte("must not be opened")},
			nameWayOutside: {gen: 3, data: []byte("must not be opened")},
		},
	}

	var gotPrefix, gotStart, gotEnd string
	b.onList = func(prefix, startOffset, endOffset string) {
		gotPrefix, gotStart, gotEnd = prefix, startOffset, endOffset
	}

	// The files are read to their end one at a time, the last one first: none is
	// opened before the reader has done all that it can with the one before.
	var res ReadResult
	var openedGens sync.Map
	bubble.Test(t, func(t *testing.T) {
		released := map[string]chan struct{}{
			nameAtTo: make(chan struct{}), nameMid: make(chan struct{}), nameAtFrom: make(chan struct{}),
		}
		b.onOpen = func(_ context.Context, obj Object) (io.ReadCloser, error) {
			openedGens.Store(obj.Name, obj.Generation)
			<-released[obj.Name]
			return io.NopCloser(bytes.NewReader(b.objects[obj.Name].data)), nil
		}
		go func() {
			for _, name := range []string{nameAtTo, nameMid, nameAtFrom} {
				synctest.Wait()
				close(released[name])
			}
		}()
		var err error
		if res, err = Read(t.Context(), b, "settle-log/", from, to, lease); err != nil {
			t.Fatalf("Read: %v", err)
		}
	})
	if gotPrefix != "settle-log/" || gotStart != "settle-log/2026-12-24T22:01:00" || gotEnd != "settle-log/2026-12-24T22:03:01" {
		t.Fatalf("list params = (%q, %q, %q)", gotPrefix, gotStart, gotEnd)
	}
	if res.Files != 3 || res.TotalMessages != 5 {
		t.Fatalf("counts: Files=%d TotalMessages=%d, want 3 and 5", res.Files, res.TotalMessages)
	}
	want := []auditor.ArchivedMessage{
		{Data: []byte("m1"), Published: pub1},
		{Data: []byte("m2"), Published: pub2},
		{Data: []byte("m3"), Published: pub3},
	}
	if !reflect.DeepEqual(res.Messages, want) {
		t.Fatalf("messages:\ngot  %+v\nwant %+v", res.Messages, want)
	}
	for name, wantGen := range map[string]int64{nameAtFrom: 11, nameMid: 22, nameAtTo: 33} {
		v, ok := openedGens.Load(name)
		if !ok || v.(int64) != wantGen {
			t.Errorf("generation for %s = %v, want %d", name, v, wantGen)
		}
	}
}

func TestReadIncludesExactWholeSecondWithPlus0000AndZ(t *testing.T) {
	ts := time.Date(2026, 12, 24, 22, 1, 0, 0, time.UTC)
	lease := "lease-a"
	mk := func(payload string) []byte {
		return encodeFile(t, defaultEncodeOpts(), [][]Message{{{
			SubscriptionName: "sub",
			MessageID:        payload,
			PublishTime:      ts,
			Attributes:       map[string]string{"ordering_key": lease},
			Data:             []byte(payload),
		}}})
	}
	b := &memBucket{
		objects: map[string]memObject{
			"settle-log/2026-12-24T22:01:00+00:00_a": {gen: 1, data: mk("plus")},
			"settle-log/2026-12-24T22:01:00Z_b":      {gen: 2, data: mk("zulu")},
		},
	}
	res, err := Read(context.Background(), b, "settle-log/", ts, ts, lease)
	if err != nil {
		t.Fatalf("Read: %v", err)
	}
	if res.Files != 2 || len(res.Messages) != 2 || string(res.Messages[0].Data) != "plus" || string(res.Messages[1].Data) != "zulu" {
		t.Fatalf("got %+v, want both +00:00 and Z objects at exact boundary", res)
	}
}

func TestReadRefusesBadObjectNamesAndMissingOrderingKey(t *testing.T) {
	from := time.Date(2026, 12, 24, 22, 0, 0, 0, time.UTC)
	to := time.Date(2026, 12, 24, 22, 5, 0, 0, time.UTC)

	badNames := []string{
		"settle-log/2026-12-24T22:01:00+00:00",       // missing underscore and suffix
		"settle-log/2026-12-24T22:01:00+00:00_",      // empty random suffix
		"settle-log/2026-12-24T22:01:00+00:00_.avro", // empty random suffix before .avro
		"settle-log/2026-12-24T22:01:00+02:00_abc",   // non-UTC offset
		"settle-log/2026-12-24T22:01:00-00:00_abc",   // -00:00 unknown offset
		"settle-log/2026-12-24T22:01:00_abc",         // missing timezone
		"settle-log/2026-12-24T22:01:00+00:00_a/b",   // nested path in suffix
		"settle-log/2026-12-24T22:01:99+00:00_abc",   // malformed timestamp inside offset range
	}
	for _, name := range badNames {
		t.Run("bad name "+name, func(t *testing.T) {
			b := &memBucket{objects: map[string]memObject{name: {gen: 1, data: encodeFile(t, defaultEncodeOpts(), nil)}}}
			if _, err := Read(context.Background(), b, "settle-log/", from, to, "lease-a"); err == nil {
				t.Fatalf("object %q accepted, want error", name)
			}
		})
	}

	for _, tc := range []struct {
		name  string
		attrs map[string]string
	}{
		{"missing ordering_key", map[string]string{"other": "x"}},
		{"empty ordering_key", map[string]string{"ordering_key": ""}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			raw := encodeFile(t, defaultEncodeOpts(), [][]Message{{{
				SubscriptionName: "sub",
				MessageID:        "m1",
				PublishTime:      from,
				Attributes:       tc.attrs,
				Data:             []byte("x"),
			}}})
			b := &memBucket{objects: map[string]memObject{
				"settle-log/2026-12-24T22:01:00+00:00_abc": {gen: 1, data: raw},
			}}
			_, err := Read(context.Background(), b, "settle-log/", from, to, "lease-a")
			if err == nil || !strings.Contains(err.Error(), "ordering_key") {
				t.Fatalf("got %v, want error naming ordering_key", err)
			}
		})
	}
}

func TestReadConcurrencyAndStopOnFirstError(t *testing.T) {
	from := time.Date(2026, 12, 24, 22, 0, 0, 0, time.UTC)
	to := time.Date(2026, 12, 24, 22, 30, 0, 0, time.UTC)

	t.Run("reads eight files at once and no ninth", func(t *testing.T) {
		objs := map[string]memObject{}
		valid := encodeFile(t, defaultEncodeOpts(), nil)
		for i := range 12 {
			name := fmt.Sprintf("settle-log/2026-12-24T22:%02d:00+00:00_f%02d", i, i)
			objs[name] = memObject{gen: int64(i + 1), data: valid}
		}
		bubble.Test(t, func(t *testing.T) {
			opened, release := make(chan struct{}, len(objs)), make(chan struct{})
			b := &memBucket{
				objects: objs,
				onOpen: func(_ context.Context, obj Object) (io.ReadCloser, error) {
					opened <- struct{}{}
					<-release
					return io.NopCloser(bytes.NewReader(objs[obj.Name].data)), nil
				},
			}
			var (
				res ReadResult
				err error
			)
			done := make(chan struct{})
			go func() {
				defer close(done)
				res, err = Read(context.Background(), b, "settle-log/", from, to, "lease-a")
			}()
			// Now every worker waits in the file it opened.
			synctest.Wait()
			if len(opened) != 8 {
				t.Errorf("%d files are open at once, want 8", len(opened))
			}
			close(release)
			<-done
			if err != nil || res.Files != 12 || len(opened) != 12 {
				t.Fatalf("Read: %+v %v after %d opens, want 12 files", res, err, len(opened))
			}
		})
	})

	// Part 2: first error cancels in-flight opens and stops remaining files.
	t.Run("stops all at first error", func(t *testing.T) {
		objs := map[string]memObject{}
		valid := encodeFile(t, defaultEncodeOpts(), nil)
		for i := range 16 {
			name := fmt.Sprintf("settle-log/2026-12-24T22:%02d:00+00:00_f%02d", i, i)
			objs[name] = memObject{gen: int64(i + 1), data: valid}
		}
		failName := "settle-log/2026-12-24T22:00:00+00:00_f00"
		boom := errors.New("broken archive file")

		var opened, canceled atomic.Int32
		allEightIn := make(chan struct{})
		var once sync.Once

		b := &memBucket{
			objects: objs,
			onOpen: func(ctx context.Context, obj Object) (io.ReadCloser, error) {
				if opened.Add(1) == 8 {
					once.Do(func() { close(allEightIn) })
				}
				<-allEightIn
				if obj.Name == failName {
					return nil, boom
				}
				<-ctx.Done()
				if errors.Is(ctx.Err(), context.Canceled) {
					canceled.Add(1)
				}
				// The file had arrived by then, so this worker goes on.
				return io.NopCloser(bytes.NewReader(valid)), nil
			},
		}
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		_, err := Read(ctx, b, "settle-log/", from, to, "lease-a")
		if ctx.Err() != nil {
			t.Fatalf("hang guard fired (%v): Read did not cancel in-flight opens on first error", ctx.Err())
		}
		if !errors.Is(err, boom) {
			t.Fatalf("got err %v, want %v", err, boom)
		}
		if canceled.Load() != 7 {
			t.Fatalf("canceled in-flight opens = %d, want 7", canceled.Load())
		}
		if opened.Load() != 8 {
			t.Fatalf("total opens = %d, want 8 (no further files started after first error)", opened.Load())
		}
	})
}

// A bucket that keeps old versions lets a file go that its retention rule holds.
// The file is then missing from the live ones, and only its version tells.
func TestGCSBucketRefusesAFileThatWasDeletedOrReplaced(t *testing.T) {
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		item := func(name string, deleted bool) map[string]any {
			one := map[string]any{"name": "settle-log/" + name, "generation": "1", "size": "9", "crc32c": "4waSgw=="}
			if deleted && strings.Contains(r.URL.Query().Get("fields"), "timeDeleted") {
				one["timeDeleted"] = "2026-12-24T23:00:00Z"
			}
			return one
		}
		kept := []map[string]any{item("2026-12-24T22:01:00+00:00_a", false)}
		if r.URL.Query().Get("versions") == "true" {
			kept = append(kept, item("2026-12-24T22:02:00+00:00_b", true))
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"items": kept})
	})
	svc, err := storage.NewService(context.Background(), option.WithEndpoint("http://storage.test/"),
		option.WithHTTPClient(&http.Client{Transport: handlerTransport{handler: handler}}))
	if err != nil {
		t.Fatal(err)
	}
	b, err := NewGCSBucket(svc, "test-bucket")
	if err != nil {
		t.Fatal(err)
	}
	objs, err := b.List(context.Background(), "settle-log/", "settle-log/2026-12-24T22:00:00", "settle-log/2026-12-24T22:03:00")
	if err == nil || !strings.Contains(err.Error(), `2026-12-24T22:02:00+00:00_b" was deleted or replaced`) {
		t.Fatalf("listed %v with %v, want the deleted file refused", objs, err)
	}
}

func TestGCSBucketPaginationGenerationAndIntegrity(t *testing.T) {
	// Verify Castagnoli CRC32C against the RFC 4960 test vector "123456789" -> 0xe3069283.
	if got := crc32cOf([]byte("123456789")); got != "4waSgw==" {
		t.Fatalf("crc32c(123456789) = %q, want 4waSgw==", got)
	}

	type fakeItem struct {
		name      string
		gen       int64
		listSize  uint64
		listCRC   string
		serveBody []byte
	}
	items := []fakeItem{
		{
			name:      "settle-log/2026-12-24T22:01:00+00:00_a",
			gen:       101,
			listSize:  uint64(len("123456789")),
			listCRC:   "4waSgw==",
			serveBody: []byte("123456789"),
		},
		{
			name:      "settle-log/2026-12-24T22:02:00+00:00_b",
			gen:       202,
			listSize:  uint64(len("hello world")),
			listCRC:   crc32cOf([]byte("hello world")),
			serveBody: []byte("hello world"),
		},
	}

	var mu sync.Mutex
	var listQueries []string
	var getQueries []string
	byName := map[string]fakeItem{items[0].name: items[0], items[1].name: items[1]}

	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if r.URL.Path == "/b/test-bucket/o" {
			mu.Lock()
			listQueries = append(listQueries, r.URL.RawQuery)
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			if q.Get("pageToken") == "" {
				page := map[string]any{
					"items": []map[string]any{{
						"name":       items[0].name,
						"generation": strconv.FormatInt(items[0].gen, 10),
						"size":       strconv.FormatUint(items[0].listSize, 10),
						"crc32c":     items[0].listCRC,
					}},
				}
				// As Cloud Storage does, only what was asked for.
				if strings.HasPrefix(q.Get("fields"), "nextPageToken,") {
					page["nextPageToken"] = "page-2"
				}
				_ = json.NewEncoder(w).Encode(page)
				return
			}
			if q.Get("pageToken") != "page-2" {
				http.Error(w, "bad page token", http.StatusBadRequest)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"items": []map[string]any{{
					"name":       items[1].name,
					"generation": strconv.FormatInt(items[1].gen, 10),
					"size":       strconv.FormatUint(items[1].listSize, 10),
					"crc32c":     items[1].listCRC,
				}},
			})
			return
		}

		objName, ok := strings.CutPrefix(r.URL.Path, "/b/test-bucket/o/")
		if !ok {
			http.NotFound(w, r)
			return
		}
		mu.Lock()
		getQueries = append(getQueries, objName+"?"+r.URL.RawQuery)
		item, exists := byName[objName]
		mu.Unlock()
		if !exists {
			http.NotFound(w, r)
			return
		}
		if q.Get("generation") != strconv.FormatInt(item.gen, 10) {
			http.Error(w, "wrong generation", http.StatusNotFound)
			return
		}
		_, _ = w.Write(item.serveBody)
	})

	httpClient := &http.Client{Transport: handlerTransport{handler: handler}}
	svc, err := storage.NewService(context.Background(), option.WithEndpoint("http://storage.test/"), option.WithHTTPClient(httpClient))
	if err != nil {
		t.Fatal(err)
	}
	b, err := NewGCSBucket(svc, "test-bucket")
	if err != nil {
		t.Fatal(err)
	}

	objs, err := b.List(context.Background(), "settle-log/", "settle-log/2026-12-24T22:00:00", "settle-log/2026-12-24T22:03:00")
	if err != nil {
		t.Fatalf("List: %v", err)
	}
	if len(objs) != 2 || len(listQueries) != 2 {
		t.Fatalf("listed %d objects over %d pages, want 2 and 2", len(objs), len(listQueries))
	}
	for i, query := range listQueries {
		got, err := url.ParseQuery(query)
		if err != nil {
			t.Fatal(err)
		}
		if got.Get("prefix") != "settle-log/" || got.Get("startOffset") != "settle-log/2026-12-24T22:00:00" ||
			got.Get("endOffset") != "settle-log/2026-12-24T22:03:00" {
			t.Fatalf("page %d asked for prefix %q from %q to %q", i, got.Get("prefix"), got.Get("startOffset"), got.Get("endOffset"))
		}
		if got.Get("versions") != "true" || got.Get("fields") != "nextPageToken,items(name,generation,size,crc32c,timeDeleted)" {
			t.Fatalf("page %d asked for versions %q and fields %q", i, got.Get("versions"), got.Get("fields"))
		}
	}

	for i, obj := range objs {
		rc, err := b.Open(context.Background(), obj)
		if err != nil {
			t.Fatalf("Open %s: %v", obj.Name, err)
		}
		got, err := io.ReadAll(rc)
		_ = rc.Close()
		if err != nil {
			t.Fatalf("ReadAll %s: %v", obj.Name, err)
		}
		if !bytes.Equal(got, items[i].serveBody) {
			t.Fatalf("body %s = %q, want %q", obj.Name, got, items[i].serveBody)
		}
	}
	if len(getQueries) != 2 || !strings.Contains(getQueries[0], "generation=101") || !strings.Contains(getQueries[1], "generation=202") {
		t.Fatalf("get queries = %v, want generation params", getQueries)
	}

	// Integrity refusals: wrong CRC32C, short download, and oversized download.
	for _, tc := range []struct {
		name    string
		mutate  func(o Object) (Object, []byte)
		wantSub string
	}{
		{
			name: "crc32c mismatch",
			mutate: func(o Object) (Object, []byte) {
				return o, []byte("123456780") // same size, one byte changed
			},
			wantSub: "crc32c",
		},
		{
			name: "short download",
			mutate: func(o Object) (Object, []byte) {
				return o, []byte("12345")
			},
			wantSub: "downloaded 5 bytes",
		},
		{
			name: "oversized download",
			mutate: func(o Object) (Object, []byte) {
				return o, []byte("123456789extra")
			},
			wantSub: "more than listed size",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			obj, body := tc.mutate(objs[0])
			mu.Lock()
			item := byName[obj.Name]
			orig := item.serveBody
			item.serveBody = body
			byName[obj.Name] = item
			mu.Unlock()
			defer func() {
				mu.Lock()
				item.serveBody = orig
				byName[obj.Name] = item
				mu.Unlock()
			}()

			rc, err := b.Open(context.Background(), obj)
			if err != nil {
				t.Fatalf("Open: %v", err)
			}
			_, err = io.ReadAll(rc)
			_ = rc.Close()
			if err == nil || !strings.Contains(err.Error(), tc.wantSub) {
				t.Fatalf("got err %v, want substring %q", err, tc.wantSub)
			}
		})
	}

	// Refuse invalid generation and invalid CRC32C in list responses.
	for _, tc := range []struct {
		name    string
		payload map[string]any
		wantSub string
	}{
		{
			name: "missing generation in list",
			payload: map[string]any{"items": []map[string]any{{
				"name": "settle-log/2026-12-24T22:01:00+00:00_a", "generation": "0", "size": "0", "crc32c": "AAAAAA==",
			}}},
			wantSub: "generation",
		},
		{
			name: "bad crc32c in list",
			payload: map[string]any{"items": []map[string]any{{
				"name": "settle-log/2026-12-24T22:01:00+00:00_a", "generation": "1", "size": "0", "crc32c": "not-base64!",
			}}},
			wantSub: "crc32c",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			badHandler := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(tc.payload)
			})
			badSvc, err := storage.NewService(context.Background(), option.WithEndpoint("http://storage.test/"),
				option.WithHTTPClient(&http.Client{Transport: handlerTransport{handler: badHandler}}))
			if err != nil {
				t.Fatal(err)
			}
			badB, err := NewGCSBucket(badSvc, "test-bucket")
			if err != nil {
				t.Fatal(err)
			}
			if _, err := badB.List(context.Background(), "settle-log/", "", ""); err == nil || !strings.Contains(err.Error(), tc.wantSub) {
				t.Fatalf("got err %v, want substring %q", err, tc.wantSub)
			}
		})
	}

	// End-to-end Read over GCSBucket: valid Avro file passes, and a valid Avro
	// file whose listed CRC32C disagrees fails even though Avro bytes decode.
	t.Run("Read over GCSBucket verifies CRC32C end-to-end", func(t *testing.T) {
		ts := time.Date(2026, 12, 24, 22, 1, 0, 0, time.UTC)
		avroBytes := encodeFile(t, defaultEncodeOpts(), [][]Message{{{
			SubscriptionName: "sub",
			MessageID:        "m1",
			PublishTime:      ts,
			Attributes:       map[string]string{"ordering_key": "lease-a"},
			Data:             []byte("ok"),
		}}})
		objName := "settle-log/2026-12-24T22:01:00+00:00_e2e"
		listedCRC := crc32cOf(avroBytes)

		e2eHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/b/test-bucket/o" {
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(map[string]any{
					"items": []map[string]any{{
						"name":       objName,
						"generation": "7",
						"size":       strconv.Itoa(len(avroBytes)),
						"crc32c":     listedCRC,
					}},
				})
				return
			}
			_, _ = w.Write(avroBytes)
		})
		e2eSvc, err := storage.NewService(context.Background(), option.WithEndpoint("http://storage.test/"),
			option.WithHTTPClient(&http.Client{Transport: handlerTransport{handler: e2eHandler}}))
		if err != nil {
			t.Fatal(err)
		}
		e2eB, err := NewGCSBucket(e2eSvc, "test-bucket")
		if err != nil {
			t.Fatal(err)
		}
		res, err := Read(context.Background(), e2eB, "settle-log/", ts, ts, "lease-a")
		if err != nil || res.Files != 1 || len(res.Messages) != 1 || string(res.Messages[0].Data) != "ok" {
			t.Fatalf("Read valid over GCSBucket: %+v %v", res, err)
		}
		// Flip the listed CRC32C while keeping valid Avro bytes.
		listedCRC = "AAAAAA=="
		if _, err := Read(context.Background(), e2eB, "settle-log/", ts, ts, "lease-a"); err == nil || !strings.Contains(err.Error(), "crc32c") {
			t.Fatalf("Read with wrong CRC32C over GCSBucket: got %v, want crc32c error", err)
		}
	})
}

type fakeMetricServer struct {
	monitoringpb.UnimplementedMetricServiceServer
	mu       sync.Mutex
	requests []*monitoringpb.ListTimeSeriesRequest
	pages    []*monitoringpb.ListTimeSeriesResponse
	rpcErr   error
}

func (f *fakeMetricServer) ListTimeSeries(_ context.Context, req *monitoringpb.ListTimeSeriesRequest) (*monitoringpb.ListTimeSeriesResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.requests = append(f.requests, req)
	if f.rpcErr != nil {
		return nil, f.rpcErr
	}
	idx := 0
	if req.GetPageToken() != "" {
		n, err := strconv.Atoi(req.GetPageToken())
		if err != nil || n < 0 || n >= len(f.pages) {
			return nil, status.Error(codes.InvalidArgument, "bad page token")
		}
		idx = n
	}
	if idx >= len(f.pages) {
		return &monitoringpb.ListTimeSeriesResponse{}, nil
	}
	return f.pages[idx], nil
}

func serveMetric(t *testing.T, srv *fakeMetricServer) *monitoring.MetricClient {
	t.Helper()
	ln := bufconn.Listen(1 << 20)
	gs := grpc.NewServer()
	monitoringpb.RegisterMetricServiceServer(gs, srv)
	go func() { _ = gs.Serve(ln) }()
	t.Cleanup(func() {
		gs.Stop()
		_ = ln.Close()
	})

	client, err := monitoring.NewMetricClient(context.Background(),
		option.WithEndpoint("passthrough:///bufnet"),
		option.WithoutAuthentication(),
		option.WithGRPCDialOption(grpc.WithTransportCredentials(insecure.NewCredentials())),
		option.WithGRPCDialOption(grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			return ln.DialContext(ctx)
		})))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client
}

type handlerTransport struct {
	handler http.Handler
}

func (h handlerTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	rec := httptest.NewRecorder()
	h.handler.ServeHTTP(rec, r)
	res := rec.Result()
	res.Request = r
	return res, nil
}

func intPoint(at time.Time, v int64) *monitoringpb.Point {
	return &monitoringpb.Point{
		Interval: &monitoringpb.TimeInterval{EndTime: timestamppb.New(at)},
		Value:    &monitoringpb.TypedValue{Value: &monitoringpb.TypedValue_Int64Value{Int64Value: v}},
	}
}

func archiveSubscription(project, name string) *monitoredres.MonitoredResource {
	return &monitoredres.MonitoredResource{Labels: map[string]string{"project_id": project, "subscription_id": name}}
}

func series(points ...*monitoringpb.Point) *monitoringpb.TimeSeries {
	return &monitoringpb.TimeSeries{Resource: archiveSubscription("my-proj", "settle-log-archive"), Points: points}
}

func TestSampleNewestPointAndZeroValue(t *testing.T) {
	now := time.Date(2026, 12, 24, 22, 10, 0, 0, time.UTC)
	tOld := now.Add(-4 * time.Minute)
	tNew := now.Add(-2 * time.Minute)
	tMid := now.Add(-3 * time.Minute)

	srv := &fakeMetricServer{
		pages: []*monitoringpb.ListTimeSeriesResponse{{
			TimeSeries: []*monitoringpb.TimeSeries{{
				Resource: archiveSubscription("my-proj", "settle-log-archive"),
				Points:   []*monitoringpb.Point{intPoint(tOld, 45), intPoint(tNew, 12), intPoint(tMid, 30)},
			}},
			Unit: "s",
		}},
	}
	client := serveMetric(t, srv)

	gotAt, gotAge, err := Sample(context.Background(), client, "my-proj", "settle-log-archive", now)
	if err != nil {
		t.Fatalf("Sample: %v", err)
	}
	if !gotAt.Equal(tNew) || gotAge != 12*time.Second {
		t.Fatalf("got (%s, %v), want (%s, 12s)", gotAt, gotAge, tNew)
	}

	req := srv.requests[0]
	wantFilter := `resource.type = "pubsub_subscription" AND resource.labels.project_id = "my-proj" AND ` +
		`resource.labels.subscription_id = "settle-log-archive" AND ` +
		`metric.type = "pubsub.googleapis.com/subscription/oldest_unacked_message_age"`
	if req.GetName() != "projects/my-proj" || req.GetFilter() != wantFilter ||
		req.GetView() != monitoringpb.ListTimeSeriesRequest_FULL || req.GetAggregation() != nil ||
		!req.GetInterval().GetStartTime().AsTime().Equal(now.Add(-10*time.Minute)) ||
		!req.GetInterval().GetEndTime().AsTime().Equal(now) {
		t.Fatalf("unexpected ListTimeSeriesRequest: %+v", req)
	}

	// A value of 0 is a valid sample.
	srv.mu.Lock()
	srv.pages = []*monitoringpb.ListTimeSeriesResponse{{
		TimeSeries: []*monitoringpb.TimeSeries{series(intPoint(tNew, 0))},
	}}
	srv.mu.Unlock()
	gotAt, gotAge, err = Sample(context.Background(), client, "my-proj", "settle-log-archive", now)
	if err != nil || !gotAt.Equal(tNew) || gotAge != 0 {
		t.Fatalf("zero value sample: got (%s, %v, %v), want (%s, 0, nil)", gotAt, gotAge, err, tNew)
	}
}

func TestSampleRefusals(t *testing.T) {
	now := time.Date(2026, 12, 24, 22, 10, 0, 0, time.UTC)
	t1 := now.Add(-2 * time.Minute)

	cases := []struct {
		name        string
		pages       []*monitoringpb.ListTimeSeriesResponse
		rpcErr      error
		wantMissing bool
	}{
		{
			name:        "no series",
			pages:       []*monitoringpb.ListTimeSeriesResponse{{}},
			wantMissing: true,
		},
		{
			name: "no points",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries: []*monitoringpb.TimeSeries{series()},
			}},
			wantMissing: true,
		},
		{
			name: "more than one series on one page",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries: []*monitoringpb.TimeSeries{
					series(intPoint(t1, 5)),
					series(intPoint(t1.Add(time.Second), 6)),
				},
			}},
			wantMissing: true,
		},
		{
			name: "more than one series across pages",
			pages: []*monitoringpb.ListTimeSeriesResponse{
				{
					NextPageToken: "1",
					TimeSeries:    []*monitoringpb.TimeSeries{series(intPoint(t1, 5))},
				},
				{
					TimeSeries: []*monitoringpb.TimeSeries{series(intPoint(t1.Add(time.Second), 6))},
				},
			},
			wantMissing: true,
		},
		{
			name: "a point at the start of the window, which is not in it",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries: []*monitoringpb.TimeSeries{series(intPoint(now.Add(-SampleWindow), 0))},
			}},
			wantMissing: true,
		},
		{
			name: "a series in minutes",
			pages: []*monitoringpb.ListTimeSeriesResponse{{TimeSeries: []*monitoringpb.TimeSeries{{
				Resource: archiveSubscription("my-proj", "settle-log-archive"),
				Points:   []*monitoringpb.Point{intPoint(t1, 7)},
				Unit:     "min",
			}}}},
			wantMissing: true,
		},
		{
			name: "an answer in minutes",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries: []*monitoringpb.TimeSeries{series(intPoint(t1, 7))},
				Unit:       "min",
			}},
			wantMissing: true,
		},
		{
			name: "a point later than now",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries: []*monitoringpb.TimeSeries{series(intPoint(now.Add(time.Second), 0))},
			}},
			wantMissing: true,
		},
		{
			name: "the subscription of another project",
			pages: []*monitoringpb.ListTimeSeriesResponse{{TimeSeries: []*monitoringpb.TimeSeries{{
				Resource: archiveSubscription("another-proj", "settle-log-archive"),
				Points:   []*monitoringpb.Point{intPoint(t1, 0)},
			}}}},
			wantMissing: true,
		},
		{
			name: "another subscription",
			pages: []*monitoringpb.ListTimeSeriesResponse{{TimeSeries: []*monitoringpb.TimeSeries{{
				Resource: archiveSubscription("my-proj", "records-archive"),
				Points:   []*monitoringpb.Point{intPoint(t1, 0)},
			}}}},
			wantMissing: true,
		},
		{
			name: "a series that does not say whose it is",
			pages: []*monitoringpb.ListTimeSeriesResponse{{TimeSeries: []*monitoringpb.TimeSeries{{
				Points: []*monitoringpb.Point{intPoint(t1, 0)},
			}}}},
			wantMissing: true,
		},
		{
			name: "negative value",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries: []*monitoringpb.TimeSeries{series(intPoint(t1, -1))},
			}},
			wantMissing: true,
		},
		{
			name: "execution errors on page with point",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries:      []*monitoringpb.TimeSeries{series(intPoint(t1, 0))},
				ExecutionErrors: []*rpcstatus.Status{{Code: int32(codes.Unavailable), Message: "backend partial"}},
			}},
			wantMissing: true,
		},
		{
			name: "execution errors on empty first page before valid second page",
			pages: []*monitoringpb.ListTimeSeriesResponse{
				{
					NextPageToken:   "1",
					ExecutionErrors: []*rpcstatus.Status{{Code: int32(codes.Unavailable), Message: "replica down"}},
				},
				{
					TimeSeries: []*monitoringpb.TimeSeries{series(intPoint(t1, 0))},
				},
			},
			wantMissing: true,
		},
		{
			name: "non-int64 value type",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries: []*monitoringpb.TimeSeries{series(&monitoringpb.Point{
					Interval: &monitoringpb.TimeInterval{EndTime: timestamppb.New(t1)},
					Value:    &monitoringpb.TypedValue{Value: &monitoringpb.TypedValue_DoubleValue{DoubleValue: 1.5}},
				})},
			}},
			wantMissing: true,
		},
		{
			name: "missing point timestamp",
			pages: []*monitoringpb.ListTimeSeriesResponse{{
				TimeSeries: []*monitoringpb.TimeSeries{series(&monitoringpb.Point{
					Value: &monitoringpb.TypedValue{Value: &monitoringpb.TypedValue_Int64Value{Int64Value: 1}},
				})},
			}},
			wantMissing: true,
		},
		{
			name:        "rpc error is not sample missing",
			rpcErr:      status.Error(codes.PermissionDenied, "denied"),
			wantMissing: false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := &fakeMetricServer{pages: tc.pages, rpcErr: tc.rpcErr}
			client := serveMetric(t, srv)
			_, _, err := Sample(context.Background(), client, "my-proj", "settle-log-archive", now)
			if err == nil {
				t.Fatal("expected error, got nil")
			}
			if gotMissing := errors.Is(err, ErrSampleMissing); gotMissing != tc.wantMissing {
				t.Fatalf("errors.Is(err, ErrSampleMissing) = %v, want %v (err=%v)", gotMissing, tc.wantMissing, err)
			}
		})
	}
}
