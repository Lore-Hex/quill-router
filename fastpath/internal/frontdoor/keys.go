package frontdoor

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"regexp"
	"strings"
	"time"

	"google.golang.org/api/option"
	secretmanager "google.golang.org/api/secretmanager/v1"
)

// pinnedSecretVersion is a Secret Manager secret version named by its positive
// integer number, never "latest" (used by cmd/fastpath and cmd/fastpathctl).
var pinnedSecretVersion = regexp.MustCompile(`^projects/[^/]+/secrets/[^/]+/versions/[1-9][0-9]*$`)

// quietSecretLogger discards all logs from the Secret Manager client so debug
// logging cannot print secret payload bytes.
var quietSecretLogger = slog.New(slog.DiscardHandler)

// SDKLoggingEnv is the environment variable that turns Google client library
// request and response logging on.
const SDKLoggingEnv = "GOOGLE_SDK_GO_LOGGING_LEVEL"

// PrintsSecrets reports why getenv would print secret material (client library
// request/response logs or HTTP/2 frame debugging). It returns "" when neither
// is enabled.
func PrintsSecrets(getenv func(string) string) string {
	if v := getenv(SDKLoggingEnv); v != "" {
		return fmt.Sprintf("%s=%s prints the client libraries' requests and responses, credentials and keys "+
			"with them; unset it", SDKLoggingEnv, v)
	}
	godebug := getenv("GODEBUG")
	for _, on := range []string{"http2debug=1", "http2debug=2"} {
		if strings.Contains(godebug, on) {
			return fmt.Sprintf("GODEBUG holds %s, which prints every HTTP/2 frame, keys with them; remove it", on)
		}
	}
	return ""
}

// CheckKeySources validates the -key (development only), -key-secret and
// -accept-key-secrets flag values and secret version pinning without reading
// any file or secret.
func CheckKeySources(keyPath, keySecret, accept string) error {
	switch {
	case keyPath != "" && keySecret != "":
		return errors.New("-key or -key-secret, not both")
	case accept != "" && keySecret == "":
		return errors.New("-accept-key-secrets goes with -key-secret")
	case keySecret == "":
		return nil
	}
	if !pinnedSecretVersion.MatchString(keySecret) {
		return fmt.Errorf("%q is not a secret version pinned by its number", keySecret)
	}
	if accept != "" {
		for _, name := range strings.Split(accept, ",") {
			if !pinnedSecretVersion.MatchString(name) {
				return fmt.Errorf("%q is not a secret version pinned by its number", name)
			}
		}
	}
	return nil
}

// CheckKeys reports an error when key or any accepted key is shorter than
// MinKeySize.
func CheckKeys(key []byte, accept [][]byte) error {
	if len(key) < MinKeySize {
		return errors.New("frontdoor: a key must be at least 32 bytes")
	}
	for _, k := range accept {
		if len(k) < MinKeySize {
			return errors.New("frontdoor: every key accepted must be at least 32 bytes")
		}
	}
	return nil
}

// LoadKeys reads the current sealing key and any keys accepted beside it: a
// development-only raw key file read while observing ctx, or pinned Secret
// Manager versions read with a discard logger and bounded by deadline per
// secret when deadline is positive. It validates each secret version just
// before reading it (sealing version first, then each accepted version in
// order) so the first error matches the node's original sequential behavior;
// callers wanting whole-list preflight before any read call CheckKeySources
// first. With neither keyPath nor keySecret set it returns nil, nil, nil.
func LoadKeys(ctx context.Context, keyPath, keySecret, accept string, deadline time.Duration,
	opts ...option.ClientOption) ([]byte, [][]byte, error) {
	switch {
	case keyPath != "" && keySecret != "":
		return nil, nil, errors.New("-key or -key-secret, not both")
	case accept != "" && keySecret == "":
		return nil, nil, errors.New("-accept-key-secrets goes with -key-secret")
	case keyPath != "":
		key, err := readFileContext(ctx, keyPath)
		return key, nil, err
	case keySecret == "":
		return nil, nil, nil
	}
	key, err := ReadSecret(ctx, keySecret, deadline, opts...)
	if err != nil {
		return nil, nil, err
	}
	var accepted [][]byte
	if accept != "" {
		for _, name := range strings.Split(accept, ",") {
			k, err := ReadSecret(ctx, name, deadline, opts...)
			if err != nil {
				return nil, nil, err
			}
			accepted = append(accepted, k)
		}
	}
	return key, accepted, nil
}

// readFileContext reads a development-only local key file in a goroutine so
// the caller stops waiting when ctx ends (for example on a blocking FIFO). The
// goroutine stays blocked until the underlying open or read returns; production
// callers must use Secret Manager (-key-secret), not -key.
func readFileContext(ctx context.Context, path string) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	type fileResult struct {
		data []byte
		err  error
	}
	done := make(chan fileResult, 1)
	go func() {
		data, err := os.ReadFile(path)
		done <- fileResult{data: data, err: err}
	}()
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case res := <-done:
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		return res.data, res.err
	}
}

// ReadSecret reads a pinned Secret Manager secret version's decoded payload
// using a discard logger, bounded by deadline when deadline is positive.
func ReadSecret(ctx context.Context, name string, deadline time.Duration, opts ...option.ClientOption) ([]byte, error) {
	if !pinnedSecretVersion.MatchString(name) {
		return nil, fmt.Errorf("%q is not a secret version pinned by its number", name)
	}
	if deadline > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, deadline)
		defer cancel()
	}
	// The discard logger comes last so no caller option can replace it.
	svc, err := secretmanager.NewService(ctx, append(opts[:len(opts):len(opts)], option.WithLogger(quietSecretLogger))...)
	if err != nil {
		return nil, err
	}
	resp, err := svc.Projects.Secrets.Versions.Access(name).Context(ctx).Do()
	if err != nil {
		return nil, fmt.Errorf("reading %s: %w", name, err)
	}
	if resp.Payload == nil {
		return nil, fmt.Errorf("%s has no payload", name)
	}
	key, err := base64.StdEncoding.DecodeString(resp.Payload.Data)
	if err != nil {
		return nil, fmt.Errorf("%s's payload: %w", name, err)
	}
	return key, nil
}
