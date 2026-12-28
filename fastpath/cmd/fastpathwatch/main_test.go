package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/service"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
	"github.com/Lore-Hex/quill-router/fastpath/internal/watch"
)

var (
	emulator *storetest.Emulator
	skipped  string
	shared   *spanner.Client
)

func TestMain(m *testing.M) {
	ctx := context.Background()
	var err error
	if emulator, skipped, err = storetest.Start(ctx); err != nil {
		fmt.Fprintln(os.Stderr, "fastpathwatch tests:", err)
		os.Exit(1)
	}
	if emulator != nil {
		if shared, err = emulator.Database(ctx, "spike", nil); err != nil {
			fmt.Fprintln(os.Stderr, "fastpathwatch tests:", err)
			_ = emulator.Close(ctx)
			os.Exit(1)
		}
	}
	code := m.Run()
	if emulator != nil {
		shared.Close()
		if err := emulator.Close(ctx); err != nil {
			fmt.Fprintln(os.Stderr, "fastpathwatch tests: deleting the emulator's instance:", err)
			code = 1
		}
	}
	os.Exit(code)
}

// sources are fixed readings.
type sources struct{ cpu float64 }

func (s sources) SpannerCPU(context.Context) (float64, error)              { return s.cpu, nil }
func (s sources) Subscriptions() []string                                  { return []string{"auditor"} }
func (s sources) Undelivered(context.Context, string) (int64, error)       { return 0, nil }
func (s sources) OldestAge(context.Context, string) (time.Duration, error) { return 0, nil }
func (s sources) Pending(context.Context) ([]string, error)                { return nil, nil }
func (s sources) Booked(context.Context) (int64, error)                    { return 0, nil }

var flags = []string{"-database", "d", "-project", "p", "-instance", "i", "-subscriptions", "auditor",
	"-max-cpu", "0.35", "-every", "10ms", "-stop-wait", "2m"}

// guard is a real time that no passing test comes near.
const guard = 2 * time.Minute

// ends is run, which must end by itself, whatever the watch does or does not
// look at. Past guard the test fails; its loads run only while a file of the
// test's is there, and so end with it.
func ends(t *testing.T, ctx context.Context, args []string, out io.Writer, d deps) (code int, err error) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		defer close(done)
		code, err = run(ctx, args, out, d)
	}()
	select {
	case <-done:
	case <-time.After(guard):
		t.Fatal("the command did not end")
	}
	return code, err
}

// stepping is d on a clock that moves by 20 seconds each time it is read: a
// load that will not stop has its 90 seconds in five readings.
func stepping(d deps) deps {
	var readings atomic.Int64
	began := time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)
	d.clock = func() time.Time { return began.Add(time.Duration(readings.Add(1)) * 20 * time.Second) }
	return d
}

// endAtLook is a source that ends the watch as its nth look begins. It answers
// once the look's own context has ended, which takes a goroutine of its own
// for a context that is not the standard library's.
type endAtLook struct {
	sources
	n     int
	end   func()
	looks atomic.Int32
}

func (a *endAtLook) SpannerCPU(ctx context.Context) (float64, error) {
	if int(a.looks.Add(1)) == a.n {
		a.end()
		<-ctx.Done()
	}
	return a.sources.SpannerCPU(ctx)
}

// onSight is a source that does a thing at each look that finds file there.
type onSight struct {
	sources
	file string
	do   func()
}

func (o onSight) SpannerCPU(ctx context.Context) (float64, error) {
	if _, err := os.Stat(o.file); err == nil {
		o.do()
	}
	return o.sources.SpannerCPU(ctx)
}

