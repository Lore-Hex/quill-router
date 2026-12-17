package main

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	secretmanager "google.golang.org/api/secretmanager/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

func secretServer(t *testing.T, held map[string][]byte) []option.ClientOption {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		name := strings.TrimSuffix(strings.TrimPrefix(r.URL.Path, "/v1/"), ":access")
		key, ok := held[name]
		if r.Method != http.MethodGet || !ok {
			http.Error(w, `{"error":{"code":404,"message":"no such version"}}`, http.StatusNotFound)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"name":    name,
			"payload": map[string]string{"data": base64.StdEncoding.EncodeToString(key)},
		})
	}))
	t.Cleanup(srv.Close)
	return []option.ClientOption{option.WithEndpoint(srv.URL + "/"), option.WithHTTPClient(srv.Client())}
}

func runEnvCmd(t *testing.T, env runEnv, open opener, args ...string) (int, string, map[string]any, error) {
	t.Helper()
	return runEnvCmdCtx(t, context.Background(), env, open, args...)
}

func runEnvCmdCtx(t *testing.T, ctx context.Context, env runEnv, open opener, args ...string) (int, string, map[string]any, error) {
	t.Helper()
	var out bytes.Buffer
	code, err := env.run(ctx, append([]string{"-database", "d"}, args...), &out, open)
	var got map[string]any
	if out.Len() > 0 {
		if jerr := json.Unmarshal(out.Bytes(), &got); jerr != nil {
			t.Fatalf("%q wrote invalid JSON %q: %v", args, out.String(), jerr)
		}
	}
	return code, out.String(), got, err
}

func toStrings(v any) []string {
	arr, _ := v.([]any)
	out := make([]string, len(arr))
	for i, item := range arr {
		out[i], _ = item.(string)
	}
	return out
}

func sealEnvelopeWithAuthAndEOL(t *testing.T, key []byte, ws, lease, holdAuth string, eol time.Time) string {
	t.Helper()
	s, err := frontdoor.Seal(key, frontdoor.Envelope{
		Auth:      holdAuth,
		Workspace: ws,
		Lease:     lease,
		Owner:     "10.0.0.1:8080",
		Estimate:  100,
		EndOfLife: eol,
	})
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func sealEnvelopeWithAuth(t *testing.T, key []byte, ws, lease, holdAuth string) string {
	t.Helper()
	return sealEnvelopeWithAuthAndEOL(t, key, ws, lease, holdAuth, time.Date(2026, 10, 20, 0, 0, 0, 0, time.UTC))
}

func sealEnvelope(t *testing.T, key []byte, ws, lease string) string {
	t.Helper()
	holdAuth, err := store.NewAuthorizationID(lease)
	if err != nil {
		t.Fatal(err)
	}
	return sealEnvelopeWithAuth(t, key, ws, lease, holdAuth)
}

func seedCTLLease(t *testing.T, db *spanner.Client, ws, leaseID, state string, retireAt, admitFloor *time.Time) {
	t.Helper()
	base := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	row := map[string]any{
		"workspace_id":       ws,
		"lease_id":           leaseID,
		"region":             "us-central1",
		"workspace_shard":    int64(0),
		"owner_node":         "10.0.0.1:8080",
		"owner_epoch":        int64(1),
		"state":              state,
		"granted":            int64(100),
		"allocation":         int64(100),
		"expiry":             base.Add(time.Hour),
		"key_status_version": int64(1),
	}
	if state == "draining" || state == "closed" {
		row["expiry"] = base
		row["fence_time"] = base
		row["drained_by"] = "auditor"
	}
	if state == "closed" {
		row["closed_at"] = base
		row["close_kind"] = "auditor"
	}
	if retireAt != nil {
		row["retire_at"] = *retireAt
	}
	if admitFloor != nil {
		row["admit_floor"] = *admitFloor
	}
	if _, err := db.Apply(context.Background(), []*spanner.Mutation{spanner.InsertMap("tr_lease", row)}); err != nil {
		t.Fatal(err)
	}
}

func seedCTLAuth(t *testing.T, db *spanner.Client, resID, authID, ws string, settled bool,
	expiresAt time.Time, resCreatedAt *time.Time, authCreatedAt time.Time, leaseID, env *string) {
	t.Helper()
	res := map[string]any{
		"reservation_id":   resID,
		"workspace_id":     ws,
		"key_hash":         "kh",
		"credit_shard":     int64(0),
		"authorization_id": authID,
		"settled":          settled,
		"expires_at":       expiresAt,
	}
	if resCreatedAt != nil {
		res["created_at"] = *resCreatedAt
	}
	auth := map[string]any{
		"authorization_id":       authID,
		"workspace_id":           ws,
		"key_hash":               "kh",
		"reservation_id":         resID,
		"model_id":               "m",
		"provider":               "p",
		"usage_type":             "Credits",
		"estimated_microdollars": int64(10),
		"settled":                settled,
		"created_at":             authCreatedAt,
	}
	if leaseID != nil {
		auth["lease_id"] = *leaseID
	}
	if env != nil {
		b, _ := json.Marshal(map[string]any{
			"id":                    authID,
			"workspace_id":          ws,
			"key_hash":              "kh",
			"credit_reservation_id": resID,
			"fastpath_envelope":     *env,
			"secret_marker":         "do-not-print",
		})
		auth["payload"] = string(b)
	}
	if _, err := db.Apply(context.Background(), []*spanner.Mutation{
		spanner.InsertMap("tr_reservation", res),
		spanner.InsertMap("tr_gateway_authorization", auth),
	}); err != nil {
		t.Fatal(err)
	}
}

func interceptedCTLDB(t *testing.T, prefix string,
	onUnary func(method string, req any, invoke func() error) error,
	onSend func(msg any) error) (*spanner.Client, opener) {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	dbName := storetest.UniqueID(prefix)[:20]
	rawDB, err := emulator.Database(ctx, dbName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(rawDB.Close)
	var streamOnSend func(context.Context, string, any) error
	if onSend != nil {
		streamOnSend = func(_ context.Context, _ string, msg any) error { return onSend(msg) }
	}
	client, err := emulator.Client(ctx, dbName,
		option.WithGRPCDialOption(grpc.WithChainUnaryInterceptor(func(ictx context.Context, method string, req, reply any,
			cc *grpc.ClientConn, invoker grpc.UnaryInvoker, opts ...grpc.CallOption) error {
			invoke := func() error { return invoker(ictx, method, req, reply, cc, opts...) }
			if onUnary != nil {
				return onUnary(method, req, invoke)
			}
			return invoke()
		})),
		option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(storetest.FaultStreamInterceptor(streamOnSend))))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(client.Close)
	return rawDB, func(_ context.Context, _ string, cfg store.Config) (*store.Store, func(), error) {
		s, err := store.New(client, cfg)
		return s, func() {}, err
	}
}

func captureStderr(t *testing.T, fn func()) string {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	bufCh := make(chan string, 1)
	go func() {
		b, _ := io.ReadAll(r)
		bufCh <- string(b)
	}()
	saved := os.Stderr
	os.Stderr = w
	fn()
	os.Stderr = saved
	_ = w.Close()
	return <-bufCh
}

func ctlAuthLeaseID(t *testing.T, db *spanner.Client, authID string) spanner.NullString {
	t.Helper()
	row, err := db.Single().ReadRow(context.Background(), "tr_gateway_authorization", spanner.Key{authID}, []string{"lease_id"})
	if err != nil {
		t.Fatal(err)
	}
	var lid spanner.NullString
	if err := row.Column(0, &lid); err != nil {
		t.Fatal(err)
	}
	return lid
}

func TestLeaseCommandsRefuseInvalidArgumentsBeforeOpeningStore(t *testing.T) {
	never := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Fatal("the store was opened")
		return nil, nil, nil
	}
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, bytes.Repeat([]byte{3}, 32), 0o600); err != nil {
		t.Fatal(err)
	}
	shortFile := filepath.Join(t.TempDir(), "short")
	if err := os.WriteFile(shortFile, bytes.Repeat([]byte{3}, 16), 0o600); err != nil {
		t.Fatal(err)
	}
	ts := "2026-10-19T10:00:00Z"
	v1 := "projects/p/secrets/s/versions/1"
	env := runEnv{
		now:        func() time.Time { return time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC) },
		getenv:     func(string) string { return "" },
		secretOpts: secretServer(t, map[string][]byte{}),
	}
	for _, args := range [][]string{
		{"lease-id-backfill"},
		{"lease-id-backfill", "-checked-at", "bad", "-key", keyFile},
		{"lease-id-backfill", "-checked-at", "0001-01-01T00:00:00Z", "-key", keyFile},
		{"lease-id-backfill", "-checked-at", ts},
		{"lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-key-secret", v1},
		{"lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-accept-key-secrets", v1},
		{"lease-id-backfill", "-checked-at", ts, "-accept-key-secrets", v1},
		{"lease-id-backfill", "-checked-at", ts, "-key-secret", "projects/p/secrets/s/versions/latest"},
		{"lease-id-backfill", "-checked-at", ts, "-key-secret", "projects/p/secrets/s/versions/0"},
		{"lease-id-backfill", "-checked-at", ts, "-key-secret", v1, "-accept-key-secrets", "projects/p/secrets/s/versions/latest"},
		{"lease-id-backfill", "-checked-at", ts, "-key", shortFile},
		{"lease-id-backfill", "-checked-at", ts, "-key", keyFile, "extra"},
		{"lease-id-backfill", "-h"},
		{"-checked-at", ts, "status", "ws"},
		{"-key", keyFile, "status", "ws"},
		{"-key-secret", v1, "status", "ws"},
		{"-accept-key-secrets", v1, "status", "ws"},
		{"ready", "ws", "-checked-at", ts},
		{"release-stamped", ts, "-key", keyFile},
		{"lease-census"},
		{"lease-census", "-t", "bad"},
		{"lease-census", "-t", "0001-01-01T00:00:00Z"},
		{"lease-census", "-t", ts, "extra"},
		{"lease-census", "-h"},
		{"-t", ts, "status", "ws"},
		{"ready", "ws", "-t", ts},
		{"release-stamped", ts, "-t", ts},
		{"lease-census", "-t", ts, "-key", keyFile},
		{"lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-t", ts},
		{"-timeout", "6h1s", "lease-id-backfill", "-checked-at", ts, "-key", keyFile},
		{"lease-id-backfill", "-timeout", "7h", "-checked-at", ts, "-key", keyFile},
		{"-timeout", "6h1s", "lease-census", "-t", ts},
		{"lease-census", "-timeout", "24h", "-t", ts},
	} {
		if code, _, _, err := runEnvCmd(t, env, never, args...); code != 2 || err == nil {
			t.Errorf("%q: exit %d, %v; want exit 2", args, code, err)
		}
	}

	// Debug-logging environment variables refuse both lease commands before opening the store.
	for _, pair := range [][2]string{
		{"GOOGLE_SDK_GO_LOGGING_LEVEL", "debug"},
		{"GOOGLE_SDK_GO_LOGGING_LEVEL", "info"},
		{"GODEBUG", "http2debug=1"},
		{"GODEBUG", "netdns=go,http2debug=1"},
		{"GODEBUG", "http2debug=2"},
		{"GRPC_GO_LOG_SEVERITY_LEVEL", "info"},
		{"GRPC_GO_LOG_VERBOSITY_LEVEL", "2"},
		{"GRPC_GO_LOG_FORMATTER", "json"},
	} {
		badEnv := env
		badEnv.getenv = func(k string) string {
			if k == pair[0] {
				return pair[1]
			}
			return ""
		}
		for _, cmdArgs := range [][]string{
			{"lease-id-backfill", "-checked-at", ts, "-key-secret", v1},
			{"lease-id-backfill", "-checked-at", ts, "-key", keyFile},
			{"lease-census", "-t", ts},
			{"lease-census", "-t", ts, "-yes"},
		} {
			if code, _, _, err := runEnvCmd(t, badEnv, never, cmdArgs...); code != 2 || err == nil {
				t.Errorf("%s=%s %v: exit %d, %v; want exit 2", pair[0], pair[1], cmdArgs, code, err)
			}
		}
	}

	// Positive control: http2debug=0 and -timeout 6h are not refused and reach open for both commands.
	okEnv := env
	okEnv.getenv = func(k string) string {
		if k == "GODEBUG" {
			return "http2debug=0"
		}
		return ""
	}
	for _, cmdArgs := range [][]string{
		{"-timeout", "6h", "lease-id-backfill", "-checked-at", ts, "-key", keyFile},
		{"-timeout", "6h", "lease-census", "-t", ts, "-yes"},
	} {
		opened := false
		sentinelOpen := func(context.Context, string, store.Config) (*store.Store, func(), error) {
			opened = true
			return nil, nil, status.Error(codes.Unavailable, "stop here")
		}
		if code, _, _, err := runEnvCmd(t, okEnv, sentinelOpen, cmdArgs...); code != 1 || err == nil || !opened {
			t.Fatalf("http2debug=0 positive control %v: opened=%v code=%d err=%v", cmdArgs, opened, code, err)
		}
	}

	// CLI whole-list preflight rejects an unpinned accepted secret with zero Secret Manager calls.
	var secretCalls atomic.Int32
	countingSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		secretCalls.Add(1)
		http.Error(w, `{"error":{"code":404,"message":"no such version"}}`, http.StatusNotFound)
	}))
	t.Cleanup(countingSrv.Close)
	preflightEnv := env
	preflightEnv.secretOpts = []option.ClientOption{
		option.WithEndpoint(countingSrv.URL + "/"),
		option.WithHTTPClient(countingSrv.Client()),
	}
	if code, _, _, err := runEnvCmd(t, preflightEnv, never, "lease-id-backfill", "-checked-at", ts,
		"-key-secret", v1, "-accept-key-secrets", "projects/p/secrets/s/versions/latest"); code != 2 || err == nil || secretCalls.Load() != 0 {
		t.Fatalf("preflight: code=%d err=%v calls=%d", code, err, secretCalls.Load())
	}

	// Missing secret version returns exit 1 before opening the store.
	if code, _, _, err := runEnvCmd(t, env, never, "lease-id-backfill", "-checked-at", ts, "-key-secret", v1); code != 1 || err == nil {
		t.Errorf("missing secret version: exit %d, %v; want exit 1", code, err)
	}

	// Census refused earlier than one hour after T without opening the store.
	tooSoon := runEnv{
		now:    func() time.Time { return time.Date(2026, 10, 19, 10, 59, 59, 0, time.UTC) },
		getenv: func(string) string { return "" },
	}
	code, _, got, err := runEnvCmd(t, tooSoon, never, "lease-census", "-t", ts, "-yes")
	if code != 2 || err == nil || got["refused"] != true || got["passed"] != false {
		t.Fatalf("too-soon census: exit %d, got=%v, err=%v", code, got, err)
	}
}

