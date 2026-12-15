package main

import (
	"context"

	"google.golang.org/api/option"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
)

// sdkLogging is the variable that turns the Google client libraries' logs
// on; each library reads it as it makes a client's logger.
const sdkLogging = frontdoor.SDKLoggingEnv

// printsSecrets says why the process's environment would print what the
// node must keep: the client libraries' logs (sdkLogging) print each request
// and response, the credentials that can read the envelope keys with them,
// and HTTP/2's debugging (GODEBUG's http2debug) each frame, a Secret
// Manager answer's key with it. Both are read as the process starts or a
// client is made, so the node refuses to run under either, before anything
// else: unsetting one later would be too late. "" is an environment that
// prints neither.
func printsSecrets(getenv func(string) string) string {
	return frontdoor.PrintsSecrets(getenv)
}

// secretDeadline bounds each secret read, which the process makes as it
// starts, before the service's own deadlines (service.StartDeadline) apply:
// a read that stalled would hold the node down with nothing to restart it.
// One that runs out fails the start, and systemd starts the process again.
var secretDeadline = service.StartDeadline

// readSecret reads a pinned secret version's payload: the key's own bytes.
func readSecret(ctx context.Context, name string, opts ...option.ClientOption) ([]byte, error) {
	return frontdoor.ReadSecret(ctx, name, secretDeadline, opts...)
}

// keysOf is the node's keys as its flags give them: a file's, for
// development, or a pinned secret version's with the keys accepted beside
// it, which go only with a secret. With neither, the node has no key, as an
// auditor alone needs none.
func keysOf(ctx context.Context, keyPath, keySecret, accept string, opts ...option.ClientOption) ([]byte, [][]byte,
	error) {
	return frontdoor.LoadKeys(ctx, keyPath, keySecret, accept, secretDeadline, opts...)
}
