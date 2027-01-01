# W7 (docs/design/fast-admission-production-rollout.md): the fast path's
# alerting. A node's service writes each alert as an ERROR entry of the log
# fastpath_journal, labelled fastpath_alert with the alert's kind
# (writeAlert in fastpath/internal/service; the node's Ops Agent carries the
# journal there, infra/fastpath_node_startup.sh.tftpl). A policy for each
# kind opens an incident on its entries and, but for the few that need no
# one (fastpath_alert_kinds_unnotified), notifies; one on the lag of the stager's subscription
# and each topic's archive; two longer-lag pages on the stager's and the
# records archive's subscriptions (one hour and seven days,
# docs/design/fast-admission-terminals.md section 4.3); two on the auditor's,
# which a member whose commits are wedged stops (2026-10-26): its oldest
# unacked message, at a tighter threshold than the others', and messages
# waiting while none is acked; and one on the fleet audit's summary line gone
# quiet. What each means and what to do: docs/runbooks/fastpath-alerts.md.
#
# The channel exists already (the reliability scripts made it) and is
# read here, not managed. The applying identity's role adds and changes
# policies but cannot delete one (trustedRouterAlertReconciler,
# scripts/deploy/gateway_reliability_iam.sh): a change that replaces a
# policy, or a kind taken off the list, needs an operator.

data "google_monitoring_notification_channel" "fastpath_oncall" {
  project      = local.gcp_project_id
  display_name = "TrustedRouter Spanner on-call"
}

locals {
  fastpath_alert_channels = [
    data.google_monitoring_notification_channel.fastpath_oncall.name,
  ]
  # Each region's auditor subscription, which has policies of its own below: a
  # member wedged on it holds its leases' keys shut.
  fastpath_auditor_subscriptions = [
    google_pubsub_subscription.fastpath_auditor.name,
    google_pubsub_subscription.fastpath_second["auditor"].name,
  ]
  # The subscriptions held to the ten-minute lag: every other one.
  fastpath_lag_subscriptions = concat(
    [
      google_pubsub_subscription.fastpath_stager.name,
      google_pubsub_subscription.fastpath_second["stager"].name,
    ],
    [for subscription in google_pubsub_subscription.fastpath_archive : subscription.name],
    [for subscription in google_pubsub_subscription.fastpath_second_archive : subscription.name],
  )
  # The two of each region that hold a confirmed settle's published record until
  # the stager stages it or the archive writes it, which is the full record that
  # the auditor writes a marked settle's generation record and key usage from
  # (docs/design/fast-admission-terminals.md section 4.3): the
  # stager's and the records archive's, not the settle log's archive or the
  # auditor's.
  fastpath_record_lag_subscriptions = [
    google_pubsub_subscription.fastpath_stager.name,
    google_pubsub_subscription.fastpath_archive["records"].name,
    google_pubsub_subscription.fastpath_second["stager"].name,
    google_pubsub_subscription.fastpath_second_archive["records"].name,
  ]
  # Every kind of fastpath/internal/auditor/alerts.go, the fleet audit's
  # (the Kind constants of fastpath/internal/auditor/fleet.go), the edge's
  # (the Alert constants of fastpath/internal/edge: shadow_full.go's decide
  # shadow and decide_path.go's decide path), and "other", which the service
  # gives an alert of no kind it knows. A policy each: Cloud
  # Monitoring sends a policy at most 20 notifications a day, so a kind that
  # keeps firing cannot use up a money fault's.
  fastpath_alert_kinds = toset([
    "gap",
    "audit_fault",
    "fault_usage",
    "unreadable_record",
    "unappliable_record",
    "record_of_no_lease",
    "record_of_other_region",
    "unknown_record_kind",
    "full_record_of_no_authorization",
    "full_record_of_no_lease",
    "unreadable_pending_work",
    "no_boot_binding",
    "drain_overdue",
    "pending_work_overdue",
    "retire_overdue",
    "commit_too_large",
    "commit_mutation_underestimate",
    "lease_quarantined",
    "commit_failures_repeated",
    "record_compare_diff",
    "record_compare_late",
    "settle_quarantined",
    "fleet_audit_fault",
    "fleet_audit_stale",
    "edge_would_admit_python_refused",
    "edge_decide_unavailable",
    "edge_decide_unavailable_sustained",
    "edge_decide_pass_slow",
    "edge_decide_window_unread",
    "edge_decide_cap_unread",
    "edge_window_race",
    "edge_funding_race",
    "other",
  ])
  # The kinds whose policy opens an incident, at WARNING, and notifies no
  # one: one occurrence the path answers in full and the runbook asks
  # nothing of, while what persists raises a kind that notifies.
  # edge_decide_unavailable: a period's answers whose insert's outcome is
  # not known, each Python's retryable 503 with the hold kept
  # (docs/design/fast-admission-e2-decide.md section 8.4), as Python
  # answers its own; three such periods in a run raise
  # edge_decide_unavailable_sustained, which notifies.
  fastpath_alert_kinds_unnotified = toset([
    "edge_decide_unavailable",
  ])
}