type delayedSecretTransport struct {
	delay time.Duration
	body  string
}

func (d delayedSecretTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	timer := time.NewTimer(d.delay)
	defer timer.Stop()
	select {
	case <-r.Context().Done():
		return nil, r.Context().Err()
	case <-timer.C:
	}
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": {"application/json"}},
		Body:       io.NopCloser(strings.NewReader(d.body)),
		Request:    r,
	}, nil
}

func TestLeaseIDBackfillTimeoutCoversKeyLoading(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		key := bytes.Repeat([]byte{6}, 32)
		v1 := "projects/p/secrets/s/versions/1"
		ts := "2026-10-19T10:00:00Z"
		payload, err := json.Marshal(map[string]any{
			"name":    v1,
			"payload": map[string]string{"data": base64.StdEncoding.EncodeToString(key)},
		})
		if err != nil {
			t.Fatal(err)
		}
		newDelayedOpts := func(delay time.Duration) []option.ClientOption {
			return []option.ClientOption{
				option.WithEndpoint("http://secret.invalid/"),
				option.WithHTTPClient(&http.Client{Transport: delayedSecretTransport{delay: delay, body: string(payload)}}),
			}
		}
		never := func(context.Context, string, store.Config) (*store.Store, func(), error) {
			t.Fatal("the store was opened")
			return nil, nil, nil
		}

		// A 100ms command timeout cuts off a 2s key read before opening the store.
		env := runEnv{
			now:        func() time.Time { return time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC) },
			getenv:     func(string) string { return "" },
			secretOpts: newDelayedOpts(2 * time.Second),
		}
		began := time.Now()
		code, _, _, err := runEnvCmd(t, env, never, "-timeout", "100ms", "lease-id-backfill", "-checked-at", ts, "-key-secret", v1)
		if code != 1 || err == nil || !strings.Contains(err.Error(), "DeadlineExceeded") {
			t.Fatalf("slow key read: code=%d err=%v", code, err)
		}
		if took := time.Since(began); took != 100*time.Millisecond {
			t.Fatalf("slow key read ignored -timeout: took %v, want 100ms", took)
		}

		// Time spent loading keys comes out of the single command deadline passed to open.
		env.secretOpts = newDelayedOpts(150 * time.Millisecond)
		var remAtOpen time.Duration
		var hasDeadline bool
		inspectOpen := func(octx context.Context, _ string, _ store.Config) (*store.Store, func(), error) {
			var dl time.Time
			dl, hasDeadline = octx.Deadline()
			remAtOpen = time.Until(dl)
			return nil, nil, status.Error(codes.Unavailable, "stop here")
		}
		if code, _, _, err := runEnvCmd(t, env, inspectOpen, "-timeout", "600ms", "lease-id-backfill", "-checked-at", ts, "-key-secret", v1); code != 1 || err == nil {
			t.Fatalf("shared deadline run: code=%d err=%v", code, err)
		}
		if !hasDeadline || remAtOpen != 450*time.Millisecond {
			t.Fatalf("open did not share key-loading deadline: hasDeadline=%v rem=%v, want 450ms", hasDeadline, remAtOpen)
		}

		// Each secret keeps its own shorter deadline inside a longer parent context.
		parent, cancel := context.WithTimeout(context.Background(), time.Minute)
		defer cancel()
		began = time.Now()
		if _, _, err := frontdoor.LoadKeys(parent, "", v1, "", 80*time.Millisecond, newDelayedOpts(2*time.Second)...); !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("per-secret deadline: got %v, want DeadlineExceeded", err)
		}
		if took := time.Since(began); took != 80*time.Millisecond {
			t.Fatalf("per-secret deadline took %v, want 80ms", took)
		}
	})
}

func TestLoadKeysDoesNotLogSecretUnderSDKDebug(t *testing.T) {
	t.Setenv("GOOGLE_SDK_GO_LOGGING_LEVEL", "debug")
	key := bytes.Repeat([]byte{11}, 32)
	name := "projects/p/secrets/s/versions/1"
	opts := secretServer(t, map[string][]byte{name: key})
	encoded := base64.StdEncoding.EncodeToString(key)

	// Positive control: without the discard logger, the SDK logs the secret payload.
	unquiet := captureStderr(t, func() {
		svc, err := secretmanager.NewService(context.Background(), opts...)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := svc.Projects.Secrets.Versions.Access(name).Context(context.Background()).Do(); err != nil {
			t.Fatal(err)
		}
	})
	if !strings.Contains(unquiet, encoded) {
		t.Fatalf("positive control failed: SDK debug log did not contain payload: %q", unquiet)
	}

	var got []byte
	var loadErr error
	logged := captureStderr(t, func() {
		got, _, loadErr = frontdoor.LoadKeys(context.Background(), "", name, "", time.Minute, opts...)
	})
	if loadErr != nil || !bytes.Equal(got, key) {
		t.Fatalf("LoadKeys: %x %v", got, loadErr)
	}
	if strings.Contains(logged, encoded) {
		t.Fatal("LoadKeys printed key bytes to stderr")
	}
}

func TestLeaseCommandsErrorsDoNotLeakWorkspaceOrKey(t *testing.T) {
	ws := "ws-secret-cli-leak-42"
	keyMarker := "super-secret-key-material-99"
	ts := "2026-10-19T10:00:00Z"
	v1 := "projects/p/secrets/s/versions/1"
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, bytes.Repeat([]byte{5}, 32), 0o600); err != nil {
		t.Fatal(err)
	}
	assertNoLeak := func(t *testing.T, label string, code int, raw string, err error, wantSubstr string) {
		t.Helper()
		if code != 1 || err == nil {
			t.Fatalf("%s: code=%d err=%v, want exit 1 with error", label, code, err)
		}
		printed := "fastpathctl: " + err.Error() + "\n" + raw
		for _, forbidden := range []string{ws, keyMarker, "[" + ws} {
			if strings.Contains(printed, forbidden) {
				t.Fatalf("%s leaked %q in %q", label, forbidden, printed)
			}
		}
		if wantSubstr != "" && !strings.Contains(printed, wantSubstr) {
			t.Fatalf("%s output %q missing %q", label, printed, wantSubstr)
		}
	}

	// Secret Manager HTTP 500 body carrying secret and workspace text.
	badSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, "boom "+ws+" "+keyMarker, http.StatusInternalServerError)
	}))
	t.Cleanup(badSrv.Close)
	env := runEnv{
		now:        func() time.Time { return time.Date(2026, 10, 19, 14, 0, 0, 0, time.UTC) },
		getenv:     func(string) string { return "" },
		secretOpts: []option.ClientOption{option.WithEndpoint(badSrv.URL + "/"), option.WithHTTPClient(badSrv.Client())},
	}
	never := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Fatal("the store was opened")
		return nil, nil, nil
	}
	code, raw, _, err := runEnvCmd(t, env, never, "lease-id-backfill", "-checked-at", ts, "-key-secret", v1)
	assertNoLeak(t, "secret load HTTP 500", code, raw, err, "HTTP500")

	// Store open failure carrying workspace and key text.
	badOpen := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		return nil, nil, errors.New("failed [" + ws + ", " + keyMarker + "]")
	}
	code, raw, _, err = runEnvCmd(t, env, badOpen, "lease-id-backfill", "-checked-at", ts, "-key", keyFile)
	assertNoLeak(t, "backfill open failure", code, raw, err, "Unknown")
	code, raw, _, err = runEnvCmd(t, env, badOpen, "lease-census", "-t", ts)
	assertNoLeak(t, "census open failure", code, raw, err, "Unknown")

	// Emulator store errors (Internal and generic NotFound) carrying raw row key and secret text.
	if emulator == nil {
		return
	}
	lease := store.NewLeaseID()
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	envSealed := sealEnvelope(t, bytes.Repeat([]byte{5}, 32), ws, lease)
	for _, injectCode := range []codes.Code{codes.Internal, codes.NotFound} {
		for _, yes := range []bool{false, true} {
			rawDB, open := interceptedCTLDB(t, "ctlerr", nil, func(msg any) error {
				if r, ok := msg.(*spannerpb.ReadRequest); ok && r.GetTable() == "tr_lease" {
					return status.Errorf(injectCode, "raw row key [%s, %s] key=%s", ws, lease, keyMarker)
				}
				return nil
			})
			seedCTLLease(t, rawDB, ws, lease, "open", nil, nil)
			seedCTLAuth(t, rawDB, "r-1", "a-1", ws, false, checkedAt.Add(time.Hour), &before, before, nil, &envSealed)

			bfArgs := []string{"lease-id-backfill", "-checked-at", checkedAt.Format(time.RFC3339), "-key", keyFile}
			cenArgs := []string{"lease-census", "-t", ts}
			if yes {
				bfArgs = append(bfArgs, "-yes")
				cenArgs = append(cenArgs, "-yes")
			}
			bfCtx, bfCancel := context.WithTimeout(context.Background(), 30*time.Second)
			code, raw, _, err = runEnvCmdCtx(t, bfCtx, env, open, bfArgs...)
			bfCancel()
			assertNoLeak(t, "backfill "+injectCode.String(), code, raw, err, "a-1")
			if !strings.Contains(err.Error(), injectCode.String()) {
				t.Fatalf("backfill error %q missing code %s", err, injectCode)
			}
			cenCtx, cenCancel := context.WithTimeout(context.Background(), 30*time.Second)
			code, raw, _, err = runEnvCmdCtx(t, cenCtx, env, open, cenArgs...)
			cenCancel()
			assertNoLeak(t, "census "+injectCode.String(), code, raw, err, lease)
			if !strings.Contains(err.Error(), injectCode.String()) {
				t.Fatalf("census error %q missing code %s", err, injectCode)
			}
		}
	}
}