// stage is a workspace enabled for the fast path with an open lease, and
// the command's deps on the shared database with src as its readings.
func stage(t *testing.T, src watch.Sources) (string, store.LeaseRef, deps) {
	t.Helper()
	if shared == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	s, err := store.New(shared, service.Defaults().Store)
	if err != nil {
		t.Fatal(err)
	}
	ws := storetest.UniqueID("ws")
	if _, err := shared.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), storetest.Member("node-a", 1), spanner.InsertMap("tr_credit_balance",
		map[string]any{"workspace_id": ws, "shard": int64(0), "total_credits": int64(10_000), "trust_tier": int64(3)})}); err != nil {
		t.Fatal(err)
	}
	req := store.GrantRequest{Workspace: ws, LeaseID: store.NewLeaseID(), Region: "us-central1",
		Owner: store.Owner{Node: "node-a", Epoch: 1}, Amount: 100}
	if got, err := s.Grant(ctx, req); err != nil || got.Refused != "" {
		t.Fatalf("the grant: %+v %v", got, err)
	}
	d := production
	d.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		return src, s, func() {}, nil
	}
	return ws, store.LeaseRef{Workspace: ws, LeaseID: req.LeaseID}, d
}

// load is a process standing for the load generator, ready to be told to
// stop. Once told, it runs on, as a run ending does, until mayExit is called;
// it is reaped as it exits.
func load(t *testing.T) (cmd *exec.Cmd, exited chan struct{}, mayExit func()) {
	t.Helper()
	running := filepath.Join(t.TempDir(), "running")
	if err := os.WriteFile(running, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	cmd = exec.Command("sh", "-c",
		`trap 'while [ -e "$0" ]; do sleep 0.05; done; exit 0' TERM; echo; while :; do sleep 0.1; done`, running)
	ready, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	if _, err := io.ReadFull(ready, make([]byte, 1)); err != nil {
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
		t.Fatal(err)
	}
	exited = make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(exited)
	}()
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		<-exited
	})
	return cmd, exited, func() { _ = os.Remove(running) }
}

// TestAStagePastACeilingIsStopped: a look past a ceiling stops the load
// generator, which exits, and only then turns the workspace off, revoking
// its lease; the command says why and exits 3.
func TestAStagePastACeilingIsStopped(t *testing.T) {
	ws, ref, d := stage(t, sources{cpu: 0.5})
	cmd, _, mayExit := load(t)
	term, alive := d.term, d.alive
	d.term = func(pid int) error {
		stillOn(t, ws, "before the load generator was told to stop")
		return term(pid)
	}
	waited := 0
	d.alive = func(pid int) bool {
		a := alive(pid)
		if a {
			waited++
			stillOn(t, ws, "while the load generator still ran")
			if waited == 2 {
				mayExit()
			}
		}
		return a
	}
	var out bytes.Buffer
	code, err := ends(t, context.Background(), append(flags, "-workspace", ws, "-stop-pid", fmt.Sprint(cmd.Process.Pid)),
		&out, d)
	if code != stopped || err != nil {
		t.Fatalf("exit %d, %v", code, err)
	}
	if alive(cmd.Process.Pid) {
		t.Fatal("the load generator is still running")
	}
	var answer map[string]any
	if err := json.Unmarshal(out.Bytes(), &answer); err != nil {
		t.Fatalf("%q: %v", out.String(), err)
	}
	why, _ := json.Marshal(answer["why"])
	if !strings.Contains(string(why), "CPU") || answer["load"] != "exited" || answer["revoked_leases"] != float64(1) {
		t.Fatalf("the answer: %v", answer)
	}
	if enabled(t, ws) {
		t.Fatal("the workspace is still enabled after the stop")
	}
	if waited < 2 {
		t.Fatalf("the load generator was seen to run %d times as it exited", waited)
	}
	s, _ := store.New(shared, service.Defaults().Store)
	if l, _, err := s.ReadLease(context.Background(), ref); err != nil || !l.Revoked {
		t.Fatalf("the lease after the stop: %+v %v", l, err)
	}
}

// switchedOn says whether the switch enables the workspace.
func switchedOn(ws string) (bool, error) {
	s, err := store.New(shared, service.Defaults().Store)
	if err != nil {
		return false, err
	}
	on, _, err := s.EnabledWorkspaces(context.Background())
	return on[ws], err
}