resource "google_monitoring_alert_policy" "fastpath_alert" {
  for_each = local.fastpath_alert_kinds

  project      = local.gcp_project_id
  display_name = "TR Fast path: ${each.key}"
  combiner     = "OR"
  severity     = contains(local.fastpath_alert_kinds_unnotified, each.key) ? "WARNING" : "ERROR"

  conditions {
    display_name = "A fast path node wrote a ${each.key} alert"
    condition_matched_log {
      filter = join(" AND ", [
        "logName=\"projects/${local.gcp_project_id}/logs/fastpath_journal\"",
        "labels.fastpath_alert=\"${each.key}\"",
        "severity>=ERROR",
      ])
    }
  }

  # A fault can write an alert per record it meets (2,222 lines in one P1
  # run): one notification per five minutes, the incident closing on its
  # own half an hour after the last. A log-matched policy must carry the
  # rate limit; the API refuses one without it.
  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }

  documentation {
    content   = "A fast path node wrote a `${each.key}` alert; the entry's `subject` identifies what triggered it (a lease, an authorization, a workspace for the fleet audit, or aggregate counts and classes such as `commit_failures_repeated` and `commit_mutation_underestimate`). What it means and what to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = contains(local.fastpath_alert_kinds_unnotified, each.key) ? [] : local.fastpath_alert_channels
}

resource "google_monitoring_alert_policy" "fastpath_subscription_lag" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: subscription lag"
  combiner     = "OR"
  severity     = "ERROR"

  # An archive writes a file every max_duration (60 s), so its oldest
  # message is up to a minute old in the normal course; ten minutes, held
  # for five, is past that for every subscription, with nine minutes for
  # Pub/Sub's writer to fall behind (it does, for a few minutes, in bursts)
  # before it pages.
  conditions {
    display_name = "A fast path subscription's oldest unacked message is over ten minutes old"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"pubsub_subscription\"",
        "metric.type = \"pubsub.googleapis.com/subscription/oldest_unacked_message_age\"",
        "resource.labels.subscription_id = one_of(${join(", ", [for name in local.fastpath_lag_subscriptions : "\"${name}\""])})",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 600
      duration        = "300s"

      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "A fast path subscription is behind: the incident's resource names it (stager, settle-log-archive or records-archive, or us-east4's, which end in the region). What to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