func TestLeaseIDBackfillCLIEndToEnd(t *testing.T) {
	db, open := ownDB(t)
	curKey := bytes.Repeat([]byte{1}, 32)
	prevKey := bytes.Repeat([]byte{2}, 32)
	otherKey := bytes.Repeat([]byte{9}, 32)
	vCur := "projects/p/secrets/fastpath-envelope-key/versions/2"
	vPrev := "projects/p/secrets/fastpath-envelope-key/versions/1"
	env := runEnv{
		now:              func() time.Time { return time.Date(2026, 10, 19, 14, 0, 0, 0, time.UTC) },
		getenv:           func(string) string { return "" },
		secretOpts:       secretServer(t, map[string][]byte{vCur: curKey, vPrev: prevKey}),
		backfillPageSize: 2,
	}

	ws := "ws-cli-bf"
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	ts := checkedAt.Format(time.RFC3339)
	exp := checkedAt.Add(time.Hour)
	retiredAt := checkedAt.Add(-time.Hour)

	lCur := store.NewLeaseID()
	lPrev := store.NewLeaseID()
	lRet := store.NewLeaseID()
	lGone := store.NewLeaseID()
	seedCTLLease(t, db, ws, lCur, "open", nil, nil)
	seedCTLLease(t, db, ws, lPrev, "open", nil, nil)
	seedCTLLease(t, db, ws, lRet, "closed", &retiredAt, nil)

	otherHoldAuth, err := store.NewAuthorizationID(lPrev)
	if err != nil {
		t.Fatal(err)
	}
	envCur := sealEnvelope(t, curKey, ws, lCur)
	envPrev := sealEnvelope(t, prevKey, ws, lPrev)
	envRet := sealEnvelope(t, curKey, ws, lRet)
	envGone := sealEnvelope(t, curKey, ws, lGone)
	envBad := sealEnvelope(t, otherKey, ws, lCur)
	envBadAuth := sealEnvelopeWithAuth(t, curKey, ws, lCur, otherHoldAuth)
	envSynAuth := sealEnvelopeWithAuth(t, curKey, ws, lCur, "hold-"+lCur)

	seedCTLAuth(t, db, "r1", "a-cur", ws, false, exp, &before, before, nil, &envCur)
	seedCTLAuth(t, db, "r2", "a-prev", ws, false, exp, &before, before, nil, &envPrev)
	seedCTLAuth(t, db, "r3", "a-ret", ws, false, exp, &before, before, nil, &envRet)
	seedCTLAuth(t, db, "r4", "a-gone", ws, false, exp, &before, before, nil, &envGone)
	seedCTLAuth(t, db, "r5", "a-bad", ws, false, exp, &before, before, nil, &envBad)
	seedCTLAuth(t, db, "r5b", "a-bad-auth", ws, false, exp, &before, before, nil, &envBadAuth)
	seedCTLAuth(t, db, "r5c", "a-syn-auth", ws, false, exp, &before, before, nil, &envSynAuth)

	// Dry run: exit 3 because of a-gone and unopenable rows; no writes; no envelope/payload printed.
	code, raw, got, err := runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts,
		"-key-secret", vCur, "-accept-key-secrets", vPrev)
	if code != 3 || err != nil || got["applied"] != false || got["written"] != float64(0) ||
		got["would_write"] != float64(3) || got["would_clear_retirements"] != float64(1) ||
		got["old_writer_alive"] != false || got["clean"] != false {
		t.Fatalf("dry run: code=%d err=%v got=%v", code, err, got)
	}
	for _, secret := range []string{envCur, envPrev, envBad, envBadAuth, envSynAuth, otherHoldAuth, "do-not-print", ws} {
		if strings.Contains(raw, secret) {
			t.Fatalf("output leaked %q: %s", secret, raw)
		}
	}

	// Apply: writes 3, clears 1 retirement, rejects inconsistent envelopes as unopenable.
	code, raw, got, err = runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts,
		"-key-secret", vCur, "-accept-key-secrets", vPrev, "-yes")
	if code != 3 || err != nil || got["applied"] != true || got["written"] != float64(3) ||
		got["retirements_cleared"] != float64(1) ||
		strings.Join(toStrings(got["missing_lease_ids"]), ",") != "a-gone" ||
		strings.Join(toStrings(got["unopenable_ids"]), ",") != "a-bad,a-bad-auth,a-syn-auth" {
		t.Fatalf("apply: code=%d err=%v got=%v", code, err, got)
	}
	for _, id := range []string{"a-bad-auth", "a-syn-auth"} {
		if lid := ctlAuthLeaseID(t, db, id); lid.Valid {
			t.Fatalf("inconsistent envelope row %s was written: %v", id, lid)
		}
	}
	for _, secret := range []string{envCur, envPrev, envBad, envBadAuth, envSynAuth, otherHoldAuth, "do-not-print", ws} {
		if strings.Contains(raw, secret) {
			t.Fatalf("output leaked %q: %s", secret, raw)
		}
	}

	// Resolve review rows; add a row whose reservation committed at checkedAt
	// (with an earlier auth created_at) and one with NULL reservation created_at.
	// Both are listed and left untouched with exit 4 across repeated runs.
	if _, err := db.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: `UPDATE tr_gateway_authorization SET settled = TRUE WHERE authorization_id IN ('a-gone', 'a-bad', 'a-bad-auth', 'a-syn-auth')`,
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	envLate := sealEnvelope(t, curKey, ws, lCur)
	envNullRes := sealEnvelope(t, curKey, ws, lCur)
	seedCTLAuth(t, db, "r6", "a-late", ws, false, exp, &checkedAt, before, nil, &envLate)
	seedCTLAuth(t, db, "r7", "a-null-res", ws, false, exp, nil, before, nil, &envNullRes)

	code, _, got, err = runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts,
		"-key-secret", vCur, "-accept-key-secrets", vPrev, "-yes")
	if code != 4 || err != nil || got["written"] != float64(0) || got["old_writer_alive"] != true ||
		len(toStrings(got["linkage_mismatch_ids"])) != 0 ||
		got["after_checked_at"] != float64(2) || strings.Join(toStrings(got["after_checked_at_ids"]), ",") != "a-late,a-null-res" {
		t.Fatalf("old-writer run: code=%d err=%v got=%v", code, err, got)
	}
	for _, id := range []string{"a-late", "a-null-res"} {
		if lid := ctlAuthLeaseID(t, db, id); lid.Valid {
			t.Fatalf("late row %s was written: %v", id, lid)
		}
	}

	// Rerun with the same checked-at using -key file (omitting vPrev) still
	// exits 4 for the two late rows and flags open already-set a-prev as unopenable.
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, curKey, 0o600); err != nil {
		t.Fatal(err)
	}
	code, _, got, err = runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-yes")
	if code != 4 || err != nil || got["written"] != float64(0) || got["old_writer_alive"] != true ||
		strings.Join(toStrings(got["after_checked_at_ids"]), ",") != "a-late,a-null-res" ||
		strings.Join(toStrings(got["unopenable_ids"]), ",") != "a-prev" {
		t.Fatalf("rerun with same checked-at: code=%d err=%v got=%v", code, err, got)
	}

	// Future -checked-at (later than the walk's read timestamp) is refused with exit 2.
	futureTS := time.Now().UTC().Add(time.Hour).Format(time.RFC3339)
	code, _, got, err = runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", futureTS, "-key", keyFile, "-yes")
	if code != 2 || err == nil || got["refused"] != true || got["clean"] != false || got["written"] != float64(0) {
		t.Fatalf("future checked-at: code=%d err=%v got=%v", code, err, got)
	}

	// Once r7 has a non-null reservation timestamp and the wait repeats with a
	// newer checked-at (supplying both active keys while a-prev remains open),
	// both rows are written and a subsequent run exits 0.
	if _, err := db.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    `UPDATE tr_reservation SET created_at = @c WHERE reservation_id = 'r7'`,
			Params: map[string]any{"c": checkedAt},
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	ts2 := checkedAt.Add(time.Minute).Format(time.RFC3339)
	code, _, got, err = runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts2,
		"-key-secret", vCur, "-accept-key-secrets", vPrev, "-yes")
	if code != 0 || err != nil || got["written"] != float64(2) || got["clean"] != true || got["old_writer_alive"] != false {
		t.Fatalf("after repeated wait: code=%d err=%v got=%v", code, err, got)
	}
	code, _, got, err = runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts2,
		"-key-secret", vCur, "-accept-key-secrets", vPrev, "-yes")
	if code != 0 || err != nil || got["written"] != float64(0) || got["clean"] != true {
		t.Fatalf("idempotent rerun: code=%d err=%v got=%v", code, err, got)
	}
	// Omitting vPrev while already-set a-prev stays open exits 3 (unopenable);
	// settling a-prev lets -key keyFile alone pass cleanly.
	code, _, got, err = runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts2, "-key", keyFile, "-yes")
	if code != 3 || err != nil || got["clean"] != false || got["written"] != float64(0) ||
		strings.Join(toStrings(got["unopenable_ids"]), ",") != "a-prev" {
		t.Fatalf("missing accepted key for open already-set row: code=%d err=%v got=%v", code, err, got)
	}
	if _, err := db.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: `UPDATE tr_gateway_authorization SET settled = TRUE WHERE authorization_id = 'a-prev'`,
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	code, _, got, err = runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts2, "-key", keyFile, "-yes")
	if code != 0 || err != nil || got["written"] != float64(0) || got["clean"] != true {
		t.Fatalf("keyFile rerun after settling a-prev: code=%d err=%v got=%v", code, err, got)
	}
}

func TestLeaseIDBackfillCLILostCommitReplyStillExits4(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	const commitMethod = "/google.spanner.v1.Spanner/Commit"
	curKey := bytes.Repeat([]byte{4}, 32)
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, curKey, 0o600); err != nil {
		t.Fatal(err)
	}
	env := runEnv{
		now:    func() time.Time { return time.Date(2026, 10, 19, 14, 0, 0, 0, time.UTC) },
		getenv: func(string) string { return "" },
	}
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	ts := checkedAt.Format(time.RFC3339)
	ws := "ws-cli-lost"

	var failFirst atomic.Bool
	failFirst.Store(true)
	rawDB, open := interceptedCTLDB(t, "ctllost", func(method string, _ any, invoke func() error) error {
		if method == commitMethod && failFirst.Swap(false) {
			if err := invoke(); err != nil {
				return err
			}
			return status.Error(codes.Internal, "lost commit reply")
		}
		return invoke()
	}, nil)
	lease := store.NewLeaseID()
	seedCTLLease(t, rawDB, ws, lease, "open", nil, nil)
	sealedEarly := sealEnvelope(t, curKey, ws, lease)
	sealedLate := sealEnvelope(t, curKey, ws, lease)
	seedCTLAuth(t, rawDB, "r-early", "a-early", ws, false, checkedAt.Add(time.Hour), &before, before, nil, &sealedEarly)
	seedCTLAuth(t, rawDB, "r-late", "a-late", ws, false, checkedAt.Add(2*time.Hour), &after, before, nil, &sealedLate)

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	// Run 1 writes a-early, loses the commit reply, and fails with exit 1.
	code, _, _, err := runEnvCmdCtx(t, ctx, env, open, "lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-yes")
	if code != 1 || err == nil {
		t.Fatalf("run 1: code=%d err=%v, want exit 1", code, err)
	}
	if lid := ctlAuthLeaseID(t, rawDB, "a-early"); !lid.Valid || lid.StringVal != lease {
		t.Fatalf("a-early not written on run 1: %v", lid)
	}

	// Run 2 observes a-early already set, leaves a-late untouched, and exits 4.
	code, _, got, err := runEnvCmdCtx(t, ctx, env, open, "lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-yes")
	if code != 4 || err != nil || got["already_set"] != float64(1) || got["written"] != float64(0) ||
		strings.Join(toStrings(got["after_checked_at_ids"]), ",") != "a-late" {
		t.Fatalf("rerun: code=%d err=%v got=%v", code, err, got)
	}
	if lid := ctlAuthLeaseID(t, rawDB, "a-late"); lid.Valid {
		t.Fatalf("a-late was written on rerun: %v", lid)
	}

	// Late-only row with Aborted lost commit reply still exits 4 on both runs.
	var commits atomic.Int32
	rawDB2, open2 := interceptedCTLDB(t, "ctllost2", func(method string, _ any, invoke func() error) error {
		if method == commitMethod && commits.Add(1) == 1 {
			if err := invoke(); err != nil {
				return err
			}
			return status.Error(codes.Aborted, "lost commit reply")
		}
		return invoke()
	}, nil)
	seedCTLLease(t, rawDB2, ws, lease, "open", nil, nil)
	seedCTLAuth(t, rawDB2, "r-late", "a-late", ws, false, checkedAt.Add(time.Hour), &after, before, nil, &sealedLate)
	for runNum := 1; runNum <= 2; runNum++ {
		code, _, got, err = runEnvCmdCtx(t, ctx, env, open2, "lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-yes")
		if code != 4 || err != nil || commits.Load() != 0 ||
			strings.Join(toStrings(got["after_checked_at_ids"]), ",") != "a-late" {
			t.Fatalf("late-only run %d: code=%d err=%v commits=%d got=%v", runNum, code, err, commits.Load(), got)
		}
	}
}