// enabled is switchedOn for the test's own goroutine.
func enabled(t *testing.T, ws string) bool {
	t.Helper()
	on, err := switchedOn(ws)
	if err != nil {
		t.Fatal(err)
	}
	return on
}

// stillOn is for a hook, which runs on the command's goroutine: the test
// fails, and goes on, if the workspace is not enabled as the hook is called.
func stillOn(t *testing.T, ws, when string) {
	t.Helper()
	if on, err := switchedOn(ws); err != nil || !on {
		t.Errorf("%s: the workspace enabled %v, %v", when, on, err)
	}
}

// pastDeadline is a context whose deadline has passed once now is closed.
type pastDeadline struct {
	context.Context
	now chan struct{}
}

func (c pastDeadline) Done() <-chan struct{} { return c.now }

func (c pastDeadline) Err() error {
	select {
	case <-c.now:
		return context.DeadlineExceeded
	default:
		return nil
	}
}

// TestAWatchStoppedFirstStopsNothing: a watch whose own context ends, told to
// or at its deadline, before any look is past a ceiling exits 0, the load and
// the workspace as they were.
func TestAWatchStoppedFirstStopsNothing(t *testing.T) {
	cancelled, cancel := context.WithCancel(context.Background())
	defer cancel()
	late := pastDeadline{context.Background(), make(chan struct{})}
	for _, c := range []struct {
		name string
		ctx  context.Context
		end  func()
	}{{"cancelled", cancelled, cancel}, {"past its deadline", late, func() { close(late.now) }}} {
		t.Run(c.name, func(t *testing.T) {
			src := &endAtLook{sources: sources{cpu: 0.1}, n: 3, end: c.end}
			ws, _, d := stage(t, src)
			term := d.term
			d.term = func(pid int) error {
				t.Error("the load generator was told to stop")
				return term(pid)
			}
			cmd, exited, _ := load(t)
			code, err := ends(t, c.ctx, append(slices.Clone(flags), "-workspace", ws, "-stop-pid", fmt.Sprint(cmd.Process.Pid)),
				&bytes.Buffer{}, d)
			if looks := src.looks.Load(); code != 0 || err != nil || looks != 3 {
				t.Fatalf("exit %d, %v after %d looks", code, err, looks)
			}
			select {
			case <-exited:
				t.Fatal("the load generator was stopped")
			default:
			}
			if !enabled(t, ws) {
				t.Fatal("the workspace was turned off")
			}
		})
	}
}

// TestALoadThatWillNotStopStillLosesItsWorkspace: a load generator still
// running after it was told to stop, and its wait, is said to be; the
// workspace is turned off all the same.
func TestALoadThatWillNotStopStillLosesItsWorkspace(t *testing.T) {
	ws, _, d := stage(t, sources{cpu: 0.5})
	asked := 0
	d.term = func(int) error { return nil }
	d.alive = func(int) bool { asked++; return true }
	var out bytes.Buffer
	code, err := ends(t, context.Background(), append(flags, "-workspace", ws, "-stop-pid", "4242", "-stop-wait", "90s"),
		&out, stepping(d))
	if code != stopped || err != nil || asked != 4 || !strings.Contains(out.String(), "still running 1m30s after") {
		t.Fatalf("exit %d, %v, looked for %d times: %s", code, err, asked, out.String())
	}
	if enabled(t, ws) {
		t.Fatal("the workspace is still enabled")
	}
}

