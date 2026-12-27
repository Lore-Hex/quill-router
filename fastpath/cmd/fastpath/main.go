// Command fastpath runs one process of the fast-admission spike (spike plan
// §2): an admission node's front door and owner, an auditor member, or
// both, until it is interrupted or terminated.
//
//	fastpath -roles admission -address 10.0.0.7:8080 -region us-central1 \
//	    -database projects/P/instances/I/databases/spike -project P -key key.bin
//	fastpath -roles auditor -address auditor-1 -region us-central1 \
//	    -database projects/P/instances/I/databases/spike -project P
//
// With SPANNER_EMULATOR_HOST and PUBSUB_EMULATOR_HOST set, the clients
// reach the emulators instead.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/netip"
	"os"
	"os/signal"
	"regexp"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"cloud.google.com/go/pubsub/v2"
	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/auditor"
	"github.com/Lore-Hex/quill-router/fastpath/internal/edge"
	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
	"github.com/Lore-Hex/quill-router/fastpath/internal/settlelog"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

func main() {
	os.Exit(start(os.Getenv, run))
}

// start runs the node, and is its exit code: 1, before the node does
// anything, if the environment would print its secrets (printsSecrets).
func start(getenv func(string) string, node func() error) int {
	if why := printsSecrets(getenv); why != "" {
		fmt.Fprintln(os.Stderr, "fastpath:", why)
		return 1
	}
	if err := node(); err != nil {
		fmt.Fprintln(os.Stderr, "fastpath:", err)
		return 1
	}
	return 0
}