func TestLeaseCensusCLIEndToEnd(t *testing.T) {
	db, open := ownDB(t)
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	cutoff := anchor.Add(time.Minute)
	before := anchor.Add(-time.Minute)
	ts := anchor.Format(time.RFC3339)
	env := runEnv{
		now:            func() time.Time { return anchor.Add(time.Hour) },
		getenv:         func(string) string { return "" },
		censusPageSize: 1,
	}

	ws := "ws-cli-census"
	lOld := store.NewLeaseID()
	lNew := store.NewLeaseID()
	seedCTLLease(t, db, ws, lOld, "open", nil, nil)
	seedCTLLease(t, db, ws, lNew, "draining", nil, nil)
	seedCTLAuth(t, db, "r1", "a-old", ws, false, anchor.Add(2*time.Hour), &before, cutoff.Add(-time.Second), &lOld, nil)
	seedCTLAuth(t, db, "r2", "a-new", ws, false, anchor.Add(2*time.Hour), &before, cutoff.Add(time.Second), &lNew, nil)

	// Dry run: exit 3, raises nothing, prints lease id only (not workspace id).
	code, raw, got, err := runEnvCmd(t, env, open, "lease-census", "-t", ts)
	if code != 3 || err != nil || got["applied"] != false || got["passed"] != false ||
		got["floors_raised"] != float64(0) || got["would_raise_floors"] != float64(2) ||
		strings.Join(toStrings(got["leases_found"]), ",") != lOld {
		t.Fatalf("dry census: code=%d err=%v got=%v", code, err, got)
	}
	if strings.Contains(raw, ws) || strings.Contains(raw, "a-old") {
		t.Fatalf("census output leaked non-lease id: %s", raw)
	}
	row, err := db.Single().ReadRow(context.Background(), "tr_lease", spanner.Key{ws, lOld}, []string{"admit_floor"})
	if err != nil {
		t.Fatal(err)
	}
	var floor spanner.NullTime
	if err := row.Column(0, &floor); err != nil || floor.Valid {
		t.Fatalf("dry census raised floor: %v %v", floor, err)
	}

	// Apply: raises both floors to cutoff, still exits 3 because a-old is open.
	code, _, got, err = runEnvCmd(t, env, open, "lease-census", "-t", ts, "-yes")
	if code != 3 || err != nil || got["applied"] != true || got["passed"] != false ||
		got["floors_raised"] != float64(2) || got["would_raise_floors"] != float64(0) ||
		strings.Join(toStrings(got["leases_found"]), ",") != lOld {
		t.Fatalf("apply census: code=%d err=%v got=%v", code, err, got)
	}
	row, err = db.Single().ReadRow(context.Background(), "tr_lease", spanner.Key{ws, lOld}, []string{"admit_floor"})
	if err != nil {
		t.Fatal(err)
	}
	if err := row.Column(0, &floor); err != nil || !floor.Valid || !floor.Time.Equal(cutoff) {
		t.Fatalf("apply census floor = %v %v, want %v", floor, err, cutoff)
	}

	// Settle a-old; re-running passes with exit 0 and raises 0 floors.
	if _, err := db.ReadWriteTransaction(context.Background(), func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL: `UPDATE tr_gateway_authorization SET settled = TRUE WHERE authorization_id = 'a-old'`,
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	code, _, got, err = runEnvCmd(t, env, open, "lease-census", "-t", ts, "-yes")
	if code != 0 || err != nil || got["passed"] != true || got["floors_raised"] != float64(0) ||
		got["floors_already_at_or_above"] != float64(2) || len(toStrings(got["leases_found"])) != 0 {
		t.Fatalf("passing census: code=%d err=%v got=%v", code, err, got)
	}
}

func TestLeaseCensusDebugLoggingPositiveControlAndRefusal(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	dbName := storetest.UniqueID("cendbg")[:20]
	rawDB, err := emulator.Database(ctx, dbName, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(rawDB.Close)

	ws := "ws-census-debug-marker-77"
	lease := store.NewLeaseID()
	seedCTLLease(t, rawDB, ws, lease, "open", nil, nil)
	anchor := time.Date(2026, 10, 19, 10, 0, 0, 0, time.UTC)
	now := anchor.Add(2 * time.Hour)
	ts := anchor.Format(time.RFC3339)

	// Positive control: bypassing the CLI guard with GOOGLE_SDK_GO_LOGGING_LEVEL=debug
	// prints the floor-update parameter w (the workspace id) to stderr.
	t.Setenv("GOOGLE_SDK_GO_LOGGING_LEVEL", "debug")
	t.Setenv("GODEBUG", "")
	t.Setenv("GRPC_GO_LOG_SEVERITY_LEVEL", "")
	t.Setenv("GRPC_GO_LOG_VERBOSITY_LEVEL", "")
	t.Setenv("GRPC_GO_LOG_FORMATTER", "")
	var posRes store.LeaseCensusResult
	var posErr error
	posStderr := captureStderr(t, func() {
		c, cerr := emulator.Client(ctx, dbName)
		if cerr != nil {
			posErr = cerr
			return
		}
		defer c.Close()
		s, serr := store.New(c, service.Defaults().Store)
		if serr != nil {
			posErr = serr
			return
		}
		posRes, posErr = s.LeaseCensus(ctx, store.LeaseCensusOptions{T: anchor, Now: now, Apply: true})
	})
	if posErr != nil || posRes.FloorsRaised != 1 {
		t.Fatalf("positive control census: res=%+v err=%v", posRes, posErr)
	}
	if !strings.Contains(posStderr, ws) {
		t.Fatalf("positive control failed: Spanner SDK debug log did not contain %q: %q", ws, posStderr)
	}

	// Reset admit_floor so a bypassed CLI would also execute the floor DML.
	if _, err := rawDB.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
		_, err := txn.Update(ctx, spanner.Statement{
			SQL:    `UPDATE tr_lease SET admit_floor = NULL WHERE workspace_id = @w AND lease_id = @l`,
			Params: map[string]any{"w": ws, "l": lease},
		})
		return err
	}); err != nil {
		t.Fatal(err)
	}

	env := runEnv{now: func() time.Time { return now }, getenv: os.Getenv}
	opened := false
	freshOpen := func(octx context.Context, _ string, cfg store.Config) (*store.Store, func(), error) {
		opened = true
		c, cerr := emulator.Client(octx, dbName)
		if cerr != nil {
			return nil, nil, cerr
		}
		s, serr := store.New(c, cfg)
		if serr != nil {
			c.Close()
			return nil, nil, serr
		}
		return s, c.Close, nil
	}

	var out bytes.Buffer
	var code int
	var runErr error
	refusedStderr := captureStderr(t, func() {
		code, runErr = env.run(ctx, []string{"-database", "d", "lease-census", "-t", ts, "-yes"}, &out, freshOpen)
	})
	if code != 2 || runErr == nil || opened || out.Len() != 0 {
		t.Fatalf("guarded census under debug env: code=%d err=%v opened=%v out=%q", code, runErr, opened, out.String())
	}
	if strings.Contains(refusedStderr, ws) || strings.Contains(runErr.Error(), ws) {
		t.Fatalf("guarded census leaked %q: stderr=%q err=%v", ws, refusedStderr, runErr)
	}

	// Clean environment: census opens Spanner, raises the floor, and emits no workspace id.
	t.Setenv("GOOGLE_SDK_GO_LOGGING_LEVEL", "")
	out.Reset()
	cleanStderr := captureStderr(t, func() {
		code, runErr = env.run(ctx, []string{"-database", "d", "lease-census", "-t", ts, "-yes"}, &out, freshOpen)
	})
	if code != 0 || runErr != nil || !opened {
		t.Fatalf("clean census: code=%d err=%v opened=%v out=%q", code, runErr, opened, out.String())
	}
	if strings.Contains(cleanStderr, ws) || strings.Contains(out.String(), ws) {
		t.Fatalf("clean census leaked %q: stderr=%q out=%q", ws, cleanStderr, out.String())
	}
}

func TestLeaseIDBackfillCLILateSettledOrFilledExits4(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	curKey := bytes.Repeat([]byte{8}, 32)
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, curKey, 0o600); err != nil {
		t.Fatal(err)
	}
	ws := "ws-cli-late-race"
	lease := store.NewLeaseID()
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	after := checkedAt.Add(time.Minute)

	var rawDB *spanner.Client
	var sawSnapshotAuthRead atomic.Bool
	var triggered atomic.Bool
	var mutated atomic.Int32
	mutateBoth := func() error {
		if !triggered.CompareAndSwap(false, true) {
			return nil
		}
		mctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		for _, authID := range []string{"a-settle", "a-filled"} {
			_, err := rawDB.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				if authID == "a-filled" {
					_, err := txn.Update(ctx, spanner.Statement{
						SQL:    `UPDATE tr_gateway_authorization SET lease_id = @l WHERE authorization_id = @a`,
						Params: map[string]any{"a": authID, "l": lease},
					})
					return err
				}
				_, err := txn.Update(ctx, spanner.Statement{
					SQL:    `UPDATE tr_gateway_authorization SET settled = TRUE WHERE authorization_id = @a`,
					Params: map[string]any{"a": authID},
				})
				return err
			})
			if err != nil {
				t.Errorf("concurrent update of %s: %v", authID, err)
				return err
			}
			mutated.Add(1)
		}
		return nil
	}
	// Mutate both rows after the pinned walk snapshot reads tr_gateway_authorization
	// and before the first fresh per-row ReadOnlyTransaction calls BeginTransaction
	// (or sends an inline-begin or single-use ReadRequest). Mutating on
	// StreamingRead after an explicit BeginTransaction commits after the fresh
	// read-only snapshot is already fixed.
	var open opener
	rawDB, open = interceptedCTLDB(t, "ctllater",
		func(_ string, req any, invoke func() error) error {
			if r, ok := req.(*spannerpb.BeginTransactionRequest); ok &&
				sawSnapshotAuthRead.Load() && r.GetOptions().GetReadOnly().GetStrong() {
				if err := mutateBoth(); err != nil {
					return err
				}
			}
			return invoke()
		},
		func(msg any) error {
			r, ok := msg.(*spannerpb.ReadRequest)
			if !ok || r.GetTable() != "tr_gateway_authorization" {
				return nil
			}
			if len(r.GetKeySet().GetKeys()) == 2 {
				sawSnapshotAuthRead.Store(true)
				return nil
			}
			if sawSnapshotAuthRead.Load() &&
				(r.GetTransaction().GetBegin() != nil || r.GetTransaction().GetSingleUse() != nil) {
				return mutateBoth()
			}
			return nil
		})
	seedCTLLease(t, rawDB, ws, lease, "open", nil, nil)
	sealedSettle := sealEnvelope(t, curKey, ws, lease)
	sealedFilled := sealEnvelope(t, curKey, ws, lease)
	seedCTLAuth(t, rawDB, "r-settle", "a-settle", ws, false, checkedAt.Add(time.Hour), &after, after, nil, &sealedSettle)
	seedCTLAuth(t, rawDB, "r-filled", "a-filled", ws, false, checkedAt.Add(time.Hour), &after, after, nil, &sealedFilled)

	env := runEnv{
		now:    func() time.Time { return time.Date(2026, 10, 19, 14, 0, 0, 0, time.UTC) },
		getenv: func(string) string { return "" },
	}
	cmdCtx, cmdCancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cmdCancel()
	code, _, got, err := runEnvCmdCtx(t, cmdCtx, env, open, "lease-id-backfill",
		"-checked-at", checkedAt.Format(time.RFC3339), "-key", keyFile, "-yes")
	if err != nil {
		t.Fatal(err)
	}
	if mutated.Load() != 2 || code != 4 || got["clean"] != false || got["old_writer_alive"] != true ||
		got["written"] != float64(0) || got["changed_before_write"] != float64(2) ||
		len(toStrings(got["linkage_mismatch_ids"])) != 0 ||
		strings.Join(toStrings(got["after_checked_at_ids"]), ",") != "a-filled,a-settle" {
		t.Fatalf("mutated=%d code=%d got=%v", mutated.Load(), code, got)
	}
	if lid := ctlAuthLeaseID(t, rawDB, "a-settle"); lid.Valid {
		t.Fatalf("a-settle was written: %v", lid)
	}
	if lid := ctlAuthLeaseID(t, rawDB, "a-filled"); !lid.Valid || lid.StringVal != lease {
		t.Fatalf("a-filled lease_id = %v, want %q", lid, lease)
	}
}