// TestALoadIsLookedForTenTimesASecond: a load told to stop is looked for at
// once and then every 100 ms, so the wait ends within that of its exit, and at
// the end of its grace when it does not exit.
func TestALoadIsLookedForTenTimesASecond(t *testing.T) {
	for _, c := range []struct {
		exits, grace, took time.Duration
		says               string
	}{
		{0, 5 * time.Second, 0, "exited"},
		{250 * time.Millisecond, 5 * time.Second, 300 * time.Millisecond, "exited"},
		{time.Second, 5 * time.Second, time.Second, "exited"},
		{time.Hour, 350 * time.Millisecond, 400 * time.Millisecond, "still running 350ms after it was told to stop"},
	} {
		bubble.Test(t, func(t *testing.T) {
			began, told := time.Now(), 0
			var looks, want []time.Duration
			for at := time.Duration(0); at <= min(c.took, c.grace); at += 100 * time.Millisecond {
				want = append(want, at)
			}
			d := deps{clock: time.Now, term: func(pid int) error { told = pid; return nil }, alive: func(int) bool {
				if looks = append(looks, time.Since(began)); len(looks) > len(want) {
					t.Fatalf("looked for at %v, want %v", looks, want)
				}
				return time.Since(began) < c.exits
			}}
			says := stopLoad(d, 4242, c.grace)
			took := time.Since(began)
			if says != c.says || took != c.took || told != 4242 || !slices.Equal(looks, want) {
				t.Errorf("a load that exits after %v: %q after %v, looked for at %v; want %q after %v, at %v",
					c.exits, says, took, looks, c.says, c.took, want)
			}
		})
	}
}

// TestTheCommandRefusesWhatItCannotDo: each flag it needs missing, no
// ceiling, a window under a minute, and arguments past the flags are each
// exit 2, and none opens anything.
func TestTheCommandRefusesWhatItCannotDo(t *testing.T) {
	d := production
	d.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		t.Fatal("opened")
		return nil, nil, nil, nil
	}
	full := append(slices.Clone(flags), "-workspace", "ws")
	with := func(more ...string) []string { return append(slices.Clone(full), more...) }
	cases := [][]string{with("extra"), with("-window", "30s"), with("-fresh", "11m"), with("-fresh", "0s"),
		with("-max-cpu", "NaN"), with("-max-cpu", "-0.1"), with("-max-cpu", "0", "-max-overdue", "1"), with("-fresh", "1m"),
		with("-every", "0s"), with("-timeout", "0s"), with("-misses", "0"),
		with("-every", "10m", "-window", "5m"), with("-timeout", "10m"), with("-misses", "10", "-window", "5m"),
		with("-every", "10s", "-timeout", "10s", "-fresh", "2m", "-window", "2m30s"),
		{"-database", "d", "-project", "p", "-instance", "i", "-subscriptions", "a", "-workspace", "ws"}}
	for _, name := range []string{"-database", "-project", "-instance", "-subscriptions", "-workspace"} {
		var without []string
		for i := 0; i < len(full); i += 2 {
			if full[i] != name {
				without = append(without, full[i], full[i+1])
			}
		}
		cases = append(cases, without)
	}
	for _, args := range cases {
		if code, err := run(context.Background(), args, &bytes.Buffer{}, d); code != 2 || err == nil {
			t.Errorf("%q: exit %d, %v", args, code, err)
		}
	}
}

// TestTheWorkspaceIsTurnedOffThoughTheWatchIsStopping: the watch's own
// context ending as it stops the load, or the load not told to stop at
// all, still leaves the workspace turned off.
func TestTheWorkspaceIsTurnedOffThoughTheWatchIsStopping(t *testing.T) {
	for _, failTerm := range []bool{false, true} {
		ws, _, d := stage(t, sources{cpu: 0.5})
		ctx, cancel := context.WithCancel(context.Background())
		d.term = func(int) error {
			cancel()
			if failTerm {
				return fmt.Errorf("no such process")
			}
			return nil
		}
		d.alive = func(int) bool { return false }
		var out bytes.Buffer
		code, err := ends(t, ctx, append(slices.Clone(flags), "-workspace", ws, "-stop-pid", "4242"), &out, d)
		if code != stopped || err != nil {
			t.Fatalf("SIGTERM failing %v: exit %d, %v: %s", failTerm, code, err, out.String())
		}
		if failTerm != strings.Contains(out.String(), "not told to stop") {
			t.Fatalf("SIGTERM failing %v: %s", failTerm, out.String())
		}
		if enabled(t, ws) {
			t.Fatalf("SIGTERM failing %v: the workspace is still enabled", failTerm)
		}
	}
}

// cancelling are readings whose first read of the bookings is the moment
// the watch is itself stopped.
type cancelling struct {
	sources
	cancel func()
}