resource "google_monitoring_alert_policy" "fastpath_record_lag_one_hour" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: record subscription lag, one hour"
  combiner     = "OR"
  severity     = "ERROR"
  enabled      = true

  # docs/design/fast-admission-terminals.md section 4.3: the first of the two
  # pages watching stager and records-archive (31-day retention). The auditor
  # writes a marked settle's production generation record and key usage from the
  # staged full record; of a settle that has no mark the router writes both
  # itself (typed_finalize_leased_result). stager stages full records for unretired
  # leases so pending packs with settle or reap winners can write the
  # tr_lease_record generation rows (outcome messages and
  # retired leases need no staging, and refunds and releases need no staged
  # body), while records-archive copies every topic message to Cloud Storage.
  # On a stalled
  # subscription whose oldest message ages steadily with continuous telemetry,
  # the ten-minute policy fires about fifty minutes earlier, though a backlog
  # can sit above ten minutes for hours before reaching one hour (and a gap in
  # the metric can delay either page). Duration is 300 s over 60 s aligned
  # samples, matching fastpath_subscription_lag and staying well under Cloud
  # Monitoring's 25-hour lookback limit because the metric itself reports the
  # message's age. With evaluation_missing_data unset (Cloud Monitoring's
  # default), a violation already underway can complete its 300 s duration
  # during a metric gap (so a single violating sample followed by missing data
  # can still trip the page), an open incident stays open through a gap until a
  # nonviolating sample arrives or auto_close expires, and a gap before
  # violating samples arrive delays discovery.
  conditions {
    display_name = "The stager or records archive subscription's oldest unacked message is over one hour old"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"pubsub_subscription\"",
        "metric.type = \"pubsub.googleapis.com/subscription/oldest_unacked_message_age\"",
        "resource.labels.subscription_id = one_of(${join(", ", [for name in local.fastpath_record_lag_subscriptions : "\"${name}\""])})",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 3600
      duration        = "300s"

      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }

      trigger {
        count = 1
      }
    }
  }

  # Once a sample at or below 3,600 s arrives, Cloud Monitoring closes the
  # incident. With evaluation_missing_data unset, an open incident stays open
  # through a telemetry gap until a nonviolating sample arrives or this 24-hour
  # auto_close expires, avoiding a false resolved notice during a brief gap
  # while the subscription is still behind.
  alert_strategy {
    auto_close = "86400s"
  }

  documentation {
    content   = "The stager or records-archive subscription's oldest unacked message is over an hour old; the incident's resource names which. What to do: docs/runbooks/fastpath-alerts.md, \"Record subscription lag at one hour\"."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

resource "google_monitoring_alert_policy" "fastpath_record_lag_seven_days" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: record subscription lag, seven days"
  combiner     = "OR"
  severity     = "CRITICAL"
  enabled      = true

  # docs/design/fast-admission-terminals.md section 4.3: the louder page on
  # stager and records-archive once a message has waited over seven days, when
  # at most 24 days remain before Pub/Sub drops that message at 31 days.
  # Duration is 300 s over 60 s aligned samples, well under Cloud Monitoring's
  # 25-hour lookback limit because oldest_unacked_message_age already carries
  # the cumulative age. With evaluation_missing_data unset (Cloud Monitoring's
  # default), a violation already underway can complete its 300 s duration
  # during a metric gap (so a single violating sample followed by missing data
  # can still trip the page), an open incident stays open through a gap until a
  # nonviolating sample arrives or auto_close expires, and a gap in the metric
  # can delay the page so fewer than 24 days remain when it fires.
  conditions {
    display_name = "The stager or records archive subscription's oldest unacked message is over seven days old"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"pubsub_subscription\"",
        "metric.type = \"pubsub.googleapis.com/subscription/oldest_unacked_message_age\"",
        "resource.labels.subscription_id = one_of(${join(", ", [for name in local.fastpath_record_lag_subscriptions : "\"${name}\""])})",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 604800
      duration        = "300s"

      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }

      trigger {
        count = 1
      }
    }
  }

  # Cloud Monitoring's longest auto_close (seven days). With
  # evaluation_missing_data unset, an open CRITICAL incident stays open through
  # a telemetry gap until a nonviolating sample arrives or this seven-day
  # auto_close expires, rather than silently closing when at most 24 days
  # remain before Pub/Sub drops the observed unacknowledged message (the
  # current age cannot show that no older message already expired). What an expiry
  # costs depends on the subscription and message kind: in stager, outcome
  # messages are acknowledged without staging and retired leases need no
  # staging (fastpath/internal/auditor/staging.go), and refund or release
  # winners need no staged body (fastpath/internal/auditor/pending.go), so
  # dropping a message from stager sticks a pack only when it is a full record
  # matching an active settle or reap winner (blocking its tr_lease_record
  # generation row in fastpath/internal/store/records.go,
  # outcome publishes and lease retirement, and, of a marked settle, its
  # production generation record and key usage); dropping a message from
  # records-archive alone loses only its archived Avro copy without sticking
  # packs. A confirmed marked settle's production generation record and key
  # usage are lost only if both stager and records-archive lose its winning full
  # record. Once a sample at or below 604,800 s arrives, Cloud
  # Monitoring closes the incident.
  alert_strategy {
    auto_close = "604800s"
  }

  documentation {
    content   = "The stager or records-archive subscription's oldest unacked message is over seven days old; the incident's resource names which. At most 24 days remain before Pub/Sub drops that message at 31 days. What to do: docs/runbooks/fastpath-alerts.md, \"Record subscription lag at seven days\"."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

resource "google_monitoring_alert_policy" "fastpath_auditor_lag" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: auditor lag"
  combiner     = "OR"
  severity     = "ERROR"

  # A healthy auditor acknowledges a record within a second or two of its
  # delivery (a round of commits every second), and its oldest message is a
  # few seconds old. A member with a call stuck for a minute stops itself
  # (auditor.CommitStall), and its records come back to the
  # others within seconds; two minutes, held for one, is past both, and
  # fires on a wedged member the watchdog did not stop, on every member
  # stuck at once, or on a backlog of many batches worth a look.
  conditions {
    display_name = "The auditor subscription's oldest unacked message is over two minutes old"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"pubsub_subscription\"",
        "metric.type = \"pubsub.googleapis.com/subscription/oldest_unacked_message_age\"",
        "resource.labels.subscription_id = one_of(${join(", ", [for name in local.fastpath_auditor_subscriptions : "\"${name}\""])})",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 120
      duration        = "60s"

      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "The fast path auditor is behind: its subscription's oldest unacked message is over two minutes old. What to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

