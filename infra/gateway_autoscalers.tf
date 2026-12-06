# One autoscaler for each GCP gateway group: step 5 of
# docs/design/gateway-load-balancer.md.
#
# WHAT IT RELIES ON
#
# A group that grows adds VMs the balancer sends connections to as soon as its
# health check passes. That is safe only because of three things that were
# true when this file was merged, and each must stay true:
#
#   1. The gateway's readiness endpoint, which answers only once the VM can be
#      attested, is in every serving release.
#   2. The balancer's health check (gateway_lb.tf) probes that endpoint, so a
#      VM a scale-out adds takes no balancer connection before it can attest.
#   3. quill-cloud-proxy's DNS reconciler leaves out instances a group is
#      deleting, so a per-region name never points at a VM on its way out.
#
# WHO OWNS WHAT
#
# The policy is this file's: the size bounds, the CPU target, the
# initialization period and the scale-in control. The mode is the gateway
# tooling's (tools/gcp-mig-autoscaler.sh in quill-cloud-proxy), and Terraform
# ignores it after it has created the autoscaler (lifecycle, below):
#
#   - suspend sets OFF before a region is drained or rolled, so every VM in
#     the region passes the rollout's gates and the group keeps the size the
#     rollout's waits were budgeted for;
#   - resume sets ONLY_SCALE_OUT after the region is promoted, recovered or
#     cleaned up, in every balancer setting, `only` included, and sets an
#     autoscaler it finds ON back to it (Lore-Hex/quill-cloud-proxy#1016);
#   - detach deletes the autoscaler before the stockout workflow resizes the
#     group and deletes VMs by name (tools/relieve-mig-stockout.py refuses a
#     group that still has one). The next apply of this root creates it again.
#
# The tooling finds an autoscaler through the group it targets (the group's
# own record embeds the autoscaler attached to it, and gcloud's
# update-autoscaling and stop-autoscaling take the group's name), never by
# the autoscaler's name or description. Each is named after its group anyway,
# as gcloud names the autoscalers it creates.
#
# Terraform writes the mode only when it creates an autoscaler, and then it
# writes ONLY_SCALE_OUT: a new or recreated autoscaler never starts in ON.
# Nothing sets ON. Scale-in waits for the balancer's draining to be raised
# from 0 (gateway_lb.tf): with draining 0 the group deletes a VM without
# letting its connections finish. The design note has the plan.
#
# THE CEILING
#
# max_replicas is the most VMs any one group may have. Several things count
# the VMs of a group or of the fleet; the design note (step 5, "The ceiling")
# lists them with the limit each one sets. Before raising it, check that list.
#
# NEVER DURING A GATEWAY ROLLOUT
#
#   - An apply that creates an autoscaler: this file's first apply, or the
#     first apply after the stockout workflow detached one. A rollout reads
#     whether a group is autoscaled when it starts, and an autoscaler created
#     after its suspend step is never suspended: it can add a VM mid-roll.
#   - An apply that changes the policy. An update sends the whole policy, the
#     mode included as Terraform last read it, so a mode the tooling changed
#     between the plan and the apply is put back. (Inferred from the
#     provider's update, not observed.)
#
# CI's apply refuses both: scripts/deploy/check_gateway_autoscaler_plan.py
# refuses a plan that changes any autoscaler while the deploy journal holds
# the gcp gateway lease or a gateway workflow run is unfinished, and when it
# cannot read either. That is a timing margin, not a lock (the design note
# has the numbers). An apply run by hand has no such guard.
#
# Removing a group from local.gateway_groups (gateway_lb.tf) plans this
# file's autoscaler for it as a deletion, which the apply's plan guard
# refuses: deleting one is an operator's plan, like the rest of a group's
# removal there.

resource "google_compute_region_autoscaler" "gateway" {
  for_each = local.gateway_groups

  project     = local.gcp_project_id
  name        = each.value.name
  region      = each.value.region
  target      = "projects/${local.gcp_project_id}/regions/${each.value.region}/instanceGroupManagers/${each.value.name}"
  description = "Scales the gateway group ${each.value.name}. Policy: quill-router infra/gateway_autoscalers.tf. Mode: quill-cloud-proxy tools/gcp-mig-autoscaler.sh."

  autoscaling_policy {
    # Two is each group's fixed size before this file, so creating the
    # autoscaler resizes nothing. Sixteen is the ceiling for a c3-standard-4
    # group, so 64 VMs in the fleet. The design note (step 5, "The ceiling")
    # has the reasons and what had to be true before it was raised from 8.
    min_replicas = 2
    max_replicas = 16

    # How long the autoscaler disregards a new VM's CPU: its boot and the
    # workload's start are not load.
    cooldown_period = 480

    # Created scale-out only. Ignored afterwards: the tooling owns it.
    mode = "ONLY_SCALE_OUT"

    # Below the backend's balancing limit (max_utilization 0.8, gateway_lb.tf)
    # on purpose: a region grows before the balancer spills its new
    # connections to the next region.
    cpu_utilization {
      target = 0.6
    }

    # For scale-in, when the tooling sets ON: at most one VM removed in any
    # ten minutes. Inert while the mode is ONLY_SCALE_OUT or OFF.
    scale_in_control {
      max_scaled_in_replicas {
        fixed = 1
      }
      time_window_sec = 600
    }
  }

  lifecycle {
    # The mode, and nothing else. Without it an apply during a roll would
    # undo the tooling's suspend, and an apply under `only` would turn
    # scale-in off. A list, so its one element's field can be named.
    ignore_changes = [autoscaling_policy[0].mode]
  }
}