func (c cancelling) Booked(ctx context.Context) (int64, error) {
	c.cancel()
	<-ctx.Done()
	return 0, ctx.Err()
}

// TestAWatchStoppedAsItBeginsExitsZero: stopped while it reads what the
// stage has booked, as it begins, the watch exits 0, having stopped
// nothing, as the runbook says.
func TestAWatchStoppedAsItBeginsExitsZero(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	ws, _, d := stage(t, cancelling{sources{cpu: 0.5}, cancel})
	code, err := ends(t, ctx, append(slices.Clone(flags), "-workspace", ws), &bytes.Buffer{}, d)
	if code != 0 || err != nil {
		t.Fatalf("exit %d, %v", code, err)
	}
	if !enabled(t, ws) {
		t.Fatal("the workspace was turned off")
	}
}

// TestTheWindowCoversTheLooks: looks that answer are at most -misses looks
// apart, a look at most the larger of -every and -timeout after the last,
// and a sample shows up to Monitoring's reporting delay late, or -fresh if
// that is longer; a window of exactly that is taken, a second less refused,
// so no sample falls between the looks.
func TestTheWindowCoversTheLooks(t *testing.T) {
	opened := errors.New("not opened")
	d := production
	d.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		return nil, nil, nil, opened
	}
	base := []string{"-database", "d", "-project", "p", "-instance", "i", "-subscriptions", "a", "-workspace", "ws",
		"-max-cpu", "0.5", "-every", "1m", "-timeout", "30s", "-misses", "2"}
	for _, c := range []struct{ fresh, exact, short string }{{"4m", "6m", "5m59s"}, {"2m", "5m", "4m59s"}, {"", "7m", "6m59s"}} {
		// No -fresh: the default, five minutes.
		with := func(window string) []string {
			args := slices.Clone(base)
			if c.fresh != "" {
				args = append(args, "-fresh", c.fresh)
			}
			return append(args, "-window", window)
		}
		if code, err := run(context.Background(), with(c.exact), &bytes.Buffer{}, d); code != 1 || !errors.Is(err, opened) {
			t.Fatalf("-fresh %s: a window of exactly two looks and the delay: exit %d, %v", c.fresh, code, err)
		}
		if code, err := run(context.Background(), with(c.short), &bytes.Buffer{}, d); code != 2 || err == nil ||
			!strings.Contains(err.Error(), "-window") {
			t.Fatalf("-fresh %s: a window a second short: exit %d, %v", c.fresh, code, err)
		}
	}
}

// TestAWatchStoppedAsItOpensExitsZero: stopped while it opens its clients,
// the watch exits 0, having stopped nothing; opening that fails on its own
// exits 1.
func TestAWatchStoppedAsItOpensExitsZero(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	d := production
	d.open = func(ctx context.Context, _ target) (watch.Sources, *store.Store, func(), error) {
		cancel()
		return nil, nil, nil, ctx.Err()
	}
	args := append(slices.Clone(flags), "-workspace", "ws")
	if code, err := run(ctx, args, &bytes.Buffer{}, d); code != 0 || err != nil {
		t.Fatalf("stopped as it opens: exit %d, %v", code, err)
	}
	d.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		return nil, nil, nil, errors.New("no database")
	}
	if code, err := run(context.Background(), args, &bytes.Buffer{}, d); code != 1 || err == nil {
		t.Fatalf("opening that fails: exit %d, %v", code, err)
	}
}