func TestLeaseIDBackfillCLILaterPageFailedPreconditionExits1(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	curKey := bytes.Repeat([]byte{10}, 32)
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, curKey, 0o600); err != nil {
		t.Fatal(err)
	}
	ws := "ws-cli-retention-leak"
	lease := store.NewLeaseID()
	checkedAt := time.Date(2026, 10, 19, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)

	var sawReadTS atomic.Bool
	rawDB, open := interceptedCTLDB(t, "ctlret",
		func(_ string, req any, invoke func() error) error {
			if r, ok := req.(*spannerpb.BeginTransactionRequest); ok && r.GetOptions().GetReadOnly().GetReadTimestamp() != nil {
				sawReadTS.Store(true)
			}
			return invoke()
		},
		func(msg any) error {
			if r, ok := msg.(*spannerpb.ExecuteSqlRequest); ok && strings.Contains(r.GetSql(), "FROM tr_reservation") {
				if r.GetTransaction().GetBegin().GetReadOnly().GetReadTimestamp() != nil {
					sawReadTS.Store(true)
				}
				if strings.Contains(r.GetSql(), "expires_at IS NOT NULL") && strings.Contains(r.GetSql(), "expires_at > @e") {
					return status.Errorf(codes.FailedPrecondition, "timestamp too old for [%s]", ws)
				}
			}
			return nil
		})
	seedCTLLease(t, rawDB, ws, lease, "open", nil, nil)
	sealed1 := sealEnvelope(t, curKey, ws, lease)
	sealed2 := sealEnvelope(t, curKey, ws, lease)
	seedCTLAuth(t, rawDB, "r-1", "a-1", ws, false, checkedAt.Add(time.Hour), &before, before, nil, &sealed1)
	seedCTLAuth(t, rawDB, "r-2", "a-2", ws, false, checkedAt.Add(2*time.Hour), &before, before, nil, &sealed2)

	env := runEnv{
		now:              func() time.Time { return time.Date(2026, 10, 19, 14, 0, 0, 0, time.UTC) },
		getenv:           func(string) string { return "" },
		backfillPageSize: 1,
	}
	cmdCtx, cmdCancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cmdCancel()
	code, raw, _, err := runEnvCmdCtx(t, cmdCtx, env, open, "lease-id-backfill",
		"-checked-at", checkedAt.Format(time.RFC3339), "-key", keyFile, "-yes")
	if code != 1 || err == nil || !strings.Contains(err.Error(), "FailedPrecondition") || strings.Contains(err.Error(), ws) || raw != "" {
		t.Fatalf("code=%d err=%v raw=%q", code, err, raw)
	}
	if !sawReadTS.Load() {
		t.Fatal("expected later page read to pin a ReadTimestamp")
	}
	if lid := ctlAuthLeaseID(t, rawDB, "a-1"); !lid.Valid || lid.StringVal != lease {
		t.Fatalf("a-1 did not stay committed: %v", lid)
	}
	if lid := ctlAuthLeaseID(t, rawDB, "a-2"); lid.Valid {
		t.Fatalf("a-2 was unexpectedly written: %v", lid)
	}
}

func TestLeaseCommandsUTCTimestampsAndTimeoutScope(t *testing.T) {
	never := func(context.Context, string, store.Config) (*store.Store, func(), error) {
		t.Fatal("the store was opened")
		return nil, nil, nil
	}
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, bytes.Repeat([]byte{7}, 32), 0o600); err != nil {
		t.Fatal(err)
	}
	env := runEnv{
		now:    func() time.Time { return time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC) },
		getenv: func(string) string { return "" },
	}
	badTimestamps := []string{
		"",
		"bad",
		"0001-01-01T00:00:00Z",
		"2026-12-15T10:00:00",
		"2026-12-15T10:00:00z",
		"2026-12-15t10:00:00Z",
		"2026-12-15T10:00:00+00:00",
		"2026-12-15T10:00:00-00:00",
		"2026-12-15T10:00:00-05:00",
		"2026-12-15T10:00:00+00:65",
		"2026-12-15T10:00:00.Z",
		"2026-12-15T10:00:00.1234567890Z",
		"2026-02-30T10:00:00Z",
	}
	for _, bad := range badTimestamps {
		for _, args := range [][]string{
			{"lease-id-backfill", "-checked-at", bad, "-key", keyFile},
			{"lease-census", "-t", bad},
		} {
			if code, _, _, err := runEnvCmd(t, env, never, args...); code != 2 || err == nil {
				t.Errorf("%q: code=%d err=%v, want exit 2", args, code, err)
			}
		}
	}
	for _, good := range []string{
		"2026-12-15T10:00:00Z",
		"2026-12-15T10:00:00.5Z",
		"2026-12-15T10:00:00.123456789Z",
	} {
		for _, args := range [][]string{
			{"-timeout", "6h", "lease-id-backfill", "-checked-at", good, "-key", keyFile},
			{"-timeout", "6h", "lease-census", "-t", good},
		} {
			opened := false
			stopOpen := func(context.Context, string, store.Config) (*store.Store, func(), error) {
				opened = true
				return nil, nil, status.Error(codes.Unavailable, "stop here")
			}
			if code, _, _, err := runEnvCmd(t, env, stopOpen, args...); code != 1 || err == nil || !opened {
				t.Errorf("%q: opened=%v code=%d err=%v, want open reached", args, opened, code, err)
			}
		}
	}
	// The 6-hour cap applies only to lease-id-backfill and lease-census.
	ts := "2026-12-15T10:00:00Z"
	for _, args := range [][]string{
		{"-timeout", "6h1s", "lease-id-backfill", "-checked-at", ts, "-key", keyFile},
		{"lease-id-backfill", "-timeout", "24h", "-checked-at", ts, "-key", keyFile},
		{"-timeout", "6h1s", "lease-census", "-t", ts},
		{"lease-census", "-timeout", "24h", "-t", ts},
	} {
		if code, _, _, err := runEnvCmd(t, env, never, args...); code != 2 || err == nil {
			t.Errorf("%q: code=%d err=%v, want exit 2", args, code, err)
		}
	}
	for _, args := range [][]string{
		{"-timeout", "24h", "audit", "ws"},
		{"-timeout", "24h", "disable-all"},
		{"-timeout", "24h", "status", "ws"},
		{"-timeout", "24h", "decide-restore", "-at", "2026-12-15T10:00:00+02:00"},
		{"-timeout", "24h", "release-stamped", "2026-12-15T10:00:00+02:00"},
	} {
		var opened bool
		var rem time.Duration
		inspectOpen := func(octx context.Context, _ string, _ store.Config) (*store.Store, func(), error) {
			opened = true
			if dl, ok := octx.Deadline(); ok {
				rem = time.Until(dl)
			}
			return nil, nil, errors.New("stop here")
		}
		if code, _, _, err := runEnvCmd(t, env, inspectOpen, args...); code != 1 || err == nil || !opened || rem < 23*time.Hour {
			t.Errorf("%q: opened=%v rem=%v code=%d err=%v, want >23h deadline", args, opened, rem, code, err)
		}
	}
}