func run() error {
	cfg := service.Defaults()
	roles := flag.String("roles", "admission", "the roles to run: admission, auditor, or both, separated by a comma")
	flag.StringVar(&cfg.Address, "address", "", "an admission node's host and port, as other nodes reach it; an auditor member's own names its row")
	flag.StringVar(&cfg.Region, "region", "", "the settle log's region")
	flag.TextVar(&cfg.RegionRange, "region-range", cfg.RegionRange,
		"the address range of the region's nodes, 10.128.0.0/20 say: the node sees the members in it alone, and does not "+
			"start unless -address is an IP address in it and a port, an auditor's too "+
			"(docs/design/fast-admission-regions.md section 5); empty sees every member")
	database := flag.String("database", "", "the spike's database: projects/P/instances/I/databases/D")
	keyPath := flag.String("key", "", "a file with the fleet's envelope key, at least 32 bytes")
	keySecret := flag.String("key-secret", "",
		"the fleet's envelope key as a Secret Manager version pinned by its number: projects/P/secrets/S/versions/N")
	acceptSecrets := flag.String("accept-key-secrets", "",
		"keys also accepted when verifying, a rotation's other key, as pinned secret versions, separated by commas; "+
			"see docs/runbooks/fastpath-key-rotation.md")
	flag.Int64Var(&cfg.Shards, "shards", cfg.Shards, "every workspace's shard count")
	project, name := logFlags(flag.CommandLine)
	flag.DurationVar(&cfg.Store.Window, "window", cfg.Store.Window, "a lease's expiry window")
	flag.DurationVar(&cfg.SpannerKeepaliveTimeout, "spanner-keepalive-timeout", cfg.SpannerKeepaliveTimeout,
		"how long a Spanner gRPC connection waits for a keepalive ping reply (also Linux TCP_USER_TIMEOUT) before closing, "+
			"with Spanner's 120s ping interval; 0 leaves the Spanner client at its defaults")
	flag.DurationVar(&cfg.SwitchAttempt, "switch-attempt", cfg.SwitchAttempt,
		"bound on the first try of the fast path's switch read, inside its 1s budget; a timeout is tried once more under the rest; 0 tries once")
	flag.DurationVar(&cfg.Store.Skew, "skew", cfg.Store.Skew, "the skew allowance for nodes' clocks")
	flag.DurationVar(&cfg.Store.PublishDeadline, "publish-deadline", cfg.Store.PublishDeadline,
		"the owner's deadline for a publish")
	flag.DurationVar(&cfg.SettleHedge, "settle-hedge", cfg.SettleHedge,
		"how long a settle log publish call may go unanswered before its batch is sent again beside it, "+
			"within the publish deadline; 0 sends each batch once")
	flag.DurationVar(&cfg.Store.MaxLife, "max-life", cfg.Store.MaxLife, "a hold's longest life")
	flag.DurationVar(&cfg.Store.Grace, "grace", cfg.Store.Grace, "the reaper's grace")
	moneyFlags(flag.CommandLine, &cfg.Store)
	flag.DurationVar(&cfg.Owner.HeartbeatEvery, "heartbeat-every", cfg.Owner.HeartbeatEvery,
		"the deadline each heartbeat's answer grants")
	flag.DurationVar(&cfg.Owner.RenewEvery, "renew-every", cfg.Owner.RenewEvery, "how often an owner renews its leases")
	flag.DurationVar(&cfg.Owner.FirstHeartbeat, "first-heartbeat", cfg.Owner.FirstHeartbeat,
		"how long a declared stream's hold waits for its first heartbeat, before the grace; 0 releases none")
	flag.DurationVar(&cfg.Owner.StreamReap.AfterAdmission, "stream-reap-after-admission",
		cfg.Owner.StreamReap.AfterAdmission,
		"a stream's hold is reaped no sooner than its admission plus this (the control plane's reservation life)")
	flag.DurationVar(&cfg.Owner.StreamReap.AfterHeartbeat, "stream-reap-after-heartbeat",
		cfg.Owner.StreamReap.AfterHeartbeat,
		"a stream's hold is reaped no sooner than its last accepted heartbeat plus this (the control plane's renewal)")
	flag.Var(&cfg.Owner.StarvedLeases, "starved-leases",
		"what an owner does with a shard's leases when a request none has room for meets a top-up the store refused "+
			"for the floor or the allowance (docs/design/billing-503-reduction-2026-11.md): off, log (the default, "+
			"shadow), or close, which stops them admitting so their next checkpoint returns their free room")
	flag.DurationVar(&cfg.HandOff, "hand-off", cfg.HandOff,
		"how long a stopping node's owner has to hand its leases off; 0 hands none off")
	flag.DurationVar(&cfg.ClockOffset, "clock-offset", cfg.ClockOffset,
		"added to the owner's clock readings, to inject an owner's clock error; 0 for a true clock")
	flag.StringVar(&cfg.Edge.Address, "edge-address", "",
		"where the edge listens for the enclave's control-plane calls (docs/design/fast-admission-enclave-direct.md, E1); "+
			"empty runs none")
	flag.StringVar(&cfg.Edge.Upstream, "edge-upstream", "", "the control plane's internal surface the edge passes calls to, a URL with no path")
	edgeTokenSecret := flag.String("edge-token-secret", "",
		"the internal service token the enclave sends, as a Secret Manager version pinned by its number")
	flag.DurationVar(&cfg.Edge.BootWait, "edge-boot-wait", cfg.Edge.BootWait, "how long the edge's boot read may take before its verdict is unread")
	flag.DurationVar(&cfg.Edge.BootAttempt, "edge-boot-attempt", cfg.Edge.BootAttempt,
		"bound on the first try of the edge's boot read, inside -edge-boot-wait; a timeout is tried once more under the rest; 0 tries once")
	flag.StringVar(&cfg.Edge.SnapshotURL, "edge-snapshot-url", "",
		"the routing snapshot the edge polls on its upstream, GET /internal/fastpath/routing-snapshot "+
			"(docs/design/routing-snapshot-v1.md, E2); empty polls none")
	flag.StringVar(&cfg.Edge.SnapshotPublicKey, "edge-snapshot-public-key", "",
		"the routing snapshot manifest key's Ed25519 public key, unpadded base64url, or a rotation's two separated "+
			"by a comma; never the test key")
	flag.StringVar(&cfg.Edge.SnapshotKid, "edge-snapshot-kid", "",
		"the routing snapshot manifest key's kid, or a rotation's two in the public keys' order")
	flag.StringVar(&cfg.Edge.SnapshotPlane, "edge-snapshot-plane", "",
		"the plane the routing snapshot is signed for, as cloud/region (gcp/us-central1)")
	flag.StringVar(&cfg.Edge.PolicyURL, "edge-policy-url", "",
		"the signed edge policy the edge polls on its upstream, GET /internal/fastpath/edge-policy "+
			"(docs/design/fast-admission-e2-decide.md section 4), verified with the routing snapshot's public key, kid "+
			"and plane; empty polls none")
	flag.BoolVar(&cfg.Edge.Shadow, "edge-shadow", false,
		"compare Go's answer from the routing snapshot with Python's on each authorize the edge passes on, "+
			"logging counts alone; Python still decides")
	flag.BoolVar(&cfg.Edge.DecideShadow, "edge-decide-shadow", false,
		"run the edge's decide pipeline over each authorize it passes on and compare the whole answer, and sampled "+
			"rows, with Python's (docs/design/fast-admission-e2-decide.md section 11), logging counts alone; needs "+
			"-edge-snapshot-url and -edge-policy-url; Python still decides")
	flag.BoolVar(&cfg.Edge.Decide, "edge-decide", false,
		"answer the authorizes the edge decides itself: admit through the node's front door, insert the rows and "+
			"answer (docs/design/fast-admission-e2-decide.md section 1), for the workspaces the decide table names; "+
			"needs -edge-snapshot-url and -edge-policy-url; every other request still passes to Python")
	flag.DurationVar(&cfg.Edge.DecideCacheWait, "edge-decide-cache-wait", 0,
		"how long the decide path waits for the strong read of a key or credit entry its cache holds cold or stale "+
			"before it passes the request as cache.key (docs/design/fast-admission-e2-decide.md decision 2), at most "+
			"250ms; needs -edge-decide; 0 waits for none")
	flag.BoolVar(&cfg.FleetAudit, "fleet-audit", false,
		"audit every workspace the switch names, an hour a pass, while this node owns the ring key fleet-audit "+
			"(docs/design/fast-admission-widening.md section 7); needs -roles admission; off audits nothing")
	flag.BoolVar(&cfg.CompareRecords, "compare-records", cfg.CompareRecords,
		"compare settled full records with Python's rows, writing nothing, while this node owns the ring key "+
			"record-compare (docs/design/fast-admission-terminals.md section 8, step 7); a process without "+
			"-roles admission compares nothing")
	flag.BoolVar(&cfg.WriteSettles, "write-settles", false,
		"write the rows of the leased settles whose authorization is marked, with the pending work "+
			"(docs/design/fast-admission-terminals.md section 8, step 8); needs -roles auditor and the envelope key; "+
			"off leaves every settle's to Python, and is right only while no open authorization is marked")
	flag.IntVar(&cfg.Pending.Workers, "pending-workers", auditor.DefaultPendingWorkers,
		"how many leases' pending work the auditor works at once, 1 to 64")
	flag.IntVar(&cfg.MaxOutstanding, "max-outstanding", cfg.MaxOutstanding,
		"how many messages each of the auditor's subscriptions has out at once, 1 to 10000")
	debugAddress := flag.String("debug-address", service.DebugAddress,
		"where the goroutine dump is served, GET /debug/goroutines (docs/runbooks/fastpath-alerts.md): a loopback IP address "+
			"and port only; empty serves none")
	flag.DurationVar(&edge.DefaultAsyncTicketTimeout, "async-ticket-timeout", 250*time.Millisecond,
		"the deadline for Python's sign-only ticket call")
	flag.DurationVar(&edge.DefaultAsyncTicketGrace, "async-ticket-grace", 40*time.Millisecond,
		"the maximum wait for a ticket after a durable commit, within the decide budget")
	flag.Parse()

	if err := parsed(flag.Args(), cfg); err != nil {
		return err
	}
	switch *roles {
	case "admission":
		cfg.Admission = true
	case "auditor":
		cfg.Auditor = true
	case "admission,auditor", "auditor,admission":
		cfg.Admission, cfg.Auditor = true, true
	default:
		return fmt.Errorf("-roles %q: admission, auditor, or both", *roles)
	}
	if *database == "" || *project == "" {
		return errors.New("-database and -project")
	}
	if err := name(&cfg); err != nil {
		return err
	}
	// From here to service.Run the process reads its secrets and makes its
	// clients, before the service's own watchdogs run: one of those stalled
	// would leave the node down with no exit for systemd to restart. The
	// watch stays armed through a start that fails here, so writing its
	// error to a blocked stderr cannot hold the process either. A flag
	// refused above is not watched: it fails the same way on every start,
	// so a restart would not bring the node back, and a stderr that blocks
	// holds the running service's every log line as much as the start's.
	reads := 0
	for _, name := range append(strings.Split(*acceptSecrets, ","), *keySecret, *edgeTokenSecret) {
		if name != "" {
			reads++
		}
	}
	unwatch := armStartWatch(startBudget(reads), os.Exit)
	var err error
	if cfg.Key, cfg.AcceptKeys, err = keysOf(context.Background(), *keyPath, *keySecret, *acceptSecrets); err != nil {
		return err
	}
	if (cfg.Edge.Address == "") != (*edgeTokenSecret == "") {
		return errors.New("-edge-address and -edge-token-secret go together")
	}
	if *edgeTokenSecret != "" {
		// The token's bytes as the secret holds them: Python compares its
		// own copy of the same secret byte for byte.
		token, err := readSecret(context.Background(), *edgeTokenSecret)
		if err != nil {
			return err
		}
		cfg.Edge.Token = string(token)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if *debugAddress != "" {
		// A dump that cannot listen, its port taken, leaves the node running
		// without it; an address off the loopback interface is refused.
		ln, err := service.ListenDebug(*debugAddress)
		switch {
		case errors.Is(err, service.ErrNotLoopback):
			return err
		case err != nil:
			fmt.Fprintln(os.Stderr, "fastpath: the goroutine dump does not listen:", err)
		default:
			defer service.ServeDebug(ln)()
		}
	}
	// SIGUSR1 marks the node leaving, as a deploy does before it stops it.
	usr1 := make(chan os.Signal, 1)
	signal.Notify(usr1, syscall.SIGUSR1)
	defer signal.Stop(usr1)
	leave := make(chan struct{})
	go func() {
		select {
		case <-usr1:
			close(leave)
		case <-ctx.Done():
		}
	}()
	cfg.Leave = leave
	// A failed process exits within service.FailStop, so that systemd
	// starts it again, though a part of it is wedged.
	cfg.Exit = os.Exit
	sp, err := newSpannerClient(ctx, *database, spannerOptions(cfg.SpannerKeepaliveTimeout)...)
	if err != nil {
		return err
	}
	defer sp.Close()
	ps, err := pubsub.NewClient(ctx, *project, service.PubSubOptions(cfg.Region)...)
	if err != nil {
		return err
	}
	defer ps.Close()
	if !unwatch() {
		return errors.New("the start stalled before its parts began")
	}
	began := time.Now()
	err = service.Run(ctx, cfg, service.Clients{Spanner: sp, PubSub: ps})
	fmt.Fprintf(os.Stderr, "fastpath: stopped after %v\n", time.Since(began).Round(time.Second))
	return err
}

// logFlags declares the settle log's project and names on fs. It returns the
// project, and what gives a configuration the names once fs is parsed.
func logFlags(fs *flag.FlagSet) (*string, func(cfg *service.Config) error) {
	project := fs.String("project", "", "the Pub/Sub project")
	topics := fs.String("topics", "", "the settle log's topic and the record topic; empty is the region's own (settlelog.Names)")
	subs := fs.String("subscriptions", "",
		"the auditor's subscriptions to the two topics; empty is the region's own (settlelog.Names)")
	return project, func(cfg *service.Config) error { return nameLogs(cfg, *project, *topics, *subs) }
}

// pubsubName is the name of a topic or a subscription, without its project. One
// that begins with "goog" is Google's own.
var pubsubName = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9._~+%-]{2,254}$`)

// nameLogs gives cfg its topics and subscriptions: the region's own, or the
// two that topics or subs names. A node that is told its region's range has
// other regions beside it, and opens no log but its own region's: another's
// auditors book nothing of its leases.
func nameLogs(cfg *service.Config, project, topics, subs string) error {
	topicNames, subNames := settlelog.Names(cfg.Region)
	ownTopics, ownSubs := topicNames, subNames
	if topics != "" {
		topicNames = strings.Split(topics, ",")
	}
	if subs != "" {
		subNames = strings.Split(subs, ",")
	}
	if len(topicNames) != 2 || len(subNames) != 2 {
		return errors.New("-topics and -subscriptions name two each")
	}
	for _, name := range slices.Concat(topicNames, subNames) {
		if !pubsubName.MatchString(name) || strings.HasPrefix(name, "goog") {
			return fmt.Errorf("-topics and -subscriptions: %q is no name that Pub/Sub takes", name)
		}
	}
	if cfg.RegionRange != (netip.Prefix{}) && !(slices.Equal(topicNames, ownTopics) && slices.Equal(subNames, ownSubs)) {
		return fmt.Errorf("with -region-range the topics and subscriptions are region %s's own: %s and %s",
			cfg.Region, strings.Join(ownTopics, ","), strings.Join(ownSubs, ","))
	}
	cfg.SettleTopic = "projects/" + project + "/topics/" + topicNames[0]
	cfg.RecordTopic = "projects/" + project + "/topics/" + topicNames[1]
	cfg.SettleSubscription = "projects/" + project + "/subscriptions/" + subNames[0]
	cfg.RecordSubscription = "projects/" + project + "/subscriptions/" + subNames[1]
	return nil
}

// moneyFlags declares the store's money settings on fs
// (docs/design/fast-admission-widening.md, (b)), each defaulting to cfg's,
// today's values; service.CheckMoney holds them to their bounds once
// parsed. The node's startup script passes each only when the instance's
// metadata names it.
func moneyFlags(fs *flag.FlagSet, cfg *store.Config) {
	fs.Var(service.Money{P: &cfg.RequiredTier}, "required-tier", "the trust tier leases need, 0 to 3")
	fs.Var(service.Money{P: &cfg.Allowance}, "allowance",
		"a tier-3 workspace's most exposure in leases, across its regions and shards, in microdollars: at least "+
			"the owner's largest top-up, at most 1 << 50")
	fs.Var(service.Money{P: &cfg.AllowanceTier2}, "allowance-tier2",
		"a tier-2 workspace's most exposure in leases, in microdollars: 0, no lease, or at least the owner's "+
			"largest top-up, at most -allowance")
	fs.Var(service.Money{P: &cfg.AllowanceTier1}, "allowance-tier1",
		"a tier-1 workspace's most exposure in leases, in microdollars: 0, no lease, or at least the owner's "+
			"largest top-up, at most -allowance-tier2")
	fs.Var(service.Money{P: &cfg.Floor}, "floor",
		"the headroom a grant leaves the workspace outside leases, in microdollars: 0, or 1000000 to 1 << 50")
}

// parsed holds the parsed command line to what the node runs with: no
// argument left over, since the flag parser stops at the first one and
// would silently drop every flag after it (the startup script passes the
// money flags last), and the money settings within their bounds.
func parsed(args []string, cfg service.Config) error {
	if len(args) != 0 {
		return fmt.Errorf("arguments %q after the flags: every setting is a flag, and the parser stops at the first", args)
	}
	if err := service.CheckMoney(cfg); err != nil {
		return err
	}
	if err := service.CheckSpanner(cfg); err != nil {
		return err
	}
	if err := service.CheckRange(cfg); err != nil {
		return err
	}
	if n := cfg.Pending.Workers; n < 1 || n > 64 {
		return fmt.Errorf("-pending-workers is 1 to 64, not %d", n)
	}
	if n := cfg.MaxOutstanding; n < 1 || n > 10000 {
		return fmt.Errorf("-max-outstanding is 1 to 10000, not %d", n)
	}
	return nil
}

// newSpannerClient and spannerOptions make the node's Spanner client; tests
// replace them to check the exact options passed to spanner.NewClient.
var (
	newSpannerClient = spanner.NewClient
	spannerOptions   = service.SpannerOptions
)

// startBudget is how long the start before service.Run may take: each of
// its secret reads up to its deadline, one after another, and then
// service.StartStall for the clients' construction, so a start whose every
// read nearly runs out still reaches the service.
func startBudget(reads int) time.Duration {
	return time.Duration(reads)*secretDeadline + service.StartStall
}

// watchLog is where the watch says why it exits; a test's writer that
// never returns stands in for a stderr that blocks.
var watchLog io.Writer = os.Stderr

// armStartWatch is startWatch; a test that ends run before the watch is
// disarmed replaces it, so that no watch outlives the test.
var armStartWatch = startWatch

// startWatch exits the process with code 1 unless the stop it returns is
// called within d. Its line is written at most a second before the exit,
// so a blocked stderr cannot hold the exit back. stop reports whether it
// disarmed the watch in time; once the watch has fired, stop waits for the
// exit, which in the process never returns, so nothing after a late stop
// runs. Every call of stop after the first answers as the first.
func startWatch(d time.Duration, exit func(int)) (stop func() bool) {
	fired, w := make(chan struct{}), watchLog
	t := time.AfterFunc(d, func() {
		defer close(fired)
		logged := make(chan struct{})
		go func() {
			fmt.Fprintf(w, "fastpath: the start stalled before its parts began, after %v; exiting\n", d)
			close(logged)
		}()
		select {
		case <-logged:
		case <-time.After(time.Second):
		}
		exit(1)
	})
	return sync.OnceValue(func() bool {
		if t.Stop() {
			return true
		}
		<-fired
		return false
	})
}
