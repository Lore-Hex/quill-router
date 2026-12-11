# A load balancer and autoscaling for the GCP gateways

Status: step 1 (the balancer, built dark) is `infra/gateway_lb.tf`, applied
and proven on 2026-12-02. Step 2: the balancer writes the PROXY line, and the
gateway change that reads it is merged (Lore-Hex/quill-cloud-proxy#977). Step
3 is the tooling in Lore-Hex/quill-cloud-proxy#981 and, in this repository,
#3110. Step 4's `mixed` setting went live on 2026-12-05, and `only` on
2026-12-06, once Lore-Hex/quill-cloud-proxy#1016 let it be set: the
canonical name and the names derived from it (its mirror, the plain NYTE
name and the backup domains' copies) resolve to the balancer alone. The
per-region names keep instance addresses in every setting. The
policy names (the confidential and trusted names, and NYTE's confidential
name) list only instances, in every setting: since
Lore-Hex/quill-cloud-proxy#1012 (merged 2026-12-05), a policy name never
takes the balancer's address, because the balancer can send a connection
to an instance the policy probe has not covered. Attestation through the
balancer passes for all fifteen names (step 3, "Not verified"). Step 5's
autoscalers are `infra/gateway_autoscalers.tf`, added once
the three conditions its section lists held. Of step 4's prerequisites, this
repository's two are done: the receipt-key collector enumerates the VMs
without the canonical name, and the backend service keeps no connection log.
The dark test listeners per region were removed on 2026-12-06: a second
backend service over a region's group made every drain fail (step 3, "Not
verified").
Four of the items step 3 left unverified were done in production on
2026-12-04, one, the stale fingerprint, on a throwaway backend service on
2026-12-05, and one, the reconciler account's reads of the backend service
and `get-health`, has been seen on every pass that published the balancer's
address since `mixed`; one is open (step 3, "Not verified").

## Why

The GCP gateways are four regional groups of two Confidential Space VMs.
Clients reach them through DNS: quill-cloud-proxy's reconciler attests each
VM and publishes the VMs' own addresses under the API names. That has four
limits the fleet has outgrown:

- **No scale-in, and slow rollouts.** DNS cannot stop sending a VM new
  connections while it finishes the ones it has. Removing a VM cuts its
  requests, so the groups are a fixed size, and a rollout takes a whole region
  out of DNS and waits out the record's lifetime before it replaces anything.
- **No overflow.** A client keeps the address it resolved. A saturated region
  cannot hand new connections to a region with room.
- **A fixed fleet.** The open autoscaling change (quill-cloud-proxy #432)
  could only scale out, for the first reason.
- **No locality.** The canonical name lists addresses in several regions,
  and which one a new connection uses depends on the client's resolver,
  address ordering and DNS cache. So one client's connections may land in
  different regions. An upstream implicit prompt cache can miss when a
  session hops, if it is local to the calling region: Google's for Gemini,
  for one (google-ai-studio, where we cannot set a TTL or a cache key).
  Measured (step 4, "Locality, measured", has every run): on 2026-12-06,
  after `only`, with the output cap raised so Gemini's reasoning never
  ran out (below), the canonical name hit 43 of 48 warm turns with 67% of
  input cached, one region hit 45 of 48 (69%), and OpenRouter, at the same
  time, 34 of 36 (68%). On 2026-12-05, before `only` and at a cap of 64,
  the canonical name had hit 26 of 48, and every session changed region;
  no run before `only` was repeated at 512, so that comparison mixes the
  two changes. Under `only` the canonical name caches about as well as one
  region does, and as well as OpenRouter. The earlier runs that disagreed
  were likely confounded by the output cap rather than by routing.

  Our working hypothesis is that the gain comes from the provider's
  regional cache, not our sticky routing, which does not hold a session
  even inside one region. `routes/internal/gateway.py`
  keys a session by the API key, the model, `authorization.region` and the
  request's `cache_affinity_key`. The gateway computes that key as an HMAC
  under a secret that each enclave process draws at random when it starts
  (quill-cloud-proxy `enclave-go/internal/trustedrouter/cache_affinity.go`),
  so a new connection that reaches another VM of the same region carries
  another key; and `routing_state.py` is held per control-plane process
  besides. The one-region arm's sessions very likely moved between that
  region's VMs too, and still hit 44 of 48. So our working hypothesis is
  that the upstream cache follows the region, not our machine. The run
  recorded the region, not the VM, so this is not yet shown: a later run
  should record a per-VM signal to confirm it. The counts above are from
  one manual run, recorded here; no code reproduces them.

  A balancer in `UTILIZATION` mode prefers the client's nearest healthy
  region that has capacity. It sends new connections elsewhere when that
  region is unhealthy, drained, or past `max_utilization`, so under `only`
  a session usually stays in one region, but nothing guarantees it. Inside
  that region it can still reach another VM on each new connection: the
  balancer sets no session affinity, so the affinity key still changes,
  which the one-region arm suggests does not cost this cache. GEO DNS
  (quill-cloud-proxy `docs/runbooks/geo-canonical-dns.md`) would give the
  same locality without the proxy; the reconciler refuses the two together,
  so this is a choice between them. `mixed` does not give this: the
  balancer is one address among several, so only some connections take it,
  and how many depends on clients' resolvers.

## Why the 2026-06 trials failed, and why this one is different

Those trials used passthrough Network Load Balancers, and the health check
never passed against a gateway on any port, while plain VMs passed. The cause
was not recorded then. It is this: a passthrough balancer delivers packets
still addressed to the balancer's address, and a VM accepts them only after
Google's guest agent installs a local route for that address. The hardened
Confidential Space image disables the guest agent
(`configure_systemd_units_for_hardened` in google/go-tpm-tools,
`launcher/image/preload.sh`). The probes, and any client traffic, were dropped
in the guest. The debug image keeps the agent, which is consistent with the
one group that passed then: it predated the fleet's move to the hardened
image.

A proxy Network Load Balancer does not need the agent. It ends the client's
TCP connection at Google's edge and opens its own connection to the VM's
primary internal address; its health checks go to that address too. The proxy
carries TCP only. TLS still ends inside the measured workload, the certificate
is still the one the attestation binds, and the balancer holds no key. What
Google's proxy can see is what the network path sees today.

## Step 1: the balancer, dark

One global address, a TCP listener on 443, a TCP proxy, and one backend
service over the four groups, health-checked on the gateways' liveness port
(8081: `200 ok` while serving, `503 draining` once the workload is told to
stop). A firewall rule admits Google's health checker ranges to 8081 and
nothing else. No DNS name points at the address.

Connection draining is 0. A group that is a backend waits out the draining
time before it deletes any instance it removes, a rollout's old instances
included, and the gateway rollout's waits have no room for that. This note
planned to raise it in step 3. It stays 0 until step 5, which has the reason
and the plan ("Draining" there).

One thing is set outside Terraform: each group's named port `tls:443`, which
the backend service resolves. The provider has no resource for a regional
group's named ports unless it owns the group, and the groups belong to the
gateway's deploy tooling. It was set once by hand
(`gcloud compute instance-groups set-named-ports <group> --region <region>
--named-ports tls:443`). From step 3 the gateway's deploy script keeps it.

Proof that the path works, before anything depends on it: every backend
reports healthy, and a client that connects to the balancer's address with the
API name (`--connect-ip` in `tools/verify-attestation.py`) gets a verified
attestation and a served request.

Proven on 2026-12-02 against the serving fleet. All eight gateways report
healthy on the liveness check, the check that never passed in 2026-06. The
verifier passed every binding through the balancer's address: the image
digest, the live certificate, the TLS exporter channel binding (the direct
evidence that TLS ends in the workload and not at the proxy), the caller's
nonce and the debug status. An unauthenticated request got the gateway's own
401. For its first few minutes the new listener accepted TCP and closed
before the handshake while the backends already reported healthy; that is the
balancer starting, not a fault.

**Dark means unpublished, not unreachable.** The address is public, and
whoever connects to it with an API server name is served, as they are today
on any gateway's own public address. Until step 2, two things differ on this
path. Failed sign-ins are counted against Google's proxy addresses: callers
here share buckets, and one caller's failures are spread over many proxy
addresses, which loosens the limit for that caller (the extra key checks reach
the control plane, as they already do for a caller who tries each gateway's
address in turn). And during a rollout the balancer can hand a caller a new VM
before the rollout's gates have passed it. Both are accepted for the dark
stage. Neither is acceptable for customers, which is why no name points here
before step 2 and, for the second, step 3. Between items 1 and 2 of step 2
the path serves no one at all, by design: see there.

**Switching it off.** For clients the switch is the reconciler's setting
(step 3): while two or more VMs attest, `off` publishes the VMs' own
addresses within one pass and one record lifetime, and needs nothing from
this repository. Below that floor, from `only`, `off` alone publishes
nothing, and the VM addresses go back by a hand publish (step 4). The
balancer stays up either way.

Emptying `local.gateway_groups` in `infra/gateway_lb.tf` used to detach every
backend. From step 3 it does nothing to what is live: Terraform ignores the
backend set (step 3, "Terraform and the backends"), and the file's tests no
longer accept the empty map. Taking the balancer itself out of service is an
operator's `gcloud compute backend-services remove-backend` for each group.
Reverting the file plans deletions, which the apply's plan guard refuses, and
that blocks every later apply of the root; deleting the resources is an
operator's plan. Before a gateway group is deleted or renamed, remove its
backend by hand and then take it out of the map: GCP will not delete a group a
backend service names, and the root's plan fails on a group it cannot find.
The gateway repository's runbooks said the fleet has no balancer and must
never get one; step 3's gateway change corrects them to the real state, and
none of them says a client is served through the balancer.

## Step 2: the gateway learns the caller's address

**This blocks any client traffic.** The gateway limits failed sign-ins by the
address of the socket's peer, and refuses every sign-in from an address whose
bucket is empty. Behind a proxy the peer is one of Google's proxy addresses,
shared by many callers, so one caller with a bad key would lock out others.

The gateway has to read the PROXY protocol v1 line the balancer can prepend.
Two rules make that safe, and the second fixes an error in this note's first
version, which asked for either order:

- **Only from the balancer.** A line is read only from a peer inside Google's
  proxy ranges. A caller on the Internet cannot use those source addresses,
  and a direct caller's bytes are never read for a line.
- **Required from the balancer, and the balancer writes first.** A gateway
  that reads lines must never serve a proxied connection without one. While a
  gateway reads lines and the balancer does not write them, the first bytes
  of a proxied connection are the caller's own, and a caller could write a
  line naming any address: its own choice of bucket, or someone else's to
  empty. So the order is fixed:
  1. `proxy_header = "PROXY_V1"` on the balancer, while it is dark. From then
     on the balancer's line is the first thing on every proxied connection.
     Today's gateways read it as a bad TLS record and close, so the dark path
     stops working until the next step. Nothing depends on it.
  2. The gateway release that requires the line from a proxy peer, and closes
     a proxied connection that does not start with one.
  3. The proof of step 1 again, now with callers' own addresses.

  `proxy_header` must not go back to `NONE` while a release that reads lines
  serves.

  **Where this stands.** Item 1 is done: `infra/gateway_lb.tf` sets
  `PROXY_V1`, and `tests/test_gateway_lb_terraform.py` pins it. Item 2 is the
  gateway change Lore-Hex/quill-cloud-proxy#977, merged on 2026-12-02; item 3
  is not recorded here yet. That release brings a deploy check with it:
  before it rolls, it reads the project's live target TCP proxies and refuses
  unless each one that has backends is set to write the line. The check reads
  the setting, not whether the setting has spread; watching the dark path
  fail for several minutes, below, is what covers that.

What the gateway change and its rollout have to hold to:

- **Exactly one line.** The gateway consumes one line and then expects TLS.
  Assume the balancer passes on, untouched, a line the caller sends after
  the balancer's own: Google's documentation does not say it strips one. A
  parser that accepted a second line would then believe the caller's.
- **`PROXY UNKNOWN`.** The balancer sends it when it does not know the
  caller's address. The gateway then charges the peer, as it does today.
- **Every path, not this one header.** Once a release reads lines, any other
  route from Google's proxy ranges to a gateway's 443 that does not write the
  line reopens the hole: a second proxy on this backend service, or a second
  balancer over the same groups. `tests/test_gateway_lb_terraform.py` keeps
  this file the only place that reaches the groups, the backend service or
  the proxy, among this root's top-level `infra/*.tf` files. That is all it
  can see: a module, another Terraform root or a resource made by hand is
  outside it, which is why the gateway release's deploy check reads the live
  proxies.
- **The switch takes time to spread.** After `PROXY_V1` is applied, the dark
  path has to be seen failing, repeatedly and for several minutes, before the
  first gateway that reads lines serves.
- **Rollback after the cutover.** A region rolled back to an image from before
  this change closes every connection from the balancer while its liveness
  check stays healthy, so the balancer keeps sending to it. That was harmless
  while dark. The cutover (step 4) waited until the image a rollback would
  restore also read the line; step 3 ("The image floor") is how the tooling
  tells such an image from an older one, and what keeps an older one out of
  the balancer.

This is a change to the measured image.

## Step 3: the deploy tooling and the reconciler

Built. The gateway's part is Lore-Hex/quill-cloud-proxy#981: one change,
because each piece of it triggers a fleet rollout. This repository's part is
the lifecycle rule and the marker on the backend service, the two alert
policies in `infra/gateway_balancer_alerts.tf`, and the admission of the
workflow that changes the setting (`infra/gcp_wif.tf`). The operator's
runbook is `docs/runbooks/gateway-balancer.md` in the gateway repository.
This section says what was built and where it differs from what this note
planned.

### The setting

Three values. `off` is what the fleet did before: the API names resolve to
the attested VMs' own addresses. `mixed` publishes the balancer's address
beside them, so some clients take the balancer: a canary with no routing
policy. How many depends on clients' resolvers and address choice, not a
fixed fraction. `only` publishes the balancer's address alone. It applies to
the canonical name and the names derived from it. The per-region names keep
VM addresses in every setting: the rollout's gates and the regional monitors
need them.

It is not a repository variable. It lives in the record that already carries
the rollout's drains, the TXT record `_rollout-drain.<api host>`: `off` is the
payload that record always had, byte for byte, and a missing record is `off`;
`mixed` and `only` are a new payload version that carries the mode. Three
writers publish these names (the scheduled job, the five-minute workflow and a
rollout), and a rollout runs for hours. A variable would have to be equal in
all three at the same moment, and writers that disagree rewrite the records
against each other on every pass. One record, read by every pass together
with the drains, cannot disagree with itself, and it gives one thing more:
code from before step 3 refuses the new payload version. An older reconciler
image then writes no record at all, and a deploy run from before step 3 stops
before its first drain. So while the balancer is published, nothing that does
not know about it writes DNS or rolls a region. This note did not say that
old writers have to be kept out; they do.

With `off`, every record, every rollout step and every gate is what it was.
The gateway change proves it against the code before it: the reconciler from
before the change runs beside the new one over the same scenarios and has to
produce the same commands, log and exit code; the rollout scripts' command
logs have to equal captures from the commit before, apart from a named list
of read-only calls; and the suites that pinned the old behaviour pass. Two
existing test files are edited, and only these: the hint string that
`tools/tests/test-enclave-rollout-drains.sh` expects (the hint now names the
host and zone), and the list of files `tools/check_a2_mutations.py` copies
(one module added). What `off` does add: those read-only calls in a roll (a
group's named ports, whether it has an autoscaler, the drain record), a tag on
each released image, and a standing probe of the balancer's path in the
five-minute DNS workflow.

Changing it: an operator-dispatched workflow in the deploy's concurrency
group, so it never runs beside a rollout. The reconciler refuses, and leaves
the setting as it was, unless no rollout drain is set, the backend service
carries the marker (below), every region's two newest instance templates
carry an image that reads the PROXY line, and GEO routing is off. It then
brings every backend's capacity in line with the drain set, requires the
balancer to be publishable at that moment, writes the setting, makes one
pass, and waits for the scheduled job to report the new setting; a failure
after the write, or a cancelled run, sets `off` again. The way back needs
none of that: `off` is never refused, takes no lease, and can be written from
any checkout by anyone who can write the zone.

`only` could not be set by anything in step 3. The workflow refused it before
it authenticated, and the reconciler's flag refused it unless an override was
passed that the workflow never passed. The logic for `only` was built and
tested in step 3; lifting the refusal was a reviewed change in step 4.
Lore-Hex/quill-cloud-proxy#1016 lifted it, with no override left, and `only`
has been the setting since 2026-12-06.

### What a pass checks before it publishes the balancer's address

All of it, on every pass. If any of it fails, the pass publishes the VMs' own
addresses under the guards it always had, which is exactly the `off` output.
The log calls that "withdrawn".

1. GEO routing is off. The combination is refused, not designed.
2. The address reads back by its resource name. Every target TCP proxy in the
   project writes the PROXY line (the check #977 brought), and the balancer's
   own fronts its backend service. The backend service carries the marker.
3. Every backend is a gateway group of the inventory, and a region that is
   drained, pending or excluded is at capacity 0.
4. Every instance the balancer lists (`get-health`) behind a backend with
   capacity above 0 was attested by its own address in this pass, on an image
   that reads the PROXY line. At least two of them are healthy.
5. A plain TLS handshake through the address completes, and one that follows
   a PROXY line of the probe's own does not (below).

And for each name: every instance of item 4 qualified for that name by the
probe the reconciler always made, and attestation through the balancer's
address passes for that name, with the TLS exporter binding required. That is
the binding that shows TLS ends in the workload and not at the proxy.

So the balancer's address is published only when every instance it can send
to has passed the checks a VM's own address gets, in the same pass, and the
path through the balancer has passed them too. `get-health` is used for
membership only; it is liveness and says nothing of what an instance is.

The minimum-size guards. The reconciler's own is unchanged: item 4 already
requires two healthy, attested instances behind the address. The Route 53
copy for the backup domains accepts a single address only when it equals the
balancer's, read by resource name at that moment; any other single address is
refused as before.

This note left open what the reconciler does with a VM that fails attestation
once the record is the balancer's. It withdraws: item 4 fails, and that pass
publishes the attested VMs without the failing one. The line names the
instance. The remedy is an operator drain of its region, after which the
balancer is publishable on the others, or deleting the instance. The
reconciler does not change capacity itself. Its account can read Compute and
write DNS; a loop that takes regions in and out of the balancer is a larger
grant than that.

A withdrawal does not fail the pass, so it does not fail a rollout's
reconcile step either: a VM elsewhere that stops attesting does not fail a
rollout today. Two findings do fail it: the caller's line being taken (below),
and a drained region that is still a balancer target.

No hysteresis. A read of the balancer's state that fails after its retries
means the balancer was not verified in that pass, so it is not published in
that pass. A flaky read therefore moves the names to VM addresses for a pass
and back.

Below the floor. With fewer than two attested VMs a pass has always refused
to shrink the canonical record: it leaves the last-good record and fails,
before it reaches the canonical writes. With the setting on, that last-good
record can hold the balancer's address with nothing verified behind it, so
such a pass first rewrites the canonical record and its mirror without the
balancer's address, keeping the VM addresses that were there, and then fails
as before. Two cases are left open, one for each later setting: step 4 lists
both.

### The caller's line ("B7")

A gateway believes the PROXY line on a connection from the balancer because
the balancer writes its own line first. The probe connects through the
balancer, sends a line of its own with documentation addresses, and then
starts a TLS handshake. With the balancer's line in front, the gateway reads
the probe's as a bad TLS record and closes. If that handshake completes, the
caller's bytes were taken for the balancer's. A control handshake without the
line has to complete in the same run, or "refused" could mean "down".

- In every pass while the setting is on. A completed handshake writes
  `reconcile: EMERGENCY ...`, withdraws the balancer from every name and
  exits non-zero, which also stops a rollout at its next reconcile step.
  `infra/gateway_balancer_alerts.tf` pages on that line from the scheduled
  job.
- In every setting, `off` included, from the five-minute DNS workflow. There
  a finding fails the step with a generic message and files nothing: that
  repository's logs and issues are public.

While the setting is `off` the scheduled job does not probe, so nothing pages:
the failing workflow step is then the only signal, as it was in the dark
stage. And that
workflow runs less often than its name says: GitHub drops scheduled runs,
and its schedule has in fact run one to three times a day. Every run since
2026-12-02 has reported the probe ok.

### Drains

A rollout drained a region by removing it from DNS, then verified the new VMs
by address before DNS admitted them. Behind the balancer a new VM takes
traffic as soon as its liveness port answers, before those gates. The
equivalent drain is the region's backend at capacity 0: no new connections,
open ones finish.

The existing drain flag does it, because every place in the tooling that
means "take this region out" already calls that flag. With the setting on:

- Set: capacity 0, read back, wait a settle time (90 s, a guess until it is
  measured), then read the record again and record the drain in it. The
  second read matters: the wait is long enough for an operator to set `off`
  or another drain, and a write from the first read would undo either.
- Clear: clear the drain, then capacity 1, but only if every running instance
  of the region attests on an image that reads the PROXY line, and only if
  the record, read again after that check, does not show the region drained
  again. Otherwise the region stays at capacity 0, with a warning that says
  why.

The order is chosen so that an interruption leaves "capacity 0, not marked
drained" (less capacity) and never "marked drained, still a target". The
deploy script refuses to roll a region whose backend is above capacity 0
while the setting is on. With `off` the flags do what they did.

### Terraform and the backends

This note said "Terraform ignores that field". It cannot. A backend service's
`backend` is a set, and `ignore_changes` cannot name one attribute inside a
set's element. So `google_compute_backend_service.gateway` ignores the whole
backend set, and that has costs:

- CI no longer applies a change to membership, balancing mode or utilization.
  Adding or removing a backend is an operator's `gcloud` step, followed by
  the edit of `local.gateway_groups`. A `check` block compares the live
  backends with the map and warns on every plan while they differ.
- The old off switch (the empty map) does nothing. The switch is the
  setting.

The gateway tooling cannot read this repository at run time, so it cannot see
whether that rule is applied. The backend service's description carries a
marker, `[gateway-rollout-owns-capacity]`, which the reconciler requires
before it turns the setting on and on every pass that would publish the
balancer. Without the rule, an apply of this root during a roll would put a
drained region's capacity back to 1. `tests/test_gateway_lb_terraform.py`
keeps the marker and the rule together.

An apply that races a drain cannot silently undo it: with the rule it plans
no backend change, and an update of another field carries the fingerprint of
the state it read, so it fails if the rollout changed capacity in between.
Both halves were seen on 2026-12-05 on a throwaway backend service ("Not
verified", below).

Two applies get round the rule, and both are made by hand. An apply of
`infra/` from a checkout older than this change knows neither the rule nor
the marker: in one update it takes the marker off and sends the backends as
that checkout writes them, every capacity back at 1. And a replacement of the
backend service, which only an operator's own plan can carry out, creates it
again from the map with every backend at capacity 1. CI does neither: it
applies this root from main only, and its plan guard refuses a replacement.
The way to avoid both is never to apply `infra/` locally.

The check block cannot fail a plan. A backend that is not a regional instance
group, such as a zonal group or a network endpoint group added by hand, is a
difference like any other: the check warns, and every other change of the
root still applies.

### The image floor

Step 2 says the cutover waits until the image a rollback would restore reads
the PROXY line. Nothing could tell such an image from an older one. Now the
deploy's build job tags a released image `gcp-proxy-line-<commit>` when its
commit descends from #977's merge commit, from the real history, and never
moves a tag.

- The reconciler counts an image as reading the line only if it carries such
  a tag (item 4 above).
- The setting cannot be turned on while a rollback would restore an untagged
  image: every region's two newest instance templates must carry tagged
  images.
- The clear never restores capacity to a region on an untagged image. A
  rollback to one, by the recovery script or by hand, leaves that region out
  of the balancer and served by VM address, where an older image serves
  correctly.

#977's own image was built before the build job had that step and carries no
tag. No image is tagged by hand, so the first tagged image is the one
released from step 3's gateway change itself, and the setting can be turned
on only after one more release has rolled every region.

### Named port

`deploy-gcp-mig.sh` gives a new group `tls:443` and reads it back; gives it
to an existing group that lacks it, keeping the group's other named ports;
and refuses, before any change, to roll a group whose `tls` is another port
or whose ports it cannot read. With today's groups that is one read and no
change.

### Autoscaler awareness

The decisions of #432, redone on today's tooling, ahead of step 5 so that a
group can be given an autoscaler at all. The tooling suspends a group's
autoscaler before the region is drained and resumes it after the region is
promoted, recovered or cleaned up; the deploy script never resizes an
autoscaled group, and sizes the surge so that a grown group still rolls in
two holds per zone; the stockout workflow detaches the autoscaler first, and
its tool refuses a group that still has one. On a group with no autoscaler,
which was all of them before step 5, each of these is one read and the same
commands as before, in the same order.

### Not built: draining

The balancer's connection draining stays 0, and the rollout's hold and waits
are untouched. Step 5 has the analysis.

### Not verified

Nothing in step 3 was run against production when it was built. Step 4
needs each of these measured or seen. Four were done on 2026-12-04, with the
setting `off`, and the stale fingerprint on 2026-12-05; the reconciler
account's reads have been seen on every pass that published the balancer's
address since `mixed` went live on 2026-12-05; one finding was added from
production on 2026-12-06 (a drain refused while a second backend service
named the group, the last item); one is open, the certificate renewal.

- **Measured: how long a capacity change takes to stop new connections.**
  With the setting `off` and no rollout running, an operator set us-west1's
  backend from capacity 1 to 0 by hand, and later back to 1. Throughout, a
  client opened a TLS handshake through the balancer every 0.5 s with
  us-west1's own regional server name, which only that region's VMs accept;
  before the change the balancer sent every one of that client's handshakes
  to us-west1. To 0: the update call took 38 s, and the last handshake to
  reach us-west1 came 69 s after the write began, 31 s after the call
  returned. Every handshake after it reached another region, whose VMs
  refused the regional name with a TLS alert; no connection was refused or
  reset. Back to 1: handshakes reached us-west1 again 62 s after the write
  began, and all of them within 76 s. The tooling's settle wait starts once
  the update has returned and read back, so the 90 s settle time holds with
  margin: new connections had stopped 31 s into it. Each handshake was a new
  connection, so this measured when new connections move, and that none was
  refused or reset on the way; no connection was held open across the
  change.
- **Measured: how the API reports a backend at capacity 0.** As
  `capacityScaler: 0.0`, with the field present. The tooling takes a
  capacity it cannot read as unknown and fails closed (if the field were
  left out at 0, a drain would not read back, the drain flag would fail,
  and no rollout could start while the setting is on); with the field
  present, its readback works.
- **Seen: attestation through the balancer for every derived name.**
  `tools/verify-attestation.py` from main, with `--connect-ip` at the
  balancer's address and `--samples 2`, passed for all fifteen API names:
  `api.`, `api.confidential.` and `api.trusted.` under trustedrouter.com,
  quillrouter.com, allyrouter.com, uptimerouter.com and nytokenexchange.com.
  Every binding passed, the TLS exporter binding and the serving release's
  image digest among them. The negative control, a name the gateways do not
  serve, failed with a TLS alert.
- **Seen: the page for the EMERGENCY line.** One synthetic entry carrying the
  line's exact prefix, written to the `enclave-dns-reconciler` job's stderr
  log and labelled as a test, raised the CRITICAL security alert, and its
  email reached the security channel within about two minutes. The incident
  closes on its own.
- Open, analysed but not observed: a certificate renewal while a canonical
  name resolves to the balancer. On GCP the gateway runs a DNS-01 renewer
  beside autocert's TLS-ALPN-01, and both write the shared sealed cache
  (`enclave-go/cmd/enclave/main.go` in quill-cloud-proxy). DNS-01 does not
  depend on where the A records point. TLS-ALPN-01 already lands on
  whichever VM round-robin DNS gives the CA, and the balancer relays TLS
  unchanged, so the analysis says the balancer changes nothing for renewal.
  It is still owed as an observation: a renewal watched while a name
  resolves to the balancer, as the canonical names have since `mixed`
  (2026-12-05), and alone under `only` since 2026-12-06.
- **Seen: `get-health` and the backend service read the way the
  reconciler's account sees them in production.** Every pass with the
  setting on reads both with that account, and publishes the balancer's
  address only if both check out ("What a pass checks before it publishes
  the balancer's address", items 2 to 4). Passes have published it since
  `mixed` went live on 2026-12-05, and alone under `only` since 2026-12-06,
  so both reads have passed in production since.
- **Seen: a capacity update with a stale fingerprint fails, and so does
  Terraform's.** Tested on 2026-12-05 on a throwaway backend service in the
  same project, shaped like this one (global, EXTERNAL_MANAGED, TCP,
  UTILIZATION 0.8, draining 0, logging off, the backend set ignored), with
  two empty instance groups as backends and no proxy or listener in front,
  created and destroyed with Terraform from local state. An update that
  leaves no backend above capacity 0 is refused with 400 ("None of the
  backends have a valid capacity"), so here a drain of the last region still
  above 0 would fail, and the drain flag with it.
  - The same fingerprint used twice: the first update (one backend to
    capacity 0) succeeded; the second, sent with the same fingerprint, was
    refused with 412 `conditionNotMet` ("Invalid fingerprint."), and the
    capacity was unchanged. A third update with the fresh fingerprint
    succeeded, so the refusal was the fingerprint's.
  - A saved Terraform plan applied after a drain also fails with 412. The
    plan (provider 7.46.1) changed only the description and carried the
    fingerprint it had read; a drain went in between; the apply was refused
    with 412 `conditionNotMet`, and the drained backend stayed at 0.
  - A PATCH without a fingerprint is accepted, so the protection holds only
    for callers that send one.
  - The fingerprint is a hash of the contents: once the contents return to
    an earlier state, that state's fingerprint is accepted again. A write
    made against identical contents changes nothing, so this costs nothing.

  **Every capacity write of the gateway tooling sends one.** Read in
  quill-cloud-proxy at main a577e1c7. There is one write:
  `gcloud compute backend-services update-backend ... --capacity-scaler` in
  `set_capacity`, `tools/gcp_gateway_balancer.py:667`. Its callers are
  `tools/reconcile-enclave-dns.py:1084` (a drain sets 0), `:1165` (a clear
  restores 1) and `:2316` (a change of the setting, from
  `set-gateway-balancer-mode.yml`). The drain tooling
  (`deploy-enclave-gcp.yml`, `relieve-mig-stockout.yml`, `deploy-gcp-mig.sh`,
  `roll-secondary-region.sh`, `recover-gcp-region.sh`,
  `cleanup-enclave-rollout-drains.sh`) reaches it only through
  `--set-drain-region` and `--clear-drain-region`. Nothing else in `tools/`
  or `.github/` writes a backend service. gcloud's `update-backend` reads the
  backend service, copies it, changes the one backend and sends the whole
  resource back with its Update request, the fingerprint of that read
  included (Google Cloud SDK 591.0.0,
  `lib/surface/compute/backend_services/update_backend.py`, `Run` and
  `_Modify`). So a writer that gets in between that read and the write makes
  the write fail, and `set_capacity` retries from a fresh read, three
  attempts in all. Two limits. The fingerprint is gcloud's own read, taken
  just before the write, not the tooling's earlier one: what the tooling
  decided from its earlier read (whether the region is drained again before
  a clear) rests on its own second read, as step 3 has it, not on the
  fingerprint. And a write that sends none is not protected: an operator's
  own REST call, or any future tool that patches without one. gcloud's
  Update was read from its source, not replayed with a stale fingerprint;
  that such a request is refused is what the API documents and what the
  PATCH and Terraform tests showed.

- **Seen: a group that two backend services name cannot be drained on
  one of them.** On 2026-12-06 the first rollout after the dark test
  listeners were applied failed at its drain. Each test listener's backend
  service named one region's group at capacity 1, and the update of
  `tr-gateway-backend` setting that group to 0 was refused every time
  (400 `INCOMPATIBLE_BACKEND_SERVICES`, in the admin activity audit log), in
  the rollout and again in its recovery step. The same update had succeeded
  many times on 2026-12-05, before the listeners existed. The two backend
  services had the same scheme, protocol, named port, health check, balancing
  mode and utilization; only the capacity differed. Setting the test backend
  service to 0 as well is not possible, because it had only that one backend
  (400, "None of the backends have a valid capacity"). The failure was safe:
  `set_capacity` raised before any drain was recorded, so nothing was rolled.
  The listeners were removed, and
  `test_no_other_file_makes_the_gateway_groups_a_backend` again refuses any
  second backend service over the groups.

## Step 4: cutover

`mixed`, watch, then `only`: `mixed` went live on 2026-12-05 and `only` on
2026-12-06. The way back at every point is the reconciler's setting: `off`
republishes the VM addresses within one pass and one record lifetime, about
three minutes, while two or more VMs attest. Below that floor `off` alone
publishes nothing, and the VM addresses go back by a hand publish
(quill-cloud-proxy `docs/runbooks/gateway-balancer.md`, "Below the floor, by
hand"). The balancer stays up either way.

Two things that step 3 did not build are prerequisites of this step. Under
`mixed` the VM addresses stay beside the balancer's, so each costs less there
than under `only`. The second is built (below); the first is still open, and
`mixed` and `only` both went live without it. The tooling refused `only`
outright, giving the first of these and the receipt keys (below) as its
reasons, until Lore-Hex/quill-cloud-proxy#1016 lifted the refusal. Until a
follow-up change gives the gates a test path, the first region restored after
a release is the canary on the balancer's path, watched before the next
region rolls (that runbook, "Interim, until the follow-up change").

- **A way to test a region through the balancer before it takes balancer
  traffic.** One global backend service cannot be steered to one region, and
  the path that carries the PROXY line cannot be exercised from outside
  Google's ranges. So no rollout gate tests a region on that path: the gates
  verify each VM by its own address, and the first region whose capacity is
  restored is the canary for a release on the balancer's path. Under `mixed`
  that canary carries a share of traffic; under `only`, the setting now, it
  carries all of a region's. A dark listener per region would give the
  gates a path to test; it touches the "one balancer" tests in this
  repository.
  **Tried and removed.** One dark test listener per region, each with a
  backend service over that region's group alone, was applied on 2026-12-05
  and removed on 2026-12-06: with a group named by two backend services, GCP
  refuses to set its capacity on one of them to 0 (step 3, "Not verified"),
  so no region could be drained. A test path has to reach a region without a
  second backend service over its group; that is open.
- **Liveness answers before a VM can attest.** A new VM answers its liveness
  port before its attestation endpoint is ready. In a rollout that is
  harmless, because new VMs appear only in a region at capacity 0. A VM that
  a group replaces by itself in a serving region takes balancer traffic at
  once, and item 4 of the pass fails until it attests, which withdraws the
  balancer for those minutes: every name moves to VM addresses and back.
  Either liveness comes to mean "can attest", or item 4 gets an allowance for
  an instance's first minutes.
  **Built:** the gateway answers `/ready` on its health port with 200 and
  the body `ready` only once it has served an attestation (503 while
  starting or draining), and item 4 judges only the instances the balancer
  reports HEALTHY (Lore-Hex/quill-cloud-proxy#1005). The balancer's health
  check asks for `/ready` and requires the body `ready` (this repository's
  `infra/gateway_lb.tf`), applied only once every region runs that release:
  an older image answers `ok` on every path and so fails the check. The
  gateway tooling refuses `mixed` and `only`, and every pass with the
  setting on withdraws, unless the check reads exactly that.

Before `mixed`, also:

- Both step 3 changes are merged, the gateway's has rolled, and this root is
  applied: the backend service's description reads back with the marker, and
  the workflow that changes the setting can authenticate.
- Every region's two newest instance templates carry tagged images (step 3,
  "The image floor"): the release of step 3's gateway change and one more
  after it.
- No deploy run from before step 3 is queued. Such a run cannot roll while the
  setting is on, and must not be re-run.
- The list under "Not verified" in step 3 is measured or seen. Four of its
  items were done on 2026-12-04: the settle time (by hand, on one backend,
  sampling handshakes with that region's own server name), the capacity
  readback, attestation for every derived name, and the page; the stale
  fingerprint on 2026-12-05. `get-health` and the backend service as the
  reconciler's account reads them were seen once the setting was on: every
  pass that has published the balancer's address since `mixed` read both
  first. The renewal can only be watched once a name resolves to the
  balancer, so it was owed from `mixed` on, and still is (below). The
  standing probe has reported no finding since 2026-12-02, in the one to
  three runs a day that GitHub actually makes of the five-minute schedule.
- Done: the decision on connection logs. The backend service keeps none
  ("Costs and limits").
- **The backup domains below the floor.** The Route 53 copy runs after a pass
  that succeeds. A pass below the floor fails, so the backup names keep their
  last copy, the balancer's address included, while the canonical record
  loses it. The copy has to follow that withdrawal before the setting is
  turned on.

Before `only`, also. Nothing in step 3 could set it; lifting that refusal was
a reviewed change, Lore-Hex/quill-cloud-proxy#1016, and `only` went live on
2026-12-06 with the first two of these still open:

- **The floor.** Below the floor a record that also holds VM addresses loses
  the balancer's address (step 3). Under `only` the record is the balancer's
  address alone, nothing attested can take its place, and the pass leaves it
  as it is, with `off` too. Until a follow-up change makes the pass publish
  the VMs instead, the way back below the floor is a hand publish of the
  per-region records of the regions not drained (quill-cloud-proxy
  `docs/runbooks/gateway-balancer.md`, "Below the floor, by hand").
- **A certificate renewal on the balancer's path, observed.** Analysed in
  step 3 ("Not verified") and not yet seen: watch a renewal complete while
  the canonical name resolves to the balancer, as it has since `mixed`.

- **Receipt keys. Done** (`src/trusted_router/services/receipt_key_collector.py`,
  in the change that carries this revision, with Lore-Hex/quill-cloud-proxy#1019).
  The control plane's collector resolved the canonical name and fetched one
  receipt key per address, so with the balancer's address alone it would
  have seen one VM per run. It now reads the gateways from a record the DNS
  reconciler publishes for that purpose: `_gateway-vms.api.trustedrouter.com`
  (and the same beside the mirror), an A record holding the instances the
  canonical name would get with `off`, attested in the reconciler's last
  pass and in a region that gets canonical traffic, less any instance its
  group is deleting or abandoning, in every setting (with `off` the groups
  of its members' regions are read for this record alone). It is written
  just before the canonical record and never holds the balancer's address.
  Below the floor it keeps its last-good value, as the canonical name does.

  Beside it is a freshness marker, a TXT value
  `v2 at=<unix seconds> set=<digest>` at the same name: when a reconciler
  pass last verified the record, and which addresses it verified. The
  digest is the first 16 hex digits of the SHA-256 of those addresses, each
  as its dotted quad, without duplicates, sorted as strings and joined by
  newlines, with no newline at the end (`membership_set_digest`, in both
  repositories; quill-cloud-proxy `docs/runbooks/gateway-balancer.md`, "The
  membership record", has a shell check). The reconciler writes the marker
  only after the A record is verified, for that set, and rewrites it at most
  every five minutes or when the set changes, so while its passes succeed
  the marker is at most about seven minutes old (eight with a resolver's
  60 s cache). The collector refuses the record when the marker is missing,
  malformed (a `v1` marker, from before the digest, included), more than 15
  minutes old or more than five minutes ahead of its clock, when it names
  another set than the A record holds, and when either answer came through
  an alias (a CNAME) rather than from the name itself: about three failed or
  skipped passes of slack before a record that stopped being reconciled is
  refused rather than trusted, and none for a record that anything but a
  verifying pass changed. Ages are whole seconds, the collector's clock
  taken down to one.

  The canonical names never wait on this record: a pass that fails to
  reconcile it still publishes them, and the marker ages. An A record write
  is retried on transient failures (server errors, conflicts, rate limits,
  transport and token failures) within a phase deadline; one that still
  fails ends the pass with a `[FAIL]` line at once. Only a failed read (of
  the groups, or of the record before any write) and a marker that alone
  could not be rewritten wait: a warning while the marker is under eight
  minutes old, since the next pass tries again, and the `[FAIL]` line from
  then on, or with no marker the reconciler can trust: at least five minutes
  before the collector would refuse the record. What pages on that line is
  the policy "TR Gateway: the DNS reconciler stopped a pass on a [FAIL]
  guard" in `infra/dns_reconciler_alerts.tf` (#3203), on the log metric
  `dns_reconciler_fatal`, which matches `[FAIL] ` at the start of the
  job's log line. Rollouts, recoveries and the reconciler's five-minute
  workflow go on after it, with a warning; only entering `only` stops on it,
  on any membership failure whatever the marker's age.

  Every address it lists is a target, with the canonical name as server name
  and `Host`, as before, and a run is complete when every one was read. The
  canonical name is no longer read, nor are the per-region names: they can
  list a VM that is no longer a member (a cold alias cached from `off`, a
  region's last-good record), miss one that is (a promoted region's cached
  alias, a VM whose regional certificate is not ready), and keep a region
  that stopped qualifying on its last-good record indefinitely. Membership
  comes from the reconciler's current pass instead, and a VM it excludes
  leaves the record on the next pass, within the record's 60 s lifetime.

  A record that cannot be read (it does not exist, a negative answer is
  cached, the lookup fails, it is empty) or that the marker does not vouch
  for makes the run incomplete (503, no heartbeat): the run cannot know
  which VMs it missed. So does a configured region target that does not
  resolve or has no IPv4 address, and so do targets past the collector's
  limit of 128, which the run does not read. A standalone deployment without
  the reconciler (`TR_SYNTHETIC_REGIONAL_PROBES_ENABLED=false`) reads the
  canonical name's A records, as before, and a lookup of it that fails is
  incomplete too.

  Order of deploys: #3203 merged and applied first, so that the `[FAIL]`
  line pages before anything depends on it; then the reconciler change
  (Lore-Hex/quill-cloud-proxy#1019) live: merged, the reconciler job
  redeployed, and `_gateway-vms.api.trustedrouter.com` resolving with its A
  record and a current `v2` marker for that A record's set; only then this
  collector. Rolling back goes the other way: revert this collector and
  deploy it before the reconciler change is rolled back, or collection
  stops succeeding within 15 minutes, when the markers age out.

  One consequence to watch: a rollout drains a region before it replaces
  its VMs, and a drained region's VMs, and any VM its group is deleting or
  abandoning, leave the record on the reconciler's next pass. A VM that is
  stopped or deleted without that (a crash, a preemption, a deletion by hand)
  stays in the record until the next pass sees it, up to the two minutes
  between passes, and in a resolver's cache for the record's 60 s lifetime
  after that; a run in that window fails to reach it and is incomplete. One
  such run is not a page; two in a row leave the collector's heartbeat stale
  past its 11 minutes, and the remediator pages. The canonical name has the
  same window today. A reconciler rolled back to a release from before the
  record leaves it frozen, and its marker ages: runs are refused within 15
  minutes.
- **The backup domains.** They copy the canonical record, so under `only`
  they hold the one address too. Keeping them on VM addresses would leave a
  path that does not depend on the balancer. They follow the canonical name
  as built; the choice is open.
- **Locality, measured.** `only` is live since 2026-12-06 00:44 UTC, so
  the canonical name is the balancer. Measured since: the balancer holds
  each session in its first region, and Gemini 4 Neon caches as well
  through it as through one region's own name. The check below is how
  this was measured; rerun it after any change to the balancer's routing.

  Results, warm turns that hit (turns 2 onward):

  | Run | Output cap | Canonical | One region | Balancer | OpenRouter |
  | --- | --- | --- | --- | --- | --- |
  | 12-05 first | 64 | 26/48 | 44/48 | not run | not run |
  | 12-05 second (17 turns, 8.1k prefix) | 32 | 34/48 | 29/48 | 32/48 | not run |
  | 12-05 third | 32 | 18/48 | 18/48 | 17/48 | not run |
  | 12-06 after `only` (random region per turn as canonical) | 32 (per the protocol) | 18/50 | 24/51 | 22/49 | not run |
  | 12-06 06:27 UTC | 64 | is the balancer | not run | 14/20 | 16/22 |
  | 12-06 18:28 UTC | 512 | is the balancer | 45/48 | 43/48 | 34/36 |
  | 12-06 18:28 UTC, baseline arm | 64 | is the balancer | not run | 18/24 | not run |

  Cached share in the 18:28 UTC run at 512: balancer 67%, one region 69%,
  OpenRouter 68%. No session changed region on our side (OpenRouter's
  changed provider in 2 of 11). No turn ended `finish_reason: length`, of
  167. Against the rule below, per gap (6 sessions each): the one-region
  control hit 23 of 24 at 10 s and 22 of 24 at 60 s, above 70%; every
  balancer turn stayed in its session's first region; and the balancer's
  cached share was 65.0% against the control's 70.2% at 10 s, missing the
  5-point bar by 0.2 points (one session's worth of noise), and 68.1%
  against 66.9% at 60 s, a pass. So strictly the 10 s gap fails and the
  60 s gap passes; at a margin this small, 6 sessions per gap cannot tell
  them apart, and the rule's 20 sessions per gap would. OpenRouter's arm
  has 11 sessions (34 warm turns of 36 recorded, 47 turns in all) because
  its test key hit its spend limit. The run cost $2.32 on our side.

  Why the earlier runs disagreed: the output cap. When Gemini's reasoning
  uses up `max_tokens`, the turn ends with `finish_reason: length`, reports
  about 600 more prompt tokens than it sent, and misses the cache or hits
  only the system prefix. The next turn usually misses too. OpenRouter
  shows the same, so it is upstream. At a cap of 64 with
  `reasoning.effort: low`, 21% to 35% of turns ended this way (8 of 30 in
  the baseline arm above, whose 6 misses all sit on or after one; its
  other turns hit 14 of 14). The runs at 32 set no reasoning effort and
  probably lost more, which fits their hit rates climbing with turn
  number. Their rows were not checked for it. At 512, none did. Gateway
  code does not cause it: the gateway passes `max_tokens` and
  `reasoning_effort` to Google unchanged, and a normal turn's prompt size
  and reasoning tokens match OpenRouter's. Why it happened more often
  through our default name than through one region or OpenRouter at 64 is
  not known; OpenRouter appears to call a different Google endpoint and a
  dated model snapshot. Counting a jump of about 600 prompt tokens as a
  `length` turn, across every run at a cap of 64: default name 34 of 140
  turns (24%), one region 10 of 83 (12%), OpenRouter 4 of 44 (9%). In the
  two runs that recorded `finish_reason`: default name 17 of 56 (30%),
  OpenRouter 3 of 28 (11%).

  Who runs it and who pays: an operator, by hand, with the owner's OK for
  each run, using an API key of an internal test workspace, which is billed
  for it. Never a customer's key, and never in CI or on a schedule. A run of
  the fixed size below costs about $5 to $10 at Neon's list prices.

  The three arms run at the same time, from one client:
  1. The canonical name, `https://api.trustedrouter.com`, as DNS resolves
     it.
  2. One region: the per-region name of the region nearest the client,
     `https://api-<region>.quillrouter.com`, which is the region the
     balancer should send that client to.
  3. The balancer: the canonical URL, with the connection sent to the
     balancer's address by curl's `--connect-to` (below). The server name,
     the certificate checked and `Host` all stay `api.trustedrouter.com`.
     Read the address with `gcloud compute addresses describe tr-gateway-lb
     --global --format='value(address)'`. Under `mixed` it is public in
     DNS, but it still goes in an environment variable only: not into this
     repository, nor into the written result.

  No tool in this repository runs the sessions. A short script would, for
  each arm and each gap (10 s and 60 s), run exactly 20 sessions of 5
  turns: 600 requests in all. Each session starts with its own prefix of
  about 4,500 tokens, so sessions and arms cannot warm the cache for each
  other. Each turn is its own `curl` process, so it opens a new connection.
  It posts `"model": "google/gemini-4-neon"`, `"stream": false`,
  `"max_tokens": 512`, `"reasoning": {"effort": "low"}` and the session's
  messages so far, and the script
  waits the gap before the next turn. Set the cap: without it the gateway
  keeps the provider's default output limit. Stop the run if its cost
  passes $10. A
  balancer-arm turn, for example (the other arms leave out `--connect-to`,
  and the one-region arm uses its own name in the URL):

  ```sh
  curl -sS https://api.trustedrouter.com/v1/chat/completions \
    --connect-to "api.trustedrouter.com:443:$BALANCER_ADDRESS:443" \
    -H "Authorization: Bearer $TEST_WORKSPACE_KEY" \
    -H 'Content-Type: application/json' -d @turn.json
  ```

  From each response the script keeps four fields:
  - `usage.provider_usage.gateway_region`: the region of the gateway that
    served the turn, which the gateway sets from its own region
    (quill-cloud-proxy `enclave-go/cmd/enclave/response_metadata.go`). A
    turn without it counts as a change of region.
  - `usage.prompt_tokens`.
  - `usage.prompt_tokens_details.cached_tokens`. The gateway leaves
    `prompt_tokens_details` out when nothing was cached; that is 0.
  - `choices[0].finish_reason`. If more than 5% of an arm's turns end
    `length`, raise the cap and rerun: the run is confounded.

  Then per arm: turns 2 onward are warm turns, and a warm turn hits when
  its cached tokens are above 0. The cached share is the sum of cached
  tokens over the sum of prompt tokens, across the warm turns. A session's
  first region is turn 1's.

  The one-region arm is the positive control. If fewer than 70% of its
  warm turns hit, at either gap, the run is inconclusive: the cache was not
  working, so the run says nothing about the balancer. Otherwise the
  balancer passes only if, at each gap separately, at least 95% of its
  turns stay in the session's first region, and its cached share is no
  more than 5 percentage points below the one-region arm's at that gap
  (doing better than the control also passes). Do not pool the gaps: a
  good 10 s result can hide a bad 60 s one. If the region holds and the
  cached share still falls short, region changes do not explain the
  shortfall: check that the balancer chose the one-region arm's region,
  then look at eviction or the provider's best effort.

  Three limits stay true whatever the result. The policy names
  (`api.confidential.*`, `api.trusted.*` and NYTE's confidential name)
  never take the balancer's address, in any setting
  (Lore-Hex/quill-cloud-proxy#1012), so they get none of this. A drain or
  an overflow still moves a session. And nearest-region routing is not
  data residency: nothing here promises that an EU caller stays in the EU.

## Step 5: autoscaling

Built in `infra/gateway_autoscalers.tf`, pinned by
`tests/test_gateway_autoscalers_terraform.py`. A merge to main applies this
root, and an autoscaler acts as soon as it exists, so the change is not
merged until all three of these hold:

1. The gateway release with a readiness endpoint has rolled every region.
2. The balancer's health check (`google_compute_health_check.gateway`) uses
   that endpoint.
3. The reconciler leaves out instances a group is deleting.

The first two are the first way out of step 4's second prerequisite: the
health check then passes only once a VM can attest, so a VM a scale-out adds
takes no balancer connection before it can, and the pass judges only
HEALTHY instances (step 4), so such a VM does not withdraw the balancer
while it starts either. The third is for scale-in: a VM
the group is deleting is otherwise still listed by its region's name until a
pass drops it.

What is built. One `google_compute_region_autoscaler` per entry of
`local.gateway_groups` (`infra/gateway_lb.tf`), so the four groups
(us-central1, us-east4, europe-west4, us-west1), each named after its group
and targeting the group's manager. The policy: 2 to 8 VMs, 60% CPU, a 480 s
initialization period, created in scale-out only, and at most one VM removed
in any 10 minutes, which does nothing until the mode is on. The CPU target is
below the backends' balancing limit (80%), so a region grows before the
balancer spills its new connections to another region. Two is each group's
size before the change, so creating the autoscalers resizes nothing. TDX VMs
cannot be reserved, so a scale-out can meet a zone with none to give; the
balancer overflows to other regions meanwhile.

**Who owns the mode.** The tooling, since step 3
(`tools/gcp-mig-autoscaler.sh` in the gateway repository): it suspends an
autoscaler (`OFF`) for a roll and resumes it to `ONLY_SCALE_OUT` in every
setting, `only` included, and sets an autoscaler it finds `ON` back to that
(Lore-Hex/quill-cloud-proxy#1016). Terraform ignores `autoscaling_policy[0].mode`
and nothing else. It writes the mode only when it creates an autoscaler, and
then it writes `ONLY_SCALE_OUT`: no autoscaler Terraform creates starts in
`ON`.

**What the tooling expects, and what it does not.** The tooling finds an
autoscaler through the group: the group's own record embeds the autoscaler
attached to it, and `update-autoscaling` and `stop-autoscaling` take the
group's name. It reads no autoscaler name or description and needs no
marker, so nothing here is something Terraform cannot express. The names
follow gcloud's convention all the same. The project is the one the tooling
defaults to.

**The stockout tool detaches the autoscaler.** The next apply of this root
creates it again, in `ONLY_SCALE_OUT`. Applies run when a change to `infra/`
or to `sites/token-exchange/markets.json` is merged to main, or when someone
dispatches the workflow, so that may be days later; until then the group has
a fixed size, as every group did before this step.

**Never during a gateway rollout.** Two kinds of apply must not run while a
GCP gateway rollout runs:

- An apply that creates an autoscaler: the merge of this change, or the first
  apply after a stockout run. A rollout reads whether a group is autoscaled
  when it starts. An autoscaler created after the rollout's suspend step is
  not suspended for that roll, and can add a VM mid-roll that the region's
  gates never see.
- An apply that changes the policy. The update sends the whole policy, the
  mode as Terraform last read it included, so a mode the tooling changed
  between the plan and the apply is put back. This is inferred from how the
  provider updates the resource, not observed.

CI's apply enforces this. `scripts/deploy/check_gateway_autoscaler_plan.py`
runs in `infra-apply.yml` on the saved plan, after the deletion guard and
just before `terraform apply`. If the plan creates, updates or deletes any
`google_compute_region_autoscaler`, it refuses the apply while either of
these shows a rollout:

- The deploy journal
  (`gs://tr-deploy-mutex-quill-cloud-proxy/locks/trusted-router-production.json`)
  holds a lease on the gcp gateway lane, active or blocked. It is read the
  way a gateway gate reads it (`cloud_rollout.py lanes`), so a lease that
  names no component counts as the gateway's. A control-plane lease does
  not count: it touches no gateway group.
- A run of `deploy-enclave-gcp.yml` or `relieve-mig-stockout.yml` in the
  gateway repository is queued, waiting or in progress. A rollout takes its
  lease only after its build, and the stockout workflow takes none, so the
  lease alone would miss both.

Each read of the journal and of the runs is tried three times, a second
and then three seconds apart, so one transient error does not refuse the
apply. It fails closed: if it still cannot read the journal, the repository
or a workflow's runs, it refuses. A plan that changes no autoscaler passes
without reading anything, so the guard is no new way for an unrelated apply
to fail. A refusal stops the whole apply, not just the autoscaler. An apply
that runs during a rollout therefore applies nothing while its plan still
changes an autoscaler (after a stockout run, every plan does until one
applies). Dispatch the workflow (operation `terraform`) again once the
rollout has finished.

**It is a timing margin, not a lock.** Nothing stops a rollout that starts
after the runs are listed. The fast case is a re-run
(`gh run rerun --failed`, which is how most deploy attempts run). It skips
the build: the lease is taken about 30 s after the run starts, and the
first suspend comes about 140 s after it starts. The guard reads the journal
last, after the runs. So a re-run that started before that read either holds
the lease, which refuses, or started less than about 30 s earlier. The
autoscalers depend on no other resource, so the apply that follows changes
them in its first batch, about 10 to 30 s in. That is at most about a minute
after such a rollout started, against about 140 s before its first suspend,
which then holds them as usual. Terraform walks ten resources at a time, so
a plan with many other independent changes can delay them and shrink that
margin. A stockout run that starts after the listing holds no lease. Its
tool checks for an autoscaler before it resizes or deletes anything, so one
created after the workflow's detach step makes it refuse at its next check.
The robust option is for infra-apply to take the gcp gateway lease itself
around an apply that changes an autoscaler. This change does not do that.

What it cannot see at all:

- a recovery or roll run by hand from an operator's machine;
- an apply run locally, which this root's rule already forbids.

Draining has no such guard (below).

Removing a group from `local.gateway_groups` plans its autoscaler's
deletion, which the apply's plan guard refuses, so that removal becomes an
operator's plan, like the rest of it (step 1).

**Still open after the merge:**

- **Draining, before `ON`.** Scale-in is the first deletion with no drain
  before it, so nothing sets `ON` until draining is done, below. `only` was
  allowed without it (Lore-Hex/quill-cloud-proxy#1016), because the tooling
  keeps `ONLY_SCALE_OUT` in every setting.
- **A group stays grown.** In scale-out only, nothing shrinks a group: not
  the autoscaler, and not the deploy script, which never resizes an
  autoscaled group. A group that grows keeps its size until scale-in.

### Draining

Until scale-in, nothing needs it. Every VM the tooling deletes is in a region
whose backend is already at capacity 0, because a rollout drains first.
Scale-in is the first deletion with no drain before it.

Raising it the way this note planned does not fit. The plan was to keep the
rollout's readiness hold, set draining to 600 s and add ten minutes to every
stable wait. Per replaced VM the cost becomes 760 + 600 + up to 60 s, and a
pair of VMs in one zone goes from 25 to 47 minutes. Growing the primary's
stable wait, the secondaries' forward deadline and both recoveries by 20
minutes takes the rollout job's modelled worst case from 354.5 minutes to
434.5, against the job's limit of 355 and GitHub's of 360.

The plan instead: the draining wait takes the place of the readiness hold.
The hold (600 s) exists so that an old VM outlives its replacement's boot by
ten minutes. With draining D on a group, the group itself keeps the old VM for
D seconds after it decides to delete it. So the deploy script would set the
hold to max(0, 600 - D), where D is read live at each region's roll: the
longest draining time of any backend service that names the group, 0 if
none. D = 0 is today's argument. D = 600 is no hold and the same timeline,
plus up to 60 s per deletion. D above 600 refuses the roll before any drain.
No workflow timeout changes. The stockout tool's 900 s wait after a delete
becomes 900 + D.

It rests on one behaviour that is inferred and has to be proven first: during
the draining wait the old VM stays running and keeps answering on its own
address, so the per-region names and the reconciler see it as they do today.
Google documents that the deletion is delayed and the instance terminated
afterwards; it does not say in so many words that direct connections go on.
The proof: with draining raised, the stockout workflow's add-then-remove on
one region, which that workflow has already drained; time the delete, and
confirm the VM answers its attestation endpoint on its own address
throughout. If the inference were false, a region's own name would point at
dead VMs for the minutes their replacements need to attest, in a region
already out of canonical traffic, and the way back is draining 0 here.

The alternative keeps the hold, grows the waits by 20 minutes each and moves
two regions into a second job with its own budget and finalizer. Every
release is then up to about 50 minutes longer.

Whichever is chosen: no apply of this root may change draining while a
gateway rollout runs, in either direction, because a region's hold is
computed when its roll begins. Nothing enforces that.

## Costs and limits

- The balancer bills a listener and each gigabyte through the proxy. API
  traffic is small in bytes, so this is minor next to the VMs it fronts.
- No connection logs. A connection log line of the backend service carries
  the caller's address, and the decision is privacy first: the backend
  service keeps none, sampled or not, from before the first customer
  connection (`infra/gateway_lb.tf`; `tests/test_gateway_lb_terraform.py`
  pins it). It logged every connection while dark, until the apply of the
  change that carries this revision; entries already written stay until the
  log bucket's retention ends them. Nothing depended on these logs: the
  balancer's alerts read the DNS reconciler's own lines
  (`infra/gateway_balancer_alerts.tf`), and no log metric, sink or exclusion
  of this root names the balancer, which the same test file holds. The
  health check still logs backend health transitions, which name instances,
  not callers. The change itself was proven on a scratch backend service on
  2026-12-04, with the same scheme and protocol (global, EXTERNAL_MANAGED,
  TCP) and provider 7.46.1: created with logging on at sample rate 1.0, the
  live state matched this one's; the edit to `enable = false` planned one
  in-place update, applied in 63 s, and read back disabled, and the next plan
  was empty. Turning connection logs on again, for an incident or a
  measurement, is a reviewed change to that file with the window it is for.
- The autoscalers can grow each group from 2 VMs to 8, so the fleet from 8
  to 32, and in scale-out only a grown group keeps its size (step 5). Each
  region's quota for the machine type has to cover its ceiling, or a
  scale-out stops at the quota.
- The idle timeout is one hour. The gateway closes idle connections first
  (60 s), and sends a keep-alive every 15 s on a stream.
- A gateway that has attested once but is otherwise broken stays in the
  balancer: the check is readiness, latched at its first served
  attestation, not a continuous attestation. The reconciler keeps attesting
  every VM,
  and when one fails, the pass stops publishing the balancer's address
  (step 3).

## Decisions for the operator

- Done: step 2 needed a gateway release, with the per-image grants a release
  needs, and it rolled before `mixed`.
- Decided: the balancer does not log customers' connections (their
  addresses), at any sample rate. Connection logging was off before the
  cutover and still is ("Costs and limits").
- Done: the gateway's public trust page says that an API name may resolve
  to a load balancer that relays TCP and holds no key
  (Lore-Hex/quill-cloud-proxy#1005). "May" keeps it true in every setting.
- Whether the backup domains stay on VM addresses under `only`.
- Whether the per-region names stay on VM addresses for good or get regional
  balancers later.
- Machine size. #432 doubled it to c3-standard-8; this plan keeps
  c3-standard-4 and lets the group grow instead.
