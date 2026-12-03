# A load balancer and autoscaling for the GCP gateways

Status: step 1 (the balancer, dark) is `infra/gateway_lb.tf`, applied and
proven on 2026-12-02. Step 2's first item, the balancer writing the PROXY
line, is in that file too; the gateway release that reads the line is not out
yet. Steps 3 to 5 are planned here and not built.

## Why

The GCP gateways are four regional groups of two Confidential Space VMs.
Clients reach them through DNS: quill-cloud-proxy's reconciler attests each
VM and publishes the VMs' own addresses under the API names. That has three
limits the fleet has outgrown:

- **No scale-in, and slow rollouts.** DNS cannot stop sending a VM new
  connections while it finishes the ones it has. Removing a VM cuts its
  requests, so the groups are a fixed size, and a rollout takes a whole region
  out of DNS and waits out the record's lifetime before it replaces anything.
- **No overflow.** A client keeps the address it resolved. A saturated region
  cannot hand new connections to a region with room.
- **A fixed fleet.** The open autoscaling change (quill-cloud-proxy #432)
  could only scale out, for the first reason.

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

## Step 1: the balancer, dark (this change)

One global address, a TCP listener on 443, a TCP proxy, and one backend
service over the four groups, health-checked on the gateways' liveness port
(8081: `200 ok` while serving, `503 draining` once the workload is told to
stop). A firewall rule admits Google's health checker ranges to 8081 and
nothing else. No DNS name points at the address.

Connection draining is 0 for now. A group that is a backend waits out the
draining time before it deletes any instance it removes, a rollout's old
instances included, and the gateway rollout's waits have no room for that
yet. Step 3 raises it together with those waits.

One thing is set outside Terraform: each group's named port `tls:443`, which
the backend service resolves. The provider has no resource for a regional
group's named ports unless it owns the group, and the groups belong to the
gateway's deploy tooling. It is set once by hand
(`gcloud compute instance-groups set-named-ports <group> --region <region>
--named-ports tls:443`); step 3 makes the deploy tooling assert it.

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

**Switching it off.** Empty `local.gateway_groups` in `infra/gateway_lb.tf`
(`= {}`): the backend service keeps no backend, an in-place update that CI
applies, and the file's tests accept the empty map as that state.
Reverting the file plans deletions, which the apply's plan guard refuses, and
that blocks every later apply of the root; deleting the resources is an
operator's plan. The same list is the first thing to edit before a gateway
group is deleted or renamed: GCP will not delete a group a backend service
names, and the root's plan fails on a group it cannot find. The gateway
repository's runbooks still say the fleet has no balancer and must never get
one; they are corrected with step 3, and until then this note is the record.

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
  `PROXY_V1`, and `tests/test_gateway_lb_terraform.py` pins it. Items 2 and 3
  follow with the gateway release (Lore-Hex/quill-cloud-proxy#977, not merged
  as this is written). That release brings a deploy check with it: before it
  rolls, it reads the project's live target TCP proxies and refuses unless
  each one that has backends is set to write the line. The check reads the
  setting, not whether the setting has spread; watching the dark path fail
  for several minutes, below, is what covers that.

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
  check stays healthy, so the balancer keeps sending to it. That is harmless
  while dark. The cutover (step 4) waits until the image a rollback would
  restore also reads the line.

This is a change to the measured image.

## Step 3: the deploy tooling and the reconciler

In quill-cloud-proxy, and each one triggers a fleet rollout, so they ship
together:

- **Named port.** `deploy-gcp-mig.sh` asserts `tls:443` on create and update.
- **Reconciler.** A setting with three values. `off` is today. `mixed`
  publishes the balancer's address beside the attested VM addresses, so about
  one client in N+1 takes the balancer: a canary with no routing policy.
  `only` publishes the balancer's address alone. It applies to the canonical
  name and the names derived from it; the per-region names keep VM addresses,
  which the rollout's gates and the regional monitors need. The minimum-size
  guards (two addresses, here and in the Route 53 copy) have to count the
  balancer as enough.
- **Drains.** Today a rollout drains a region by removing it from DNS, then
  verifies the new VMs by address before DNS admits them. Behind the balancer a
  new VM would take traffic as soon as its liveness port answers, before those
  gates. The equivalent drain is the region's backend at capacity 0: no new
  connections, existing ones finish. The tooling sets it before a roll and
  restores it after the gates, and Terraform ignores that field.
- **Draining.** The rollout's stable waits gain room for the balancer's
  connection draining, and the backend service's draining time goes from 0 to
  ten minutes in the same change.
- **Autoscaler awareness.** The tooling suspends a group's autoscaler for a
  roll, never resizes an autoscaled group, and the stockout tool detaches it
  first (the decisions in #432, redone on today's tooling).

## Step 4: cutover

`mixed`, watch, then `only`. The way back at every point is the reconciler's
setting: `off` republishes the VM addresses within one pass and one record
lifetime. The balancer stays up either way.

## Step 5: autoscaling

One autoscaler per group, in Terraform: 2 to 8 VMs, 60% CPU, a 480 s
initialization period, at most one VM removed per 10 minutes. Scale-out only
until `only`; then scale-in too, since the balancer drains a VM before the
group deletes it (10 minutes, then the workload's own 90 s). TDX VMs cannot be
reserved, so a scale-out can meet a zone with none to give; the balancer
overflows to other regions meanwhile.

## Costs and limits

- The balancer bills a listener and each gigabyte through the proxy. API
  traffic is small in bytes, so this is minor next to the VMs it fronts.
- The backend service logs every connection while dark, and a log line
  carries the caller's address. Keeping, sampling or stopping that once
  customers' connections arrive is a cutover decision, for privacy first.
- The idle timeout is one hour. The gateway closes idle connections first
  (60 s), and sends a keep-alive every 15 s on a stream.
- A gateway that accepts connections but is otherwise broken stays in the
  balancer: the check is liveness. The reconciler keeps attesting every VM;
  what it should do with a failure once it no longer owns the record is part
  of step 3.

## Decisions for the operator

- Step 2 needs a gateway release, with the per-image grants a release needs.
- Whether the balancer logs customers' connections (their addresses) after
  the cutover, and at what sample rate.
- Whether the per-region names stay on VM addresses for good or get regional
  balancers later.
- Machine size. #432 doubled it to c3-standard-8; this plan keeps
  c3-standard-4 and lets the group grow instead.
