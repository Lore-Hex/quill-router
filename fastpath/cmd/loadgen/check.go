package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/frontdoor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/loadgen"
	"github.com/Lore-Hex/quill-router/fastpath/internal/marks"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
)

// errCheckFailed is a check that ran and found something bad. Its line has
// said so, and main adds nothing to it.
var errCheckFailed = errors.New("the check found something bad")

// The check's amounts are micro-credits, so that a day of it costs next to
// nothing.
const (
	checkDeadline     = 45 * time.Second
	checkEstimate     = int64(4)
	checkBillPermill  = int64(500)
	checkSettleCharge = checkEstimate * checkBillPermill / 1000
)

// defaultCheckRetryDelays are the enclave's, as -retry-delays has them: a
// terminal that is taken at a second try is good.
var defaultCheckRetryDelays = []time.Duration{
	0, 500 * time.Millisecond, time.Second, 2 * time.Second, 4 * time.Second, 8 * time.Second,
}

// checkOptions are what a test puts in the place of the real ones.
type checkOptions struct {
	client         *http.Client
	heartbeatEvery time.Duration
	retryDelays    []time.Duration
	seed           func() uint64
}

func defaultCheckOptions() checkOptions {
	return checkOptions{
		client:         &http.Client{Transport: &http.Transport{DisableKeepAlives: true}},
		heartbeatEvery: time.Second,
		retryDelays:    defaultCheckRetryDelays,
		seed:           rand.Uint64,
	}
}

// checkReport is what a bad check's line says: words from this file and
// counts, since the journal must hold nothing of an envelope, an ID or a reply.
type checkReport struct {
	Stream partReport `json:"stream"`
	Refund partReport `json:"refund"`
	Edge   edgeReport `json:"edge"`
}

type partReport struct {
	OK            bool   `json:"ok"`
	Outcome       string `json:"outcome"`
	Authorized    string `json:"authorized,omitempty"`
	Streamed      string `json:"streamed,omitempty"`
	Heartbeats    int    `json:"heartbeats,omitempty"`
	Terminal      string `json:"terminal,omitempty"`
	TerminalTries int    `json:"terminal_tries,omitempty"`
	Won           string `json:"won,omitempty"`
}

type edgeReport struct {
	OK      bool   `json:"ok"`
	Outcome string `json:"outcome"`
	Status  int    `json:"status,omitempty"`
}

// checkedGateway is the node's front door, asked as a marked request's callers ask
// it (internal/edge): each call after the authorize states the row that its answer
// would make, which the front door holds to the envelope, and a heartbeat asks for
// the hold. An answer that they could not use is an error.
type checkedGateway struct {
	loadgen.Gateway
	row frontdoor.RowOf
}

var errUnusable = errors.New("an answer that no caller could use")

// usable is a call's error, or that its answer came as its time ended or, where
// the answer is a good one, is not whole.
func usable(ctx context.Context, err error, good, whole bool) error {
	switch {
	case err != nil:
		return err
	case ended(ctx, "") != "":
		return context.DeadlineExceeded
	case good && !whole:
		return errUnusable
	default:
		return nil
	}
}

func (c *checkedGateway) Authorize(ctx context.Context, a frontdoor.AuthorizeOf) (frontdoor.Authorized, error) {
	a.Admission = marks.Admission(a.Request, "", "", "", a.Estimate)
	got, err := c.Gateway.Authorize(ctx, a)
	c.row = frontdoor.RowOf{Admission: a.Admission, Lease: got.Lease, EndOfLife: got.EndOfLife.Truncate(time.Microsecond)}
	return got, usable(ctx, err, got.Status == frontdoor.Admitted,
		got.Envelope != "" && got.Lease != "" && got.EndOfLife.After(time.Now()))
}