func TestLeaseIDBackfillCLILateUnopenableAndLinkageMismatch(t *testing.T) {
	ctx := context.Background()
	curKey := bytes.Repeat([]byte{1}, 32)
	prevKey := bytes.Repeat([]byte{2}, 32)
	vCur := "projects/p/secrets/fastpath-envelope-key/versions/2"
	vPrev := "projects/p/secrets/fastpath-envelope-key/versions/1"
	ws := "ws-cli-r3"
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	ts := checkedAt.Format(time.RFC3339)

	t.Run("late unopenable envelope reports both lists and exits 4", func(t *testing.T) {
		db, open := ownDB(t)
		env := runEnv{
			now:        func() time.Time { return checkedAt.Add(2 * time.Hour) },
			getenv:     func(string) string { return "" },
			secretOpts: secretServer(t, map[string][]byte{vCur: curKey, vPrev: prevKey}),
		}
		lPrev := store.NewLeaseID()
		seedCTLLease(t, db, ws, lPrev, "open", nil, nil)
		envPrev := sealEnvelope(t, prevKey, ws, lPrev)
		// Reviewer's reproduction: a-prev reservation committed at checkedAt,
		// supply only vCur (omitting vPrev).
		seedCTLAuth(t, db, "r2", "a-prev", ws, false, exp, &checkedAt, before, nil, &envPrev)

		for _, yes := range []bool{false, true} {
			args := []string{"lease-id-backfill", "-checked-at", ts, "-key-secret", vCur}
			if yes {
				args = append(args, "-yes")
			}
			code, raw, got, err := runEnvCmd(t, env, open, args...)
			if code != 4 || err != nil || got["old_writer_alive"] != true || got["clean"] != false ||
				got["written"] != float64(0) ||
				strings.Join(toStrings(got["unopenable_ids"]), ",") != "a-prev" ||
				strings.Join(toStrings(got["after_checked_at_ids"]), ",") != "a-prev" ||
				len(toStrings(got["linkage_mismatch_ids"])) != 0 {
				t.Fatalf("yes=%v: code=%d err=%v got=%v", yes, code, err, got)
			}
			if strings.Contains(raw, envPrev) || strings.Contains(raw, ws) {
				t.Fatalf("yes=%v: output leaked secret or workspace: %s", yes, raw)
			}
			if lid := ctlAuthLeaseID(t, db, "a-prev"); lid.Valid {
				t.Fatalf("yes=%v: a-prev was written: %v", yes, lid)
			}
		}
	})

	insertRawPair := func(t *testing.T, db *spanner.Client, authID, ownResID, firstResID string, firstAt time.Time,
		secondResID string, secondAt time.Time, sealed string) {
		t.Helper()
		b, _ := json.Marshal(map[string]any{
			"id":                    authID,
			"workspace_id":          ws,
			"key_hash":              "kh",
			"credit_reservation_id": ownResID,
			"fastpath_envelope":     sealed,
			"secret_marker":         "do-not-print",
		})
		if _, err := db.Apply(ctx, []*spanner.Mutation{
			spanner.InsertMap("tr_reservation", map[string]any{
				"reservation_id": firstResID, "workspace_id": ws, "key_hash": "kh", "credit_shard": int64(0),
				"authorization_id": authID, "settled": false, "created_at": firstAt,
			}),
			spanner.InsertMap("tr_reservation", map[string]any{
				"reservation_id": secondResID, "workspace_id": ws, "key_hash": "kh", "credit_shard": int64(0),
				"authorization_id": authID, "settled": false, "expires_at": exp, "created_at": secondAt,
			}),
			spanner.InsertMap("tr_gateway_authorization", map[string]any{
				"authorization_id": authID, "workspace_id": ws, "key_hash": "kh", "reservation_id": ownResID,
				"model_id": "m", "provider": "p", "usage_type": "Credits", "estimated_microdollars": int64(10),
				"settled": false, "created_at": before, "payload": string(b),
			}),
		}); err != nil {
			t.Fatal(err)
		}
	}

	t.Run("cross-phase earlier unrelated reservation and late own reservation exits 4", func(t *testing.T) {
		db, open := ownDB(t)
		env := runEnv{
			now:              func() time.Time { return checkedAt.Add(2 * time.Hour) },
			getenv:           func(string) string { return "" },
			secretOpts:       secretServer(t, map[string][]byte{vCur: curKey}),
			backfillPageSize: 1,
		}
		lease := store.NewLeaseID()
		seedCTLLease(t, db, ws, lease, "open", nil, nil)
		sealed := sealEnvelope(t, curKey, ws, lease)
		insertRawPair(t, db, "a-cross", "r-late", "r-first", before, "r-late", after, sealed)

		code, _, got, err := runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts, "-key-secret", vCur, "-yes")
		if code != 4 || err != nil || got["clean"] != false || got["old_writer_alive"] != true ||
			got["written"] != float64(0) || got["needs_review"] != float64(1) ||
			strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-cross" ||
			strings.Join(toStrings(got["after_checked_at_ids"]), ",") != "a-cross" {
			t.Fatalf("cross-phase: code=%d err=%v got=%v", code, err, got)
		}
		if lid := ctlAuthLeaseID(t, db, "a-cross"); lid.Valid {
			t.Fatalf("a-cross was written: %v", lid)
		}
	})

	t.Run("early own reservation with late unrelated reservation exits 3 without writing", func(t *testing.T) {
		db, open := ownDB(t)
		env := runEnv{
			now:              func() time.Time { return checkedAt.Add(2 * time.Hour) },
			getenv:           func(string) string { return "" },
			secretOpts:       secretServer(t, map[string][]byte{vCur: curKey}),
			backfillPageSize: 1,
		}
		lease := store.NewLeaseID()
		seedCTLLease(t, db, ws, lease, "open", nil, nil)
		sealed := sealEnvelope(t, curKey, ws, lease)
		insertRawPair(t, db, "a-rev", "r-rev-own", "r-rev-own", before, "r-rev-extra", after, sealed)

		code, _, got, err := runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts, "-key-secret", vCur, "-yes")
		if code != 3 || err != nil || got["clean"] != false || got["old_writer_alive"] != false ||
			got["written"] != float64(0) || got["needs_review"] != float64(1) ||
			strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-rev" ||
			len(toStrings(got["after_checked_at_ids"])) != 0 {
			t.Fatalf("reverse cross-phase: code=%d err=%v got=%v", code, err, got)
		}
		if lid := ctlAuthLeaseID(t, db, "a-rev"); lid.Valid {
			t.Fatalf("a-rev was written: %v", lid)
		}
	})

	t.Run("payload_only corruption exits 3 without writing", func(t *testing.T) {
		db, open := ownDB(t)
		env := runEnv{
			now:        func() time.Time { return checkedAt.Add(2 * time.Hour) },
			getenv:     func(string) string { return "" },
			secretOpts: secretServer(t, map[string][]byte{vCur: curKey}),
		}
		lease := store.NewLeaseID()
		seedCTLLease(t, db, ws, lease, "open", nil, nil)
		sealed := sealEnvelope(t, curKey, ws, lease)
		seedCTLAuth(t, db, "r-po", "a-po", ws, false, exp, &before, before, nil, &sealed)
		badPayload, _ := json.Marshal(map[string]any{
			"id":                    "a-po",
			"workspace_id":          ws,
			"key_hash":              "kh",
			"credit_reservation_id": "r-other",
			"fastpath_envelope":     sealed,
		})
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = 'a-po'`,
				Params: map[string]any{"p": string(badPayload)},
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}

		cmdCtx, cmdCancel := context.WithTimeout(ctx, 30*time.Second)
		defer cmdCancel()
		code, _, got, err := runEnvCmdCtx(t, cmdCtx, env, open, "lease-id-backfill", "-checked-at", ts, "-key-secret", vCur, "-yes")
		if code != 3 || err != nil || got["clean"] != false || got["old_writer_alive"] != false ||
			got["written"] != float64(0) ||
			strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-po" ||
			len(toStrings(got["after_checked_at_ids"])) != 0 {
			t.Fatalf("payload_only early: code=%d err=%v got=%v", code, err, got)
		}
		if lid := ctlAuthLeaseID(t, db, "a-po"); lid.Valid {
			t.Fatalf("a-po was written: %v", lid)
		}
	})

	t.Run("null or absent authorization, workspace mismatch, and late payload_only exit 4", func(t *testing.T) {
		db, open := ownDB(t)
		env := runEnv{
			now:        func() time.Time { return checkedAt.Add(2 * time.Hour) },
			getenv:     func(string) string { return "" },
			secretOpts: secretServer(t, map[string][]byte{vCur: curKey}),
		}
		lease := store.NewLeaseID()
		seedCTLLease(t, db, ws, lease, "open", nil, nil)
		sealed := sealEnvelope(t, curKey, ws, lease)
		seedCTLAuth(t, db, "r-po-late", "a-po-late", ws, false, exp, &after, before, nil, &sealed)
		seedCTLAuth(t, db, "r-ws", "a-ws", ws, false, exp, &before, before, nil, &sealed)
		badPayload, _ := json.Marshal(map[string]any{
			"id":                    "a-po-late",
			"workspace_id":          ws,
			"key_hash":              "kh",
			"credit_reservation_id": "r-other",
			"fastpath_envelope":     sealed,
		})
		if _, err := db.Apply(ctx, []*spanner.Mutation{
			spanner.InsertMap("tr_reservation", map[string]any{
				"reservation_id": "r-null-auth", "workspace_id": ws, "credit_shard": int64(0),
				"settled": false, "expires_at": exp, "created_at": before,
			}),
			spanner.InsertMap("tr_reservation", map[string]any{
				"reservation_id": "r-absent-auth", "workspace_id": ws, "credit_shard": int64(0),
				"authorization_id": "a-does-not-exist", "settled": false, "expires_at": exp, "created_at": before,
			}),
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			if _, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = 'a-po-late'`,
				Params: map[string]any{"p": string(badPayload)},
			}); err != nil {
				return err
			}
			_, err := txn.Update(ctx, spanner.Statement{
				SQL: `UPDATE tr_reservation SET workspace_id = 'ws-other' WHERE reservation_id = 'r-ws'`,
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}

		cmdCtx, cmdCancel := context.WithTimeout(ctx, 30*time.Second)
		defer cmdCancel()
		code, _, got, err := runEnvCmdCtx(t, cmdCtx, env, open, "lease-id-backfill", "-checked-at", ts, "-key-secret", vCur, "-yes")
		if code != 4 || err != nil || got["clean"] != false || got["old_writer_alive"] != true ||
			got["written"] != float64(0) ||
			strings.Join(toStrings(got["after_checked_at_ids"]), ",") != "a-po-late" ||
			strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-po-late,a-ws,r-absent-auth,r-null-auth" {
			t.Fatalf("combined mismatch: code=%d err=%v got=%v", code, err, got)
		}
		for _, id := range []string{"a-po-late", "a-ws"} {
			if lid := ctlAuthLeaseID(t, db, id); lid.Valid {
				t.Fatalf("%s was written: %v", id, lid)
			}
		}
	})

	t.Run("payload workspace mismatch and wrong existing lease_id exit 3 without writing", func(t *testing.T) {
		db, open := ownDB(t)
		env := runEnv{
			now:        func() time.Time { return checkedAt.Add(2 * time.Hour) },
			getenv:     func(string) string { return "" },
			secretOpts: secretServer(t, map[string][]byte{vCur: curKey}),
		}
		lease := store.NewLeaseID()
		otherLease := store.NewLeaseID()
		seedCTLLease(t, db, ws, lease, "open", nil, nil)
		seedCTLLease(t, db, ws, otherLease, "open", nil, nil)
		sealed := sealEnvelope(t, curKey, ws, lease)
		seedCTLAuth(t, db, "r-wrong-pws", "a-wrong-pws", ws, false, exp, &before, before, nil, &sealed)
		seedCTLAuth(t, db, "r-miss-pws", "a-miss-pws", ws, false, exp, &before, before, nil, &sealed)
		seedCTLAuth(t, db, "r-wrong-lease", "a-wrong-lease", ws, false, exp, &before, before, &otherLease, &sealed)
		wrongPWS, _ := json.Marshal(map[string]any{
			"id":                    "a-wrong-pws",
			"workspace_id":          "ws-other",
			"key_hash":              "kh",
			"credit_reservation_id": "r-wrong-pws",
			"fastpath_envelope":     sealed,
		})
		missPWS, _ := json.Marshal(map[string]any{
			"id":                    "a-miss-pws",
			"key_hash":              "kh",
			"credit_reservation_id": "r-miss-pws",
			"fastpath_envelope":     sealed,
		})
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			if _, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = 'a-wrong-pws'`,
				Params: map[string]any{"p": string(wrongPWS)},
			}); err != nil {
				return err
			}
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = 'a-miss-pws'`,
				Params: map[string]any{"p": string(missPWS)},
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}

		cmdCtx, cmdCancel := context.WithTimeout(ctx, 30*time.Second)
		defer cmdCancel()
		code, raw, got, err := runEnvCmdCtx(t, cmdCtx, env, open, "lease-id-backfill", "-checked-at", ts, "-key-secret", vCur, "-yes")
		if code != 3 || err != nil || got["clean"] != false || got["old_writer_alive"] != false ||
			got["written"] != float64(0) || got["already_set"] != float64(0) ||
			strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-miss-pws,a-wrong-lease,a-wrong-pws" ||
			len(toStrings(got["unopenable_ids"])) != 0 ||
			len(toStrings(got["after_checked_at_ids"])) != 0 {
			t.Fatalf("pws/wrong-lease: code=%d err=%v got=%v", code, err, got)
		}
		for _, secret := range []string{ws, "ws-other", sealed} {
			if strings.Contains(raw, secret) {
				t.Fatalf("output leaked %q: %s", secret, raw)
			}
		}
		for _, id := range []string{"a-wrong-pws", "a-miss-pws"} {
			if lid := ctlAuthLeaseID(t, db, id); lid.Valid {
				t.Fatalf("%s was written: %v", id, lid)
			}
		}
		if lid := ctlAuthLeaseID(t, db, "a-wrong-lease"); !lid.Valid || lid.StringVal != otherLease {
			t.Fatalf("a-wrong-lease lease_id = %v, want %q", lid, otherLease)
		}
	})
}

func TestHelpDocumentsBackfillReverseLinkLimit(t *testing.T) {
	var code int
	var err error
	var out bytes.Buffer
	stderr := captureStderr(t, func() {
		code, err = run(context.Background(), []string{"-h"}, &out, nil)
	})
	if code != 0 || err != nil {
		t.Fatalf("-h: code=%d err=%v", code, err)
	}
	for _, want := range []string{
		"lease-id-backfill limit:",
		"tr_gateway_authorization",
		"hand-made inconsistency",
		"payload_only",
		"Python refund path",
		"settle one authorization together with another's reservation",
		"outside the walk",
		"full table scan",
		"reservation-driven reaper",
		"lease-id-backfill live-lease check:",
		"missing_lease_ids",
		"retired_lease_ids",
		"retire_at",
		"already_set",
		"needs_review",
		"exiting 3",
	} {
		if !strings.Contains(stderr, want) {
			t.Fatalf("-h stderr missing %q:\n%s", want, stderr)
		}
	}
}

