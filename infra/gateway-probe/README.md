# Independent regional gateway test listener

This is a **review/staging root**, not part of the production Terraform root.
The PR workflow uses a mock provider and no backend or cloud credentials.
No production workflow invokes it. Do not merge an infrastructure apply, change customer
DNS, or retire an existing check as part of reviewing it.

On December 6, GCP rejected the production region drain with
`INCOMPATIBLE_BACKEND_SERVICES`: a second service referred to the **same**
instance group at capacity 1 while the production service needed capacity 0.
Updating just the TLS policy, retrying, or ignoring that error cannot drain
the region. The incompatible *old* attachment must be removed through a
separately reviewed migration; merely adding this listener does not fix it.

The replacement (`tr-gateway-probe-<key>`) uses one zonal
`GCE_VM_IP_PORT` network endpoint group per allowed MIG zone. It targets
the current gateway VMs' private IPv4 addresses on port 443, not the MIG
as a backend. It has its own TCP proxy with PROXY_V1, the existing production
readiness check, no connection logging, and no DNS publication. Do not output
its address in public logs. A NEG uses connection capacity, not the
production group's utilization setting; its synthetic capacity is independent.
See [Google's backend guidance](https://docs.cloud.google.com/load-balancing/docs/backend-service#instance_groups).

**One locked GCS state per region.** Never use the production infra state.
For an authorized rehearsal, initialize with the reviewed backend bucket and
a unique prefix ending in the region. Use a private temporary work directory
for inventory, saved plans and plan JSON. Those files contain VM addresses.
Never commit or post them. Initial provisioning requires its own reviewed
create-only plan: only this region's probe address, forwarding rule, proxy,
backend, NEGs, endpoints and local VM identity records. No DNS, firewall,
instance template, production backend, IAM or key change is needed here.

**Membership is not automatic on the Google side.** After any replacement
or resize, and before *each* dark-path gate, under the region's existing
rollout lock:

1. Generate fresh tfvars with `python3 membership.py snapshot REGION`
   (stdout goes to a private tfvars JSON file). It checks the stable MIG,
   numeric instance IDs, network, target template and allowed zones. Use a
   reviewed Terraform version and the checked-in provider lock.
2. Create a saved Terraform plan with those tfvars and refresh enabled.
   Pipe `terraform show -json PLAN` into `python3 membership.py check-plan REGION`.
   The guard rejects stale snapshots, unknown target fields, foreign projects
   or groups, and changes other than this probe's endpoint membership and
   local VM identity records. A zone-set or listener change needs a separate
   review. Apply only that saved plan, never a fresh unreviewed plan.
3. Run `python3 membership.py verify REGION --approved-digest SHA256 --gateway-checkout REVIEWED_TREE`.
   It requires exact endpoint and healthy target sets, the correct listener
   and proxy, and strict same-socket attestation through the actual listener
   against the independently approved digest. It re-reads the topology and
   MIG afterwards. Missing or stale members, changed VMs, absent proof, or
   timeout are a stop, never a skipped test or a direct-IP substitute.

**Before rollout integration:** rehearse with a disposable fleet. Prove the
production-equivalent backend can go 1 → 0 → 1 while the test path remains
reachable at 0, and that scale-out, same-name replacement, wrong image and
unhealthy targets stop admission when expected. In production, change the
rollout to run the membership sync and verifier before clearing its drain.
Keep its existing per-instance proofs, canonical drain and holdback,
streaming, billing and rollback checks. Only then retire obsolete attachments
with a separate reviewed plan. No rehearsal or production migration is
implied by passing the offline tests.