resource "google_monitoring_alert_policy" "fastpath_auditor_no_acks" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: auditor acknowledges nothing"
  combiner     = "OR"
  severity     = "ERROR"

  # Messages waiting at every reading of the last five minutes and not one
  # acknowledged: the subscription has stopped, not slowed. After a gap in the
  # metric one reading is enough, so a page can come early.
  # The ack count can be absent rather than zero when nothing is acked, so
  # the query keeps the waiting series unless a nonzero ack rate matches
  # it, which a threshold condition cannot say. It is a policy of its own,
  # as a query condition is kept apart from threshold ones.
  conditions {
    display_name = "The auditor subscription has messages waiting and no acks for five minutes"
    condition_prometheus_query_language {
      query               = <<-EOT
        min_over_time(pubsub_googleapis_com:subscription_num_undelivered_messages{monitored_resource="pubsub_subscription",subscription_id=~"${join("|", local.fastpath_auditor_subscriptions)}"}[5m]) > 0
        unless on (subscription_id)
        sum by (subscription_id) (rate(pubsub_googleapis_com:subscription_ack_message_count{monitored_resource="pubsub_subscription",subscription_id=~"${join("|", local.fastpath_auditor_subscriptions)}"}[5m])) > 0
      EOT
      evaluation_interval = "60s"
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "The fast path auditor has acknowledged nothing for five minutes while messages wait on its subscription. After a gap in the metric one reading is enough, so look at the subscription's oldest message first. What to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

# The fleet audit's line (FleetSummaryLine in
# fastpath/internal/auditor/fleet.go), which whichever node owns the ring key
# fleet-audit writes as each pass begins, every 30 minutes as it goes and as
# it ends, a pass an hour, counted from the nodes' journal: the lines are
# never more than an hour and a minute apart, though a pass may run its
# whole hour. No line from any node for 90 minutes is fleet_audit_stale: no
# owner runs it, or its owner cannot read the workspaces due. A node cannot
# see its own silence, so this is Cloud Monitoring's to see, where a leased
# workspace left unaudited is the owner's own fleet_audit_stale alert above.
# The count is summed over the nodes, so the key moving from one node to
# another is not an absence. The policy is on with the nodes' attribute
# (local.fastpath_fleet_audit in infra/fastpath.tf), so it pages nobody
# while the audit is dark.
locals {
  fastpath_fleet_audit_summary_filter = join(" AND ", [
    "logName=\"projects/${local.gcp_project_id}/logs/fastpath_journal\"",
    "jsonPayload.MESSAGE:\"fastpath fleet audit: due=\"",
  ])
}

resource "google_logging_metric" "fastpath_fleet_audit_summary" {
  project     = local.gcp_project_id
  name        = "fastpath_fleet_audit_summary"
  description = "A fast path node wrote one of the fleet audit's lines, a pass's start, progress or summary (docs/design/fast-admission-widening.md section 7)."
  filter      = local.fastpath_fleet_audit_summary_filter

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "fastpath_fleet_audit_absent" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: fleet_audit_stale, no summary"
  combiner     = "OR"
  severity     = "ERROR"
  enabled      = local.fastpath_fleet_audit

  conditions {
    display_name = "No fast path node wrote a fleet audit line for 90 minutes"
    condition_absent {
      filter = join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.fastpath_fleet_audit_summary.name}\"",
      ])
      duration = "5400s"

      aggregations {
        alignment_period     = "600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "No fast path node has written any of the fleet audit's lines, a pass's start, progress or summary (`fastpath fleet audit: due=...`), for 90 minutes: `fleet_audit_stale`. What to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

# The record comparer's line (CompareSummaryLine in
# fastpath/internal/auditor/compare.go), which whichever node owns the ring
# key record-compare writes once a window is read, whether it finished or
# not and a quiet window too: a line every ten minutes while the comparer
# keeps up. No line for 45 minutes is no node comparing, or a window that
# takes too long to read for it to keep up. A node that takes the key reads
# the hour before, so a silence misses a window only if no node compares for
# longer than that, or if the comparer was behind already; three failed reads
# miss one too, with lines that say complete=false, which this does not see. Nor does it see a comparer that
# never wrote a line since the policy was last changed: an absence is of a
# series that had a point since (docs/runbooks/fastpath-deploy.md, "Turning the
# record comparer on"). A node cannot see its own silence, so this is Cloud
# Monitoring's to see, as the fleet audit's is, and is summed over the nodes
# for the same reason. The policy is on with the pin of a release that
# compares (local.fastpath_record_compare in infra/fastpath.tf).
locals {
  fastpath_record_compare_filter = join(" AND ", [
    "logName=\"projects/${local.gcp_project_id}/logs/fastpath_journal\"",
    "jsonPayload.MESSAGE:\"fastpath record compare: window_start=\"",
  ])
}

resource "google_logging_metric" "fastpath_record_compare_window" {
  project     = local.gcp_project_id
  name        = "fastpath_record_compare_window"
  description = "A fast path node read a window of settles and compared their full records with Python's rows (docs/design/fast-admission-terminals.md section 8, step 7)."
  filter      = local.fastpath_record_compare_filter

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "fastpath_record_compare_absent" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: record comparer, no window read"
  combiner     = "OR"
  severity     = "ERROR"
  enabled      = local.fastpath_record_compare

  conditions {
    display_name = "No fast path node wrote a record comparer line for 45 minutes"
    condition_absent {
      filter = join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.fastpath_record_compare_window.name}\"",
      ])
      duration = "2700s"

      aggregations {
        alignment_period     = "600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    content   = "No fast path node has written the record comparer's line (`fastpath record compare: window_start=...`) for 45 minutes, so settles are not being compared. After an hour, or sooner if the comparer was behind, windows are missed. What to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

# The edge's settle comparison difference line (settle_compare.go logDiff,
# written by service.go through writeError at journald err priority <3> as
# plain text). Step 10's shadow comparison and step 11's reference hundredth
# must have zero differences (docs/design/fast-admission-terminals.md section
# 8.1, "The reference after a cut-over"). The line begins with the event's
# name, so the pattern is held to the start: another line can carry the name in
# an id that it was given. The space after it keeps longer names out.
locals {
  fastpath_settle_differs_filter = join(" AND ", [
    "logName=\"projects/${local.gcp_project_id}/logs/fastpath_journal\"",
    "labels.unit=\"fastpath.service\"",
    "jsonPayload.MESSAGE=~\"^fastpath[.]settle_differs \"",
    "severity>=ERROR",
  ])
}

resource "google_logging_metric" "fastpath_settle_differs" {
  project     = local.gcp_project_id
  name        = "fastpath_settle_differs"
  description = "A fast path node wrote a fastpath.settle_differs line (docs/design/fast-admission-terminals.md section 8.1)."
  filter      = local.fastpath_settle_differs_filter

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "fastpath_settle_differs" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: settle_differs"
  combiner     = "OR"
  severity     = "ERROR"

  conditions {
    display_name = "A fast path node wrote a fastpath.settle_differs line"
    condition_matched_log {
      filter = local.fastpath_settle_differs_filter
    }
  }

  # As the other log-matched policies: one notification per five minutes, the
  # incident closing on its own half an hour after the last line.
  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }

  documentation {
    content   = "A fast path node wrote a `fastpath.settle_differs` line; the line names the authorization, what differed and Python's status. What it means and what to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

# The edge's heartbeat comparison difference line (heartbeat_compare.go logDiff
# and logOwnerDiff), written and matched as the settle's above. Step 13's
# comparison and step 14's reference hundredth must have none. A heartbeat's
# line waits in a queue that a node drops when it is full or its shutdown runs
# out of time, and the counts keep the difference: so a minute with "differs"
# among its ends, or with any entry in its diffs (including an owner verdict
# that is not as the rules have it), is matched too.
locals {
  fastpath_heartbeat_differs_filter = join(" AND ", [
    "logName=\"projects/${local.gcp_project_id}/logs/fastpath_journal\"",
    "labels.unit=\"fastpath.service\"",
    "((severity>=ERROR AND jsonPayload.MESSAGE=~\"^fastpath[.]heartbeat_differs \") OR jsonPayload.MESSAGE=~\"^([0-9/]+ [0-9:.]+ )?fastpath edge heartbeats: .*( ends=[{][^}]*\\\"differs\\\":[1-9]| diffs=[{][^}]*:[1-9])\")",
  ])
}

resource "google_logging_metric" "fastpath_heartbeat_differs" {
  project     = local.gcp_project_id
  name        = "fastpath_heartbeat_differs"
  description = "A fast path node wrote a fastpath.heartbeat_differs line, or a minute's counts with a difference (docs/design/fast-admission-terminals.md section 8.1)."
  filter      = local.fastpath_heartbeat_differs_filter

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "fastpath_heartbeat_differs" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: heartbeat_differs"
  combiner     = "OR"
  severity     = "ERROR"

  conditions {
    display_name = "A fast path node wrote a fastpath.heartbeat_differs line or counted one"
    condition_matched_log {
      filter = local.fastpath_heartbeat_differs_filter
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }

  documentation {
    content   = "A fast path node wrote a `fastpath.heartbeat_differs` line, or counted a difference in its minute's counts. The line names the authorization, what differed and the edge's answer beside Python's, or beside the front door's. What it means and what to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

# That the two comparisons go on. A node writes the period's counts once a
# minute (settle.go flush, heartbeat.go snapshot), with "same" or "differs"
# among the ends of a minute in which it compared one; the logger puts the date
# and the time before the line's words. A comparison that has stopped has no
# difference either, so the two policies above say nothing of it: this one says
# that for about twelve hours no such minute of any node reached Monitoring.
# Twelve, as traffic can be quiet for two or three, and once the edge answers a
# route for every workspace only the hundredth it holds back is still compared.
# Each is on while its route sends everything through the edge: the weight
# (fastpath_edge_backend.tf) is 100, and the balancer has the route at all
# (control_terminal_backend.tf). At a smaller weight whole hours can pass with
# nothing to compare, and the step's own hourly reads stand in for it. A route
# that is taken out for good keeps its entry, with on = false: the apply does
# not delete a policy.
locals {
  fastpath_compared = {
    settle    = { line = "settles", on = local.terminal_c1_route_enabled && local.fastpath_edge_settle_weight == 100 }
    heartbeat = { line = "heartbeats", on = local.terminal_c1_route_enabled && local.fastpath_edge_heartbeat_weight == 100 }
  }
}

resource "google_logging_metric" "fastpath_compared" {
  for_each    = local.fastpath_compared
  project     = local.gcp_project_id
  name        = "fastpath_${each.key}_compared"
  description = "A minute in which a fast path node compared a ${each.key} with Python's (docs/design/fast-admission-terminals.md section 8.1)."
  filter = join(" AND ", [
    "logName=\"projects/${local.gcp_project_id}/logs/fastpath_journal\"",
    "labels.unit=\"fastpath.service\"",
    "jsonPayload.MESSAGE=~\"^([0-9/]+ [0-9:.]+ )?fastpath edge ${each.value.line}: .* ends=[{][^}]*\\\"(same|differs)\\\":[1-9]\"",
  ])

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "fastpath_compared_absent" {
  for_each     = local.fastpath_compared
  project      = local.gcp_project_id
  display_name = "TR Fast path: no ${each.key} compared"
  combiner     = "OR"
  severity     = "ERROR"
  enabled      = each.value.on

  conditions {
    display_name = "No point of a compared ${each.key} for about twelve hours"
    condition_absent {
      filter = join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.fastpath_compared[each.key].name}\"",
        # The nodes of every region that the balancer sends to, counted together
        # by their zones, so another region's test traffic cannot keep this quiet.
        # This watches for nothing compared in any region; fastpath_answered_uncompared
        # below watches each region on its own while it answers traffic.
        "resource.labels.zone = monitoring.regex.full_match(\"(${join("|", local.fastpath_edge_regions)})-[a-z]\")",
      ])
      # With the ten minutes that a point stays in the window below: twelve hours.
      duration = "42600s"

      aggregations {
        alignment_period     = "600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  # The longest that Monitoring takes. It closes an incident once the policy has
  # had no data for this long, and here no data is the fault itself: a short time
  # would say "resolved" while still nothing is compared. A compared one closes it.
  alert_strategy {
    auto_close = "604800s"
  }

  documentation {
    content   = "For about twelve hours Monitoring has had no point of a ${each.key} that a fast path node compared with Python's, so a wrong one may raise no alert. What to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

# How many settles or heartbeats the edge answered itself in a node's minute,
# taken from "answered" inside ends={...} (not the answered=N field before it).
resource "google_logging_metric" "fastpath_answered" {
  for_each    = local.fastpath_compared
  project     = local.gcp_project_id
  name        = "fastpath_${each.key}_answered"
  description = "How many ${each.value.line} a fast path node answered itself in a minute (docs/design/fast-admission-regions.md section 9)."
  filter = join(" AND ", [
    "logName=\"projects/${local.gcp_project_id}/logs/fastpath_journal\"",
    "labels.unit=\"fastpath.service\"",
    "jsonPayload.MESSAGE=~\"^([0-9/]+ [0-9:.]+ )?fastpath edge ${each.value.line}: .* ends=[{][^}]*\\\"answered\\\":[1-9]\"",
  ])
  value_extractor = "REGEXP_EXTRACT(jsonPayload.MESSAGE, \" ends=[{][^}]*\\\"answered\\\":([1-9][0-9]*)\")"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "1"
  }

  # DISTRIBUTION requires bucket_options; the policy below reads only _sum.
  bucket_options {
    exponential_buckets {
      num_finite_buckets = 16
      growth_factor      = 2
      scale              = 1
    }
  }
}

# How many of a kind a region answers in twelve hours before none compared is a
# fault. One authorization in a hundred is held back and compared, chosen by its
# hash. Each has one settle, so 2000 settles with none compared have a chance of
# about 0.99^2000 = 2e-9. A stream's heartbeats are all held back or none is, so
# what counts is the streams: 20000 heartbeats are 2000 streams at ten each. A
# few hundred very long streams could still page alone, and the runbook says how
# to tell.
locals {
  fastpath_answered_least = { settle = 2000, heartbeat = 20000 }
}

# Per-region watch alongside fastpath_compared_absent. With nothing answered or
# compared in any region only fastpath_compared_absent speaks; what one of two
# regions compares keeps it quiet, and then only this policy speaks of the other.
# A region that answered fewer has no part in it.
resource "google_monitoring_alert_policy" "fastpath_answered_uncompared" {
  for_each     = local.fastpath_compared
  project      = local.gcp_project_id
  display_name = "TR Fast path: ${each.key}s answered and none compared"
  combiner     = "OR"
  severity     = "ERROR"
  enabled      = each.value.on

  conditions {
    display_name = "A region answered many ${each.key}s in twelve hours and compared none"
    condition_prometheus_query_language {
      query               = <<-EOT
        sum by (region) (label_replace(increase(logging_googleapis_com:user_${google_logging_metric.fastpath_answered[each.key].name}_sum{monitored_resource="gce_instance"}[12h]), "region", "$1", "zone", "(.*)-[a-z]")) > ${local.fastpath_answered_least[each.key]}
        unless on (region)
        sum by (region) (label_replace(increase(logging_googleapis_com:user_${google_logging_metric.fastpath_compared[each.key].name}{monitored_resource="gce_instance"}[12h]), "region", "$1", "zone", "(.*)-[a-z]")) > 0
      EOT
      duration            = "0s"
      evaluation_interval = "300s"
    }
  }

  alert_strategy {
    auto_close = "21600s"
  }

  documentation {
    content   = "Over the last twelve hours a fast path region answered more than ${local.fastpath_answered_least[each.key]} ${each.key}s and compared none with Python's, so a wrong one there may raise no alert. What to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}

# The second region's check (docs/design/fast-admission-regions.md, section 6):
# each of its nodes checks itself every minute and writes one line. No passing one
# from any of them for fifteen minutes pages; one bad minute pages no one. On while
# the region has a node.
locals {
  fastpath_cell_check_ok_filter = join(" AND ", [
    "logName=\"projects/${local.gcp_project_id}/logs/fastpath_journal\"",
    "labels.unit=\"fastpath-check.service\"",
    "jsonPayload.MESSAGE=~\"^fastpath cell check: ok=true took_ms=[0-9]+$\"",
  ])
  fastpath_second_region_has_nodes = length([
    for node in google_compute_instance.fastpath_node : node.zone
    if local.fastpath_zones[node.zone].region == local.fastpath_second_region
  ]) > 0
}

resource "google_logging_metric" "fastpath_cell_check_ok" {
  project     = local.gcp_project_id
  name        = "fastpath_cell_check_ok"
  description = "A second-region fast path node passed its minute cell check (docs/design/fast-admission-regions.md section 6)."
  filter      = local.fastpath_cell_check_ok_filter

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "fastpath_cell_check_absent" {
  project      = local.gcp_project_id
  display_name = "TR Fast path: second region cell check silent"
  combiner     = "OR"
  severity     = "ERROR"
  enabled      = local.fastpath_second_region_has_nodes

  conditions {
    display_name = "No second-region fast path node passed the cell check for 15 minutes"
    condition_absent {
      filter = join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"logging.googleapis.com/user/${google_logging_metric.fastpath_cell_check_ok.name}\"",
        "resource.labels.zone = starts_with(\"${local.fastpath_second_region}-\")",
      ])
      # With the minute that a point stays in the window below: fifteen minutes.
      duration = "840s"

      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }

      trigger {
        count = 1
      }
    }
  }

  # The longest there is, as for "nothing compared" above: here no data is the fault.
  alert_strategy {
    auto_close = "604800s"
  }

  documentation {
    content   = "No fast path node in ${local.fastpath_second_region} has passed its check of itself for 15 minutes. Customers depend on that region as soon as TR_FASTPATH_CELLS names it or a load balancer leads to it. What to do: docs/runbooks/fastpath-alerts.md in Lore-Hex/quill-router."
    mime_type = "text/markdown"
  }

  notification_channels = local.fastpath_alert_channels
}