func (c *checkedGateway) Heartbeat(ctx context.Context, hb frontdoor.HeartbeatOf) (frontdoor.HeartbeatAnswer, error) {
	hb.Row, hb.Tell = &c.row, true
	hb.Counts, hb.Endpoint = &record.Counts{OutputTokens: hb.Usage}, "cell-check"
	got, err := c.Gateway.Heartbeat(ctx, hb)
	// Before is the sequence that the hold was at: the one before, or this one if
	// an earlier try of it arrived.
	hold := got.Hold
	return got, usable(ctx, err, got.Status == frontdoor.Accepted, got.Deadline.After(time.Now()) &&
		hold != nil && hold.Rule == "" && hold.Before >= min(1, hb.GatewaySeq-1) && hold.Before <= hb.GatewaySeq &&
		hold.Counts != nil && *hold.Counts == *hb.Counts && hold.Endpoint == hb.Endpoint)
}

func (c *checkedGateway) Settle(ctx context.Context, s frontdoor.SettleOf) (frontdoor.TerminalAnswer, error) {
	s.Row = &c.row
	got, err := c.Gateway.Settle(ctx, s)
	want := sha256.Sum256(s.Full)
	return got, usable(ctx, err, got.Status == frontdoor.Won && got.Kind == record.Settle, bytes.Equal(got.Digest, want[:]))
}

func (c *checkedGateway) Refund(ctx context.Context, r frontdoor.RefundOf) (frontdoor.TerminalAnswer, error) {
	r.Row = &c.row
	got, err := c.Gateway.Refund(ctx, r)
	return got, usable(ctx, err, false, false)
}

// checkCell is the second region's check (docs/design/fast-admission-regions.md,
// section 6): one stream with two heartbeats and a settle, one request that is
// refunded, and the way through the edge to its region's router. It writes one
// line, whatever the node does, and ends within checkDeadline.
func checkCell(ctx context.Context, out io.Writer, front, edge, workspace string, opts checkOptions) error {
	began := time.Now()
	ctx, cancel := context.WithTimeout(ctx, checkDeadline)
	defer cancel()
	var said checkReport
	said.Stream = checkRequest(ctx, front, workspace, true, opts)
	said.Refund = checkRequest(ctx, front, workspace, false, opts)
	said.Edge = checkEdge(ctx, edge, opts.client)
	took := time.Since(began).Milliseconds()
	if said.Stream.OK && said.Refund.OK && said.Edge.OK {
		_, err := fmt.Fprintf(out, "fastpath cell check: ok=true took_ms=%d\n", took)
		return err
	}
	what, err := json.Marshal(said)
	if err != nil {
		return err
	}
	if _, err := fmt.Fprintf(out, "fastpath cell check: ok=false took_ms=%d what=%s\n", took, what); err != nil {
		return err
	}
	return errCheckFailed
}

// checkRequest sends one request, a stream that is settled or one that does not
// stream and is refunded, and judges it from what the run logged of it.
func checkRequest(ctx context.Context, front, workspace string, stream bool, opts checkOptions) partReport {
	always := func(value int64) []loadgen.Weight { return []loadgen.Weight{{Value: value, Weight: 1}} }
	mix := loadgen.Mix{Heartbeats: always(2), Estimates: always(checkEstimate), BillPermill: always(checkBillPermill)}
	kind, charge := record.Refund, int64(0)
	if stream {
		mix.StreamShare = 1
		kind, charge = record.Settle, checkSettleCharge
	} else {
		mix.RefundShare = 1
	}
	var logged bytes.Buffer
	if _, err := loadgen.Run(ctx, loadgen.Config{
		Gateways: []loadgen.Gateway{&checkedGateway{Gateway: frontdoor.Gateway{Client: opts.client, Base: front}}},
		// One generation: the rate's first within the duration.
		Rate: 1000, Duration: time.Millisecond, MaxInFlight: 1,
		Workspaces: []string{workspace}, Mix: mix, Seed: opts.seed(), Log: &logged,
		OpenHeartbeat: true, EchoGranted: true, HeartbeatEvery: opts.heartbeatEvery, HeartbeatWait: 5 * time.Second,
		Boot: []byte("cell-check"), Enclaves: 1, RetryDelays: opts.retryDelays, RetryQueue: 1, CallWait: 28 * time.Second,
	}); err != nil {
		return partReport{Outcome: "not_run"}
	}
	var g loadgen.Generation
	if json.Unmarshal(logged.Bytes(), &g) != nil {
		return partReport{Outcome: ended(ctx, "not_run")}
	}
	said := partReport{
		Authorized: known(g.Authorized, string(frontdoor.Admitted), string(frontdoor.Busy), string(frontdoor.Off),
			string(frontdoor.Failed), string(frontdoor.Invalid), "error", "cancelled"),
		Streamed:   known(g.Streamed, "complete", "stopped", "refused", "cancelled"),
		Heartbeats: len(g.Heartbeats),
	}
	done := g.Terminal
	if done != nil {
		said.Terminal = known(done.Status, string(frontdoor.Won), string(frontdoor.Recorded), string(frontdoor.Settled),
			string(frontdoor.Invalid), string(frontdoor.EndpointMismatch), "lost", "dropped", "cancelled")
		said.TerminalTries = len(done.Tries)
		said.Won = known(string(done.Won), string(record.Settle), string(record.Refund), string(record.Reap), string(record.Release))
	}
	switch {
	case g.Authorized != string(frontdoor.Admitted):
		said.Outcome = ended(ctx, "authorize_failed")
	case stream && g.Streamed != "complete":
		said.Outcome = ended(ctx, "heartbeat_failed")
	case done == nil || done.Status != string(frontdoor.Won):
		said.Outcome = ended(ctx, "terminal_failed")
	case done.Won != kind:
		said.Outcome = "wrong_winner"
	case done.WonFor != charge:
		said.Outcome = "wrong_charge"
	default:
		said.OK, said.Outcome = true, "ok"
	}
	return said
}