// TestARunStartsTheLoadOnceTheWatchSeesAndEndsWithIt: with -run, the load
// starts only after the watch's first look, is stopped past a ceiling with
// the workspace turned off after it, and when it ends on its own the watch
// ends too, exiting as the load did; a watch that cannot see never starts
// it.
func TestARunStartsTheLoadOnceTheWatchSeesAndEndsWithIt(t *testing.T) {
	ws, _, d := stage(t, sources{cpu: 0.1})
	marker := filepath.Join(t.TempDir(), "started")
	// Each load that does not end at once runs while this file is there.
	running := filepath.Join(t.TempDir(), "running")
	if err := os.WriteFile(running, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	// The load ends on its own, after looks at it: exit 0, the workspace left on.
	unwatched := filepath.Join(filepath.Dir(running), "unwatched")
	if err := os.WriteFile(unwatched, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	calm := d
	calm.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		_, s, closeAll, _ := d.open(context.Background(), target{})
		var looks atomic.Int32 // A look given up on may still be at it as the next begins.
		return onSight{sources{cpu: 0.1}, marker, func() {
			if looks.Add(1) == 2 {
				if err := os.Remove(unwatched); err != nil {
					t.Error(err)
				}
			}
		}}, s, closeAll, nil
	}
	code, err := ends(t, context.Background(), append(flags, "-workspace", ws, "-run", "sh", "-c",
		"touch "+marker+"; while [ -e "+unwatched+" ]; do sleep 0.05; done; exit 0"), &bytes.Buffer{}, calm)
	if code != 0 || err != nil {
		t.Fatalf("a load that ended: exit %d, %v", code, err)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatal("the load never started")
	}
	if !enabled(t, ws) {
		t.Fatal("the workspace was turned off by a load that ended")
	}
	// The load fails: exit 1, naming it.
	if code, err := ends(t, context.Background(), append(flags, "-workspace", ws, "-run", "sh", "-c", "exit 7"),
		&bytes.Buffer{}, d); code != 1 || err == nil || !strings.Contains(err.Error(), "exit status 7") {
		t.Fatalf("a load that failed: exit %d, %v", code, err)
	}
	// A ceiling passed once the load runs: the load is told to stop, exits,
	// and the workspace is turned off after it.
	// The CPU runs hot once the load says its trap is set. Told to stop, the
	// load runs on until it has been seen to run twice, and the workspace with
	// it.
	ready, held := filepath.Join(t.TempDir(), "ready"), filepath.Join(t.TempDir(), "held")
	if err := os.WriteFile(held, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	hot, seen := d, 0
	hot.alive = func(pid int) bool {
		a := d.alive(pid)
		if a {
			stillOn(t, ws, "while its load still ran")
			if seen++; seen == 2 {
				_ = os.Remove(held)
			}
		}
		return a
	}
	hot.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		_, s, closeAll, _ := d.open(context.Background(), target{})
		return &warming{cool: 1, armed: ready}, s, closeAll, nil
	}
	var out bytes.Buffer
	code, err = ends(t, context.Background(), append(flags, "-workspace", ws, "-run", "sh", "-c",
		"trap 'while [ -e "+held+" ]; do sleep 0.05; done; exit 0' TERM; touch "+ready+"; while [ -e "+running+" ]; do sleep 0.1; done"), &out, hot)
	if code != stopped || err != nil {
		t.Fatalf("a load stopped past a ceiling: exit %d, %v %s", code, err, out.String())
	}
	var answer map[string]any
	if err := json.Unmarshal(out.Bytes(), &answer); err != nil || answer["load"] != "exited" ||
		answer["revoked_leases"] != float64(1) || seen < 2 {
		t.Fatalf("the answer: %v %v, its load seen to run %d times", answer, err, seen)
	}
	if enabled(t, ws) {
		t.Fatal("the workspace is still enabled after the stop")
	}
	// A ceiling past before any load: the stage stops, exit 3, and the
	// load never starts.
	if _, err := shared.Apply(context.Background(), []*spanner.Mutation{storetest.Enabled(ws)}); err != nil {
		t.Fatal(err)
	}
	already := d
	already.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		_, s, closeAll, _ := d.open(context.Background(), target{})
		return sources{cpu: 0.5}, s, closeAll, nil
	}
	none := filepath.Join(t.TempDir(), "none")
	out.Reset()
	code, err = ends(t, context.Background(), append(flags, "-workspace", ws, "-run", "sh", "-c", "touch "+none), &out, already)
	if code != stopped || err != nil || strings.Contains(out.String(), `"load"`) {
		t.Fatalf("a ceiling past before the load: exit %d, %v %s", code, err, out.String())
	}
	if _, err := os.Stat(none); err == nil {
		t.Fatal("the load started under a ceiling already past")
	}
	if enabled(t, ws) {
		t.Fatal("the workspace is still enabled after a stop before the load")
	}
	if _, err := shared.Apply(context.Background(), []*spanner.Mutation{storetest.Enabled(ws)}); err != nil {
		t.Fatal(err)
	}
	// A watch whose first look cannot read everything, though its spend
	// baseline read, never starts the load: exit 1, naming the read.
	partial := d
	partial.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		_, s, closeAll, _ := d.open(context.Background(), target{})
		return noCPU{sources{cpu: 0.1}}, s, closeAll, nil
	}
	unseen := filepath.Join(t.TempDir(), "unseen")
	if code, err := ends(t, context.Background(), append(flags, "-workspace", ws, "-run", "sh", "-c", "touch "+unseen),
		&bytes.Buffer{}, partial); code != 1 || err == nil || !strings.Contains(err.Error(), "could not read") {
		t.Fatalf("a watch whose first look cannot read the CPU: exit %d, %v", code, err)
	}
	if _, err := os.Stat(unseen); err == nil {
		t.Fatal("the load started under a watch that could not read the CPU")
	}
	// A load that ignores the stop is killed, before the workspace is
	// turned off, and is gone, not a zombie, once the command returns; and
	// so is one the watch's own stop leaves running. The load says when it
	// ignores the stop, and the CPU runs hot only then: a stop sent before
	// the shell set its trap would end it. The command's term hook sees
	// the load's PID, and the workspace still on as it is told to stop.
	armed := filepath.Join(t.TempDir(), "armed")
	stubborn := "trap '' TERM; touch " + armed + "; while [ -e " + running + " ]; do sleep 0.1; done"
	// The command's term and kill hooks see the load's PID and, at each,
	// the workspace still enabled: the turn-off comes after the load is
	// gone, which gone confirms once the command returns.
	var told, killed int
	observing := func(base deps) deps {
		o := base
		o.term = func(pid int) error {
			told = pid
			stillOn(t, ws, "before the load was told to stop")
			return base.term(pid)
		}
		o.kill = func(pid int) error {
			killed = pid
			stillOn(t, ws, "before the load that would not stop was killed")
			if syscall.Kill(pid, 0) != nil {
				t.Error("the load was already gone as it was killed")
			}
			return base.kill(pid)
		}
		return o
	}
	gone := func(what string) {
		t.Helper()
		if told == 0 || killed != told {
			t.Fatalf("%s: the load was told to stop as %d and killed as %d", what, told, killed)
		}
		if err := syscall.Kill(told, 0); !errors.Is(err, syscall.ESRCH) {
			t.Fatalf("%s: the load %d is still there once the command returned: %v", what, told, err)
		}
	}
	hot.alive = d.alive
	hot.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		_, s, closeAll, _ := d.open(context.Background(), target{})
		return &warming{cool: 1, armed: armed}, s, closeAll, nil
	}
	out.Reset()
	code, err = ends(t, context.Background(), append(slices.Clone(flags), "-workspace", ws, "-stop-wait", "90s", "-run",
		"sh", "-c", stubborn), &out, stepping(observing(hot)))
	if code != stopped || err != nil || !strings.Contains(out.String(), "still running 1m30s after it was told to stop; killed") {
		t.Fatalf("a load that will not stop: exit %d, %v %s", code, err, out.String())
	}
	gone("a load that will not stop")
	if _, err := shared.Apply(context.Background(), []*spanner.Mutation{storetest.Enabled(ws)}); err != nil {
		t.Fatal(err)
	}
	_ = os.Remove(armed)
	told, killed = 0, 0
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ending := d
	ending.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		_, s, closeAll, _ := d.open(context.Background(), target{})
		return onSight{sources{cpu: 0.1}, armed, cancel}, s, closeAll, nil
	}
	out.Reset()
	code, err = ends(t, ctx, append(slices.Clone(flags), "-workspace", ws, "-stop-wait", "90s", "-run", "sh", "-c",
		stubborn), &out, stepping(observing(ending)))
	if code != 0 || err != nil || !strings.Contains(out.String(), "still running 1m30s after it was told to stop; killed") {
		t.Fatalf("a watch stopped first over a load that will not stop: exit %d, %v %s", code, err, out.String())
	}
	gone("a watch stopped first")
	if !enabled(t, ws) {
		t.Fatal("the workspace was turned off by a watch stopped first")
	}
	// With one miss allowed, a first look that cannot read is still exit 1
	// and no load, not a stop; and so is one that cannot read a backlog
	// while the CPU it did read is past the ceiling.
	for _, c := range []struct {
		what string
		src  watch.Sources
	}{
		{"the first look cannot read the CPU", noCPU{sources{cpu: 0.1}}},
		{"the first look cannot read a backlog, and the CPU is past the ceiling", noBacklog{sources{cpu: 0.5}}},
	} {
		blindish := d
		blindish.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
			_, s, closeAll, _ := d.open(context.Background(), target{})
			return c.src, s, closeAll, nil
		}
		unseenOnce := filepath.Join(t.TempDir(), "unseen-once")
		if code, err := ends(t, context.Background(), append(slices.Clone(flags), "-workspace", ws, "-misses", "1", "-run",
			"sh", "-c", "touch "+unseenOnce), &out, blindish); code != 1 || err == nil || !strings.Contains(err.Error(), "could not read") {
			t.Fatalf("one miss allowed, %s: exit %d, %v", c.what, code, err)
		}
		if _, err := os.Stat(unseenOnce); err == nil {
			t.Fatalf("one miss allowed, %s: the load started", c.what)
		}
		if !enabled(t, ws) {
			t.Fatalf("one miss allowed, %s: the workspace was turned off", c.what)
		}
	}
	// A watch that cannot open never starts the load.
	blind := d
	blind.open = func(context.Context, target) (watch.Sources, *store.Store, func(), error) {
		return nil, nil, nil, errors.New("no Monitoring")
	}
	never := filepath.Join(t.TempDir(), "never")
	if code, err := ends(t, context.Background(), append(flags, "-workspace", ws, "-run", "sh", "-c", "touch "+never),
		&bytes.Buffer{}, blind); code != 1 || err == nil {
		t.Fatalf("a watch that cannot open: exit %d, %v", code, err)
	}
	if _, err := os.Stat(never); err == nil {
		t.Fatal("the load started under a watch that cannot see")
	}
	// -run with no command, or beside -stop-pid, is usage.
	for _, args := range [][]string{append(slices.Clone(flags), "-workspace", ws, "-run"),
		append(slices.Clone(flags), "-workspace", ws, "-run", "-stop-pid", "4242", "sh")} {
		if code, _ := run(context.Background(), args, &bytes.Buffer{}, d); code != 2 {
			t.Fatalf("%q: exit %d", args, code)
		}
	}
}

// noCPU is a source whose CPU read fails, the rest reading as src does.
type noCPU struct{ sources }

func (noCPU) SpannerCPU(context.Context) (float64, error) { return 0, errors.New("no Monitoring") }

// warming is a source whose CPU reads under the ceiling for its first cool
// looks, and past it after, once the file armed exists if one is named:
// the stage is fine as its load starts, and not once it runs.
type warming struct {
	sources
	mu    sync.Mutex
	cool  int
	armed string
	looks int
}

func (w *warming) SpannerCPU(context.Context) (float64, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.looks++
	if w.looks <= w.cool {
		return 0.1, nil
	}
	if w.armed != "" {
		if _, err := os.Stat(w.armed); err != nil {
			return 0.1, nil
		}
	}
	return 0.5, nil
}

// noBacklog is a source whose backlog reads fail, the rest reading as src
// does.
type noBacklog struct{ sources }

func (noBacklog) Undelivered(context.Context, string) (int64, error) {
	return 0, errors.New("no Monitoring")
}
