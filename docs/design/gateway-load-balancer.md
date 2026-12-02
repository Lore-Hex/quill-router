# A load balancer and autoscaling for the GCP gateways

Status: step 1 (the balancer, dark) is `infra/gateway_lb.tf`. Steps 2 to 5
are planned here and not built.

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
before step 2 and, for the second, step 3.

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

The gateway has to read the PROXY protocol v1 line the balancer can prepend,
and only from a peer inside Google's proxy ranges: a caller on the Internet
cannot use those source addresses, and a direct caller sends no such line. It
has to accept a proxied connection with or without the line, so that the
gateway release and the balancer's `proxy_header = "PROXY_V1"` switch can ship
in either order. This is a change to the measured image.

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