// checkEdge asks the edge for its router's /health, which the edge passes on.
func checkEdge(ctx context.Context, edge string, client *http.Client) edgeReport {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, edge+"/health", nil)
	if err != nil {
		return edgeReport{Outcome: "not_run"}
	}
	direct := *client
	direct.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	resp, err := direct.Do(req)
	if err != nil {
		return edgeReport{Outcome: ended(ctx, "unreachable")}
	}
	defer resp.Body.Close()
	said := edgeReport{Outcome: "bad_status", Status: resp.StatusCode}
	if resp.StatusCode/100 == 3 {
		said.Outcome = "redirect"
	}
	if resp.StatusCode != http.StatusOK {
		return said
	}
	const most = 64 << 10
	body, err := io.ReadAll(io.LimitReader(resp.Body, most+1))
	members, unread := record.DecodeStrictObject(body)
	status, unsaid := record.DecodeStrictString(members["status"])
	switch {
	case err != nil || ended(ctx, "") != "":
		said.Outcome = ended(ctx, "unreachable")
	case len(body) > most || unread != nil:
		said.Outcome = "bad_json"
	case unsaid != nil || status != "ok":
		said.Outcome = "bad_body"
	default:
		said.OK, said.Outcome = true, "ok"
	}
	return said
}

// ended is why a part is bad: that the check's time was over, which its context can
// be late to say, or else what is given.
func ended(ctx context.Context, why string) string {
	deadline, timed := ctx.Deadline()
	switch {
	case errors.Is(ctx.Err(), context.Canceled):
		return "cancelled"
	case ctx.Err() != nil || timed && !time.Now().Before(deadline):
		return "timeout"
	default:
		return why
	}
}

// known is a word that a reply gave, if it is one of these. Another could be anything.
func known(word string, words ...string) string {
	if word == "" || slices.Contains(words, word) {
		return word
	}
	return "other"
}

// checkFlags holds a check's flags: the three that it needs, and no other.
func checkFlags(given []string, args int, front, edge, workspace string) error {
	for _, name := range given {
		if !slices.Contains([]string{"check", "front", "edge", "workspace"}, name) {
			return fmt.Errorf("-check does not take -%s", name)
		}
	}
	if args > 0 {
		return errors.New("-check takes flags alone")
	}
	for _, one := range [][2]string{{"front", front}, {"edge", edge}} {
		name, base := one[0], one[1]
		u, err := url.Parse(base)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" || base != u.Scheme+"://"+u.Host {
			return fmt.Errorf("-check needs one base URL as -%s", name)
		}
	}
	if workspace == "" || strings.ContainsAny(workspace, ", \t\r\n") {
		return errors.New("-check needs one -workspace")
	}
	return nil
}