func TestLeaseIDBackfillCLIRound6ReviewChecks(t *testing.T) {
	ctx := context.Background()
	curKey := bytes.Repeat([]byte{12}, 32)
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, curKey, 0o600); err != nil {
		t.Fatal(err)
	}
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)
	retiredAt := checkedAt.Add(-2 * time.Hour)
	ts := checkedAt.Format(time.RFC3339)
	env := runEnv{
		now:    func() time.Time { return checkedAt.Add(2 * time.Hour) },
		getenv: func(string) string { return "" },
	}

	for _, tc := range []struct {
		name    string
		retired bool
	}{
		{"retired_lease", true},
		{"missing_lease", false},
	} {
		t.Run("a-ok-set with "+tc.name+" exits 3", func(t *testing.T) {
			db, open := ownDB(t)
			ws := "ws-cli-r6-" + tc.name
			lease := store.NewLeaseID()
			if tc.retired {
				seedCTLLease(t, db, ws, lease, "closed", &retiredAt, nil)
			}
			sealed := sealEnvelope(t, curKey, ws, lease)
			seedCTLAuth(t, db, "r-ok-set", "a-ok-set", ws, false, exp, &before, before, &lease, &sealed)

			for _, yes := range []bool{false, true} {
				args := []string{"lease-id-backfill", "-checked-at", ts, "-key", keyFile}
				if yes {
					args = append(args, "-yes")
				}
				code, raw, got, err := runEnvCmd(t, env, open, args...)
				wantRetired, wantMissing := "", ""
				if tc.retired {
					wantRetired = "a-ok-set"
				} else {
					wantMissing = "a-ok-set"
				}
				if code != 3 || err != nil || got["clean"] != false || got["already_set"] != float64(0) ||
					got["needs_review"] != float64(1) || got["written"] != float64(0) ||
					strings.Join(toStrings(got["retired_lease_ids"]), ",") != wantRetired ||
					strings.Join(toStrings(got["missing_lease_ids"]), ",") != wantMissing {
					t.Fatalf("yes=%v: code=%d err=%v got=%v", yes, code, err, got)
				}
				if strings.Contains(raw, ws) || strings.Contains(raw, sealed) {
					t.Fatalf("yes=%v: output leaked secret or workspace: %s", yes, raw)
				}
			}
			code, _, got, err := runEnvCmd(t, env, open, "lease-census", "-t", ts)
			if code != 0 || err != nil || got["leases_listed"] != float64(0) || got["passed"] != true {
				t.Fatalf("census: code=%d err=%v got=%v", code, err, got)
			}
		})
	}

	t.Run("early deleted auth with open reservation exits 3 on first pass", func(t *testing.T) {
		if emulator == nil {
			t.Skip(skipped)
		}
		ws := "ws-cli-r6-del"
		lease := store.NewLeaseID()
		var rawDB *spanner.Client
		var sawSnapshotAuth atomic.Bool
		var triggered atomic.Bool
		var deleted atomic.Int32
		deleteAuth := func() error {
			if !triggered.CompareAndSwap(false, true) {
				return nil
			}
			mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
			defer cancel()
			_, err := rawDB.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
				_, err := txn.Update(ctx, spanner.Statement{
					SQL: `DELETE FROM tr_gateway_authorization WHERE authorization_id = 'a-gone-early'`,
				})
				return err
			})
			if err != nil {
				t.Errorf("delete a-gone-early: %v", err)
				return err
			}
			deleted.Add(1)
			return nil
		}
		var open opener
		rawDB, open = interceptedCTLDB(t, "ctlr6del",
			func(_ string, req any, invoke func() error) error {
				if r, ok := req.(*spannerpb.BeginTransactionRequest); ok && sawSnapshotAuth.Load() &&
					(r.GetOptions().GetReadWrite() != nil || r.GetOptions().GetReadOnly().GetStrong()) {
					if err := deleteAuth(); err != nil {
						return err
					}
				}
				return invoke()
			},
			func(msg any) error {
				r, ok := msg.(*spannerpb.ReadRequest)
				if !ok || r.GetTable() != "tr_gateway_authorization" {
					return nil
				}
				if !sawSnapshotAuth.Swap(true) {
					return nil
				}
				if r.GetTransaction().GetBegin() != nil || r.GetTransaction().GetSingleUse() != nil {
					return deleteAuth()
				}
				return nil
			})
		seedCTLLease(t, rawDB, ws, lease, "open", nil, nil)
		sealed := sealEnvelope(t, curKey, ws, lease)
		seedCTLAuth(t, rawDB, "r-gone-early", "a-gone-early", ws, false, exp, &before, before, nil, &sealed)

		cmdCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
		defer cancel()
		code, _, got, err := runEnvCmdCtx(t, cmdCtx, env, open, "lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-yes")
		if deleted.Load() != 1 || code != 3 || err != nil || got["clean"] != false ||
			got["written"] != float64(0) || got["changed_before_write"] != float64(0) ||
			strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "r-gone-early" {
			t.Fatalf("deleted=%d code=%d err=%v got=%v", deleted.Load(), code, err, got)
		}
	})

	t.Run("payload K1/K2 mismatch exits 3 without writing or leaking key_hash", func(t *testing.T) {
		db, open := ownDB(t)
		ws := "ws-cli-r6-kh"
		lease := store.NewLeaseID()
		seedCTLLease(t, db, ws, lease, "open", nil, nil)
		sealed := sealEnvelope(t, curKey, ws, lease)
		seedCTLAuth(t, db, "r-k1k2", "a-k1k2", ws, false, exp, &before, before, nil, &sealed)
		badPayload, _ := json.Marshal(map[string]any{
			"id":                    "a-k1k2",
			"workspace_id":          ws,
			"key_hash":              "K2-secret-keyhash",
			"credit_reservation_id": "r-k1k2",
			"fastpath_envelope":     sealed,
		})
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			if _, err := txn.Update(ctx, spanner.Statement{
				SQL: `UPDATE tr_reservation SET key_hash = 'K1-secret-keyhash' WHERE reservation_id = 'r-k1k2'`,
			}); err != nil {
				return err
			}
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_gateway_authorization SET key_hash = 'K1-secret-keyhash', payload = @p WHERE authorization_id = 'a-k1k2'`,
				Params: map[string]any{"p": string(badPayload)},
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}

		code, raw, got, err := runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-yes")
		if code != 3 || err != nil || got["clean"] != false || got["written"] != float64(0) ||
			strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-k1k2" {
			t.Fatalf("code=%d err=%v got=%v", code, err, got)
		}
		for _, secret := range []string{ws, sealed, "K1-secret-keyhash", "K2-secret-keyhash"} {
			if strings.Contains(raw, secret) {
				t.Fatalf("output leaked %q: %s", secret, raw)
			}
		}
		if lid := ctlAuthLeaseID(t, db, "a-k1k2"); lid.Valid {
			t.Fatalf("a-k1k2 was written: %v", lid)
		}
	})
}

func TestLeaseIDBackfillCLIRound7ReviewChecks(t *testing.T) {
	ctx := context.Background()
	curKey := bytes.Repeat([]byte{14}, 32)
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, curKey, 0o600); err != nil {
		t.Fatal(err)
	}
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	after := checkedAt.Add(time.Minute)
	exp := checkedAt.Add(time.Hour)
	ts := checkedAt.Format(time.RFC3339)

	t.Run("shared owner hold across pages exits 3 without writing collisions or leaking hold auth", func(t *testing.T) {
		db, open := ownDB(t)
		ws := "ws-cli-r7-hold"
		lease := store.NewLeaseID()
		seedCTLLease(t, db, ws, lease, "open", nil, nil)
		sharedHold, err := store.NewAuthorizationID(lease)
		if err != nil {
			t.Fatal(err)
		}
		sharedEnv := sealEnvelopeWithAuth(t, curKey, ws, lease, sharedHold)
		distinctEnv := sealEnvelope(t, curKey, ws, lease)
		seedCTLAuth(t, db, "r1", "a-cur", ws, false, exp, &before, before, &lease, &sharedEnv)
		seedCTLAuth(t, db, "r6", "a-late", ws, false, exp.Add(time.Minute), &before, before, nil, &sharedEnv)
		seedCTLAuth(t, db, "r7", "a-null-res", ws, false, exp.Add(2*time.Minute), &before, before, nil, &sharedEnv)
		seedCTLAuth(t, db, "r8", "a-distinct", ws, false, exp.Add(3*time.Minute), &before, before, nil, &distinctEnv)

		env := runEnv{
			now:              func() time.Time { return checkedAt.Add(2 * time.Hour) },
			getenv:           func(string) string { return "" },
			backfillPageSize: 1,
		}
		for _, yes := range []bool{false, true} {
			args := []string{"lease-id-backfill", "-checked-at", ts, "-key", keyFile}
			if yes {
				args = append(args, "-yes")
			}
			code, raw, got, err := runEnvCmd(t, env, open, args...)
			wantWritten, wantWould, wantAlready := 0, 1, 0
			if yes {
				wantWritten, wantWould = 1, 0
			}
			if code != 3 || err != nil || got["clean"] != false ||
				got["already_set"] != float64(wantAlready) ||
				got["written"] != float64(wantWritten) ||
				got["would_write"] != float64(wantWould) ||
				got["needs_review"] != float64(3) ||
				strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-cur,a-late,a-null-res" {
				t.Fatalf("yes=%v: code=%d err=%v got=%v", yes, code, err, got)
			}
			for _, secret := range []string{ws, sharedEnv, sharedHold, distinctEnv} {
				if strings.Contains(raw, secret) {
					t.Fatalf("yes=%v: output leaked %q: %s", yes, secret, raw)
				}
			}
			for _, id := range []string{"a-late", "a-null-res"} {
				if lid := ctlAuthLeaseID(t, db, id); lid.Valid {
					t.Fatalf("yes=%v: colliding row %s was written: %v", yes, id, lid)
				}
			}
		}
		if lid := ctlAuthLeaseID(t, db, "a-distinct"); !lid.Valid || lid.StringVal != lease {
			t.Fatalf("a-distinct lease_id = %v, want %q", lid, lease)
		}
	})

	for _, yes := range []bool{false, true} {
		mode := "dry"
		if yes {
			mode = "apply"
		}
		t.Run("deleted auth plus cleared NULL authorization_id exits 3 on first pass ("+mode+")", func(t *testing.T) {
			if emulator == nil {
				t.Skip(skipped)
			}
			ws := "ws-cli-r7-del-" + mode
			lease := store.NewLeaseID()
			var rawDB *spanner.Client
			var sawSnapshotAuth atomic.Bool
			var triggered atomic.Bool
			var mutated atomic.Int32
			deleteAndClear := func() error {
				if !triggered.CompareAndSwap(false, true) {
					return nil
				}
				mctx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				_, err := rawDB.ReadWriteTransaction(mctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
					if _, err := txn.Update(ctx, spanner.Statement{
						SQL: `DELETE FROM tr_gateway_authorization WHERE authorization_id = 'a-gone-null'`,
					}); err != nil {
						return err
					}
					_, err := txn.Update(ctx, spanner.Statement{
						SQL: `UPDATE tr_reservation SET authorization_id = NULL WHERE reservation_id = 'r-gone-null'`,
					})
					return err
				})
				if err != nil {
					t.Errorf("delete and clear: %v", err)
					return err
				}
				mutated.Add(1)
				return nil
			}
			var open opener
			rawDB, open = interceptedCTLDB(t, "ctlr7del",
				func(_ string, req any, invoke func() error) error {
					if r, ok := req.(*spannerpb.BeginTransactionRequest); ok && sawSnapshotAuth.Load() &&
						(r.GetOptions().GetReadWrite() != nil || r.GetOptions().GetReadOnly().GetStrong()) {
						if err := deleteAndClear(); err != nil {
							return err
						}
					}
					return invoke()
				},
				func(msg any) error {
					r, ok := msg.(*spannerpb.ReadRequest)
					if !ok || r.GetTable() != "tr_gateway_authorization" {
						return nil
					}
					if !sawSnapshotAuth.Swap(true) {
						return nil
					}
					if r.GetTransaction().GetBegin() != nil || r.GetTransaction().GetSingleUse() != nil {
						return deleteAndClear()
					}
					return nil
				})
			seedCTLLease(t, rawDB, ws, lease, "open", nil, nil)
			sealed := sealEnvelope(t, curKey, ws, lease)
			seedCTLAuth(t, rawDB, "r-gone-null", "a-gone-null", ws, false, exp, &before, before, nil, &sealed)

			env := runEnv{
				now:    func() time.Time { return checkedAt.Add(2 * time.Hour) },
				getenv: func(string) string { return "" },
			}
			args := []string{"lease-id-backfill", "-checked-at", ts, "-key", keyFile}
			if yes {
				args = append(args, "-yes")
			}
			cmdCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			code, _, got, err := runEnvCmdCtx(t, cmdCtx, env, open, args...)
			if mutated.Load() != 1 || code != 3 || err != nil || got["clean"] != false ||
				got["written"] != float64(0) || got["would_write"] != float64(0) ||
				got["changed_before_write"] != float64(0) ||
				strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "r-gone-null" {
				t.Fatalf("mutated=%d code=%d err=%v got=%v", mutated.Load(), code, err, got)
			}
		})
	}

	t.Run("fastpath_end_of_life without fastpath_envelope exits 3", func(t *testing.T) {
		db, open := ownDB(t)
		ws := "ws-cli-r7-eol"
		seedCTLAuth(t, db, "r-eol", "a-eol", ws, false, exp, &before, before, nil, nil)
		seedCTLAuth(t, db, "r-eol-late", "a-eol-late", ws, false, exp, &after, before, nil, nil)
		seedCTLAuth(t, db, "r-unleased", "a-unleased", ws, false, exp, &before, before, nil, nil)
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			if _, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = 'a-eol'`,
				Params: map[string]any{"p": `{"id":"a-eol","workspace_id":"` + ws + `","key_hash":"kh","credit_reservation_id":"r-eol","fastpath_end_of_life":"2026-12-15T14:00:00Z"}`},
			}); err != nil {
				return err
			}
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = 'a-eol-late'`,
				Params: map[string]any{"p": `{"fastpath_envelope":null,"fastpath_end_of_life":"2026-12-15T14:00:00Z"}`},
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}

		env := runEnv{
			now:    func() time.Time { return checkedAt.Add(2 * time.Hour) },
			getenv: func(string) string { return "" },
		}
		for _, yes := range []bool{false, true} {
			args := []string{"lease-id-backfill", "-checked-at", ts, "-key", keyFile}
			if yes {
				args = append(args, "-yes")
			}
			code, raw, got, err := runEnvCmd(t, env, open, args...)
			if code != 3 || err != nil || got["clean"] != false || got["unleased"] != float64(1) ||
				got["written"] != float64(0) || len(toStrings(got["after_checked_at_ids"])) != 0 ||
				strings.Join(toStrings(got["unopenable_ids"]), ",") != "a-eol,a-eol-late" {
				t.Fatalf("yes=%v: code=%d err=%v got=%v", yes, code, err, got)
			}
			if strings.Contains(raw, ws) {
				t.Fatalf("yes=%v: output leaked workspace: %s", yes, raw)
			}
			for _, id := range []string{"a-eol", "a-eol-late"} {
				if lid := ctlAuthLeaseID(t, db, id); lid.Valid {
					t.Fatalf("yes=%v: %s was written: %v", yes, id, lid)
				}
			}
		}
	})
}

func TestOpenBackfillEnvelopePreservesEndOfLife(t *testing.T) {
	curKey := bytes.Repeat([]byte{21}, 32)
	prevKey := bytes.Repeat([]byte{22}, 32)
	otherKey := bytes.Repeat([]byte{23}, 32)
	ws := "ws-cli-r8-open"
	lease := store.NewLeaseID()
	hold, err := store.NewAuthorizationID(lease)
	if err != nil {
		t.Fatal(err)
	}
	eolNano := time.Date(2026, 12, 15, 14, 0, 0, 123456789, time.UTC)
	eolOffset := time.Date(2026, 12, 15, 16, 0, 0, 654321000, time.FixedZone("UTC+2", 2*3600))
	sealedCur := sealEnvelopeWithAuthAndEOL(t, curKey, ws, lease, hold, eolNano)
	sealedPrev := sealEnvelopeWithAuthAndEOL(t, prevKey, ws, lease, hold, eolOffset)
	sealedOther := sealEnvelopeWithAuthAndEOL(t, otherKey, ws, lease, hold, eolNano)
	open := openBackfillEnvelope([][]byte{curKey, prevKey})

	cases := []struct {
		name    string
		sealed  string
		wantOK  bool
		wantEOL time.Time
	}{
		{"current_key_nanos", sealedCur, true, eolNano},
		{"accepted_key_offset_normalized_utc", sealedPrev, true, eolOffset.UTC()},
		{"unknown_key_rejected", sealedOther, false, time.Time{}},
		{"tampered_rejected", sealedCur + "x", false, time.Time{}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			gotWS, gotLease, gotAuth, gotEOL, ok := open(tc.sealed)
			if ok != tc.wantOK {
				t.Fatalf("ok=%v want=%v", ok, tc.wantOK)
			}
			if !ok {
				if !gotEOL.IsZero() {
					t.Fatalf("expected zero eol on failure, got %v", gotEOL)
				}
				return
			}
			if gotWS != ws || gotLease != lease || gotAuth != hold || !gotEOL.Equal(tc.wantEOL) || gotEOL.Location() != time.UTC {
				t.Fatalf("got=(%q,%q,%q,%v) want=(%q,%q,%q,%v)", gotWS, gotLease, gotAuth, gotEOL, ws, lease, hold, tc.wantEOL)
			}
		})
	}
}

func TestLeaseIDBackfillCLIRound8ReviewChecks(t *testing.T) {
	ctx := context.Background()
	curKey := bytes.Repeat([]byte{24}, 32)
	keyFile := filepath.Join(t.TempDir(), "key")
	if err := os.WriteFile(keyFile, curKey, 0o600); err != nil {
		t.Fatal(err)
	}
	checkedAt := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	before := checkedAt.Add(-time.Minute)
	exp := checkedAt.Add(time.Hour)
	ts := checkedAt.Format(time.RFC3339)
	env := runEnv{
		now:    func() time.Time { return checkedAt.Add(2 * time.Hour) },
		getenv: func(string) string { return "" },
	}

	t.Run("swapped signed envelopes exit 3 without writing and rerun still blocks", func(t *testing.T) {
		db, open := ownDB(t)
		ws := "ws-cli-r8-swap"
		l1, l2 := store.NewLeaseID(), store.NewLeaseID()
		seedCTLLease(t, db, ws, l1, "open", nil, nil)
		seedCTLLease(t, db, ws, l2, "open", nil, nil)
		h1, err := store.NewAuthorizationID(l1)
		if err != nil {
			t.Fatal(err)
		}
		h2, err := store.NewAuthorizationID(l2)
		if err != nil {
			t.Fatal(err)
		}
		eol1 := time.Date(2026, 12, 15, 14, 0, 0, 123456789, time.UTC)
		eol2 := time.Date(2026, 12, 15, 15, 0, 0, 654321987, time.UTC)
		sealed1 := sealEnvelopeWithAuthAndEOL(t, curKey, ws, l1, h1, eol1)
		sealed2 := sealEnvelopeWithAuthAndEOL(t, curKey, ws, l2, h2, eol2)
		seedCTLAuth(t, db, "r-1", "a-1", ws, false, exp, &before, before, nil, &sealed2)
		seedCTLAuth(t, db, "r-2", "a-2", ws, false, exp, &before, before, nil, &sealed1)
		p1, _ := json.Marshal(map[string]any{
			"id": "a-1", "workspace_id": ws, "key_hash": "kh", "credit_reservation_id": "r-1",
			"fastpath_envelope": sealed2, "fastpath_end_of_life": "2026-12-15T14:00:00.123456Z",
		})
		p2, _ := json.Marshal(map[string]any{
			"id": "a-2", "workspace_id": ws, "key_hash": "kh", "credit_reservation_id": "r-2",
			"fastpath_envelope": sealed1, "fastpath_end_of_life": "2026-12-15T15:00:00.654321Z",
		})
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			for id, p := range map[string]string{"a-1": string(p1), "a-2": string(p2)} {
				if _, err := txn.Update(ctx, spanner.Statement{
					SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
					Params: map[string]any{"a": id, "p": p},
				}); err != nil {
					return err
				}
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		for _, yes := range []bool{false, true, true} {
			args := []string{"lease-id-backfill", "-checked-at", ts, "-key", keyFile}
			if yes {
				args = append(args, "-yes")
			}
			code, raw, got, err := runEnvCmd(t, env, open, args...)
			if code != 3 || err != nil || got["clean"] != false ||
				got["written"] != float64(0) || got["would_write"] != float64(0) ||
				got["already_set"] != float64(0) ||
				strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-1,a-2" {
				t.Fatalf("yes=%v: code=%d err=%v got=%v", yes, code, err, got)
			}
			for _, secret := range []string{ws, sealed1, sealed2, h1, h2} {
				if strings.Contains(raw, secret) {
					t.Fatalf("yes=%v: output leaked %q: %s", yes, secret, raw)
				}
			}
			for _, id := range []string{"a-1", "a-2"} {
				if lid := ctlAuthLeaseID(t, db, id); lid.Valid {
					t.Fatalf("yes=%v: %s was written: %v", yes, id, lid)
				}
			}
		}
	})

	t.Run("truncated matching end_of_life exits 0 and contradictory unleased exits 3", func(t *testing.T) {
		db, open := ownDB(t)
		ws := "ws-cli-r8-trunc"
		lease := store.NewLeaseID()
		seedCTLLease(t, db, ws, lease, "open", nil, nil)
		hold, err := store.NewAuthorizationID(lease)
		if err != nil {
			t.Fatal(err)
		}
		eol := time.Date(2026, 12, 15, 14, 0, 0, 123456999, time.UTC)
		sealed := sealEnvelopeWithAuthAndEOL(t, curKey, ws, lease, hold, eol)
		seedCTLAuth(t, db, "r-ok", "a-ok", ws, false, exp, &before, before, nil, &sealed)
		seedCTLAuth(t, db, "r-bad-u", "a-bad-u", ws, false, exp, &before, before, nil, nil)
		pOK, _ := json.Marshal(map[string]any{
			"id": "a-ok", "workspace_id": ws, "key_hash": "kh", "credit_reservation_id": "r-ok",
			"fastpath_envelope": sealed, "fastpath_end_of_life": "2026-12-15T14:00:00.123456Z",
		})
		pBadU, _ := json.Marshal(map[string]any{
			"id": "a-bad-u", "workspace_id": ws, "key_hash": "kh", "credit_reservation_id": "r-other",
		})
		if _, err := db.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			for id, p := range map[string]string{"a-ok": string(pOK), "a-bad-u": string(pBadU)} {
				if _, err := txn.Update(ctx, spanner.Statement{
					SQL:    `UPDATE tr_gateway_authorization SET payload = @p WHERE authorization_id = @a`,
					Params: map[string]any{"a": id, "p": p},
				}); err != nil {
					return err
				}
			}
			return nil
		}); err != nil {
			t.Fatal(err)
		}
		code, _, got, err := runEnvCmd(t, env, open, "lease-id-backfill", "-checked-at", ts, "-key", keyFile, "-yes")
		if code != 3 || err != nil || got["written"] != float64(1) || got["unleased"] != float64(0) ||
			strings.Join(toStrings(got["linkage_mismatch_ids"]), ",") != "a-bad-u" {
			t.Fatalf("apply: code=%d err=%v got=%v", code, err, got)
		}
		if lid := ctlAuthLeaseID(t, db, "a-ok"); !lid.Valid || lid.StringVal != lease {
			t.Fatalf("a-ok lease_id = %v, want %q", lid, lease)
		}
	})
}
